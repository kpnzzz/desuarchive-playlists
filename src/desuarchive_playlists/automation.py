"""One bounded, fail-closed step of the local unattended backlog worker.

The caller owns scheduling and the cross-process singleton lock. Writer waits
are interruptible by the persistent pause control.
"""
from datetime import datetime, timedelta, timezone
import time
import math

from .manifest import canonical_json
from .oauth import OAuthError
from .storage import WriteQuotaError
from .youtube import ChannelCandidate, YouTubeReadService
from .youtube_backlog import QuotaWindowBacklog, next_quota_day, quota_day


class _StopTick(Exception):
    def __init__(self, state):
        self.state = state


class _PauseAwareBacklog(QuotaWindowBacklog):
    def __init__(self, worker, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.worker = worker

    def _guard(self):
        if self.worker._paused():
            raise _StopTick('paused')
        try:
            self._require_write_metadata()
            metadata = self.store.get_oauth_metadata()
            if not self.worker._verified_identity or metadata['authorized_at'] != self.worker._verified_identity[0]:
                raise ValueError('authorization changed')
            policy = self._approved_policy(self.worker.policy_fingerprint)
            if any(policy.get(k) != v for k, v in policy['policy'].items()):
                raise ValueError('policy changed')
            with self.store._lock:
                cancelled = self.store.connection.execute("SELECT 1 FROM youtube_backlog_references r JOIN manifest_approvals a ON a.fingerprint=r.manifest_fingerprint WHERE r.state IN ('waiting','allocated') AND a.state='cancelled' LIMIT 1").fetchone()
            if cancelled:
                raise ValueError('manifest cancelled')
        except Exception as exc:
            raise _StopTick('blocked') from exc

    def _ensure_playlist(self, batch, current):
        self._guard()
        return super()._ensure_playlist(batch, current)

    def _insert_video(self, batch, video_id, current):
        self._guard()
        return super()._insert_video(batch, video_id, current)

    def _wait_until(self, batch_id, deadline):
        while True:
            self._guard()
            self._renew_lease(batch_id)
            remaining = (deadline - self._run_now()).total_seconds()
            if remaining <= 0:
                return
            self.sleeper(min(remaining, 1.0, max(0.1, self.lease_seconds / 3)))


class _ReadStore:
    """The read service journals after dispatch; this worker reserves before it."""
    def __init__(self, store):
        self._store = store

    def __getattr__(self, name):
        return getattr(self._store, name)

    def record_youtube_api_read(self, *args, **kwargs):
        pass


class _ReservedVideoAdapter:
    def __init__(self, worker, manager, policy, adapter):
        self.worker, self.manager, self.policy, self.adapter = worker, manager, policy, adapter

    def list_videos(self, ids):
        self.worker._reserve_read(self.manager, self.policy, 'videos.list')
        return self.adapter.list_videos(ids)


class LocalPlaylistWorker:
    def __init__(self, store, inbox, policy_fingerprint, adapter_factory, *, clock=None, sleeper=None, writes_enabled=False):
        if writes_enabled and not policy_fingerprint:
            raise ValueError('an explicit standing policy is required for unattended writes')
        self.store, self.inbox = store, inbox
        self.policy_fingerprint, self.adapter_factory = policy_fingerprint, adapter_factory
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.sleeper = sleeper or time.sleep
        self.writes_enabled = bool(writes_enabled)
        self._state, self._next_run_at = 'idle', None
        self._verified_adapter, self._verified_identity = None, None
        self._cooldown_until = None
        with store._lock:
            store.connection.execute('CREATE TABLE IF NOT EXISTS automation_control (singleton INTEGER PRIMARY KEY CHECK(singleton=1), paused INTEGER NOT NULL CHECK(paused IN (0,1)))')
            if self.writes_enabled:
                store.connection.execute('INSERT OR IGNORE INTO automation_control VALUES (1, 0)')
            store.connection.execute('CREATE TABLE IF NOT EXISTS automation_processed (fingerprint TEXT PRIMARY KEY, policy_fingerprint TEXT NOT NULL, FOREIGN KEY(fingerprint) REFERENCES manifests(fingerprint))')
            store.connection.execute('CREATE TABLE IF NOT EXISTS automation_duplicate_skips (reference_id INTEGER PRIMARY KEY REFERENCES youtube_backlog_references(reference_id) ON DELETE CASCADE, inserted_reference_id INTEGER NOT NULL REFERENCES youtube_backlog_references(reference_id) ON DELETE CASCADE, skipped_at TEXT NOT NULL)')

    def _skip_previously_inserted(self):
        """Retire waiting duplicates using only confirmed local insert history.

        Allocated references and batch provenance are deliberately untouched:
        their order is part of the active writer's reconciliation contract.
        """
        now = self.clock().astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')
        with self.store._lock:
            try:
                self.store.connection.execute('BEGIN IMMEDIATE')
                rows = self.store.connection.execute("""
                    SELECT waiting.reference_id, MIN(inserted.reference_id) AS inserted_reference_id
                    FROM youtube_backlog_references waiting
                    JOIN youtube_backlog_references inserted
                      ON inserted.video_id = waiting.video_id AND inserted.state = 'inserted'
                    WHERE waiting.state = 'waiting'
                    GROUP BY waiting.reference_id
                """).fetchall()
                for row in rows:
                    self.store.connection.execute('INSERT INTO automation_duplicate_skips VALUES (?, ?, ?)', (row['reference_id'], row['inserted_reference_id'], now))
                    self.store.connection.execute("UPDATE youtube_backlog_references SET state = 'unavailable', reason = 'already_added' WHERE reference_id = ? AND state = 'waiting'", (row['reference_id'],))
                if rows:
                    self.store._record_audit_locked('youtube_automation_duplicates_skipped', None, {'reference_count': len(rows)})
                self.store.connection.commit()
            except Exception:
                self.store.connection.rollback()
                raise

    def set_paused(self, paused: bool):
        if not isinstance(paused, bool):
            raise ValueError('paused must be a boolean')
        with self.store._lock:
            self.store.connection.execute('INSERT INTO automation_control VALUES (1, ?) ON CONFLICT(singleton) DO UPDATE SET paused=excluded.paused', (int(paused),))
        return self.snapshot()

    def _paused(self):
        with self.store._lock:
            row = self.store.connection.execute('SELECT paused FROM automation_control WHERE singleton=1').fetchone()
            return bool(row[0]) if row else False

    def snapshot(self):
        manager = QuotaWindowBacklog(self.store, None, clock=self.clock)
        try:
            status = manager.status(policy_fingerprint=self.policy_fingerprint) if self.policy_fingerprint else None
        except (KeyError, ValueError, RuntimeError):
            status = None
        try:
            receipts = list(self.inbox.scan())
            inbox_count = len(receipts)
        except (OSError, ValueError):
            receipts, inbox_count = None, None
        with self.store._lock:
            # Keep receipt eligibility and backlog state on one SQLite read snapshot,
            # including when another process is moving a receipt into the backlog.
            self.store.connection.execute('SAVEPOINT automation_snapshot')
            try:
                candidates = self._receipts(receipts) if receipts is not None else None
                rows = self.store.connection.execute("""
                    SELECT r.video_id, r.state, r.manifest_fingerprint, r.source_ordinal,
                           COALESCE(a.state, 'unapproved') AS approval_state
                    FROM youtube_backlog_references r
                    LEFT JOIN manifest_approvals a ON a.fingerprint = r.manifest_fingerprint
                """).fetchall()
                excluded = {r['video_id'] for r in rows if r['state'] in ('allocated', 'inserted')}
                waiting_ids = {r['video_id'] for r in rows
                               if r['state'] == 'waiting' and r['approval_state'] != 'cancelled'} - excluded
                terminal = {(r['manifest_fingerprint'], r['source_ordinal']) for r in rows
                            if r['state'] == 'unavailable'}
                pending_ids = None if candidates is None else {
                    item['video_id'] for manifest in candidates
                    for ordinal, item in enumerate(manifest.get('youtube', ()))
                    if (manifest['fingerprint'], ordinal) not in terminal
                } - excluded - waiting_ids
                pending_count = None if candidates is None else len(candidates)
                expected = None if pending_ids is None else len(waiting_ids) + len(pending_ids)
                counts = {}
                for row in rows:
                    counts[row['state']] = counts.get(row['state'], 0) + 1
                waiting = len({r['video_id'] for r in rows if r['state'] == 'waiting'})
                batches = [dict(r) for r in self.store.connection.execute("SELECT batch_id, playlist_title, playlist_id, state, next_run_at, block_reason, seal_reason FROM youtube_backlog_batches ORDER BY created_at, batch_id")]
            finally:
                self.store.connection.execute('RELEASE automation_snapshot')
        deadlines = [b['next_run_at'] for b in batches if b['state'] in ('allocated', 'running') and b['next_run_at']]
        channel = self.store.get_selected_channel()
        paused = self._paused()
        state = 'disabled' if not self.writes_enabled else ('paused' if paused else self._state)
        messages = {
            'authorization_required': 'Reauthorize the write profile, then retry.',
            'channel_mismatch': 'Select and authorize the approved YouTube channel.',
            'blocked': 'Review the blocked batch, cancelled manifest, or standing policy before continuing.',
            'quota_wait': 'The quota reserve is exhausted; retry after the next quota day.',
            'error': 'Check the local configuration and connection; the worker will retry.',
        }
        return {'state': state, 'paused': paused, 'writes_enabled': self.writes_enabled,
                'message': messages.get(state),
                'policy_fingerprint': self.policy_fingerprint, 'quota_day': quota_day(self.clock()),
                'quota_used_units': manager._quota_used(quota_day(self.clock())),
                'quota_available_units': status['quota_available_units'] if status else None,
                'ready_reason': status['ready_reason'] if status else 'approved standing policy required',
                'window_capacity': status['window_capacity'] if status else None,
                'privacy_status': 'private' if status and status['policy'] else None,
                'queue_counts': counts, 'waiting_distinct_videos': waiting,
                'validated_waiting_distinct_videos': len(waiting_ids),
                'expected_distinct_videos': expected,
                'pending_validation_distinct_videos': None if pending_ids is None else len(pending_ids),
                'pending_manifest_count': pending_count,
                'inbox_count': inbox_count, 'confirmed_channel': channel.as_dict() if channel else None,
                'next_run_at': self._next_run_at or (min(deadlines) if deadlines else (status['next_run_at'] if status else None)),
                'batches': batches}

    def _reserve_read(self, manager, policy, operation):
        now = self.clock()
        with self.store._lock:
            try:
                self.store.connection.execute('BEGIN IMMEDIATE')
                if manager._quota_used(quota_day(now)) + 1 > int(policy['daily_limit_units']) - int(policy['reserve_units']):
                    raise WriteQuotaError('quota reserve', next_run_at=next_quota_day(now))
                self.store.connection.execute('INSERT INTO youtube_api_journal (operation, manifest_fingerprint, quota_units, created_at, detail_json) VALUES (?, NULL, 1, ?, ?)',
                    (operation, now.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z'), '{}'))
                self.store._record_audit_locked('youtube_api_read', None, {'operation': operation, 'quota_units': 1})
                self.store.connection.commit()
            except Exception:
                self.store.connection.rollback()
                raise

    def _receipts(self, manifests=None):
        """Only process folder manifests with a committed matching receipt."""
        candidates = []
        for manifest in self.inbox.scan() if manifests is None else manifests:
            fingerprint = manifest['fingerprint']
            with self.store._lock:
                receipt = self.store.connection.execute("""
                    SELECT m.rowid, m.canonical_json
                    FROM manifests m
                    LEFT JOIN automation_processed p ON p.fingerprint = m.fingerprint
                    LEFT JOIN manifest_approvals a ON a.fingerprint = m.fingerprint
                    WHERE m.fingerprint = ? AND p.fingerprint IS NULL
                      AND COALESCE(a.state, 'unapproved') != 'cancelled'
                """, (fingerprint,)).fetchone()
            if receipt and receipt['canonical_json'] == canonical_json(manifest):
                candidates.append((receipt['rowid'], manifest))
        return [manifest for _, manifest in sorted(candidates, key=lambda item: item[0])]

    def _cooldown(self, state, seconds=60):
        self._state = state
        try:
            seconds = float(seconds)
            if not math.isfinite(seconds) or seconds < 0:
                seconds = 60
            deadline = self.clock() + timedelta(seconds=max(60, seconds))
        except (ValueError, TypeError):
            deadline = self.clock() + timedelta(seconds=60)
        except OverflowError:
            deadline = datetime.max.replace(tzinfo=timezone.utc)
        self._cooldown_until = deadline
        self._next_run_at = self._cooldown_until.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')

    def tick(self):
        self._next_run_at = None
        if not self.writes_enabled:
            self._state = 'disabled'
            return self.snapshot()
        if self._paused():
            self._state = 'paused'
            return self.snapshot()
        if self._cooldown_until and self.clock() < self._cooldown_until:
            self._next_run_at = self._cooldown_until.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
            return self.snapshot()
        self._cooldown_until = None
        manager = QuotaWindowBacklog(self.store, None, clock=self.clock)
        try:
            manager._require_write_metadata()
            policy = manager._approved_policy(self.policy_fingerprint)
            if any(policy.get(key) != value for key, value in policy['policy'].items()):
                raise ValueError('standing policy fields do not match its fingerprint')
            with self.store._lock:
                active = [dict(r) for r in self.store.connection.execute("SELECT * FROM youtube_backlog_batches WHERE state IN ('allocated','running','blocked') AND policy_fingerprint IS NOT NULL ORDER BY created_at, batch_id")]
                cancelled = self.store.connection.execute("SELECT 1 FROM youtube_backlog_references r JOIN manifest_approvals a ON a.fingerprint=r.manifest_fingerprint WHERE r.state IN ('waiting','allocated') AND a.state='cancelled' LIMIT 1").fetchone()
            if cancelled:
                self._state = 'blocked'
                return self.snapshot()
            if len(active) > 1 or any(b['state'] == 'blocked' or b['policy_fingerprint'] != self.policy_fingerprint for b in active):
                self._state = 'blocked'
                return self.snapshot()
            self._skip_previously_inserted()
            if active and active[0]['next_run_at'] and datetime.fromisoformat(active[0]['next_run_at'].replace('Z', '+00:00')) > self.clock():
                self._state, self._next_run_at = 'waiting', active[0]['next_run_at']
                return self.snapshot()
            candidates = self._receipts()
            status = manager.status(policy_fingerprint=self.policy_fingerprint)
            if not candidates and not active and not status['ready']:
                self._state = 'idle'
                return self.snapshot()
            adapter = self.adapter_factory()
            manager = _PauseAwareBacklog(self, self.store, adapter, clock=self.clock, sleeper=self.sleeper)
            # Require explicit adapter metadata, not merely an absent profile.
            from .youtube import YOUTUBE_WRITE_SCOPE
            if getattr(adapter, 'profile', None) != 'write' or getattr(adapter, 'scope', None) != YOUTUBE_WRITE_SCOPE:
                raise ValueError('write adapter required')
            identity = (self.store.get_oauth_metadata()['authorized_at'], policy['channel_id'])
            if adapter is not self._verified_adapter or identity != self._verified_identity:
                self._reserve_read(manager, policy, 'channels.list')
                channels = adapter.list_channels()
                ids = {c.channel_id if isinstance(c, ChannelCandidate) else str(c.get('channel_id', c.get('id', ''))) for c in channels}
                if str(policy['channel_id']) not in ids:
                    self._cooldown('channel_mismatch')
                    return self.snapshot()
                self._verified_adapter, self._verified_identity = adapter, identity
            if self._paused():
                self._state = 'paused'
                return self.snapshot()
            service = YouTubeReadService(_ReadStore(self.store), _ReservedVideoAdapter(self, manager, policy, adapter))
            # Process receipts in committed intake order before allocating a batch.
            for manifest in candidates[:200]:
                manager._guard()
                fp = manifest['fingerprint']
                if self.store.get_approval_state(fp) == 'unapproved':
                    self.store.approve_manifest(fp, fp)
                service.validate_manifest(fp)
                with self.store._lock:
                    latest = self.store.connection.execute('SELECT MAX(enqueue_at) FROM youtube_backlog_references').fetchone()[0]
                enqueued_at = self.clock().astimezone(timezone.utc)
                if latest:
                    enqueued_at = max(enqueued_at, datetime.fromisoformat(latest.replace('Z', '+00:00')) + timedelta(microseconds=1))
                enqueue_text = enqueued_at.isoformat(timespec='microseconds').replace('+00:00', 'Z')
                if latest and enqueue_text <= latest:
                    enqueued_at = datetime.fromisoformat(latest.replace('Z', '+00:00')).replace(microsecond=0) + timedelta(seconds=1)
                    enqueue_text = enqueued_at.isoformat(timespec='microseconds').replace('+00:00', 'Z')
                manager.enqueue_manifest(fp, enqueue_at=enqueue_text)
                with self.store._lock:
                    self.store.connection.execute('INSERT OR IGNORE INTO automation_processed VALUES (?, ?)', (fp, self.policy_fingerprint))
            self._skip_previously_inserted()
            if len(candidates) > 200:
                self._state = 'ready'
                return self.snapshot()
            if self._paused():
                self._state = 'paused'
                return self.snapshot()
            with self.store._lock:
                batch_count = self.store.connection.execute('SELECT COUNT(*) FROM youtube_backlog_batches').fetchone()[0]
            outcome = manager.run_window(policy_fingerprint=self.policy_fingerprint, max_operations=200)
            self._skip_previously_inserted()
            current = manager._active_batch(self.policy_fingerprint)
            with self.store._lock:
                new_count = self.store.connection.execute('SELECT COUNT(*) FROM youtube_backlog_batches').fetchone()[0]
            if not current and new_count == batch_count and outcome['ready']:
                self._cooldown('error')
            else:
                self._state = 'waiting' if current and current.get('next_run_at') else 'ready'
        except _StopTick as exc:
            self._state = exc.state
        except WriteQuotaError as exc:
            self._state, self._next_run_at = 'quota_wait', exc.next_run_at
        except Exception as exc:
            # Do not expose exception text: providers can include credentials.
            error = exc
            auth_failure = False
            while error is not None:
                if isinstance(error, OAuthError) or getattr(error, 'status_code', None) in (401, 403) or (type(error).__module__.startswith(('google.auth', 'keyring.')) and type(error).__name__ in ('RefreshError', 'KeyringError', 'NoKeyringError', 'InitError')):
                    auth_failure = True
                    break
                error = error.__cause__
            metadata = self.store.get_oauth_metadata()
            if auth_failure or not metadata or metadata.get('reauthorization_required'):
                self._verified_adapter, self._verified_identity = None, None
                self._cooldown('authorization_required')
            else:
                retry_after = getattr(exc, 'retry_after', None) or 60
                self._cooldown('error', retry_after)
        return self.snapshot()
