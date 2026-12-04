from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
import os

from desuarchive_playlists.manifest import canonical_json, fingerprint_manifest
from desuarchive_playlists.storage import MIGRATIONS, ManifestStore, WritePlanError
from desuarchive_playlists.youtube import ChannelCandidate, VideoValidation, YouTubeHTTPError, YouTubePage, YOUTUBE_WRITE_SCOPE
from desuarchive_playlists.youtube_backlog import (
    BacklogApprovalError,
    BacklogBlockedError,
    BacklogError,
    QuotaWindowBacklog,
    maximum_window_videos,
    required_window_units,
)
from desuarchive_playlists.youtube_writer import QuotaAwarePlaylistWriter, WriterBlockedError
from tests.test_youtube import manifest_with_videos


NOW = datetime(2026, 9, 19, 17, 45, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self):
        self.now = NOW
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += timedelta(seconds=seconds)


def _manager(store, adapter, **kwargs):
    clock = FakeClock()
    manager = QuotaWindowBacklog(store, adapter, clock=clock, sleeper=clock.sleep, **kwargs)
    manager.fake_clock = clock
    return manager


class FakeBacklogAdapter:
    profile = "write"
    scope = YOUTUBE_WRITE_SCOPE

    def __init__(self):
        self.playlist = None
        self.items = []
        self.calls = []
        self.create_errors = []
        self.item_errors = []
        self.video_payloads = {}
        self.video_errors = []

    def create_playlist(self, title, description, *, privacy_status="private"):
        self.calls.append(("create", title, privacy_status))
        if self.playlist is None:
            self.playlist = {
                "id": "PL-window",
                "title": title,
                "description": description,
                "privacy_status": privacy_status,
            }
        if self.create_errors:
            raise self.create_errors.pop(0)
        return {"id": self.playlist["id"]}

    def list_playlists(self, *, marker=None, page_token=None):
        self.calls.append(("list_playlists", page_token))
        return YouTubePage((self.playlist,) if self.playlist is not None else (), None)

    def list_playlist_items(self, playlist_id, *, page_token=None):
        self.calls.append(("list_items", playlist_id, page_token))
        if self.item_errors:
            raise self.item_errors.pop(0)
        return YouTubePage(tuple(self.items), None)

    def list_videos(self, video_ids):
        self.calls.append(("list_videos", tuple(video_ids)))
        if self.video_errors:
            raise self.video_errors.pop(0)
        items = []
        for video_id in video_ids:
            value = self.video_payloads.get(video_id, "accepted")
            if value == "accepted":
                items.append(
                    {
                        "id": video_id,
                        "status": {"privacyStatus": "public", "uploadStatus": "processed"},
                    }
                )
        return {"items": items}

    def insert_playlist_item(self, playlist_id, video_id):
        self.calls.append(("insert", playlist_id, video_id))
        item = {"id": f"PI-{len(self.items)}", "video_id": video_id}
        self.items.append(item)
        return item


def _ready_store(path: Path, count: int = 2, *, thread_number: str = "920000001"):
    store = ManifestStore(path)
    manifest = manifest_with_videos(count, thread_number=thread_number)
    manifest["playlist"]["title"] = "/bleep/"
    manifest["fingerprint"] = fingerprint_manifest(manifest)
    store.accept_manifest(manifest)
    store.approve_manifest(manifest["fingerprint"], manifest["fingerprint"])
    store.store_oauth_metadata([YOUTUBE_WRITE_SCOPE])
    store.replace_channel_candidates([ChannelCandidate("UC-window", "Window")])
    store.select_channel("UC-window", "UC-window")
    store.save_video_validations(
        manifest["fingerprint"],
        [VideoValidation(item["video_id"], "accepted", "usable", "public", "processed") for item in manifest["youtube"]],
    )
    return store, manifest


