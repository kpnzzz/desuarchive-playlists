"""Quota-window playlist backlog.

This module is the deep interface for the post-Slice-6 write model.  A caller
does not manage playlist identity, quota reservations, leases, reconciliation,
or provenance directly; it enqueues a manifest, approves one standing policy,
and runs a bounded quota window through a narrow playlist adapter seam.

The adapter receives only sanitized pages and resource IDs.  Tests use the
same seam with a fake and the production CLI supplies ``AuthorizedYouTubeClient``.
No daemon is part of this increment.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import time
import threading
import math
import uuid
from typing import Any, Callable, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

from .manifest import canonical_json
from .storage import (
    ManifestStore,
    StorageError,
    WritePlanError,
    WriteQuotaError,
)
from .youtube import (
    MAX_VIDEO_IDS_PER_REQUEST,
    OAUTH_PROFILE_WRITE,
    VIDEO_LIST_QUOTA_UNITS,
    VideoValidation,
    YOUTUBE_WRITE_SCOPE,
    YouTubeHTTPError,
    YouTubePage,
    validate_video_response,
)
from .youtube_writer import (
    PLAYLIST_CREATE_QUOTA_UNITS,
    PLAYLIST_INSERT_QUOTA_UNITS,
    PLAYLIST_READ_QUOTA_UNITS,
    WriterBlockedError,
    WriterQuotaExceededError,
    WriterTerminalError,
    WriterTransientError,
    _adapter_call,
    _classify_adapter_error,
    _page_parts,
    _response_id,
)


PACIFIC = ZoneInfo("America/Los_Angeles")
BUDAPEST = ZoneInfo("Europe/Budapest")
BACKLOG_PLAYLIST_PREFIX = "/bleep/"
DEFAULT_DAILY_QUOTA_LIMIT = 10_000
DEFAULT_QUOTA_RESERVE = 1_000
DEFAULT_LEASE_SECONDS = 60
DEFAULT_VALIDATION_FRESHNESS = "same_window"
VALIDATION_FRESHNESSES = frozenset({"same_window", "prior_accepted"})
POLICY_VERSION = 1


class BacklogError(WritePlanError):
    """Base class for local backlog failures."""


class BacklogApprovalError(BacklogError):
    """Raised when a standing policy is not exactly approved."""


class BacklogBlockedError(BacklogError):
    """Raised when remote state needs explicit intervention."""


class BacklogNotReady(BacklogError):
    """Raised only by explicit callers that require a full quota window."""


@runtime_checkable
class QuotaWindowPlaylistAdapter(Protocol):
    """Narrow seam for one private playlist and one sanitized read page."""

    profile: str
    scope: str

    def list_videos(self, video_ids: Sequence[str]) -> Mapping[str, Any]: ...

    def create_playlist(self, title: str, description: str, *, privacy_status: str = "private") -> Mapping[str, Any]: ...

    def list_playlists(self, *, marker: str | None = None, page_token: str | None = None) -> YouTubePage: ...

    def insert_playlist_item(self, playlist_id: str, video_id: str) -> Mapping[str, Any]: ...

    def list_playlist_items(self, playlist_id: str, *, page_token: str | None = None) -> YouTubePage: ...


def _utc_now(value: datetime | None = None) -> datetime:
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise BacklogError("backlog clock must return an aware datetime")
    return current.astimezone(timezone.utc)


def _timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def quota_day(value: datetime) -> str:
    return value.astimezone(PACIFIC).date().isoformat()


def next_quota_day(value: datetime) -> str:
    local = value.astimezone(PACIFIC)
    tomorrow = datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), tzinfo=PACIFIC)
    return _timestamp(tomorrow)


def required_window_units(distinct_videos: int, *, validation_freshness: str = DEFAULT_VALIDATION_FRESHNESS) -> int:
    """Return create + insertion + optional same-window validation units."""

    if isinstance(distinct_videos, bool) or distinct_videos < 0:
        raise ValueError("distinct_videos must be non-negative")
    if validation_freshness not in VALIDATION_FRESHNESSES:
        raise ValueError("validation freshness is unsupported")
    validation_reads = (distinct_videos + 49) // 50 if validation_freshness == "same_window" else 0
    return PLAYLIST_CREATE_QUOTA_UNITS + distinct_videos * PLAYLIST_INSERT_QUOTA_UNITS + validation_reads


def maximum_window_videos(
    available_units: int,
    *,
    validation_freshness: str = DEFAULT_VALIDATION_FRESHNESS,
) -> int:
    """Calculate capacity without assuming a hard-coded 178/179 threshold."""

    if available_units < PLAYLIST_CREATE_QUOTA_UNITS:
        return 0
    result = 0
    while required_window_units(result + 1, validation_freshness=validation_freshness) <= available_units:
        result += 1
    return result


def clean_window_capacity(policy: Mapping[str, Any]) -> int:
    """Return the full clean-window threshold, independent of today's usage."""

    daily_limit = int(policy["daily_limit_units"])
    reserve = int(policy["reserve_units"])
    return maximum_window_videos(
        max(0, daily_limit - reserve),
        validation_freshness=str(policy["validation_freshness"]),
    )


def _safe_reason(error: BaseException, fallback: str) -> str:
    reason = getattr(error, "reason", None)
    if isinstance(reason, str) and reason and len(reason) <= 120 and all(ch.isalnum() or ch in "._-" for ch in reason):
        return reason
    return fallback


def _policy_fingerprint(fields: Mapping[str, Any]) -> str:
    unsigned = {"policy_version": POLICY_VERSION, **dict(fields)}
    return "sha256:" + sha256(canonical_json(unsigned).encode("utf-8")).hexdigest()


