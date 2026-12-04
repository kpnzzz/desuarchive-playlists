from datetime import timedelta
from pathlib import Path
import tempfile
import unittest

from desuarchive_playlists.automation import LocalPlaylistWorker
from desuarchive_playlists.automation_inbox import ManifestInbox
from desuarchive_playlists.manifest import fingerprint_manifest
from desuarchive_playlists.oauth import OAuthError
from desuarchive_playlists.youtube import ChannelCandidate, YouTubeHTTPError
from tests.test_youtube import manifest_with_videos
from tests.test_youtube_backlog import FakeBacklogAdapter, FakeClock, _manager, _ready_store


class Adapter(FakeBacklogAdapter):
    def list_channels(self):
        self.calls.append(('channels',))
        return [ChannelCandidate('UC-window', 'Window')]


class AutomationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.store, self.manifest = _ready_store(root / 'db.sqlite', 2)
        self.store.connection.execute('DELETE FROM manifest_approvals')
        self.inbox = ManifestInbox(root / 'inbox')
        self.clock = FakeClock()
        self.adapter = Adapter()
        manager = _manager(self.store, self.adapter)
        policy = manager.prepare_policy('UC-window', 'UC-window', daily_quota_limit=159, quota_reserve=0, validation_freshness='prior_accepted')
        self.fp = policy['policy_fingerprint']
        manager.approve_policy(self.fp, self.fp)
        self.worker = self.new_worker()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def new_worker(self, enabled=True):
        return LocalPlaylistWorker(self.store, self.inbox, self.fp, lambda: self.adapter, clock=self.clock, sleeper=self.clock.sleep, writes_enabled=enabled)

    def test_idle_pause_disabled_and_receipt_gate(self):
        self.assertFalse(self.worker.snapshot()['paused'])
        self.worker.set_paused(False)
        self.assertEqual(self.worker.tick()['state'], 'idle')
        self.assertEqual(self.store.get_approval_state(self.manifest['fingerprint']), 'unapproved')
        self.assertEqual(self.adapter.calls, [])

    def test_disabled_start_does_not_seed_pause_and_status_has_local_channel(self):
        with tempfile.TemporaryDirectory() as directory:
            store, manifest = _ready_store(Path(directory) / 'state.sqlite')
            try:
                inbox = ManifestInbox(Path(directory) / 'inbox')
                inbox.write(manifest)
                disabled = LocalPlaylistWorker(store, inbox, None, lambda: self.fail('unexpected adapter'))
                status = disabled.snapshot()
                self.assertEqual(status['inbox_count'], 1)
                self.assertEqual(status['confirmed_channel']['channel_id'], 'UC-window')
                enabled = LocalPlaylistWorker(store, inbox, 'explicit', lambda: self.adapter, writes_enabled=True)
                self.assertFalse(enabled.snapshot()['paused'])
                enabled.set_paused(True)
                self.assertTrue(LocalPlaylistWorker(store, inbox, 'explicit', lambda: self.adapter, writes_enabled=True).snapshot()['paused'])
            finally:
                store.close()
        self.inbox.write(self.manifest)
        disabled = self.new_worker(False)
        self.assertEqual(disabled.tick()['state'], 'disabled')
        self.worker.set_paused(True)
        self.assertTrue(self.new_worker().snapshot()['paused'])
        self.assertEqual(self.worker.tick()['state'], 'paused')
        self.assertEqual(self.adapter.calls, [])

    def test_receipt_enqueue_and_resume_same_playlist_after_restart(self):
        self.inbox.write(self.manifest)
        original = self.adapter.insert_playlist_item
        def pause_after_first(*args):
            result = original(*args)
            self.worker.set_paused(True)
            return result
        self.adapter.insert_playlist_item = pause_after_first
        self.assertEqual(self.worker.tick()['state'], 'paused')
        self.assertEqual(len(self.adapter.items), 1)
        self.adapter.insert_playlist_item = original
        self.worker.set_paused(False)
        self.assertEqual(self.new_worker().tick()['state'], 'ready')
        self.assertEqual(len(self.adapter.items), 2)
        self.assertEqual(len([c for c in self.adapter.calls if c[0] == 'create']), 1)
        for _ in range(2):
            self.new_worker().tick()
        self.assertEqual(len(self.adapter.items), 2)
        self.assertEqual(self.store.connection.execute('SELECT COUNT(*) FROM youtube_backlog_references').fetchone()[0], 2)

    def test_later_capture_skips_local_history_even_after_remote_removal(self):
        self.inbox.write(self.manifest)
        self.worker.tick()
        self.assertEqual(len(self.adapter.items), 2)
        self.adapter.items.clear()  # A manual remote removal does not erase local success.
        second = manifest_with_videos(3, thread_number='920000002')
        second['playlist']['title'] = '/bleep/'
        second['fingerprint'] = fingerprint_manifest(second)
        self.store.accept_manifest(second)
        self.inbox.write(second)
        self.clock.now += timedelta(days=1)
        self.worker.tick()
        rows = self.store.connection.execute("SELECT video_id, state, reason FROM youtube_backlog_references WHERE thread_number = ? ORDER BY source_ordinal", ('920000002',)).fetchall()
        self.assertEqual([(r['state'], r['reason']) for r in rows], [('unavailable', 'already_added'), ('unavailable', 'already_added'), ('waiting', None)])
        links = self.store.connection.execute('SELECT s.reference_id, r.state, r.video_id FROM automation_duplicate_skips s JOIN youtube_backlog_references r ON r.reference_id=s.inserted_reference_id').fetchall()
        self.assertEqual({(r['state'], r['video_id']) for r in links}, {('inserted', '00000000000'), ('inserted', '00000000001')})
        self.assertEqual(self.worker.snapshot()['waiting_distinct_videos'], 1)
        self.assertEqual(len([c for c in self.adapter.calls if c[0] == 'insert']), 2)

    def test_waiting_duplicate_is_skipped_without_changing_active_batch(self):
        self.inbox.write(self.manifest)
        original = self.adapter.insert_playlist_item
        def pause_after_first(*args):
            result = original(*args)
            self.worker.set_paused(True)
            return result
        self.adapter.insert_playlist_item = pause_after_first
        self.worker.tick()
        second = manifest_with_videos(1, thread_number='920000002')
        second['playlist']['title'] = '/bleep/'
        second['fingerprint'] = fingerprint_manifest(second)
        self.store.accept_manifest(second)
        self.store.approve_manifest(second['fingerprint'], second['fingerprint'])
        from desuarchive_playlists.youtube import VideoValidation
        self.store.save_video_validations(second['fingerprint'], [VideoValidation(second['youtube'][0]['video_id'], 'accepted', 'usable', 'public', 'processed')])
        _manager(self.store, self.adapter).enqueue_manifest(second['fingerprint'])
        before = [tuple(r) for r in self.store.connection.execute('SELECT reference_id, video_id, state FROM youtube_backlog_references WHERE batch_id IS NOT NULL ORDER BY reference_id')]
        self.worker._skip_previously_inserted()
        after = [tuple(r) for r in self.store.connection.execute('SELECT reference_id, video_id, state FROM youtube_backlog_references WHERE batch_id IS NOT NULL ORDER BY reference_id')]
        self.assertEqual(before, after)
        self.adapter.insert_playlist_item = original
        self.worker.set_paused(False)
        self.worker.tick()
        self.assertEqual(len(self.adapter.items), 2)
        self.assertEqual(self.store.connection.execute("SELECT reason FROM youtube_backlog_references WHERE thread_number='920000002'").fetchone()[0], 'already_added')

    def test_success_history_and_skip_links_survive_reauthorization_cleanup(self):
        self.inbox.write(self.manifest)
        self.worker.tick()
        second = manifest_with_videos(1, thread_number='920000002')
        second['playlist']['title'] = '/bleep/'
        second['fingerprint'] = fingerprint_manifest(second)
        self.store.accept_manifest(second)
        self.store.approve_manifest(second['fingerprint'], second['fingerprint'])
        from desuarchive_playlists.youtube import VideoValidation
        self.store.save_video_validations(second['fingerprint'], [VideoValidation(second['youtube'][0]['video_id'], 'accepted', 'usable', 'public', 'processed')])
        _manager(self.store, self.adapter).enqueue_manifest(second['fingerprint'])
        self.store.delete_youtube_data(preserve_backlog=True)
        self.worker._skip_previously_inserted()
        self.assertEqual(self.store.connection.execute('SELECT COUNT(*) FROM automation_duplicate_skips').fetchone()[0], 1)
        self.assertEqual(self.store.connection.execute("SELECT COUNT(*) FROM youtube_backlog_references WHERE state='inserted'").fetchone()[0], 2)

    def test_cancelled_and_uncommitted_receipts_ignored(self):
        self.inbox.write(self.manifest)
        self.store.cancel_manifest(self.manifest['fingerprint'], self.manifest['fingerprint'])
        self.worker.set_paused(False)
        self.assertEqual(self.worker.tick()['state'], 'idle')
        self.assertFalse(self.adapter.calls)

    def test_channel_mismatch_and_revocation_fail_closed(self):
        self.inbox.write(self.manifest)
        self.worker.set_paused(False)
        self.adapter.list_channels = lambda: [ChannelCandidate('UC-other', 'Other')]
        self.assertEqual(self.worker.tick()['state'], 'channel_mismatch')
        self.assertEqual(self.store.get_approval_state(self.manifest['fingerprint']), 'unapproved')
        self.store.mark_oauth_reauthorization_required()
        self.clock.now += timedelta(seconds=61)
        self.assertEqual(self.worker.tick()['state'], 'authorization_required')
        self.assertEqual(len(self.adapter.items), 0)

    def test_multiple_receipts_wait_for_quota_and_then_enter_the_fifo(self):
        self.inbox.write(self.manifest)
        self.worker.set_paused(False)
        self.store.record_youtube_api_read('channels.list', 159, created_at=self.clock().isoformat())
        quota_status = self.worker.tick()
        self.assertEqual(quota_status['state'], 'quota_wait')
        self.assertEqual((quota_status['expected_distinct_videos'], quota_status['pending_validation_distinct_videos'], quota_status['pending_manifest_count']), (2, 2, 1))
        second = manifest_with_videos(3, thread_number='920000002')
        second['youtube'] = second['youtube'][2:]
        second['playlist']['title'] = '/bleep/'
        second['fingerprint'] = fingerprint_manifest(second)
        self.store.accept_manifest(second)
        self.inbox.write(second)
        status = self.worker.tick()
        self.assertEqual((status['expected_distinct_videos'], status['pending_validation_distinct_videos'], status['pending_manifest_count']), (3, 3, 2))
        self.assertEqual([item['thread_number'] for item in self.worker._receipts()],
                         [self.manifest['thread_number'], second['thread_number']])
        self.assertEqual(self.adapter.calls, [])
        self.clock.now += timedelta(days=1)
        self.assertEqual(self.worker.tick()['state'], 'ready')
        self.assertEqual(len(self.adapter.items), 2)
        self.assertEqual(self.worker._receipts(), [])
        row = self.store.connection.execute(
            'SELECT state FROM youtube_backlog_references WHERE thread_number = ?',
            (second['thread_number'],),
        ).fetchone()
        self.assertEqual(row['state'], 'waiting')
        status = self.worker.snapshot()
        self.assertEqual((status['expected_distinct_videos'], status['pending_validation_distinct_videos'], status['pending_manifest_count']), (1, 0, 0))

    def test_snapshot_deduplicates_receipts_and_excludes_local_history(self):
        self.store.approve_manifest(self.manifest['fingerprint'], self.manifest['fingerprint'])
        _manager(self.store, self.adapter).enqueue_manifest(self.manifest['fingerprint'])
        self.store.connection.execute("UPDATE youtube_backlog_references SET state='inserted' WHERE source_ordinal=0")
        second = manifest_with_videos(5, thread_number='920000002')
        second['playlist']['title'] = '/bleep/'
        second['fingerprint'] = fingerprint_manifest(second)
        self.store.accept_manifest(second)
        self.inbox.write(second)
        third = manifest_with_videos(5, thread_number='920000003')
        third['playlist']['title'] = '/bleep/'
        third['fingerprint'] = fingerprint_manifest(third)
        self.store.accept_manifest(third)
        self.inbox.write(third)
        self.store.approve_manifest(third['fingerprint'], third['fingerprint'])
        self.store.cancel_manifest(third['fingerprint'], third['fingerprint'])
        self.store.connection.execute("""
            INSERT INTO youtube_backlog_references
                (manifest_fingerprint, source_ordinal, thread_number, video_id, enqueue_at, state)
            SELECT ?, 0, ?, video_id, enqueue_at, 'waiting'
            FROM youtube_backlog_references WHERE manifest_fingerprint=? AND source_ordinal=0
        """, (third['fingerprint'], third['thread_number'], self.manifest['fingerprint']))
        status = self.worker.set_paused(True)
        self.assertEqual((status['waiting_distinct_videos'], status['validated_waiting_distinct_videos'], status['expected_distinct_videos'], status['pending_validation_distinct_videos'], status['pending_manifest_count']), (2, 1, 4, 3, 1))
        self.assertEqual(self.adapter.calls, [])

    def test_snapshot_uses_local_terminal_results_and_allocated_ids_during_transition(self):
        self.inbox.write(self.manifest)
        self.store.approve_manifest(self.manifest['fingerprint'], self.manifest['fingerprint'])
        _manager(self.store, self.adapter).enqueue_manifest(self.manifest['fingerprint'])
        # A crash can leave an enqueued receipt before its processed marker.
        before = self.worker.snapshot()
        self.assertEqual((before['expected_distinct_videos'], before['pending_validation_distinct_videos'], before['pending_manifest_count']), (2, 0, 1))
        self.store.connection.execute("UPDATE youtube_backlog_references SET state='allocated' WHERE source_ordinal=0")
        self.store.connection.execute("UPDATE youtube_backlog_references SET state='unavailable' WHERE source_ordinal=1")
        after = self.worker.snapshot()
        self.assertEqual((after['expected_distinct_videos'], after['pending_validation_distinct_videos'], after['pending_manifest_count']), (0, 0, 1))
        self.assertEqual(self.adapter.calls, [])

    def test_unmatched_receipt_and_cancelled_queued_items_fail_closed(self):
        orphan = dict(self.manifest)
        orphan['thread_number'] = '999999999'
        self.worker.inbox = type('Inbox', (), {'scan': lambda self: iter([orphan])})()
        self.worker.set_paused(False)
        status = self.worker.snapshot()
        self.assertEqual((status['inbox_count'], status['expected_distinct_videos'], status['pending_manifest_count']), (1, 0, 0))
        self.assertEqual(self.worker.tick()['state'], 'idle')
        self.assertEqual(self.adapter.calls, [])
        self.worker.inbox = self.inbox
        self.inbox.write(self.manifest)
        original = self.adapter.insert_playlist_item
        def cancel_after_first(*args):
            result = original(*args)
            self.store.cancel_manifest(self.manifest['fingerprint'], self.manifest['fingerprint'])
            return result
        self.adapter.insert_playlist_item = cancel_after_first
        self.worker.tick()
        self.assertEqual(self.worker.tick()['state'], 'blocked')
        self.assertEqual(len(self.adapter.items), 1)

    def test_retry_deadline_and_quota_reservations(self):
        self.inbox.write(self.manifest)
        self.worker.set_paused(False)
        def fail(*args):
            raise YouTubeHTTPError('private token', status_code=503)
        self.adapter.insert_playlist_item = fail
        def pause_during_wait(seconds):
            self.clock.sleep(seconds)
            self.worker.set_paused(True)
        self.worker.sleeper = pause_during_wait
        snapshot = self.worker.tick()
        self.assertEqual(snapshot['state'], 'paused')
        deadline = snapshot['next_run_at']
        self.assertIsNotNone(deadline)
        count = len(self.adapter.calls)
        second = manifest_with_videos(3, thread_number='920000002')
        second['playlist']['title'] = '/bleep/'
        second['fingerprint'] = fingerprint_manifest(second)
        self.store.accept_manifest(second)
        self.inbox.write(second)
        self.worker.set_paused(False)
        waiting = self.worker.tick()
        self.assertEqual(waiting['state'], 'waiting')
        self.assertEqual((waiting['expected_distinct_videos'], waiting['pending_validation_distinct_videos'], waiting['pending_manifest_count']), (1, 1, 1))
        self.assertEqual(len(self.adapter.calls), count)
        self.assertNotIn('private token', str(snapshot))
        self.assertGreaterEqual(snapshot['quota_used_units'], 52)

    def test_full_178_video_window_uses_one_playlist_and_bounded_reads(self):
        with tempfile.TemporaryDirectory() as directory:
            store, manifest = _ready_store(Path(directory) / 'state.sqlite', 178)
            try:
                inbox = ManifestInbox(Path(directory) / 'inbox')
                inbox.write(manifest)
                adapter, clock = Adapter(), FakeClock()
                manager = _manager(store, adapter)
                policy = manager.prepare_policy('UC-window', 'UC-window', daily_quota_limit=10000, quota_reserve=1000, validation_freshness='same_window')
                fp = policy['policy_fingerprint']
                manager.approve_policy(fp, fp)
                worker = LocalPlaylistWorker(store, inbox, fp, lambda: adapter, clock=clock, sleeper=clock.sleep, writes_enabled=True)
                result = worker.tick()
                self.assertEqual(result['state'], 'ready')
                self.assertEqual(len(adapter.items), 178)
                self.assertEqual(len([c for c in adapter.calls if c[0] == 'create']), 1)
                self.assertLessEqual(result['quota_used_units'], 8960)
                self.assertLessEqual(len([c for c in adapter.calls if c[0] == 'list_items']), 1)
                self.assertEqual(result['privacy_status'], 'private')
                self.assertEqual(result['window_capacity'], 178)
            finally:
                store.close()

    def test_receipts_follow_database_accept_order_not_scan_order(self):
        second = manifest_with_videos(2, thread_number='920000002')
        second['playlist']['title'] = '/bleep/'
        second['fingerprint'] = fingerprint_manifest(second)
        self.store.accept_manifest(second)
        self.worker.inbox = type('Inbox', (), {'scan': lambda self: iter([second, self_manifest])})()
        self_manifest = self.manifest
        self.worker.tick()
        rows = self.store.connection.execute('SELECT thread_number, MIN(enqueue_at) t FROM youtube_backlog_references GROUP BY thread_number ORDER BY t').fetchall()
        self.assertEqual([r['thread_number'] for r in rows], [self.manifest['thread_number'], second['thread_number']])

    def test_auth_failure_and_channel_mismatch_are_rate_limited(self):
        self.inbox.write(self.manifest)
        calls = []
        def fail_factory():
            calls.append(1)
            raise OAuthError('secret token')
        self.worker.adapter_factory = fail_factory
        result = self.worker.tick()
        self.assertEqual(result['state'], 'authorization_required')
        self.assertTrue(result['message'])
        self.assertNotIn('secret token', str(result))
        self.worker.tick()
        self.assertEqual(len(calls), 1)
        self.clock.now += timedelta(seconds=61)
        self.worker.tick()
        self.assertEqual(len(calls), 2)

    def test_long_retry_after_and_manual_whole_second_fifo(self):
        self.worker._cooldown('error', 7200)
        self.assertEqual(self.worker._cooldown_until, self.clock.now + timedelta(seconds=7200))
        self.worker._cooldown('error', 'invalid')
        self.assertEqual(self.worker._cooldown_until, self.clock.now + timedelta(seconds=60))
        self.worker._cooldown_until = None
        self.store.approve_manifest(self.manifest['fingerprint'], self.manifest['fingerprint'])
        manager = _manager(self.store, self.adapter)
        manager.enqueue_manifest(self.manifest['fingerprint'], enqueue_at=self.clock().isoformat().replace('+00:00', 'Z'))
        second = manifest_with_videos(2, thread_number='920000002')
        second['playlist']['title'] = '/bleep/'
        second['fingerprint'] = fingerprint_manifest(second)
        self.store.accept_manifest(second)
        self.inbox.write(second)
        self.worker.tick()
        rows = self.store.connection.execute('SELECT thread_number, MIN(enqueue_at) t FROM youtube_backlog_references GROUP BY thread_number ORDER BY t').fetchall()
        self.assertEqual([r['thread_number'] for r in rows], [self.manifest['thread_number'], second['thread_number']])


if __name__ == '__main__':
    unittest.main()