class BacklogTests(unittest.TestCase):
    def test_recovery_rejects_unsafe_states_and_remote_prefixes(self):
        cases = ('short', 'extension', 'order', 'item_id', 'missing_item_id', 'allocated_id', 'public', 'wrong_playlist', 'reason', 'reference', 'terminal', 'unapproved', 'lease', 'active_batch', 'quota', 'read_error', 'repeated_page')
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                store, manifest = _ready_store(Path(directory) / 'state.sqlite3', 3)
                try:
                    adapter = FakeBacklogAdapter()
                    manager = _manager(store, adapter, worker_id='test')
                    policy = manager.prepare_policy('UC-window', 'UC-window', daily_quota_limit=251, quota_reserve=50, validation_freshness='prior_accepted')
                    fp = policy['policy_fingerprint']
                    manager.approve_policy(fp, fp)
                    manager.enqueue_manifest(manifest['fingerprint'])
                    batch_id = manager.run_window(max_operations=1)['batches'][0]['batch_id']
                    batch = manager._get_batch(batch_id)
                    pending = store.connection.execute("SELECT reference_id, video_id FROM youtube_backlog_references WHERE batch_id = ? AND state = 'allocated' ORDER BY reference_id", (batch_id,)).fetchall()
                    attempt = manager._reserve(batch, manager._get_policy(fp), 'playlistItems.insert', 50, NOW, reference_id=pending[0]['reference_id'])
                    manager._attempt(attempt, 'failed', reason='SERVICE_UNAVAILABLE', current=NOW)
                    manager._update_batch(batch_id, state='blocked', block_reason='playlist_item_insert_failed')
                    playlist_id = 'PL-window'
                    if case == 'short':
                        adapter.items.clear()
                    elif case == 'extension':
                        adapter.items.extend({'id': f'PI-{i}', 'video_id': row['video_id']} for i, row in enumerate(pending, 1))
                    elif case == 'order':
                        adapter.items[0]['video_id'] = pending[0]['video_id']
                    elif case == 'item_id':
                        adapter.items[0]['id'] = 'PI-changed'
                    elif case == 'missing_item_id':
                        adapter.items[0]['id'] = ''
                    elif case == 'allocated_id':
                        store.connection.execute('UPDATE youtube_backlog_references SET remote_item_id = ? WHERE reference_id = ?', ('PI-unexplained', pending[0]['reference_id']))
                    elif case == 'public':
                        adapter.playlist['privacy_status'] = 'public'
                    elif case == 'wrong_playlist':
                        playlist_id = 'PL-other'
                    elif case == 'reason':
                        store.connection.execute("UPDATE youtube_backlog_attempts SET reason = 'other' WHERE id = ?", (attempt,))
                    elif case == 'reference':
                        store.connection.execute('UPDATE youtube_backlog_attempts SET reference_id = ? WHERE id = ?', (pending[1]['reference_id'], attempt))
                    elif case == 'terminal':
                        store.connection.execute("UPDATE youtube_backlog_batches SET block_reason = 'playlist_item_retry_failed' WHERE batch_id = ?", (batch_id,))
                    elif case == 'unapproved':
                        store.connection.execute("UPDATE youtube_backlog_policies SET approval_state = 'cancelled' WHERE policy_fingerprint = ?", (fp,))
                    elif case == 'lease':
                        manager._acquire_lease(batch_id, NOW)
                    elif case == 'active_batch':
                        store.connection.execute("INSERT INTO youtube_backlog_batches SELECT 'other', policy_fingerprint, playlist_title, 'other-marker', description, privacy_status, quota_day, 'running', 'other-playlist', NULL, NULL, NULL, created_at, updated_at FROM youtube_backlog_batches WHERE batch_id = ?", (batch_id,))
                    elif case == 'quota':
                        store.record_youtube_api_read('channels.list', 51, created_at='2026-09-19T17:45:00Z')
                    elif case == 'read_error':
                        adapter.item_errors = [YouTubeHTTPError('temporary', status_code=503)]
                    elif case == 'repeated_page':
                        adapter.list_playlist_items = lambda playlist_id, **kwargs: YouTubePage(tuple(adapter.items), 'repeat')
                    with self.assertRaises((BacklogBlockedError, BacklogApprovalError, BacklogError)):
                        manager.recover_service_unavailable(batch_id, playlist_id, policy_fingerprint=fp)
                    self.assertEqual(manager._get_batch(batch_id)['state'], 'blocked')
                    self.assertEqual(store.connection.execute('SELECT status, quota_units FROM youtube_backlog_attempts WHERE id = ?', (attempt,)).fetchone()[:], ('failed', 50))
                    self.assertEqual(len([c for c in adapter.calls if c[0] == 'insert']), 1)
                    self.assertEqual(len([c for c in adapter.calls if c[0] == 'create']), 1)
                finally:
                    store.close()

    def test_recover_service_unavailable_after_sixteen_inserts(self):
        for remote_has_failed_item in (False, True):
            with self.subTest(remote_has_failed_item=remote_has_failed_item), tempfile.TemporaryDirectory() as directory:
                store, manifest = _ready_store(Path(directory) / "state.sqlite3", 20)
                try:
                    adapter = FakeBacklogAdapter()
                    manager = _manager(store, adapter, worker_id="test")
                    policy = manager.prepare_policy("UC-window", "UC-window", daily_quota_limit=1101, quota_reserve=50, validation_freshness="prior_accepted")
                    manager.approve_policy(policy["policy_fingerprint"], policy["policy_fingerprint"])
                    manager.enqueue_manifest(manifest["fingerprint"])
                    batch_id = manager.run_window(max_operations=16)["batches"][0]["batch_id"]
                    batch = manager._get_batch(batch_id)
                    reference = store.connection.execute("SELECT reference_id, video_id FROM youtube_backlog_references WHERE batch_id = ? AND state = 'allocated' ORDER BY reference_id LIMIT 1", (batch_id,)).fetchone()
                    attempt = manager._reserve(batch, manager._get_policy(policy["policy_fingerprint"]), "playlistItems.insert", 50, NOW, reference_id=reference["reference_id"])
                    manager._attempt(attempt, "failed", reason="SERVICE_UNAVAILABLE", current=NOW)
                    manager._update_batch(batch_id, state="blocked", block_reason="playlist_item_insert_failed", updated_at="2026-09-19T17:45:00Z")
                    if remote_has_failed_item:
                        adapter.items.append({"id": "PI-16", "video_id": reference["video_id"]})
                    def paginated_items(playlist_id, *, page_token=None):
                        adapter.calls.append(('list_items', playlist_id, page_token))
                        start = int(page_token or 0)
                        end = min(start + 7, len(adapter.items))
                        return YouTubePage(tuple(adapter.items[start:end]), str(end) if end < len(adapter.items) else None)
                    adapter.list_playlist_items = paginated_items
                    manager.recover_service_unavailable(batch_id, "PL-window", policy_fingerprint=policy["policy_fingerprint"])
                    self.assertEqual(manager._get_batch(batch_id)["state"], "running")
                    self.assertEqual(store.connection.execute("SELECT status, reason, quota_units FROM youtube_backlog_attempts WHERE id = ?", (attempt,)).fetchone()[:], ("failed", "SERVICE_UNAVAILABLE", 50))
                    self.assertEqual(store.connection.execute("SELECT state FROM youtube_backlog_references WHERE reference_id = ?", (reference["reference_id"],)).fetchone()[0], "inserted" if remote_has_failed_item else "allocated")
                    self.assertEqual(len([c for c in adapter.calls if c[0] == "insert"]), 16)
                    self.assertEqual(len([c for c in adapter.calls if c[0] == "create"]), 1)
                    manager.run_window(policy_fingerprint=policy["policy_fingerprint"], max_operations=1)
                    self.assertEqual(len([item for item in adapter.items if item['video_id'] == reference['video_id']]), 1)
                    self.assertEqual(len([c for c in adapter.calls if c[0] == 'insert']), 17)
                    self.assertEqual(len([c for c in adapter.calls if c[0] == 'create']), 1)
                finally:
                    store.close()

    def _paced_fixture(self, directory, count=10):
        store, manifest = _ready_store(Path(directory) / "state.sqlite3", count)
        adapter = FakeBacklogAdapter()
        manager = _manager(store, adapter, worker_id="test")
        policy = manager.prepare_policy("UC-window", "UC-window", daily_quota_limit=50 * (count + 2) + 1, quota_reserve=50, validation_freshness="prior_accepted")
        manager.approve_policy(policy["policy_fingerprint"], policy["policy_fingerprint"])
        manager.enqueue_manifest(manifest["fingerprint"])
        return store, adapter, manager

    def test_pacing_across_bounded_runs_with_subsecond_success(self):
        with tempfile.TemporaryDirectory() as directory:
            store, adapter, manager = self._paced_fixture(directory)
            try:
                manager.fake_clock.now += timedelta(microseconds=900000)
                manager.run_window(max_operations=5)
                self.assertEqual(len(adapter.items), 5)
                manager.run_window(max_operations=1)
                self.assertEqual(manager.fake_clock.sleeps, [5.0])
                self.assertEqual(len(adapter.items), 6)
            finally:
                store.close()

    def test_retry_exhaustion_and_new_quota_day_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            store, adapter, manager = self._paced_fixture(directory)
            try:
                original = adapter.insert_playlist_item
                failures = [YouTubeHTTPError("temporary", status_code=400, reason="SERVICE_UNAVAILABLE") for _ in range(4)]
                post_times = []
                def insert(playlist_id, video_id):
                    post_times.append(manager.fake_clock.now)
                    if failures:
                        adapter.calls.append(("insert", playlist_id, video_id))
                        raise failures.pop(0)
                    return original(playlist_id, video_id)
                adapter.insert_playlist_item = insert
                result = manager.run_window(max_operations=1)
                self.assertEqual(sum(manager.fake_clock.sleeps), 210)
                self.assertEqual([(b - a).total_seconds() for a, b in zip(post_times, post_times[1:])], [30, 60, 120])
                batch = result["batches"][0]
                self.assertEqual(batch["block_reason"], "insert_retry_exhausted")
                self.assertEqual(batch["next_run_at"], "2026-09-20T07:00:00Z")
                attempts = store.connection.execute("SELECT status, reason, attempt_number, quota_units FROM youtube_backlog_attempts WHERE operation='playlistItems.insert' ORDER BY id").fetchall()
                self.assertEqual([tuple(row) for row in attempts], [("ambiguous", "SERVICE_UNAVAILABLE", n, 50) for n in range(1, 5)])
                manager.run_window(max_operations=1)
                self.assertEqual(len([c for c in adapter.calls if c[0] == "insert"]), 4)
                manager.fake_clock.now = datetime(2026, 9, 20, 7, tzinfo=timezone.utc)
                manager.run_window(max_operations=1)
                self.assertEqual(len(adapter.items), 1)
                self.assertEqual(store.connection.execute("SELECT quota_day FROM youtube_backlog_attempts WHERE operation='playlistItems.insert' ORDER BY id DESC LIMIT 1").fetchone()[0], "2026-09-20")
            finally:
                store.close()

    def test_ambiguous_success_visible_during_wait_is_adopted(self):
        with tempfile.TemporaryDirectory() as directory:
            store, adapter, manager = self._paced_fixture(directory)
            try:
                original = adapter.insert_playlist_item
                def insert(playlist_id, video_id):
                    adapter.calls.append(("insert", playlist_id, video_id))
                    manager.fake_clock.pending_video = video_id
                    raise TimeoutError()
                adapter.insert_playlist_item = insert
                sleep = manager.fake_clock.sleep
                def delayed_visibility(seconds):
                    sleep(seconds)
                    if not adapter.items:
                        adapter.items.append({"id": "PI-late", "video_id": manager.fake_clock.pending_video})
                manager.sleeper = delayed_visibility
                manager.run_window(max_operations=1)
                self.assertEqual(len([c for c in adapter.calls if c[0] == "insert"]), 1)
                self.assertEqual(len(adapter.items), 1)
                self.assertEqual(store.connection.execute("SELECT status FROM youtube_backlog_attempts WHERE operation='playlistItems.insert'").fetchone()[0], "reconciled")
            finally:
                store.close()

    def test_interrupted_retry_wait_preserves_deadline_and_allowance(self):
        with tempfile.TemporaryDirectory() as directory:
            store, adapter, manager = self._paced_fixture(directory)
            try:
                def insert(playlist_id, video_id):
                    adapter.calls.append(("insert", playlist_id, video_id))
                    raise TimeoutError()
                adapter.insert_playlist_item = insert
                def interrupt(seconds):
                    raise KeyboardInterrupt()
                manager.sleeper = interrupt
                with self.assertRaises(KeyboardInterrupt):
                    manager.run_window(max_operations=1)
                batch = manager.status()["batches"][0]
                self.assertEqual(batch["block_reason"], "insert_retry_wait")
                self.assertEqual(batch["next_run_at"], "2026-09-19T17:45:30Z")
                manager.run_window(max_operations=1)
                self.assertEqual(len([c for c in adapter.calls if c[0] == "insert"]), 1)
                manager.fake_clock.now += timedelta(seconds=30)
                manager.sleeper = manager.fake_clock.sleep
                manager.run_window(max_operations=1)
                attempts = store.connection.execute("SELECT attempt_number FROM youtube_backlog_attempts WHERE operation='playlistItems.insert' ORDER BY id").fetchall()
                self.assertEqual([r[0] for r in attempts], [1, 2, 3, 4])
                self.assertEqual(sum(manager.fake_clock.sleeps), 180)
            finally:
                store.close()

    def test_lost_lease_prevents_retry_post(self):
        with tempfile.TemporaryDirectory() as directory:
            store, adapter, manager = self._paced_fixture(directory)
            try:
                def insert(playlist_id, video_id):
                    adapter.calls.append(("insert", playlist_id, video_id))
                    raise TimeoutError()
                adapter.insert_playlist_item = insert
                def steal(seconds):
                    manager.fake_clock.sleep(seconds)
                    store.connection.execute("UPDATE youtube_backlog_leases SET owner = 'other'")
                manager.sleeper = steal
                with self.assertRaises(BacklogError):
                    manager.run_window(max_operations=1)
                self.assertEqual(len([c for c in adapter.calls if c[0] == "insert"]), 1)
            finally:
                store.close()

    def test_success_resets_retry_allowance_for_next_video(self):
        with tempfile.TemporaryDirectory() as directory:
            store, adapter, manager = self._paced_fixture(directory)
            try:
                original = adapter.insert_playlist_item
                per_video = {}
                def insert(playlist_id, video_id):
                    per_video[video_id] = per_video.get(video_id, 0) + 1
                    if per_video[video_id] <= 3:
                        adapter.calls.append(("insert", playlist_id, video_id))
                        raise YouTubeHTTPError("temporary", status_code=503, reason="backendError")
                    return original(playlist_id, video_id)
                adapter.insert_playlist_item = insert
                manager.run_window(max_operations=2)
                self.assertEqual(list(per_video.values()), [4, 4])
                self.assertEqual(sum(manager.fake_clock.sleeps), 420)
                self.assertEqual(len(adapter.items), 2)
            finally:
                store.close()

    def test_quota_error_during_ambiguous_reconciliation_stays_sealed(self):
        with tempfile.TemporaryDirectory() as directory:
            store, adapter, manager = self._paced_fixture(directory)
            try:
                def insert(playlist_id, video_id):
                    adapter.calls.append(("insert", playlist_id, video_id))
                    raise TimeoutError()
                def list_playlists(**kwargs):
                    raise YouTubeHTTPError("quota", status_code=403, reason="quotaExceeded")
                adapter.insert_playlist_item = insert
                adapter.list_playlists = list_playlists
                result = manager.run_window(max_operations=1)
                self.assertEqual(result["batches"][0]["state"], "sealed")
                self.assertEqual(result["batches"][0]["seal_reason"], "quota_exhausted_during_playlist_reconciliation")
                self.assertEqual(result["reference_counts"], {"waiting": 10})
                self.assertEqual(len([c for c in adapter.calls if c[0] == "insert"]), 1)
            finally:
                store.close()

    def test_long_retry_after_persists_without_sleep(self):
        with tempfile.TemporaryDirectory() as directory:
            store, adapter, manager = self._paced_fixture(directory)
            try:
                def insert(playlist_id, video_id):
                    raise YouTubeHTTPError("temporary", status_code=503, reason="backendError", retry_after=300)
                adapter.insert_playlist_item = insert
                batch = manager.run_window(max_operations=1)["batches"][0]
                self.assertEqual(batch["next_run_at"], "2026-09-19T17:50:00Z")
                self.assertEqual(batch["block_reason"], "insert_retry_wait")
                self.assertEqual(manager.fake_clock.sleeps, [])
            finally:
                store.close()

    def test_reconciliation_transient_preserves_retry_checkpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            store, adapter, manager = self._paced_fixture(directory)
            try:
                def insert(playlist_id, video_id):
                    adapter.calls.append(("insert", playlist_id, video_id))
                    raise TimeoutError()
                adapter.insert_playlist_item = insert
                original = adapter.list_playlists
                adapter.list_playlists = lambda **kwargs: (_ for _ in ()).throw(YouTubeHTTPError("temporary", status_code=503, reason="backendError"))
                batch = manager.run_window(max_operations=1)["batches"][0]
                self.assertEqual(batch["block_reason"], "insert_retry_wait")
                self.assertEqual(batch["next_run_at"], "2026-09-19T17:45:32Z")
                manager.fake_clock.now += timedelta(seconds=2)
                adapter.list_playlists = original
                manager.run_window(max_operations=1)
                attempts = store.connection.execute("SELECT attempt_number FROM youtube_backlog_attempts WHERE operation='playlistItems.insert' ORDER BY id").fetchall()
                self.assertEqual([row[0] for row in attempts], [1, 2, 3, 4])
            finally:
                store.close()

    def test_authorization_failure_does_not_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            store, adapter, manager = self._paced_fixture(directory)
            try:
                def insert(playlist_id, video_id):
                    adapter.calls.append(("insert", playlist_id, video_id))
                    raise YouTubeHTTPError("denied", status_code=401, reason="authError")
                adapter.insert_playlist_item = insert
                with self.assertRaises(BacklogBlockedError):
                    manager.run_window(max_operations=1)
                self.assertEqual(len([c for c in adapter.calls if c[0] == "insert"]), 1)
                self.assertEqual(manager.status()["batches"][0]["state"], "blocked")
            finally:
                store.close()

    def test_threshold_calculation_is_not_hardcoded(self):
        self.assertEqual(required_window_units(178), 8954)
        self.assertEqual(maximum_window_videos(9_000), 178)
        self.assertEqual(maximum_window_videos(9_000, validation_freshness="prior_accepted"), 179)

    def test_partial_day_does_not_lower_full_window_threshold(self):
        with tempfile.TemporaryDirectory() as directory:
            store, manifest = _ready_store(Path(directory) / "state.sqlite3", 1, thread_number="920000000")
            try:
                adapter = FakeBacklogAdapter()
                manager = _manager(store, adapter, worker_id="test")
                policy = manager.prepare_policy(
                    "UC-window",
                    "UC-window",
                    daily_quota_limit=151,
                    quota_reserve=50,
                    validation_freshness="same_window",
                )
                manager.approve_policy(policy["policy_fingerprint"], policy["policy_fingerprint"])
                manager.enqueue_manifest(manifest["fingerprint"])
                store.record_youtube_api_read("channels.list", 1, created_at="2026-09-19T17:45:00Z")
                result = manager.run_window()
                self.assertFalse(result["ready"])
                self.assertIn("full clean quota window", result["ready_reason"])
                self.assertEqual(result["window_capacity"], 1)
                self.assertEqual(result["next_run_at"], "2026-09-20T07:00:00Z")
                self.assertEqual(adapter.calls, [])
            finally:
                store.close()

    def test_same_window_validation_is_reserved_and_unavailable_refs_do_not_create(self):
        with tempfile.TemporaryDirectory() as directory:
            store, manifest = _ready_store(Path(directory) / "state.sqlite3", 1, thread_number="920000010")
            try:
                adapter = FakeBacklogAdapter()
                adapter.video_payloads[manifest["youtube"][0]["video_id"]] = "unavailable"
                manager = _manager(store, adapter, worker_id="test")
                policy = manager.prepare_policy(
                    "UC-window",
                    "UC-window",
                    daily_quota_limit=152,
                    quota_reserve=50,
                    validation_freshness="same_window",
                )
                manager.approve_policy(policy["policy_fingerprint"], policy["policy_fingerprint"])
                manager.enqueue_manifest(manifest["fingerprint"])
                result = manager.run_window()
                self.assertEqual([call[0] for call in adapter.calls], ["list_videos"])
                self.assertFalse(result["ready"])
                self.assertEqual(result["reference_counts"], {"unavailable": 1})
                self.assertEqual(store.connection.execute("SELECT COUNT(*) FROM youtube_backlog_batches").fetchone()[0], 0)
                journal = store.list_youtube_api_journal()
                self.assertEqual([(row["operation"], row["quota_units"]) for row in journal], [("videos.list", 1)])
            finally:
                store.close()

    def test_six_waiting_references_do_not_create_a_playlist(self):
        with tempfile.TemporaryDirectory() as directory:
            store, manifest = _ready_store(Path(directory) / "state.sqlite3", 6)
            try:
                adapter = FakeBacklogAdapter()
                manager = _manager(store, adapter, worker_id="test")
                policy = manager.prepare_policy("UC-window", "UC-window", validation_freshness="same_window")
                manager.approve_policy(policy["policy_fingerprint"], policy["policy_fingerprint"])
                manager.enqueue_manifest(manifest["fingerprint"])
                result = manager.run_window()
                self.assertFalse(result["ready"])
                self.assertEqual(adapter.calls, [])
                self.assertEqual(result["waiting_distinct_videos"], 6)
            finally:
                store.close()

    def test_mixed_batch_coalesces_video_and_preserves_thread_playlist_lookup(self):
        with tempfile.TemporaryDirectory() as directory:
            store, first = _ready_store(Path(directory) / "state.sqlite3", 2, thread_number="920000002")
            second = manifest_with_videos(1, thread_number="920000003")
            second["playlist"]["title"] = "/bleep/"
            second["youtube"][0]["video_id"] = first["youtube"][0]["video_id"]
            second["youtube"][0]["canonical_url"] = f"https://www.youtube.com/watch?v={second['youtube'][0]['video_id']}"
            second["fingerprint"] = fingerprint_manifest(second)
            try:
                store.accept_manifest(second)
                store.approve_manifest(second["fingerprint"], second["fingerprint"])
                store.save_video_validations(
                    second["fingerprint"],
                    [VideoValidation(second["youtube"][0]["video_id"], "accepted", "usable", "public", "processed")],
                )
                adapter = FakeBacklogAdapter()
                manager = _manager(store, adapter, worker_id="test")
                policy = manager.prepare_policy("UC-window", "UC-window", daily_quota_limit=201, quota_reserve=50, validation_freshness="prior_accepted")
                manager.approve_policy(policy["policy_fingerprint"], policy["policy_fingerprint"])
                manager.enqueue_manifest(first["fingerprint"], enqueue_at="2026-09-19T17:40:00Z")
                manager.enqueue_manifest(second["fingerprint"], enqueue_at="2026-09-19T17:41:00Z")
                result = manager.run_window()
                self.assertEqual([call[0] for call in adapter.calls], ["create", "list_items", "insert", "insert"])
                self.assertEqual(result["reference_counts"]["inserted"], 3)
                self.assertEqual(manager.playlist_ids_for_thread("920000002"), ["PL-window"])
                self.assertEqual(manager.playlist_ids_for_thread("920000003"), ["PL-window"])
                provenance = store.connection.execute(
                    "SELECT COUNT(*) FROM youtube_backlog_provenance WHERE batch_id LIKE 'batch:%'"
                ).fetchone()[0]
                self.assertEqual(provenance, 3)
            finally:
                store.close()

    def test_quota_exhaustion_seals_batch_and_requeues_uninserted_reference(self):
        with tempfile.TemporaryDirectory() as directory:
            store, manifest = _ready_store(Path(directory) / "state.sqlite3", 2, thread_number="920000004")
            try:
                adapter = FakeBacklogAdapter()
                manager = _manager(store, adapter, worker_id="test")
                policy = manager.prepare_policy("UC-window", "UC-window", daily_quota_limit=200, quota_reserve=50, validation_freshness="prior_accepted")
                manager.approve_policy(policy["policy_fingerprint"], policy["policy_fingerprint"])
                manager.enqueue_manifest(manifest["fingerprint"])
                result = manager.run_window()
                batch = result["batches"][0]
                self.assertEqual(batch["state"], "sealed")
                self.assertEqual(result["reference_counts"], {"inserted": 1, "waiting": 1})
                self.assertEqual(result["playlist_ids"], [])
                self.assertEqual(len([call for call in adapter.calls if call[0] == "create"]), 1)
            finally:
                store.close()

    def test_transient_item_read_does_not_seal_or_create_duplicate(self):
        with tempfile.TemporaryDirectory() as directory:
            store, manifest = _ready_store(Path(directory) / "state.sqlite3", 2, thread_number="920000005")
            try:
                adapter = FakeBacklogAdapter()
                adapter.item_errors = [YouTubeHTTPError("temporary", status_code=404, reason="playlistNotFound")]
                manager = _manager(store, adapter, worker_id="test")
                policy = manager.prepare_policy("UC-window", "UC-window", daily_quota_limit=200, quota_reserve=50, validation_freshness="prior_accepted")
                manager.approve_policy(policy["policy_fingerprint"], policy["policy_fingerprint"])
                manager.enqueue_manifest(manifest["fingerprint"])
                paused = manager.run_window()
                self.assertEqual(paused["batches"][0]["state"], "running")
                self.assertEqual(paused["batches"][0]["seal_reason"], None)
                resumed = manager.run_window(now=NOW + timedelta(seconds=3))
                self.assertEqual(len([call for call in adapter.calls if call[0] == "create"]), 1)
                self.assertEqual(manager.playlist_ids_for_thread("920000005"), ["PL-window"])
            finally:
                store.close()

    def test_private_visibility_and_remote_item_id_are_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            store, manifest = _ready_store(Path(directory) / "state.sqlite3", 2, thread_number="920000006")
            try:
                adapter = FakeBacklogAdapter()
                manager = _manager(store, adapter, worker_id="test")
                policy = manager.prepare_policy("UC-window", "UC-window", daily_quota_limit=200, quota_reserve=50, validation_freshness="prior_accepted")
                manager.approve_policy(policy["policy_fingerprint"], policy["policy_fingerprint"])
                manager.enqueue_manifest(manifest["fingerprint"])
                manager.run_window(max_operations=1)
                adapter.playlist["privacy_status"] = "public"
                with self.assertRaises(BacklogBlockedError):
                    manager.run_window(now=NOW + timedelta(seconds=3))
                batch_id = store.connection.execute("SELECT batch_id FROM youtube_backlog_batches LIMIT 1").fetchone()[0]
                reference_id = store.connection.execute("SELECT reference_id FROM youtube_backlog_references WHERE state = 'inserted' LIMIT 1").fetchone()[0]
                current_id = store.connection.execute("SELECT remote_item_id FROM youtube_backlog_references WHERE reference_id = ?", (int(reference_id),)).fetchone()[0]
                manager._set_reference_remote_id(int(reference_id), str(current_id))
                with self.assertRaises(WritePlanError):
                    manager._set_reference_remote_id(int(reference_id), "PI-other")
                self.assertIsNotNone(batch_id)
            finally:
                store.close()