class QuotaWindowBacklog:
    """Manage a global FIFO backlog and sealed quota-window playlists."""

    def __init__(
        self,
        store: ManifestStore,
        adapter: QuotaWindowPlaylistAdapter | Any,
        *,
        clock: Callable[[], datetime] | None = None,
        worker_id: str | None = None,
        sleeper: Callable[[float], None] | None = None,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
    ) -> None:
        self.store = store
        self.adapter = adapter
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.sleeper = sleeper or time.sleep
        self._run_lock = threading.Lock()
        self._running_batch: str | None = None
        self._clock_offset = timedelta()
        self.worker_id = worker_id or f"backlog-{uuid.uuid4().hex}"
        if lease_seconds < 1:
            raise ValueError("lease_seconds must be positive")
        self.lease_seconds = lease_seconds
        profile = getattr(adapter, "profile", None)
        scope = getattr(adapter, "scope", None)
        if profile is not None and profile != OAUTH_PROFILE_WRITE:
            raise BacklogError("backlog writes require the explicit write OAuth profile")
        if scope is not None and scope != YOUTUBE_WRITE_SCOPE:
            raise BacklogError("backlog writes require youtube.force-ssl")

    def _now(self, value: datetime | None = None) -> datetime:
        return _utc_now(value or self.clock())

    def _require_write_metadata(self) -> None:
        metadata = self.store.get_oauth_metadata()
        if metadata is None or bool(metadata.get("reauthorization_required")):
            raise BacklogError("exact youtube.force-ssl OAuth metadata is required")
        scopes = tuple(sorted(str(scope) for scope in metadata.get("scopes", ())))
        if scopes != (YOUTUBE_WRITE_SCOPE,):
            raise BacklogError("the backlog requires exact youtube.force-ssl OAuth metadata")

    def prepare_policy(
        self,
        channel_id: str,
        channel_confirmation: str | None = None,
        *,
        daily_quota_limit: int = DEFAULT_DAILY_QUOTA_LIMIT,
        quota_reserve: int = DEFAULT_QUOTA_RESERVE,
        validation_freshness: str = DEFAULT_VALIDATION_FRESHNESS,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Freeze a standing private `/bleep/` quota policy locally."""

        if channel_confirmation is None or channel_id != channel_confirmation:
            raise BacklogApprovalError("exact selected channel confirmation is required")
        if daily_quota_limit <= 0 or quota_reserve < 0 or quota_reserve >= daily_quota_limit:
            raise BacklogError("quota policy must leave a positive writable budget")
        if validation_freshness not in VALIDATION_FRESHNESSES:
            raise BacklogError("validation freshness is unsupported")
        selected = self.store.get_selected_channel()
        if selected is None or selected.channel_id != channel_id:
            raise BacklogApprovalError("reconfirm the selected channel before preparing a backlog policy")
        self._require_write_metadata()
        current = self._now(now)
        fields = {
            "channel_id": channel_id,
            "playlist_prefix": BACKLOG_PLAYLIST_PREFIX,
            "privacy_status": "private",
            "quota_timezone": "America/Los_Angeles",
            "playlist_timezone": "Europe/Budapest",
            "daily_limit_units": int(daily_quota_limit),
            "reserve_units": int(quota_reserve),
            "validation_freshness": validation_freshness,
            "order_rule": "enqueue_at,manifest_fingerprint,source_ordinal",
            "dedup_rule": "video_id_within_batch_attach_all_provenance",
            "seal_rule": "quota_exhaustion_seals_playlist_requeues_uninserted",
        }
        fingerprint = _policy_fingerprint(fields)
        timestamp = _timestamp(current)
        policy_json = canonical_json(fields)
        with self.store._lock:
            try:
                self.store.connection.execute("BEGIN IMMEDIATE")
                self.store.connection.execute(
                    "UPDATE youtube_backlog_policies SET approval_state = 'cancelled', updated_at = ? WHERE approval_state = 'approved' AND policy_fingerprint <> ?",
                    (timestamp, fingerprint),
                )
                self.store.connection.execute(
                    """
                    INSERT INTO youtube_backlog_policies
                        (policy_fingerprint, channel_id, playlist_prefix, privacy_status,
                         quota_timezone, playlist_timezone, daily_limit_units, reserve_units,
                         validation_freshness, order_rule, dedup_rule, seal_rule,
                         policy_json, approval_state, created_at, updated_at)
                    VALUES (?, ?, ?, 'private', 'America/Los_Angeles', 'Europe/Budapest', ?, ?, ?, ?, ?, ?, ?, 'prepared', ?, ?)
                    ON CONFLICT(policy_fingerprint) DO UPDATE SET updated_at = excluded.updated_at
                    """,
                    (
                        fingerprint,
                        channel_id,
                        BACKLOG_PLAYLIST_PREFIX,
                        int(daily_quota_limit),
                        int(quota_reserve),
                        validation_freshness,
                        fields["order_rule"],
                        fields["dedup_rule"],
                        fields["seal_rule"],
                        policy_json,
                        timestamp,
                        timestamp,
                    ),
                )
                self.store._record_audit_locked(
                    "youtube_backlog_policy_prepared",
                    None,
                    {"policy_fingerprint": fingerprint, "channel_id": channel_id},
                )
                self.store.connection.commit()
            except Exception:
                self.store.connection.rollback()
                raise
        return self._get_policy(fingerprint)

    def approve_policy(self, policy_fingerprint: str, confirmation: str) -> dict[str, Any]:
        if confirmation != policy_fingerprint:
            raise BacklogApprovalError("exact standing-policy fingerprint confirmation is required")
        self._require_write_metadata()
        with self.store._lock:
            try:
                self.store.connection.execute("BEGIN IMMEDIATE")
                row = self.store.connection.execute(
                    "SELECT channel_id, approval_state FROM youtube_backlog_policies WHERE policy_fingerprint = ?",
                    (policy_fingerprint,),
                ).fetchone()
                if row is None:
                    raise KeyError(policy_fingerprint)
                selected = self.store.connection.execute(
                    "SELECT channel_id FROM youtube_selected_channel WHERE singleton = 1"
                ).fetchone()
                if selected is None or str(selected["channel_id"]) != str(row["channel_id"]):
                    raise BacklogApprovalError("the selected channel changed; prepare a fresh standing policy")
                if str(row["approval_state"]) not in {"prepared", "approved"}:
                    raise BacklogApprovalError("only a prepared standing policy can receive approval")
                if str(row["approval_state"]) != "approved":
                    now = _timestamp(self._now())
                    self.store.connection.execute(
                        "UPDATE youtube_backlog_policies SET approval_state = 'approved', updated_at = ? WHERE policy_fingerprint = ?",
                        (now, policy_fingerprint),
                    )
                    self.store._record_audit_locked(
                        "youtube_backlog_policy_approved",
                        None,
                        {"policy_fingerprint": policy_fingerprint, "channel_id": str(row["channel_id"])},
                    )
                self.store.connection.commit()
            except Exception:
                self.store.connection.rollback()
                raise
        return self._get_policy(policy_fingerprint)

    def enqueue_manifest(self, manifest_fingerprint: str, *, enqueue_at: datetime | str | None = None) -> dict[str, Any]:
        """Move one manifest's validated references into the global backlog."""

        manifest = self.store.get_manifest(manifest_fingerprint)
        approval = self.store.get_approval(manifest_fingerprint)
        if approval.state != "approved" or approval.scope != "manifest_only":
            raise BacklogApprovalError("manifest-only approval is required before enqueue")
        validations = {item.video_id: item for item in self.store.get_video_validations(manifest_fingerprint)}
        timestamp = enqueue_at
        if isinstance(timestamp, datetime):
            enqueue_value = _timestamp(self._now(timestamp))
        elif isinstance(timestamp, str):
            _parse_timestamp(timestamp)
            enqueue_value = timestamp
        else:
            enqueue_value = _timestamp(self._now())
        inserted = 0
        unavailable = 0
        with self.store._lock:
            try:
                self.store.connection.execute("BEGIN IMMEDIATE")
                for ordinal, item in enumerate(manifest.get("youtube", ())):
                    video_id = str(item["video_id"])
                    validation = validations.get(video_id)
                    if validation is None or validation.outcome == "pending":
                        raise BacklogError("complete accepted/unavailable validation is required before enqueue")
                    state = "waiting" if validation.outcome == "accepted" else "unavailable"
                    reason = None if state == "waiting" else validation.reason
                    result = self.store.connection.execute(
                        """
                        INSERT INTO youtube_backlog_references
                            (manifest_fingerprint, source_ordinal, thread_number, video_id,
                             enqueue_at, state, batch_id, remote_item_id, reason,
                             allocated_at, inserted_at)
                        VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?, NULL, NULL)
                        ON CONFLICT(manifest_fingerprint, source_ordinal) DO NOTHING
                        """,
                        (
                            manifest_fingerprint,
                            ordinal,
                            str(manifest["thread_number"]),
                            video_id,
                            enqueue_value,
                            state,
                            reason,
                        ),
                    )
                    if result.rowcount:
                        inserted += 1
                        unavailable += int(state == "unavailable")
                self.store._record_audit_locked(
                    "youtube_backlog_manifest_enqueued",
                    manifest_fingerprint,
                    {"reference_count": inserted, "unavailable_count": unavailable},
                )
                self.store.connection.commit()
            except Exception:
                self.store.connection.rollback()
                raise
        return {
            "manifest_fingerprint": manifest_fingerprint,
            "enqueued": inserted,
            "unavailable": unavailable,
            "thread_number": str(manifest["thread_number"]),
        }

    def status(self, *, thread_number: str | None = None, policy_fingerprint: str | None = None) -> dict[str, Any]:
        policy = self._get_policy(policy_fingerprint) if policy_fingerprint else self._latest_policy()
        now = self._now()
        day = quota_day(now)
        with self.store._lock:
            where = ""
            params: tuple[Any, ...] = ()
            if thread_number is not None:
                where = " WHERE thread_number = ?"
                params = (str(thread_number),)
            counts = {
                str(row["state"]): int(row["count"])
                for row in self.store.connection.execute(
                    f"SELECT state, COUNT(*) AS count FROM youtube_backlog_references{where} GROUP BY state", params
                ).fetchall()
            }
            waiting_distinct_row = self.store.connection.execute(
                f"SELECT COUNT(DISTINCT video_id) AS count FROM youtube_backlog_references WHERE state = 'waiting'" + (" AND thread_number = ?" if thread_number is not None else ""),
                params,
            ).fetchone()
            batches = self.store.connection.execute(
                "SELECT batch_id, playlist_title, playlist_id, state, seal_reason, block_reason, next_run_at, created_at FROM youtube_backlog_batches ORDER BY created_at, batch_id"
            ).fetchall()
        waiting_distinct = int(waiting_distinct_row["count"])
        quota_used = self._quota_used(day)
        if policy is None:
            capacity = 0
            required = None
            available = 0
            next_run = None
            ready = False
            ready_reason = "approved standing policy required"
        else:
            available = max(0, int(policy["daily_limit_units"]) - int(policy["reserve_units"]) - quota_used)
            capacity = clean_window_capacity(policy)
            required = required_window_units(capacity, validation_freshness=str(policy["validation_freshness"])) if capacity else None
            next_run = None
            if capacity <= 0 or waiting_distinct < capacity:
                ready = False
                ready_reason = "not enough distinct usable waiting videos for one clean quota window"
            elif required is not None and available < required:
                ready = False
                ready_reason = "the full clean quota window does not fit in the remaining Pacific-day quota; wait for the next Pacific day"
                next_run = next_quota_day(now)
            else:
                ready = True
                ready_reason = "ready"
        if thread_number is not None:
            playlist_ids = self.playlist_ids_for_thread(str(thread_number))
        else:
            playlist_ids = []
        return {
            "policy": policy,
            "quota_day": day,
            "quota_used_units": quota_used,
            "quota_available_units": available,
            "waiting_distinct_videos": waiting_distinct,
            "reference_counts": counts,
            "window_capacity": capacity,
            "window_required_units": required,
            "next_run_at": next_run,
            "ready": ready,
            "ready_reason": ready_reason,
            "batches": [dict(row) for row in batches],
            "playlist_ids": playlist_ids,
            "thread_number": str(thread_number) if thread_number is not None else None,
        }

    def playlist_ids_for_thread(self, thread_number: str) -> list[str]:
        with self.store._lock:
            rows = self.store.connection.execute(
                "SELECT DISTINCT b.playlist_id FROM youtube_backlog_provenance AS p JOIN youtube_backlog_batches AS b ON b.batch_id = p.batch_id WHERE p.thread_number = ? AND b.playlist_id IS NOT NULL ORDER BY b.created_at, b.playlist_id",
                (str(thread_number),),
            ).fetchall()
        return [str(row["playlist_id"]) for row in rows]

    def recover_service_unavailable(self, batch_id: str, playlist_id: str, *, policy_fingerprint: str) -> dict[str, Any]:
        """Reopen one specifically blocked batch after read-only reconciliation.

        This method never creates a playlist, allocates a batch, or inserts an
        item. The failed insertion and its quota reservation remain unchanged.
        """
        self._require_write_metadata()
        policy = self._approved_policy(policy_fingerprint)
        current = self._now()
        batch = self._get_batch(batch_id)
        if (batch['policy_fingerprint'] != policy_fingerprint or batch['playlist_id'] != playlist_id
                or not playlist_id or batch['state'] != 'blocked'
                or batch['block_reason'] != 'playlist_item_insert_failed' or batch['seal_reason'] is not None):
            raise BacklogBlockedError('batch is not eligible for this recovery')

        lease_owner = f'{self.worker_id}:recovery:{uuid.uuid4().hex}'
        # Reject even a lease held by this worker: concurrent calls on the same
        # manager must not both believe they have exclusive ownership.
        with self.store._lock:
            try:
                self.store.connection.execute('BEGIN IMMEDIATE')
                lease = self.store.connection.execute('SELECT leased_until FROM youtube_backlog_leases WHERE batch_id = ?', (batch_id,)).fetchone()
                if lease is not None and str(lease['leased_until']) > _timestamp(current):
                    raise BacklogError('backlog batch is already leased')
                self.store.connection.execute(
                    'INSERT INTO youtube_backlog_leases (batch_id, owner, leased_until, acquired_at) VALUES (?, ?, ?, ?) ON CONFLICT(batch_id) DO UPDATE SET owner = excluded.owner, leased_until = excluded.leased_until, acquired_at = excluded.acquired_at',
                    (batch_id, lease_owner, _timestamp(current + timedelta(seconds=self.lease_seconds)), _timestamp(current)))
                self.store.connection.commit()
            except Exception:
                self.store.connection.rollback()
                raise
        try:
            with self.store._lock:
                attempt = self.store.connection.execute("SELECT * FROM youtube_backlog_attempts WHERE batch_id = ? AND operation = 'playlistItems.insert' ORDER BY id DESC LIMIT 1", (batch_id,)).fetchone()
                refs = [dict(row) for row in self.store.connection.execute("SELECT * FROM youtube_backlog_references WHERE batch_id = ? ORDER BY reference_id", (batch_id,)).fetchall()]
                provenance = [dict(row) for row in self.store.connection.execute('SELECT * FROM youtube_backlog_provenance WHERE batch_id = ? ORDER BY reference_id', (batch_id,)).fetchall()]
            inserted = self._batch_inserted_video_ids(batch_id)
            pending = self._pending_batch_video_ids(batch_id)
            failed_ref = next((r for r in refs if attempt is not None and r['reference_id'] == attempt['reference_id']), None)
            if (attempt is None or attempt['status'] != 'failed' or attempt['reason'] != 'SERVICE_UNAVAILABLE'
                    or failed_ref is None or failed_ref['state'] != 'allocated' or not pending
                    or failed_ref['video_id'] != pending[0] or any(r['state'] not in ('inserted', 'allocated') for r in refs)
                    or set(inserted) & set(pending)):
                raise BacklogBlockedError('latest failed insertion does not match the next allocated reference')
            if {r['reference_id'] for r in refs if r['state'] == 'inserted'} != {p['reference_id'] for p in provenance}:
                raise BacklogBlockedError('inserted references and provenance disagree')
            refs_by_id = {r['reference_id']: r for r in refs}
            if any(p['video_id'] != refs_by_id[p['reference_id']]['video_id'] for p in provenance):
                raise BacklogBlockedError('provenance video does not match its reference')

            def read_pages(operation: str) -> list[Mapping[str, Any]]:
                values: list[Mapping[str, Any]] = []
                token: str | None = None
                seen: set[str] = set()
                while True:
                    observed = self._now()
                    with self.store._lock:
                        lease = self.store.connection.execute('SELECT owner, leased_until FROM youtube_backlog_leases WHERE batch_id = ?', (batch_id,)).fetchone()
                        if lease is None or lease['owner'] != lease_owner or str(lease['leased_until']) <= _timestamp(observed):
                            raise BacklogBlockedError('recovery lease expired')
                        renewed = self.store.connection.execute('UPDATE youtube_backlog_leases SET leased_until = ? WHERE batch_id = ? AND owner = ? AND leased_until > ?', (_timestamp(observed + timedelta(seconds=self.lease_seconds)), batch_id, lease_owner, _timestamp(observed)))
                        if renewed.rowcount != 1:
                            raise BacklogBlockedError('recovery lease expired')
                    try:
                        read_id = self._reserve(batch, policy, operation, PLAYLIST_READ_QUOTA_UNITS, observed)
                    except WriteQuotaError as error:
                        raise BacklogBlockedError('insufficient quota for recovery reconciliation') from error
                    self._attempt(read_id, 'dispatched', current=observed)
                    try:
                        kwargs: dict[str, Any] = {}
                        if token is not None:
                            kwargs['page_token'] = token
                        if operation == 'playlists.list':
                            kwargs['marker'] = str(batch['description_marker'])
                            page = _adapter_call(self.adapter, 'list_playlists', 'playlists_list', **kwargs)
                        else:
                            page = _adapter_call(self.adapter, 'list_playlist_items', 'playlist_items_list', playlist_id, **kwargs)
                        items, next_token = _page_parts(page)
                        self._attempt(read_id, 'succeeded', current=self._now())
                    except Exception as error:
                        self._attempt(read_id, 'failed', reason=_safe_reason(error, 'recovery_read_failed'), current=self._now())
                        raise BacklogBlockedError('recovery reconciliation read failed') from error
                    values.extend(items)
                    if next_token is None:
                        return values
                    if next_token in seen:
                        raise BacklogBlockedError('recovery reconciliation repeated a page token')
                    seen.add(next_token)
                    token = next_token

            playlists = read_pages('playlists.list')
            if len(playlists) != 1 or _response_id(playlists[0]) != playlist_id or playlists[0].get('privacy_status') != 'private':
                raise BacklogBlockedError('existing private playlist was not uniquely verified')
            remote = read_pages('playlistItems.list')
            video_ids = [str(item.get('video_id', '')) for item in remote]
            item_ids = [str(item.get('id') or '') for item in remote]
            if (len(video_ids) not in (len(inserted), len(inserted) + 1)
                    or video_ids != (inserted + pending[:1])[:len(video_ids)]
                    or not all(item_ids) or len(set(item_ids)) != len(item_ids)):
                raise BacklogBlockedError('remote items do not match the exact permitted prefix')
            remote_by_video = dict(zip(video_ids, item_ids))
            for row in refs + provenance:
                if row.get('remote_item_id') is not None and row['video_id'] in inserted and row['remote_item_id'] != remote_by_video[row['video_id']]:
                    raise BacklogBlockedError('remote playlist item ID disagrees with the journal')
            for row in refs:
                if row['state'] == 'allocated' and row['remote_item_id'] is not None:
                    if row['video_id'] not in remote_by_video or row['remote_item_id'] != remote_by_video[row['video_id']]:
                        raise BacklogBlockedError('allocated reference has an unexplained remote item ID')

            # Recheck the gate, lease and snapshots under the write lock; the
            # adoption and reopening commit together, including provenance.
            observed = self._now()
            with self.store._lock:
                try:
                    self.store.connection.execute('BEGIN IMMEDIATE')
                    self._approved_policy(policy_fingerprint)
                    latest = self.store.connection.execute("SELECT id, status, reason, reference_id FROM youtube_backlog_attempts WHERE batch_id = ? AND operation = 'playlistItems.insert' ORDER BY id DESC LIMIT 1", (batch_id,)).fetchone()
                    lease = self.store.connection.execute('SELECT owner, leased_until FROM youtube_backlog_leases WHERE batch_id = ?', (batch_id,)).fetchone()
                    active = self.store.connection.execute("SELECT 1 FROM youtube_backlog_batches WHERE policy_fingerprint = ? AND state IN ('allocated', 'running') LIMIT 1", (policy_fingerprint,)).fetchone()
                    current_refs = [dict(row) for row in self.store.connection.execute('SELECT * FROM youtube_backlog_references WHERE batch_id = ? ORDER BY reference_id', (batch_id,)).fetchall()]
                    current_provenance = [dict(row) for row in self.store.connection.execute('SELECT * FROM youtube_backlog_provenance WHERE batch_id = ? ORDER BY reference_id', (batch_id,)).fetchall()]
                    if (self._get_batch(batch_id) != batch or current_refs != refs or current_provenance != provenance
                            or latest is None or (latest['id'], latest['status'], latest['reason'], latest['reference_id']) != (attempt['id'], 'failed', 'SERVICE_UNAVAILABLE', attempt['reference_id'])
                            or lease is None or lease['owner'] != lease_owner or str(lease['leased_until']) <= _timestamp(observed) or active is not None):
                        raise BacklogBlockedError('recovery state changed or lease expired')
                    if len(video_ids) > len(inserted):
                        remote_id = item_ids[-1]
                        for row in refs:
                            if row['state'] == 'allocated' and row['video_id'] == pending[0]:
                                if row['remote_item_id'] is not None and row['remote_item_id'] != remote_id:
                                    raise BacklogBlockedError('allocated reference has a conflicting remote item ID')
                                self.store.connection.execute("UPDATE youtube_backlog_references SET state = 'inserted', remote_item_id = ?, reason = NULL, inserted_at = ? WHERE reference_id = ?", (remote_id, _timestamp(observed), row['reference_id']))
                                self.store.connection.execute('INSERT INTO youtube_backlog_provenance (batch_id, video_id, reference_id, manifest_fingerprint, source_ordinal, thread_number, remote_item_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)', (batch_id, row['video_id'], row['reference_id'], row['manifest_fingerprint'], row['source_ordinal'], row['thread_number'], remote_id, _timestamp(observed)))
                    self.store.connection.execute("UPDATE youtube_backlog_batches SET state = 'running', block_reason = NULL, next_run_at = NULL, updated_at = ? WHERE batch_id = ?", (_timestamp(observed), batch_id))
                    self.store._record_audit_locked('youtube_backlog_service_unavailable_recovered', None, {'batch_id': batch_id, 'playlist_id': playlist_id, 'failed_attempt_id': attempt['id'], 'item_already_present': len(video_ids) > len(inserted)})
                    self.store.connection.commit()
                except Exception:
                    self.store.connection.rollback()
                    raise
            return self._get_batch(batch_id)
        finally:
            with self.store._lock:
                self.store.connection.execute('DELETE FROM youtube_backlog_leases WHERE batch_id = ? AND owner = ?', (batch_id, lease_owner))

    def _run_now(self) -> datetime:
        return self._now() + self._clock_offset

    def _renew_lease(self, batch_id: str) -> None:
        current = self._run_now()
        with self.store._lock:
            cursor = self.store.connection.execute(
                "UPDATE youtube_backlog_leases SET leased_until = ? WHERE batch_id = ? AND owner = ? AND leased_until > ?",
                (_timestamp(current + timedelta(seconds=self.lease_seconds)), batch_id, self.worker_id, _timestamp(current)),
            )
            if cursor.rowcount != 1:
                raise BacklogError("backlog batch lease was lost")

    def _wait_until(self, batch_id: str, deadline: datetime) -> None:
        while True:
            self._renew_lease(batch_id)
            remaining = (deadline - self._run_now()).total_seconds()
            if remaining <= 0:
                return
            self.sleeper(min(remaining, max(0.1, self.lease_seconds / 3)))

    def _restore_retry_checkpoint(self, prior: Mapping[str, Any]) -> None:
        reason = prior.get("block_reason")
        if reason not in {"insert_retry_wait", "insert_retry_exhausted"}:
            return
        batch_id = str(prior["batch_id"])
        current = self._get_batch(batch_id)
        if current["state"] != "running":
            return
        deadlines = [str(value) for value in (prior.get("next_run_at"), current.get("next_run_at")) if value]
        self._update_batch(batch_id, state="running", block_reason=str(reason), next_run_at=max(deadlines) if deadlines else None)

    def _pace_before_insert(self, batch_id: str) -> None:
        with self.store._lock:
            rows = self.store.connection.execute(
                "SELECT video_id, MIN(created_at) AS inserted_at FROM youtube_backlog_provenance WHERE batch_id = ? GROUP BY video_id ORDER BY MIN(reference_id)",
                (batch_id,),
            ).fetchall()
        if rows and len(rows) % 5 == 0:
            deadline = _parse_timestamp(str(rows[-1]["inserted_at"])) + timedelta(seconds=5)
            if deadline > self._run_now():
                self._update_batch(batch_id, state="running", next_run_at=_timestamp(datetime.fromtimestamp(math.ceil(deadline.timestamp()), timezone.utc)), block_reason="insert_pacing")
                self._wait_until(batch_id, deadline)
                self._update_batch(batch_id, state="running")

    def run_window(self, *, policy_fingerprint: str | None = None, max_operations: int | None = None, now: datetime | None = None) -> dict[str, Any]:
        """Run a bounded number of video work items under an exclusive lease."""
        if not self._run_lock.acquire(blocking=False):
            raise BacklogError("this backlog manager is already running")
        batch_id = None
        self._clock_offset = self._now(now) - self._now() if now is not None else timedelta()
        try:
            if max_operations is not None and (isinstance(max_operations, bool) or max_operations < 1):
                raise ValueError("max_operations must be positive")
            self._require_write_metadata()
            policy = self._approved_policy(policy_fingerprint)
            current = self._run_now()
            policy_fp = str(policy["policy_fingerprint"])
            batch = self._active_batch(policy_fp)
            if batch is None:
                batch = self._allocate_batch(policy, current)
                if batch is None:
                    return self.status(policy_fingerprint=policy_fp)
            if batch.get("next_run_at") and _parse_timestamp(str(batch["next_run_at"])) > current:
                return self.status(policy_fingerprint=policy_fp)
            batch_id = str(batch["batch_id"])
            self._acquire_lease(batch_id, current)
            self._running_batch = batch_id
            batch = self._get_batch(batch_id)
            if batch["state"] in {"sealed", "completed"}:
                return self.status(policy_fingerprint=policy_fp)
            if batch.get("playlist_id") is None:
                if self._ensure_playlist(batch, current) is None:
                    return self.status(policy_fingerprint=policy_fp)
                batch = self._get_batch(batch_id)
            elif self._verify_existing_playlist(batch, current) is None:
                self._restore_retry_checkpoint(batch)
                return self.status(policy_fingerprint=policy_fp)
            if self._reconcile_items_if_needed(batch, self._run_now()) is None:
                self._restore_retry_checkpoint(batch)
                return self.status(policy_fingerprint=policy_fp)
            operations = 0
            for video_id in self._pending_batch_video_ids(batch_id):
                if max_operations is not None and operations >= max_operations:
                    break
                self._pace_before_insert(batch_id)
                result = self._insert_video(self._get_batch(batch_id), video_id, self._run_now())
                operations += 1
                if result in {"paused", "blocked"}:
                    break
            final_batch = self._get_batch(batch_id)
            if not self._pending_batch_video_ids(batch_id) and final_batch["state"] not in {"sealed", "blocked"}:
                self._update_batch(batch_id, state="completed", updated_at=_timestamp(self._run_now()))
            return self.status(policy_fingerprint=policy_fp)
        finally:
            if self._running_batch is not None:
                self._release_lease(self._running_batch)
            self._running_batch = None
            self._clock_offset = timedelta()
            self._run_lock.release()

    # ---- local persistence -------------------------------------------------

    def _get_policy(self, fingerprint: str) -> dict[str, Any]:
        with self.store._lock:
            row = self.store.connection.execute(
                "SELECT * FROM youtube_backlog_policies WHERE policy_fingerprint = ?", (fingerprint,)
            ).fetchone()
        if row is None:
            raise KeyError(fingerprint)
        value = dict(row)
        try:
            parsed = json.loads(str(value["policy_json"]))
        except (TypeError, json.JSONDecodeError) as exc:
            raise BacklogError("stored standing policy is malformed") from exc
        if _policy_fingerprint(parsed) != str(value["policy_fingerprint"]):
            raise BacklogError("stored standing policy fingerprint does not match its fields")
        value["policy"] = parsed
        return value

    def _latest_policy(self) -> dict[str, Any] | None:
        with self.store._lock:
            row = self.store.connection.execute(
                "SELECT policy_fingerprint FROM youtube_backlog_policies ORDER BY updated_at DESC, policy_fingerprint DESC LIMIT 1"
            ).fetchone()
        return self._get_policy(str(row["policy_fingerprint"])) if row is not None else None

    def _approved_policy(self, fingerprint: str | None) -> dict[str, Any]:
        policy = self._get_policy(fingerprint) if fingerprint else self._latest_policy()
        if policy is None or str(policy["approval_state"]) != "approved":
            raise BacklogApprovalError("exact approved standing policy is required before running")
        selected = self.store.get_selected_channel()
        if selected is None or selected.channel_id != str(policy["channel_id"]):
            raise BacklogApprovalError("the selected channel changed; prepare a fresh standing policy")
        return policy

    def _active_batch(self, policy_fingerprint: str) -> dict[str, Any] | None:
        with self.store._lock:
            row = self.store.connection.execute(
                "SELECT * FROM youtube_backlog_batches WHERE policy_fingerprint = ? AND state IN ('allocated', 'running') ORDER BY created_at, batch_id LIMIT 1",
                (policy_fingerprint,),
            ).fetchone()
        return dict(row) if row is not None else None

    def _get_batch(self, batch_id: str) -> dict[str, Any]:
        with self.store._lock:
            row = self.store.connection.execute(
                "SELECT * FROM youtube_backlog_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
        if row is None:
            raise KeyError(batch_id)
        return dict(row)

    def _waiting_rows(self) -> list[dict[str, Any]]:
        with self.store._lock:
            rows = self.store.connection.execute(
                "SELECT * FROM youtube_backlog_references WHERE state = 'waiting' ORDER BY enqueue_at, manifest_fingerprint, source_ordinal, reference_id"
            ).fetchall()
        return [dict(row) for row in rows]

    def _reserve_validation_page(self, policy: Mapping[str, Any], current: datetime, batch_size: int) -> None:
        """Atomically reserve one ``videos.list`` page before dispatch."""

        if batch_size < 1 or batch_size > MAX_VIDEO_IDS_PER_REQUEST:
            raise BacklogError("video validation page size is outside the API allowlist")
        current = self._run_now()
        day = quota_day(current)
        timestamp = _timestamp(current)
        with self.store._lock:
            try:
                self.store.connection.execute("BEGIN IMMEDIATE")
                used = self._quota_used(day)
                limit = int(policy["daily_limit_units"]) - int(policy["reserve_units"])
                if used + VIDEO_LIST_QUOTA_UNITS > limit:
                    raise WriteQuotaError("configured quota reserve would be consumed", next_run_at=next_quota_day(current))
                self.store.connection.execute(
                    """
                    INSERT INTO youtube_api_journal
                        (operation, manifest_fingerprint, quota_units, created_at, detail_json)
                    VALUES ('videos.list', NULL, ?, ?, ?)
                    """,
                    (VIDEO_LIST_QUOTA_UNITS, timestamp, canonical_json({"batch_size": batch_size})),
                )
                self.store._record_audit_locked(
                    "youtube_api_read",
                    None,
                    {"operation": "videos.list", "quota_units": VIDEO_LIST_QUOTA_UNITS},
                )
                self.store.connection.commit()
            except Exception:
                self.store.connection.rollback()
                raise

    def _record_validation_outcomes(self, rows: Sequence[Mapping[str, Any]], outcomes: Sequence[VideoValidation], current: datetime) -> bool:
        """Persist same-window outcomes and remove unavailable refs from waiting."""

        outcome_by_id = {str(outcome.video_id): outcome for outcome in outcomes}
        by_manifest: dict[str, set[str]] = {}
        unavailable: dict[str, str] = {}
        for row in rows:
            video_id = str(row["video_id"])
            outcome = outcome_by_id.get(video_id)
            if outcome is None:
                unavailable[video_id] = "unavailable"
            elif outcome.outcome == "unavailable":
                unavailable[video_id] = str(outcome.reason or "unavailable")
            by_manifest.setdefault(str(row["manifest_fingerprint"]), set()).add(video_id)

        # Keep the existing immutable manifest validation set intact while
        # refreshing only IDs observed by this same-window check.
        for manifest_fingerprint, video_ids in by_manifest.items():
            existing = {item.video_id: item for item in self.store.get_video_validations(manifest_fingerprint)}
            for video_id in video_ids:
                outcome = outcome_by_id.get(video_id)
                if outcome is not None:
                    existing[video_id] = outcome
            self.store.save_video_validations(manifest_fingerprint, list(existing.values()), observed_at=_timestamp(current))

        if not unavailable:
            return True
        timestamp = _timestamp(current)
        with self.store._lock:
            try:
                self.store.connection.execute("BEGIN IMMEDIATE")
                for video_id, reason in unavailable.items():
                    self.store.connection.execute(
                        "UPDATE youtube_backlog_references SET state = 'unavailable', batch_id = NULL, reason = ?, allocated_at = NULL WHERE state = 'waiting' AND video_id = ?",
                        (reason, video_id),
                    )
                self.store._record_audit_locked(
                    "youtube_backlog_validation_unavailable",
                    None,
                    {"video_count": len(unavailable)},
                )
                self.store.connection.commit()
            except Exception:
                self.store.connection.rollback()
                raise
        return False

    def _validate_waiting_candidates(
        self,
        rows: Sequence[Mapping[str, Any]],
        selected_video_ids: Sequence[str],
        policy: Mapping[str, Any],
        current: datetime,
    ) -> bool | None:
        """Validate selected IDs in quota-accounted pages before playlist creation.

        ``None`` means the read was reserved but the remote call could not
        complete; the caller must leave the backlog unallocated and retry in a
        later invocation.  ``False`` means validation completed and removed at
        least one unavailable ID, so the clean-window threshold must be
        recomputed before any playlist is created.
        """

        if str(policy["validation_freshness"]) != "same_window":
            return True
        method = getattr(self.adapter, "list_videos", None) or getattr(self.adapter, "videos_list", None)
        if not callable(method):
            raise BacklogError("same-window validation requires the allowlisted videos.list adapter")
        rows_by_id: dict[str, list[Mapping[str, Any]]] = {}
        for row in rows:
            rows_by_id.setdefault(str(row["video_id"]), []).append(row)
        ids = [str(video_id) for video_id in selected_video_ids]
        for start in range(0, len(ids), MAX_VIDEO_IDS_PER_REQUEST):
            page_ids = ids[start : start + MAX_VIDEO_IDS_PER_REQUEST]
            self._reserve_validation_page(policy, current, len(page_ids))
            try:
                payload = _adapter_call(self.adapter, "list_videos", "videos_list", page_ids)
                outcomes = validate_video_response(page_ids, payload)
            except Exception as raw_error:
                error = _classify_adapter_error(raw_error)
                if isinstance(error, (WriterQuotaExceededError, WriterTransientError)):
                    return None
                raise BacklogError("same-window video validation failed") from error
            if not self._record_validation_outcomes(
                [row for video_id in page_ids for row in rows_by_id[video_id]], outcomes, current
            ):
                return False
        return True

    def _allocate_batch(self, policy: Mapping[str, Any], current: datetime) -> dict[str, Any] | None:
        rows = self._waiting_rows()
        distinct = len({str(row["video_id"]) for row in rows})
        capacity = clean_window_capacity(policy)
        required = required_window_units(capacity, validation_freshness=str(policy["validation_freshness"])) if capacity else 0
        used = self._quota_used(quota_day(current))
        available = max(0, int(policy["daily_limit_units"]) - int(policy["reserve_units"]) - used)
        if capacity <= 0 or distinct < capacity or available < required:
            return None
        selected_ids: list[str] = []
        seen: set[str] = set()
        for row in rows:
            video_id = str(row["video_id"])
            if video_id in seen:
                continue
            if len(selected_ids) >= capacity:
                break
            selected_ids.append(video_id)
            seen.add(video_id)
        if len(selected_ids) != capacity:
            return None
        validation = self._validate_waiting_candidates(rows, selected_ids, policy, current)
        if validation is None:
            return None
        if not validation:
            return None
        # Attach every currently waiting provenance for selected IDs, even if
        # a later unselected ID occurred between two duplicate references.
        chosen = [row for row in rows if str(row["video_id"]) in set(selected_ids)]
        batch_seed = f"{policy['policy_fingerprint']}:{_timestamp(current)}:{rows[0]['reference_id']}"
        batch_id = "batch:" + sha256(batch_seed.encode("utf-8")).hexdigest()[:32]
        marker = f"desuarchive-playlists/backlog/{batch_id}"
        title = f"{BACKLOG_PLAYLIST_PREFIX} {current.astimezone(BUDAPEST):%m%d%y%H%M}"
        description = f"desuarchive-playlists marker: {marker}\nquota-window: {quota_day(current)}"
        timestamp = _timestamp(current)
        with self.store._lock:
            try:
                self.store.connection.execute("BEGIN IMMEDIATE")
                active = self.store.connection.execute(
                    "SELECT * FROM youtube_backlog_batches WHERE policy_fingerprint = ? AND state IN ('allocated', 'running') ORDER BY created_at, batch_id LIMIT 1",
                    (str(policy["policy_fingerprint"]),),
                ).fetchone()
                if active is not None:
                    self.store.connection.commit()
                    return dict(active)
                existing = self.store.connection.execute(
                    "SELECT * FROM youtube_backlog_batches WHERE batch_id = ?", (batch_id,)
                ).fetchone()
                if existing is not None:
                    self.store.connection.commit()
                    return dict(existing)
                self.store.connection.execute(
                    """
                    INSERT INTO youtube_backlog_batches
                        (batch_id, policy_fingerprint, playlist_title, description_marker,
                         description, privacy_status, quota_day, state, playlist_id,
                         seal_reason, next_run_at, block_reason, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 'private', ?, 'allocated', NULL, NULL, NULL, NULL, ?, ?)
                    """,
                    (batch_id, str(policy["policy_fingerprint"]), title, marker, description, quota_day(current), timestamp, timestamp),
                )
                for row in chosen:
                    self.store.connection.execute(
                        "UPDATE youtube_backlog_references SET state = 'allocated', batch_id = ?, allocated_at = ? WHERE reference_id = ? AND state = 'waiting'",
                        (batch_id, timestamp, int(row["reference_id"])),
                    )
                self.store._record_audit_locked(
                    "youtube_backlog_batch_allocated",
                    None,
                    {"batch_id": batch_id, "distinct_videos": len(seen), "reference_count": len(chosen)},
                )
                self.store.connection.commit()
            except Exception:
                self.store.connection.rollback()
                raise
        return self._get_batch(batch_id)

    def _update_batch(self, batch_id: str, *, state: str | None = None, playlist_id: str | None = None, next_run_at: str | None = None, block_reason: str | None = None, seal_reason: str | None = None, updated_at: str | None = None) -> None:
        if state is not None and state not in {"allocated", "running", "sealed", "completed", "blocked"}:
            raise BacklogError("batch state is invalid")
        timestamp = updated_at or _timestamp(self._now())
        with self.store._lock:
            try:
                self.store.connection.execute("BEGIN IMMEDIATE")
                row = self.store.connection.execute(
                    "SELECT playlist_id FROM youtube_backlog_batches WHERE batch_id = ?", (batch_id,)
                ).fetchone()
                if row is None:
                    raise KeyError(batch_id)
                old_id = row["playlist_id"]
                if playlist_id is not None and old_id is not None and str(old_id) != playlist_id:
                    raise BacklogError("playlist ID is immutable once recorded")
                self.store.connection.execute(
                    """
                    UPDATE youtube_backlog_batches
                    SET state = COALESCE(?, state), playlist_id = COALESCE(?, playlist_id),
                        next_run_at = ?, block_reason = ?, seal_reason = COALESCE(?, seal_reason), updated_at = ?
                    WHERE batch_id = ?
                    """,
                    (state, playlist_id, next_run_at, block_reason, seal_reason, timestamp, batch_id),
                )
                self.store.connection.commit()
            except Exception:
                self.store.connection.rollback()
                raise

    def _set_reference_remote_id(self, reference_id: int, remote_id: str) -> None:
        if not remote_id:
            raise BacklogError("playlist item ID is required")
        with self.store._lock:
            try:
                self.store.connection.execute("BEGIN IMMEDIATE")
                row = self.store.connection.execute(
                    "SELECT remote_item_id FROM youtube_backlog_references WHERE reference_id = ?", (reference_id,)
                ).fetchone()
                if row is None:
                    raise KeyError(reference_id)
                if row["remote_item_id"] is not None and str(row["remote_item_id"]) != remote_id:
                    raise BacklogError("playlist item ID is immutable once recorded")
                self.store.connection.execute(
                    "UPDATE youtube_backlog_references SET remote_item_id = ? WHERE reference_id = ?",
                    (remote_id, reference_id),
                )
                self.store.connection.commit()
            except Exception:
                self.store.connection.rollback()
                raise

    def _mark_video(self, batch_id: str, video_id: str, state: str, *, remote_item_id: str | None = None, reason: str | None = None, current: datetime) -> None:
        if state not in {"inserted", "unavailable"}:
            raise BacklogError("terminal backlog state is invalid")
        timestamp = current.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        with self.store._lock:
            try:
                self.store.connection.execute("BEGIN IMMEDIATE")
                rows = self.store.connection.execute(
                    "SELECT reference_id, manifest_fingerprint, source_ordinal, thread_number, remote_item_id FROM youtube_backlog_references WHERE batch_id = ? AND video_id = ? AND state = 'allocated' ORDER BY reference_id",
                    (batch_id, video_id),
                ).fetchall()
                batch = self.store.connection.execute(
                    "SELECT playlist_id FROM youtube_backlog_batches WHERE batch_id = ?", (batch_id,)
                ).fetchone()
                for row in rows:
                    old_id = row["remote_item_id"]
                    if remote_item_id is not None and old_id is not None and str(old_id) != remote_item_id:
                        raise BacklogError("playlist item ID is immutable once recorded")
                    self.store.connection.execute(
                        "UPDATE youtube_backlog_references SET state = ?, batch_id = ?, remote_item_id = COALESCE(?, remote_item_id), reason = ?, inserted_at = ? WHERE reference_id = ?",
                        (state, batch_id if state == "inserted" else None, remote_item_id, reason, timestamp if state == "inserted" else None, int(row["reference_id"])),
                    )
                    if state == "inserted":
                        self.store.connection.execute(
                            """
                            INSERT INTO youtube_backlog_provenance
                                (batch_id, video_id, reference_id, manifest_fingerprint,
                                 source_ordinal, thread_number, remote_item_id, created_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(batch_id, reference_id) DO UPDATE SET remote_item_id = COALESCE(excluded.remote_item_id, youtube_backlog_provenance.remote_item_id)
                            """,
                            (batch_id, video_id, int(row["reference_id"]), str(row["manifest_fingerprint"]), int(row["source_ordinal"]), str(row["thread_number"]), remote_item_id, timestamp),
                        )
                self.store.connection.commit()
            except Exception:
                self.store.connection.rollback()
                raise

    # ---- quota and attempts -----------------------------------------------

    def _quota_used(self, day: str) -> int:
        with self.store._lock:
            total = 0
            for table in ("youtube_write_attempts", "youtube_backlog_attempts"):
                row = self.store.connection.execute(f"SELECT COALESCE(SUM(quota_units), 0) AS units FROM {table} WHERE quota_day = ?", (day,)).fetchone()
                total += int(row["units"])
            for row in self.store.connection.execute("SELECT quota_units, created_at FROM youtube_api_journal").fetchall():
                try:
                    observed = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00")).astimezone(PACIFIC).date().isoformat()
                except (TypeError, ValueError):
                    continue
                if observed == day:
                    total += int(row["quota_units"])
        return total

    def _reserve(self, batch: Mapping[str, Any], policy: Mapping[str, Any], operation: str, units: int, current: datetime, *, reference_id: int | None = None, attempt_number: int = 1) -> int:
        if operation not in {"playlists.insert", "playlists.list", "playlistItems.insert", "playlistItems.list", "videos.list"}:
            raise BacklogError("backlog operation is not allowlisted")
        if self._running_batch == str(batch["batch_id"]):
            self._renew_lease(self._running_batch)
            current = self._run_now()
        day = quota_day(current)
        timestamp = _timestamp(current)
        with self.store._lock:
            try:
                self.store.connection.execute("BEGIN IMMEDIATE")
                used = self._quota_used(day)
                if used + units > int(policy["daily_limit_units"]) - int(policy["reserve_units"]):
                    raise WriteQuotaError("configured quota reserve would be consumed", next_run_at=next_quota_day(current))
                self.store.connection.execute(
                    """
                    INSERT INTO youtube_backlog_attempts
                        (batch_id, reference_id, operation, quota_day, quota_units,
                         status, attempt_number, remote_id, reason, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 'reserved', ?, NULL, NULL, ?, ?)
                    """,
                    (str(batch["batch_id"]), reference_id, operation, day, units, attempt_number, timestamp, timestamp),
                )
                attempt_id = int(self.store.connection.execute("SELECT last_insert_rowid()").fetchone()[0])
                self.store.connection.execute(
                    "UPDATE youtube_backlog_batches SET state = 'running', next_run_at = NULL, updated_at = ? WHERE batch_id = ? AND state = 'allocated'",
                    (timestamp, str(batch["batch_id"])),
                )
                self.store.connection.commit()
                return attempt_id
            except Exception:
                self.store.connection.rollback()
                raise

    def _attempt(self, attempt_id: int, status: str, *, remote_id: str | None = None, reason: str | None = None, current: datetime) -> None:
        if status not in {"reserved", "dispatched", "succeeded", "failed", "ambiguous", "reconciled"}:
            raise BacklogError("backlog attempt status is invalid")
        with self.store._lock:
            self.store.connection.execute(
                "UPDATE youtube_backlog_attempts SET status = ?, remote_id = COALESCE(?, remote_id), reason = ?, updated_at = ? WHERE id = ?",
                (status, remote_id, reason, _timestamp(current), attempt_id),
            )

    def _seal_batch(self, batch_id: str, reason: str, current: datetime) -> None:
        timestamp = _timestamp(current)
        with self.store._lock:
            try:
                self.store.connection.execute("BEGIN IMMEDIATE")
                self.store.connection.execute(
                    "UPDATE youtube_backlog_references SET state = 'waiting', batch_id = NULL, allocated_at = NULL WHERE batch_id = ? AND state = 'allocated'",
                    (batch_id,),
                )
                self.store.connection.execute(
                    "UPDATE youtube_backlog_batches SET state = 'sealed', seal_reason = ?, next_run_at = NULL, block_reason = NULL, updated_at = ? WHERE batch_id = ?",
                    (reason, timestamp, batch_id),
                )
                self.store._record_audit_locked("youtube_backlog_batch_sealed", None, {"batch_id": batch_id, "reason": reason})
                self.store.connection.commit()
            except Exception:
                self.store.connection.rollback()
                raise

    def _pause_batch(self, batch_id: str, current: datetime, *, delay: float | None = None, reason: str = "transient_backoff") -> None:
        seconds = delay if delay is not None else 2
        self._update_batch(batch_id, state="running", next_run_at=_timestamp(current + timedelta(seconds=seconds)), block_reason=reason, updated_at=_timestamp(current))

    # ---- remote operations -------------------------------------------------

    def _ensure_playlist(self, batch: Mapping[str, Any], current: datetime) -> bool | None:
        policy = self._get_policy(str(batch["policy_fingerprint"]))
        attempt_number = 1
        while True:
            try:
                attempt_id = self._reserve(batch, policy, "playlists.insert", PLAYLIST_CREATE_QUOTA_UNITS, current, attempt_number=attempt_number)
            except WriteQuotaError:
                self._seal_batch(str(batch["batch_id"]), "quota_exhausted_before_playlist_create", current)
                return None
            self._attempt(attempt_id, "dispatched", current=current)
            try:
                response = _adapter_call(self.adapter, "create_playlist", "playlists_insert", str(batch["playlist_title"]), str(batch["description"]), privacy_status="private")
                playlist_id = _response_id(response)
                self._attempt(attempt_id, "succeeded", remote_id=playlist_id, current=current)
                self._update_batch(str(batch["batch_id"]), state="running", playlist_id=playlist_id, block_reason=None, updated_at=_timestamp(current))
                return True
            except Exception as raw_error:
                error = _classify_adapter_error(raw_error)
                if isinstance(error, WriterQuotaExceededError):
                    self._attempt(attempt_id, "failed", reason="quota_exhausted", current=current)
                    self._seal_batch(str(batch["batch_id"]), "quota_exhausted_at_playlist_create", current)
                    return None
                if isinstance(error, WriterTransientError) and not error.ambiguous:
                    self._attempt(attempt_id, "failed", reason=_safe_reason(error, "transient"), current=current)
                    self._pause_batch(str(batch["batch_id"]), current, delay=error.retry_after, reason="transient_backoff")
                    return None
                if not isinstance(error, WriterTransientError) or not error.ambiguous:
                    self._attempt(attempt_id, "failed", reason=_safe_reason(error, "playlist_create_failed"), current=current)
                    self._update_batch(str(batch["batch_id"]), state="blocked", block_reason="playlist_create_failed", updated_at=_timestamp(current))
                    raise BacklogBlockedError("playlist creation failed") from error
                self._attempt(attempt_id, "ambiguous", reason="post_outcome_unknown", current=current)
                matches = self._reconcile_playlist(batch, policy, current)
                if matches is None:
                    return None
                if len(matches) == 1:
                    match_id = _response_id(matches[0])
                    if matches[0].get("privacy_status") != "private":
                        self._update_batch(str(batch["batch_id"]), state="blocked", block_reason="playlist_not_private", updated_at=_timestamp(current))
                        raise BacklogBlockedError("reconciled playlist is not private")
                    self._attempt(attempt_id, "reconciled", remote_id=match_id, current=current)
                    self._update_batch(str(batch["batch_id"]), state="running", playlist_id=match_id, block_reason=None, updated_at=_timestamp(current))
                    return True
                if len(matches) > 1:
                    self._update_batch(str(batch["batch_id"]), state="blocked", block_reason="multiple_marker_playlists_found", updated_at=_timestamp(current))
                    raise BacklogBlockedError("multiple playlists matched the immutable marker")
                if attempt_number >= 2:
                    self._update_batch(str(batch["batch_id"]), state="blocked", block_reason="playlist_create_absent_after_retry", updated_at=_timestamp(current))
                    raise BacklogBlockedError("playlist creation remained absent after one safe retry")
                attempt_number += 1

    def _reconcile_playlist(self, batch: Mapping[str, Any], policy: Mapping[str, Any], current: datetime) -> list[Mapping[str, Any]] | None:
        values: list[Mapping[str, Any]] = []
        token: str | None = None
        seen: set[str] = set()
        page_number = 1
        while True:
            try:
                attempt_id = self._reserve(batch, policy, "playlists.list", PLAYLIST_READ_QUOTA_UNITS, current, attempt_number=page_number)
            except WriteQuotaError:
                self._pause_batch(str(batch["batch_id"]), current, delay=None, reason="quota_window_exhausted")
                return None
            self._attempt(attempt_id, "dispatched", current=current)
            try:
                kwargs: dict[str, Any] = {"marker": str(batch["description_marker"])}
                if token is not None:
                    kwargs["page_token"] = token
                page = _adapter_call(self.adapter, "list_playlists", "playlists_list", **kwargs)
                items, next_token = _page_parts(page)
                self._attempt(attempt_id, "succeeded", current=current)
            except Exception as raw_error:
                error = _classify_adapter_error(raw_error)
                self._attempt(attempt_id, "failed", reason=_safe_reason(error, "playlist_reconciliation_failed"), current=current)
                if isinstance(error, WriterQuotaExceededError):
                    self._seal_batch(str(batch["batch_id"]), "quota_exhausted_during_playlist_reconciliation", current)
                    return None
                if isinstance(error, WriterTransientError):
                    self._pause_batch(str(batch["batch_id"]), current, delay=error.retry_after, reason="transient_backoff")
                    return None
                self._update_batch(str(batch["batch_id"]), state="blocked", block_reason="playlist_reconciliation_failed", updated_at=_timestamp(current))
                raise BacklogBlockedError("playlist reconciliation failed") from error
            values.extend(items)
            if next_token is None:
                return values
            if next_token in seen:
                self._update_batch(str(batch["batch_id"]), state="blocked", block_reason="playlist_reconciliation_repeated_page", updated_at=_timestamp(current))
                raise BacklogBlockedError("playlist reconciliation returned a repeated page token")
            seen.add(next_token)
            token = next_token
            page_number += 1

    def _verify_existing_playlist(self, batch: Mapping[str, Any], current: datetime) -> bool | None:
        policy = self._get_policy(str(batch["policy_fingerprint"]))
        matches = self._reconcile_playlist(batch, policy, current)
        if matches is None:
            return None
        if len(matches) != 1:
            self._update_batch(
                str(batch["batch_id"]),
                state="blocked",
                block_reason="playlist_reconciliation_failed",
                updated_at=_timestamp(current),
            )
            raise BacklogBlockedError("the existing batch playlist was not uniquely reconciled")
        playlist_id = _response_id(matches[0])
        if playlist_id != str(batch["playlist_id"]):
            self._update_batch(
                str(batch["batch_id"]),
                state="blocked",
                block_reason="playlist_id_mismatch",
                updated_at=_timestamp(current),
            )
            raise BacklogBlockedError("the existing batch playlist ID changed")
        if matches[0].get("privacy_status") != "private":
            self._update_batch(
                str(batch["batch_id"]),
                state="blocked",
                block_reason="playlist_not_private",
                updated_at=_timestamp(current),
            )
            raise BacklogBlockedError("batch playlist is not private; restore private visibility before retrying")
        return True

    def _pending_batch_video_ids(self, batch_id: str) -> list[str]:
        with self.store._lock:
            rows = self.store.connection.execute(
                "SELECT video_id FROM youtube_backlog_references WHERE batch_id = ? AND state = 'allocated' GROUP BY video_id ORDER BY MIN(reference_id)",
                (batch_id,),
            ).fetchall()
        return [str(row["video_id"]) for row in rows]

    def _batch_inserted_video_ids(self, batch_id: str) -> list[str]:
        with self.store._lock:
            rows = self.store.connection.execute(
                "SELECT video_id FROM youtube_backlog_provenance WHERE batch_id = ? GROUP BY video_id ORDER BY MIN(reference_id)",
                (batch_id,),
            ).fetchall()
        return [str(row["video_id"]) for row in rows]

    def _list_items(self, batch: Mapping[str, Any], policy: Mapping[str, Any], current: datetime) -> list[Mapping[str, Any]] | None:
        values: list[Mapping[str, Any]] = []
        token: str | None = None
        seen: set[str] = set()
        page_number = 1
        while True:
            try:
                attempt_id = self._reserve(batch, policy, "playlistItems.list", PLAYLIST_READ_QUOTA_UNITS, current, attempt_number=page_number)
            except WriteQuotaError:
                self._pause_batch(str(batch["batch_id"]), current, reason="quota_window_exhausted")
                return None
            self._attempt(attempt_id, "dispatched", current=current)
            try:
                kwargs: dict[str, Any] = {}
                if token is not None:
                    kwargs["page_token"] = token
                page = _adapter_call(self.adapter, "list_playlist_items", "playlist_items_list", str(batch["playlist_id"]), **kwargs)
                items, next_token = _page_parts(page)
                self._attempt(attempt_id, "succeeded", current=current)
            except Exception as raw_error:
                error = _classify_adapter_error(raw_error)
                self._attempt(attempt_id, "failed", reason=_safe_reason(error, "playlist_item_reconciliation_failed"), current=current)
                if isinstance(error, WriterQuotaExceededError):
                    self._seal_batch(str(batch["batch_id"]), "quota_exhausted_during_item_reconciliation", current)
                    return None
                if isinstance(error, WriterTransientError):
                    self._pause_batch(str(batch["batch_id"]), current, delay=error.retry_after, reason="transient_backoff")
                    return None
                self._update_batch(str(batch["batch_id"]), state="blocked", block_reason="playlist_item_reconciliation_failed", updated_at=_timestamp(current))
                raise BacklogBlockedError("playlist item reconciliation failed") from error
            values.extend(items)
            if next_token is None:
                return values
            if next_token in seen:
                self._update_batch(str(batch["batch_id"]), state="blocked", block_reason="playlist_item_reconciliation_repeated_page", updated_at=_timestamp(current))
                raise BacklogBlockedError("playlist-item reconciliation returned a repeated page token")
            seen.add(next_token)
            token = next_token
            page_number += 1

    def _reconcile_items_if_needed(self, batch: Mapping[str, Any], current: datetime) -> bool | None:
        inserted = self._batch_inserted_video_ids(str(batch["batch_id"]))
        pending = self._pending_batch_video_ids(str(batch["batch_id"]))
        if not pending and not inserted:
            return True
        policy = self._get_policy(str(batch["policy_fingerprint"]))
        remote = self._list_items(batch, policy, current)
        if remote is None:
            return None
        remote_ids = [str(item.get("video_id", "")) for item in remote]
        expected = inserted + pending[:1]
        if len(remote_ids) < len(inserted) or len(remote_ids) > len(inserted) + bool(pending) or remote_ids != expected[:len(remote_ids)]:
            self._update_batch(str(batch["batch_id"]), state="blocked", block_reason="playlist_item_order_diverged", updated_at=_timestamp(current))
            raise BacklogBlockedError("remote playlist items diverge from the FIFO batch prefix")
        with self.store._lock:
            known = self.store.connection.execute(
                "SELECT video_id, remote_item_id FROM youtube_backlog_provenance WHERE batch_id = ? GROUP BY video_id ORDER BY MIN(reference_id)",
                (str(batch["batch_id"]),),
            ).fetchall()
        for position, item in enumerate(remote):
            remote_id = item.get("id")
            if not isinstance(remote_id, str) or not remote_id:
                self._update_batch(str(batch["batch_id"]), state="blocked", block_reason="playlist_item_missing_id", updated_at=_timestamp(current))
                raise BacklogBlockedError("remote playlist item has no immutable ID")
            if position < len(known) and known[position]["remote_item_id"] != remote_id:
                self._update_batch(str(batch["batch_id"]), state="blocked", block_reason="playlist_item_id_mismatch", updated_at=_timestamp(current))
                raise BacklogBlockedError("remote playlist item ID changed")
        if len(remote_ids) > len(inserted):
            video_id = remote_ids[-1]
            with self.store._lock:
                attempt = self.store.connection.execute(
                    "SELECT a.id FROM youtube_backlog_attempts a JOIN youtube_backlog_references r ON r.reference_id = a.reference_id WHERE a.batch_id = ? AND r.video_id = ? AND a.operation = 'playlistItems.insert' AND a.status IN ('dispatched', 'ambiguous', 'succeeded', 'reconciled') ORDER BY a.id DESC LIMIT 1",
                    (str(batch["batch_id"]), video_id),
                ).fetchone()
            if attempt is None:
                self._update_batch(str(batch["batch_id"]), state="blocked", block_reason="playlist_item_unexplained", updated_at=_timestamp(current))
                raise BacklogBlockedError("remote playlist contains an unjournaled item")
            self._mark_video(str(batch["batch_id"]), video_id, "inserted", remote_item_id=str(remote[-1]["id"]), current=current)
        return True

    def _insert_video(self, batch: Mapping[str, Any], video_id: str, current: datetime) -> str:
        policy = self._get_policy(str(batch["policy_fingerprint"]))
        batch_id = str(batch["batch_id"])
        with self.store._lock:
            row = self.store.connection.execute(
                "SELECT reference_id FROM youtube_backlog_references WHERE batch_id = ? AND video_id = ? AND state = 'allocated' ORDER BY reference_id LIMIT 1",
                (batch_id, video_id),
            ).fetchone()
        if row is None:
            return "inserted"
        reference_id = int(row["reference_id"])
        attempt_number = 1
        if batch.get("block_reason") == "insert_retry_wait":
            with self.store._lock:
                last = self.store.connection.execute(
                    "SELECT attempt_number FROM youtube_backlog_attempts WHERE batch_id = ? AND reference_id = ? AND operation = 'playlistItems.insert' ORDER BY id DESC LIMIT 1",
                    (batch_id, reference_id),
                ).fetchone()
            if last:
                attempt_number = int(last["attempt_number"]) + 1
        while attempt_number <= 4:
            current = self._run_now()
            try:
                attempt_id = self._reserve(batch, policy, "playlistItems.insert", PLAYLIST_INSERT_QUOTA_UNITS, current, reference_id=reference_id, attempt_number=attempt_number)
            except WriteQuotaError:
                self._seal_batch(batch_id, "quota_exhausted_before_next_insert", current)
                return "paused"
            self._attempt(attempt_id, "dispatched", current=current)
            try:
                response = _adapter_call(self.adapter, "insert_playlist_item", "playlist_items_insert", str(batch["playlist_id"]), video_id)
                remote_id = _response_id(response)
            except Exception as raw_error:
                current = self._run_now()
                error = _classify_adapter_error(raw_error)
                if isinstance(error, WriterQuotaExceededError):
                    self._attempt(attempt_id, "failed", reason="quota_exhausted", current=current)
                    self._seal_batch(batch_id, "quota_exhausted_during_insert", current)
                    return "paused"
                if isinstance(error, WriterTerminalError) and error.unavailable:
                    self._attempt(attempt_id, "failed", reason=_safe_reason(error, "unavailable"), current=current)
                    self._mark_video(batch_id, video_id, "unavailable", reason=_safe_reason(error, "unavailable"), current=current)
                    return "unavailable"
                service_unavailable = (getattr(raw_error, "reason", None) == "SERVICE_UNAVAILABLE"
                                       and getattr(raw_error, "status_code", None) not in {401, 403})
                if not isinstance(error, WriterTransientError) and not service_unavailable:
                    self._attempt(attempt_id, "failed", reason=_safe_reason(error, "playlist_item_insert_failed"), current=current)
                    self._update_batch(batch_id, state="blocked", block_reason="playlist_item_insert_failed", updated_at=_timestamp(current))
                    raise BacklogBlockedError("playlist item insertion failed") from error
                ambiguous = service_unavailable or bool(getattr(error, "ambiguous", False))
                retry_after = getattr(error, "retry_after", None) or getattr(raw_error, "retry_after", None) or 0
                reason = _safe_reason(raw_error, _safe_reason(error, "post_outcome_unknown" if ambiguous else "transient"))
                delay = max((30, 60, 120)[min(attempt_number - 1, 2)] if attempt_number < 4 else 0, retry_after)
                deadline = datetime.fromtimestamp(math.ceil(current.timestamp() + delay), timezone.utc)
                if attempt_number == 4:
                    deadline = max(deadline, _parse_timestamp(next_quota_day(current)))
                checkpoint = "insert_retry_wait" if attempt_number < 4 else "insert_retry_exhausted"
                # Commit attempt and deadline together before any sleep or read.
                with self.store._lock:
                    try:
                        self.store.connection.execute("BEGIN IMMEDIATE")
                        self._attempt(attempt_id, "ambiguous" if ambiguous else "failed", reason=reason, current=current)
                        self.store.connection.execute(
                            "UPDATE youtube_backlog_batches SET state = 'running', block_reason = ?, next_run_at = ?, updated_at = ? WHERE batch_id = ?",
                            (checkpoint, _timestamp(deadline), _timestamp(current), batch_id),
                        )
                        self.store.connection.commit()
                    except Exception:
                        self.store.connection.rollback()
                        raise
                if attempt_number < 4 and delay <= 120:
                    self._wait_until(batch_id, deadline)
                elif attempt_number < 4:
                    return "paused"
                if ambiguous:
                    # Absence must be established after the wait, immediately before replay.
                    if self._verify_existing_playlist(batch, self._run_now()) is None or self._reconcile_items_if_needed(batch, self._run_now()) is None:
                        read_checkpoint = self._get_batch(batch_id)
                        read_deadline = read_checkpoint.get("next_run_at")
                        if read_checkpoint["state"] == "running":
                            if read_deadline:
                                deadline = max(deadline, _parse_timestamp(str(read_deadline)))
                            self._update_batch(batch_id, state="running", block_reason=checkpoint, next_run_at=_timestamp(deadline))
                        return "paused"
                    if video_id not in self._pending_batch_video_ids(batch_id):
                        with self.store._lock:
                            adopted = self.store.connection.execute(
                                "SELECT remote_item_id FROM youtube_backlog_references WHERE reference_id = ?", (reference_id,)
                            ).fetchone()
                        self._attempt(attempt_id, "reconciled", remote_id=str(adopted["remote_item_id"]), reason=reason, current=self._run_now())
                        self._update_batch(batch_id, state="running")
                        return "inserted"
                if attempt_number == 4:
                    return "paused"
                attempt_number += 1
                continue
            # Local persistence errors after a successful POST must escape.
            current = self._run_now()
            self._attempt(attempt_id, "succeeded", remote_id=remote_id, current=current)
            self._mark_video(batch_id, video_id, "inserted", remote_item_id=remote_id, current=current)
            self._update_batch(batch_id, state="running", updated_at=_timestamp(current))
            return "inserted"
        return "paused"

    # ---- leases ------------------------------------------------------------

    def _acquire_lease(self, batch_id: str, current: datetime) -> None:
        timestamp = _timestamp(current)
        leased_until = _timestamp(current + timedelta(seconds=self.lease_seconds))
        with self.store._lock:
            try:
                self.store.connection.execute("BEGIN IMMEDIATE")
                row = self.store.connection.execute(
                    "SELECT owner, leased_until FROM youtube_backlog_leases WHERE batch_id = ?", (batch_id,)
                ).fetchone()
                if row is not None and str(row["leased_until"]) > timestamp:
                    raise BacklogError("backlog batch is leased by another worker")
                self.store.connection.execute(
                    "INSERT INTO youtube_backlog_leases (batch_id, owner, leased_until, acquired_at) VALUES (?, ?, ?, ?) ON CONFLICT(batch_id) DO UPDATE SET owner = excluded.owner, leased_until = excluded.leased_until, acquired_at = excluded.acquired_at",
                    (batch_id, self.worker_id, leased_until, timestamp),
                )
                self.store.connection.commit()
            except Exception:
                self.store.connection.rollback()
                raise

    def _release_lease(self, batch_id: str) -> None:
        with self.store._lock:
            self.store.connection.execute("DELETE FROM youtube_backlog_leases WHERE batch_id = ? AND owner = ?", (batch_id, self.worker_id))


# These aliases make the seam discoverable without forcing callers to know a
# historical class name from the first per-thread writer increment.
QuotaAwareBacklog = QuotaWindowBacklog
QuotaWindowPlaylistWriter = QuotaWindowBacklog


__all__ = [
    "BACKLOG_PLAYLIST_PREFIX",
    "BacklogApprovalError",
    "BacklogBlockedError",
    "BacklogError",
    "BacklogNotReady",
    "DEFAULT_DAILY_QUOTA_LIMIT",
    "DEFAULT_QUOTA_RESERVE",
    "DEFAULT_VALIDATION_FRESHNESS",
    "QuotaAwareBacklog",
    "QuotaWindowBacklog",
    "QuotaWindowPlaylistAdapter",
    "QuotaWindowPlaylistWriter",
    "clean_window_capacity",
    "maximum_window_videos",
    "next_quota_day",
    "quota_day",
    "required_window_units",
]