class MigrationFiveTests(unittest.TestCase):
    def test_v4_legacy_state_migrates_to_sealed_batch_and_global_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite3"
            manifest = manifest_with_videos(185, thread_number="900000099")
            manifest["playlist"]["title"] = "/bleep/"
            manifest["fingerprint"] = fingerprint_manifest(manifest)
            plan_fingerprint = "sha256:b6e" + "0" * 61
            with sqlite3.connect(path) as connection:
                connection.execute("PRAGMA foreign_keys = ON")
                for migration in MIGRATIONS[:4]:
                    for statement in migration.sql.split(";"):
                        if statement.strip():
                            connection.execute(statement)
                connection.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, checksum TEXT NOT NULL, applied_at TEXT NOT NULL)")
                for migration in MIGRATIONS[:4]:
                    connection.execute(
                        "INSERT INTO schema_migrations (version, name, checksum, applied_at) VALUES (?, ?, ?, ?)",
                        (migration.version, migration.name, migration.checksum, "2026-09-19T17:00:00Z"),
                    )
                connection.execute(
                    "INSERT INTO manifests (fingerprint, thread_number, canonical_json, received_at, approval_state, complete) VALUES (?, ?, ?, ?, 'unapproved', 1)",
                    (manifest["fingerprint"], manifest["thread_number"], canonical_json(manifest), "2026-09-19T17:00:00Z"),
                )
                connection.execute("INSERT INTO youtube_channels (channel_id, title, thumbnail_url, discovered_at) VALUES ('UC-window', 'Window', NULL, '2026-09-19T17:00:00Z')")
                connection.execute(
                    "INSERT INTO youtube_write_plans (plan_fingerprint, manifest_fingerprint, channel_id, playlist_title, privacy_status, description_marker, description, items_json, policy_json, approval_state, state, playlist_id, next_run_at, block_reason, created_at, updated_at) VALUES (?, ?, 'UC-window', '/bleep/ 0919261945', 'private', 'marker-b6e', 'description', ?, ?, 'approved', 'paused', 'PL-test-historical-batch', NULL, NULL, '2026-09-19T17:00:00Z', '2026-09-19T17:00:00Z')",
                    (plan_fingerprint, manifest["fingerprint"], json.dumps([]), json.dumps({"daily_limit_units": 10000, "reserve_units": 1000, "quota_timezone": "America/Los_Angeles"})),
                )
                for ordinal, item in enumerate(manifest["youtube"]):
                    if ordinal == 150:
                        state, remote, reason = "skipped", None, "unavailable"
                    elif ordinal < 179:
                        state, remote, reason = "inserted", f"PI-{ordinal}", None
                    else:
                        state, remote, reason = "pending", None, None
                    connection.execute(
                        "INSERT INTO youtube_write_items (plan_fingerprint, ordinal, video_id, state, remote_item_id, reason, attempt_count, updated_at) VALUES (?, ?, ?, ?, ?, ?, 1, '2026-09-19T17:00:00Z')",
                        (plan_fingerprint, ordinal, item["video_id"], state, remote, reason),
                    )
                connection.execute(
                    "INSERT INTO youtube_write_attempts (plan_fingerprint, ordinal, operation, quota_day, quota_units, status, attempt_number, remote_id, reason, created_at, updated_at) VALUES (?, 0, 'playlists.insert', '2026-09-19', 50, 'succeeded', 1, 'PL-test-historical-batch', NULL, '2026-09-19T17:00:00Z', '2026-09-19T17:00:00Z')",
                    (plan_fingerprint,),
                )
            connection.close()
            os.chmod(path, 0o600)
            with ManifestStore(path) as store:
                counts = {
                    row["state"]: row["count"]
                    for row in store.connection.execute("SELECT state, COUNT(*) AS count FROM youtube_backlog_references GROUP BY state")
                }
                self.assertEqual(counts, {"inserted": 178, "unavailable": 1, "waiting": 6})
                batch = store.connection.execute("SELECT state, playlist_id FROM youtube_backlog_batches").fetchone()
                self.assertEqual((batch["state"], batch["playlist_id"]), ("sealed", "PL-test-historical-batch"))
                self.assertEqual(store.connection.execute("SELECT COUNT(*) FROM youtube_backlog_provenance").fetchone()[0], 178)
                self.assertEqual(store.connection.execute("SELECT COUNT(*) FROM youtube_write_attempts").fetchone()[0], 1)
                self.assertIsNotNone(store.get_legacy_write_seal(plan_fingerprint))
                with self.assertRaises(WriterBlockedError):
                    QuotaAwarePlaylistWriter(store, FakeBacklogAdapter()).run_chunk(plan_fingerprint, max_insertions=1)
