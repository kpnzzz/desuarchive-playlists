"""Quota-aware, crash-safe YouTube playlist writing.

The public module is deliberately a deep interface: callers use
``prepare``, ``approve``, ``run_chunk``, and ``status`` while SQLite state,
Pacific-time quota reservations, leases, POST reconciliation, and ordered
resume stay here.  ``PlaylistWriterAdapter`` is the narrow seam used by both
the production authorized client and deterministic fakes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import uuid
from typing import Any, Callable, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

from .manifest import canonical_json
from .storage import (
    ManifestStore,
    WriteLeaseError,
    WritePlanApprovalError,
    WritePlanError,
    WriteQuotaError,
)
from .youtube import (
    OAUTH_PROFILE_WRITE,
    YOUTUBE_WRITE_SCOPE,
    YouTubeHTTPError,
    YouTubePage,
)


PACIFIC = ZoneInfo("America/Los_Angeles")
BUDAPEST = ZoneInfo("Europe/Budapest")
WRITE_PROFILE = OAUTH_PROFILE_WRITE
WRITE_SCOPE = YOUTUBE_WRITE_SCOPE
PLAYLIST_CREATE_QUOTA_UNITS = 50
PLAYLIST_INSERT_QUOTA_UNITS = 50
PLAYLIST_READ_QUOTA_UNITS = 1
WRITER_PLAN_VERSION = 1
DEFAULT_DAILY_QUOTA_LIMIT = 10_000
DEFAULT_QUOTA_RESERVE = 1_000
DEFAULT_LEASE_SECONDS = 60


class WriterError(RuntimeError):
    """Base class for local writer failures."""


class WriterApprovalError(WriterError):
    """Raised when a write plan is not exactly approved."""


class WriterBlockedError(WriterError):
    """Raised when remote state diverged and needs explicit intervention."""


class WriterQuotaExceededError(WriterError):
    """Raised by an adapter when YouTube rejects a request for quota."""


class WriterTransientError(WriterError):
    """Raised for a bounded retryable failure with no blind POST retry."""

    def __init__(
        self,
        message: str,
        *,
        retry_after: float | None = None,
        ambiguous: bool = False,
        reason: str | None = None,
    ):
        super().__init__(message)
        self.retry_after = retry_after
        self.ambiguous = ambiguous
        self.reason = reason


class WriterTerminalError(WriterError):
    """Raised for a terminal remote/API error."""

    def __init__(self, message: str, *, reason: str | None = None, unavailable: bool = False):
        super().__init__(message)
        self.reason = reason
        self.unavailable = unavailable


@runtime_checkable
class PlaylistWriterAdapter(Protocol):
    """Narrow adapter interface for playlist writes and reconciliation reads."""

    def create_playlist(self, title: str, description: str, *, privacy_status: str = "private") -> Mapping[str, Any]: ...

    def list_playlists(
        self,
        *,
        marker: str | None = None,
        page_token: str | None = None,
    ) -> YouTubePage: ...

    def insert_playlist_item(self, playlist_id: str, video_id: str) -> Mapping[str, Any]: ...

    def list_playlist_items(self, playlist_id: str, *, page_token: str | None = None) -> YouTubePage: ...


def _utc_now(value: datetime | None = None) -> datetime:
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise WriterError("writer clock must return an aware datetime")
    return current.astimezone(timezone.utc)


def _timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def quota_day(value: datetime) -> str:
    """Return the quota ledger day in Google's Pacific Time."""

    return value.astimezone(PACIFIC).date().isoformat()


def next_quota_day(value: datetime) -> str:
    local = value.astimezone(PACIFIC)
    tomorrow = datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), tzinfo=PACIFIC)
    return _timestamp(tomorrow)


def playlist_title(manifest_title: str, value: datetime) -> str:
    """Freeze the human title in Europe/Budapest as MMDDYYHHMM."""

    return f"{manifest_title} {value.astimezone(BUDAPEST):%m%d%y%H%M}"


def description_marker(manifest_fingerprint: str, thread_number: str) -> str:
    """Build a stable marker that is unique to the immutable thread plan."""

    digest = sha256(f"{manifest_fingerprint}:{thread_number}".encode("utf-8")).hexdigest()
    # Keep the immutable manifest fingerprint visible for human inspection and
    # duplicate extraction, while the digest makes the marker compactly stable
    # for reconciliation queries.
    return f"desuarchive-playlists/plan/{manifest_fingerprint}/{thread_number}/{digest}"


def _adapter_call(adapter: Any, primary: str, alias: str, *args: Any, **kwargs: Any) -> Any:
    method = getattr(adapter, primary, None) or getattr(adapter, alias, None)
    if not callable(method):
        raise WriterError(f"playlist adapter is missing {primary}")
    return method(*args, **kwargs)


def _page_parts(value: Any) -> tuple[list[Mapping[str, Any]], str | None]:
    """Normalize one adapter page without exposing raw API response bodies."""

    if isinstance(value, Mapping):
        raw_items = value.get("items", ())
        next_token = value.get("next_page_token", value.get("nextPageToken"))
    else:
        raw_items = getattr(value, "items", None)
        next_token = getattr(value, "next_page_token", None)
    if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes, bytearray)):
        # Legacy deterministic fakes may still return a bare sequence of
        # already-sanitized entries for a single page.
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            raw_items = value
            next_token = None
        else:
            raise WriterTerminalError("playlist adapter returned an invalid page")
    items = [item for item in raw_items if isinstance(item, Mapping)]
    if next_token is not None and not isinstance(next_token, str):
        raise WriterTerminalError("playlist adapter returned an invalid page token")
    return items, next_token or None


def _response_id(value: Mapping[str, Any], field: str = "id") -> str:
    remote_id = value.get(field)
    if not isinstance(remote_id, str) or not remote_id:
        raise WriterTerminalError("YouTube response did not contain the required resource ID")
    return remote_id


def _classify_adapter_error(error: BaseException) -> BaseException:
    if isinstance(error, (WriterQuotaExceededError, WriterTransientError, WriterTerminalError, WriterBlockedError)):
        return error
    if isinstance(error, YouTubeHTTPError):
        reason = error.reason or ""
        if reason in {"quotaExceeded", "dailyLimitExceeded"}:
            return WriterQuotaExceededError("YouTube quota is exhausted")
        if error.status_code == 404 and reason == "playlistNotFound":
            return WriterTransientError(
                "YouTube playlist was temporarily unavailable during reconciliation",
                retry_after=error.retry_after,
                reason=reason,
            )
        if reason == "videoAlreadyInPlaylist":
            return WriterTransientError("YouTube reports an existing playlist item", ambiguous=True)
        if reason in {"videoNotFound", "videoUnavailable"}:
            return WriterTerminalError("YouTube resource is unavailable", reason=reason, unavailable=True)
        if error.ambiguous:
            return WriterTransientError(
                "YouTube write outcome is ambiguous",
                retry_after=error.retry_after,
                ambiguous=True,
            )
        if reason in {"rateLimitExceeded", "backendError", "backendNotConnected", "notReady"} or error.status_code == 429:
            return WriterTransientError(
                "YouTube request is temporarily unavailable",
                retry_after=error.retry_after,
                ambiguous=error.ambiguous,
                reason=reason or None,
            )
        if error.status_code is not None and error.status_code >= 500:
            return WriterTransientError(
                "YouTube request is temporarily unavailable",
                retry_after=error.retry_after,
                ambiguous=error.ambiguous,
                reason=reason or None,
            )
        if error.status_code is None:
            return WriterTransientError(
                "YouTube request is temporarily unavailable",
                retry_after=error.retry_after,
                reason=reason or None,
            )
        return WriterTerminalError("YouTube rejected the write request", reason=reason or None)
    # A fake/network adapter may use a timeout-like exception without exposing
    # its message.  Its outcome is ambiguous for a POST and must reconcile.
    if isinstance(error, (TimeoutError, ConnectionError)):
        return WriterTransientError("YouTube write outcome is ambiguous", ambiguous=True)
    return WriterTerminalError("YouTube write request failed")


class QuotaAwarePlaylistWriter:
    """Prepare, approve, execute, and inspect one durable playlist plan."""

    def __init__(
        self,
        store: ManifestStore,
        adapter: PlaylistWriterAdapter | Any,
        *,
        clock: Callable[[], datetime] | None = None,
        worker_id: str | None = None,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
    ) -> None:
        self.store = store
        self.adapter = adapter
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.worker_id = worker_id or f"writer-{uuid.uuid4().hex}"
        if lease_seconds < 1:
            raise ValueError("lease_seconds must be positive")
        self.lease_seconds = lease_seconds
        profile = getattr(adapter, "profile", None)
        scope = getattr(adapter, "scope", None)
        if profile is not None and profile != WRITE_PROFILE:
            raise WriterError("playlist writes require the explicit write OAuth profile")
        if scope is not None and scope != WRITE_SCOPE:
            raise WriterError("playlist writes require youtube.force-ssl")

    def _now(self, value: datetime | None = None) -> datetime:
        return _utc_now(value or self.clock())

    def prepare(
        self,
        manifest_fingerprint: str,
        channel_id: str,
        channel_confirmation: str,
        *,
        daily_quota_limit: int = DEFAULT_DAILY_QUOTA_LIMIT,
        quota_reserve: int = DEFAULT_QUOTA_RESERVE,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Freeze a private plan after exact channel/approval/validation checks."""

        if channel_id != channel_confirmation:
            raise WriterApprovalError("exact selected channel confirmation is required")
        if daily_quota_limit <= 0 or quota_reserve < 0 or quota_reserve >= daily_quota_limit:
            raise WritePlanError("quota reserve must leave a positive writable budget")
        current = self._now(now)
        manifest = self.store.get_manifest(manifest_fingerprint)
        selected = self.store.get_selected_channel()
        if selected is None or selected.channel_id != channel_id:
            raise WriterApprovalError("reconfirm the selected channel before preparing a write plan")
        if manifest["playlist"]["privacy"] != "private":
            raise WriterError("write plans are restricted to private playlists")
        validations = {item.video_id: item for item in self.store.get_video_validations(manifest_fingerprint)}
        items: list[dict[str, Any]] = []
        for ordinal, item in enumerate(manifest["youtube"]):
            validation = validations.get(str(item["video_id"]))
            if validation is None or validation.outcome not in {"accepted", "unavailable"}:
                raise WriterError("fresh complete video validation is required before preparing a write plan")
            items.append(
                {
                    "ordinal": ordinal,
                    "video_id": str(item["video_id"]),
                    "state": "pending" if validation.outcome == "accepted" else "skipped",
                    "reason": None if validation.outcome == "accepted" else validation.reason,
                }
            )
        title = playlist_title(str(manifest["playlist"]["title"]), current)
        marker = description_marker(manifest_fingerprint, str(manifest["thread_number"]))
        description = f"desuarchive-playlists marker: {marker}\nthread: {manifest['thread_number']}"
        policy = {
            "daily_limit_units": int(daily_quota_limit),
            "reserve_units": int(quota_reserve),
            "quota_timezone": "America/Los_Angeles",
        }
        unsigned = {
            "plan_version": WRITER_PLAN_VERSION,
            "manifest_fingerprint": manifest_fingerprint,
            "channel_id": channel_id,
            "playlist_title": title,
            "privacy_status": "private",
            "description_marker": marker,
            "items": [{"ordinal": item["ordinal"], "video_id": item["video_id"], "state": item["state"]} for item in items],
            "policy": policy,
        }
        fingerprint = "sha256:" + sha256(canonical_json(unsigned).encode("utf-8")).hexdigest()
        return self.store.create_write_plan(
            plan_fingerprint=fingerprint,
            manifest_fingerprint=manifest_fingerprint,
            channel_id=channel_id,
            playlist_title=title,
            privacy_status="private",
            description_marker=marker,
            description=description,
            items=items,
            policy=policy,
            created_at=_timestamp(current),
        )

    def approve(self, plan_fingerprint: str, confirmation: str) -> dict[str, Any]:
        """Make one exact prepared plan locally eligible for writes."""

        try:
            return self.store.approve_write_plan(plan_fingerprint, confirmation)
        except (WritePlanError, KeyError) as exc:
            raise WriterApprovalError(str(exc)) from exc

    def status(self, plan_fingerprint: str | None = None) -> dict[str, Any] | list[dict[str, Any]]:
        if plan_fingerprint is None:
            return self.store.list_write_plans()
        return self.store.get_write_plan(plan_fingerprint)

    @staticmethod
    def _can_recover_blocked_plan(plan: Mapping[str, Any]) -> bool:
        return (
            plan.get("state") == "blocked"
            and plan.get("block_reason") == "playlist_item_reconciliation_failed"
            and isinstance(plan.get("playlist_id"), str)
            and bool(plan.get("playlist_id"))
        )

    def run_chunk(
        self,
        plan_fingerprint: str,
        *,
        max_insertions: int,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Run a bounded sequential chunk, returning paused/pending state.

        No sleep or in-process retry loop occurs.  A quota response schedules
        the next Pacific quota day; transient errors schedule a later retry;
        ambiguous POSTs reconcile before any retry.
        """

        if isinstance(max_insertions, bool) or max_insertions < 1:
            raise ValueError("max_insertions must be positive")
        current = self._now(now)
        legacy_seal = self.store.get_legacy_write_seal(plan_fingerprint)
        if legacy_seal is not None:
            raise WriterBlockedError(
                "legacy write plan was migrated into the sealed quota-window backlog; use youtube backlog run-window"
            )
        plan = self.store.get_write_plan(plan_fingerprint)
        if plan["approval_state"] != "approved":
            raise WriterApprovalError("exact approved write plan is required before running")
        selected = self.store.get_selected_channel()
        if selected is None or selected.channel_id != plan["channel_id"]:
            raise WriterApprovalError("the selected channel changed; prepare a fresh write plan")
        if plan["state"] == "blocked" and not self._can_recover_blocked_plan(plan):
            raise WriterBlockedError(str(plan.get("block_reason") or "write plan is blocked"))
        if plan["state"] == "completed":
            return plan
        if plan.get("next_run_at") and _parse_timestamp(str(plan["next_run_at"])) > current:
            return plan
        self.store.acquire_write_lease(
            plan_fingerprint,
            self.worker_id,
            now=_timestamp(current),
            leased_until=_timestamp(current + timedelta(seconds=self.lease_seconds)),
        )
        try:
            plan = self.store.get_write_plan(plan_fingerprint)
            selected = self.store.get_selected_channel()
            if selected is None or selected.channel_id != plan["channel_id"]:
                raise WriterApprovalError("the selected channel changed; prepare a fresh write plan")
            if plan["state"] == "blocked":
                if not self._can_recover_blocked_plan(plan):
                    raise WriterBlockedError(str(plan.get("block_reason") or "write plan is blocked"))
                result = self._recover_blocked_plan(plan, current)
                if result is None:
                    return self.store.get_write_plan(plan_fingerprint)
                plan = self.store.get_write_plan(plan_fingerprint)
            elif plan.get("playlist_id") is None:
                result = self._ensure_playlist(plan, current)
                if result is None:
                    return self.store.get_write_plan(plan_fingerprint)
                plan = self.store.get_write_plan(plan_fingerprint)
            refreshed = self.store.get_write_plan(plan_fingerprint)
            self._verify_existing_prefix_if_needed(refreshed, current)
            refreshed = self.store.get_write_plan(plan_fingerprint)
            if refreshed["state"] == "paused":
                return refreshed
            plan = refreshed
            inserted = 0
            for item in plan["items"]:
                if item["state"] != "pending":
                    continue
                if inserted >= max_insertions:
                    break
                outcome = self._insert_item(plan, item, current)
                if outcome == "paused":
                    break
                if outcome == "inserted":
                    inserted += 1
                plan = self.store.get_write_plan(plan_fingerprint)
            plan = self.store.get_write_plan(plan_fingerprint)
            pending = any(item["state"] == "pending" for item in plan["items"])
            if not pending and plan["state"] not in {"paused", "blocked"}:
                self.store.set_write_plan_state(plan_fingerprint, "completed", updated_at=_timestamp(current))
            return self.store.get_write_plan(plan_fingerprint)
        finally:
            self.store.release_write_lease(plan_fingerprint, self.worker_id)

    def _reserve(
        self,
        plan: Mapping[str, Any],
        operation: str,
        units: int,
        current: datetime,
        *,
        ordinal: int | None = None,
        attempt_number: int = 1,
    ) -> int | None:
        try:
            return self.store.reserve_write_attempt(
                str(plan["plan_fingerprint"]),
                operation=operation,
                quota_day=quota_day(current),
                quota_units=units,
                attempt_number=attempt_number,
                ordinal=ordinal,
                now=_timestamp(current),
                next_run_at=next_quota_day(current),
            )
        except WriteQuotaError as exc:
            self.store.set_write_plan_state(
                str(plan["plan_fingerprint"]),
                "paused",
                next_run_at=exc.next_run_at or next_quota_day(current),
                block_reason="quota_window_exhausted",
                updated_at=_timestamp(current),
            )
            return None

    def _ensure_playlist(self, plan: Mapping[str, Any], current: datetime) -> bool | None:
        plan_fingerprint = str(plan["plan_fingerprint"])
        prior = [attempt for attempt in plan["attempts"] if attempt["operation"] == "playlists.insert"]
        next_attempt = len(prior) + 1
        while True:
            attempt_id = self._reserve(plan, "playlists.insert", PLAYLIST_CREATE_QUOTA_UNITS, current, attempt_number=next_attempt)
            if attempt_id is None:
                return None
            self.store.update_write_attempt(attempt_id, "dispatched", updated_at=_timestamp(current))
            try:
                response = _adapter_call(
                    self.adapter,
                    "create_playlist",
                    "playlists_insert",
                    str(plan["playlist_title"]),
                    str(plan["description"]),
                    privacy_status="private",
                )
                playlist_id = _response_id(response)
                self.store.update_write_attempt(attempt_id, "succeeded", remote_id=playlist_id, updated_at=_timestamp(current))
                self.store.set_write_plan_state(
                    plan_fingerprint,
                    "running",
                    playlist_id=playlist_id,
                    updated_at=_timestamp(current),
                )
                return True
            except Exception as raw_error:
                error = _classify_adapter_error(raw_error)
                if isinstance(error, WriterQuotaExceededError):
                    self.store.update_write_attempt(attempt_id, "failed", reason="quota_exhausted", updated_at=_timestamp(current))
                    self.store.set_write_plan_state(
                        plan_fingerprint,
                        "paused",
                        next_run_at=next_quota_day(current),
                        block_reason="quota_exhausted",
                        updated_at=_timestamp(current),
                    )
                    return None
                if isinstance(error, WriterTransientError) and not error.ambiguous:
                    self.store.update_write_attempt(attempt_id, "failed", reason="transient", updated_at=_timestamp(current))
                    self._pause_transient(plan, current, next_attempt, error)
                    return None
                if not isinstance(error, WriterTransientError) or not error.ambiguous:
                    self.store.update_write_attempt(attempt_id, "failed", reason="terminal", updated_at=_timestamp(current))
                    self.store.set_write_plan_state(plan_fingerprint, "blocked", block_reason="playlist_create_failed", updated_at=_timestamp(current))
                    raise error
                self.store.update_write_attempt(attempt_id, "ambiguous", reason="post_outcome_unknown", updated_at=_timestamp(current))
                matches = self._reconcile_playlist(plan, current)
                if matches is None:
                    return None
                if len(matches) == 1:
                    playlist_id = _response_id(matches[0])
                    if matches[0].get("privacy_status") != "private":
                        self._block(plan_fingerprint, "reconciled_playlist_is_not_private", current)
                        raise WriterBlockedError("reconciled playlist is not private")
                    self.store.update_write_attempt(attempt_id, "reconciled", remote_id=playlist_id, updated_at=_timestamp(current))
                    self.store.set_write_plan_state(plan_fingerprint, "running", playlist_id=playlist_id, updated_at=_timestamp(current))
                    return True
                if len(matches) > 1:
                    self._block(plan_fingerprint, "multiple_marker_playlists_found", current)
                    raise WriterBlockedError("multiple playlists matched the immutable reconciliation marker")
                if next_attempt >= 2:
                    self._block(plan_fingerprint, "playlist_create_absent_after_retry", current)
                    raise WriterBlockedError("playlist creation remained absent after one safe retry")
                next_attempt += 1

    def _recover_blocked_plan(self, plan: Mapping[str, Any], current: datetime) -> bool | None:
        """Re-open only an item-reconciliation block around one known playlist."""

        plan_fingerprint = str(plan["plan_fingerprint"])
        matches = self._reconcile_playlist(plan, current)
        if matches is None:
            # Keep the original narrow recovery gate across a backoff or
            # quota pause.  A later run must repeat marker/privacy validation
            # before it can reach playlistItems.list or an insertion.
            paused = self.store.get_write_plan(plan_fingerprint)
            if paused["state"] == "paused":
                self.store.set_write_plan_state(
                    plan_fingerprint,
                    "blocked",
                    next_run_at=paused.get("next_run_at"),
                    block_reason="playlist_item_reconciliation_failed",
                    playlist_id=str(plan["playlist_id"]),
                    updated_at=_timestamp(current),
                )
            return None
        if not matches:
            self._block(plan_fingerprint, "playlist_recovery_not_found", current)
            raise WriterBlockedError("the blocked playlist was not found by its immutable marker")
        if len(matches) != 1:
            self._block(plan_fingerprint, "multiple_marker_playlists_found", current)
            raise WriterBlockedError("multiple playlists matched the immutable reconciliation marker")
        try:
            playlist_id = _response_id(matches[0])
        except WriterTerminalError as exc:
            self._block(plan_fingerprint, "playlist_recovery_invalid_id", current)
            raise WriterBlockedError("the immutable reconciliation marker returned an invalid playlist ID") from exc
        if playlist_id != str(plan["playlist_id"]):
            self._block(plan_fingerprint, "playlist_recovery_id_mismatch", current)
            raise WriterBlockedError("the immutable playlist ID does not match the blocked write plan")
        if matches[0].get("privacy_status") != "private":
            # Keep this specific reconciliation block retryable after the user
            # restores private visibility, while the raised message clearly
            # prevents any insertion into a public playlist.
            attempts = self.store.get_write_plan(plan_fingerprint)["attempts"]
            latest = next(
                (attempt for attempt in reversed(attempts) if attempt["operation"] == "playlists.list"),
                None,
            )
            if latest is not None:
                self.store.update_write_attempt(
                    int(latest["id"]),
                    "succeeded",
                    reason="playlist_not_private",
                    updated_at=_timestamp(current),
                )
            raise WriterBlockedError("reconciled playlist is not private; restore private visibility before retrying")
        self.store.set_write_plan_state(
            plan_fingerprint,
            "running",
            next_run_at=None,
            block_reason=None,
            playlist_id=playlist_id,
            updated_at=_timestamp(current),
        )
        return True

    def _reconcile_playlist(self, plan: Mapping[str, Any], current: datetime) -> list[Mapping[str, Any]] | None:
        matches: list[Mapping[str, Any]] = []
        page_token: str | None = None
        seen_tokens: set[str] = set()
        page_number = 1
        while True:
            attempt_id = self._reserve(
                plan,
                "playlists.list",
                PLAYLIST_READ_QUOTA_UNITS,
                current,
                attempt_number=page_number,
            )
            if attempt_id is None:
                return None
            self.store.update_write_attempt(attempt_id, "dispatched", updated_at=_timestamp(current))
            try:
                kwargs: dict[str, Any] = {"marker": str(plan["description_marker"])}
                if page_token is not None:
                    kwargs["page_token"] = page_token
                raw_page = _adapter_call(self.adapter, "list_playlists", "playlists_list", **kwargs)
                page_items, next_token = _page_parts(raw_page)
            except Exception as raw_error:
                error = _classify_adapter_error(raw_error)
                failure_reason = getattr(error, "reason", None) or "reconciliation_failed"
                self.store.update_write_attempt(attempt_id, "failed", reason=failure_reason, updated_at=_timestamp(current))
                if isinstance(error, WriterQuotaExceededError):
                    self.store.set_write_plan_state(plan["plan_fingerprint"], "paused", next_run_at=next_quota_day(current), block_reason="quota_exhausted", updated_at=_timestamp(current))
                    return None
                if isinstance(error, WriterTransientError):
                    self._pause_transient(plan, current, page_number, error)
                    return None
                self._block(str(plan["plan_fingerprint"]), "playlist_reconciliation_failed", current)
                raise error
            self.store.update_write_attempt(attempt_id, "succeeded", updated_at=_timestamp(current))
            matches.extend(page_items)
            if next_token is None:
                return matches
            if next_token in seen_tokens:
                self._block(str(plan["plan_fingerprint"]), "playlist_reconciliation_repeated_page", current)
                raise WriterBlockedError("playlist reconciliation returned a repeated page token")
            seen_tokens.add(next_token)
            page_token = next_token
            page_number += 1

    def _verify_existing_prefix_if_needed(self, plan: Mapping[str, Any], current: datetime) -> None:
        if plan.get("playlist_id") is None or not any(item["state"] == "pending" for item in plan["items"]):
            return
        remote = self._list_items(plan, current)
        if remote is None:
            return
        expected = [item["video_id"] for item in plan["items"] if item["state"] != "skipped"]
        remote_ids = [str(item.get("video_id", "")) for item in remote]
        if remote_ids != expected[: len(remote_ids)]:
            self._block(str(plan["plan_fingerprint"]), "playlist_item_order_diverged", current)
            raise WriterBlockedError("remote playlist items diverge from the frozen ordered prefix")
        inserted_ids = set(remote_ids)
        for item in plan["items"]:
            if item["state"] == "pending" and item["video_id"] in inserted_ids:
                remote_item = next(value for value in remote if value.get("video_id") == item["video_id"])
                self.store.set_write_item_state(
                    str(plan["plan_fingerprint"]),
                    int(item["ordinal"]),
                    "inserted",
                    remote_item_id=str(remote_item.get("id")) if remote_item.get("id") else None,
                    updated_at=_timestamp(current),
                )

    def _list_items(self, plan: Mapping[str, Any], current: datetime) -> list[Mapping[str, Any]] | None:
        values: list[Mapping[str, Any]] = []
        page_token: str | None = None
        seen_tokens: set[str] = set()
        page_number = 1
        while True:
            attempt_id = self._reserve(
                plan,
                "playlistItems.list",
                PLAYLIST_READ_QUOTA_UNITS,
                current,
                attempt_number=page_number,
            )
            if attempt_id is None:
                return None
            self.store.update_write_attempt(attempt_id, "dispatched", updated_at=_timestamp(current))
            try:
                args: list[Any] = [str(plan["playlist_id"])]
                kwargs: dict[str, Any] = {}
                if page_token is not None:
                    kwargs["page_token"] = page_token
                raw_page = _adapter_call(self.adapter, "list_playlist_items", "playlist_items_list", *args, **kwargs)
                page_items, next_token = _page_parts(raw_page)
            except Exception as raw_error:
                error = _classify_adapter_error(raw_error)
                failure_reason = getattr(error, "reason", None) or "reconciliation_failed"
                self.store.update_write_attempt(attempt_id, "failed", reason=failure_reason, updated_at=_timestamp(current))
                if isinstance(error, WriterQuotaExceededError):
                    self.store.set_write_plan_state(str(plan["plan_fingerprint"]), "paused", next_run_at=next_quota_day(current), block_reason="quota_exhausted", updated_at=_timestamp(current))
                    return None
                if isinstance(error, WriterTransientError):
                    self._pause_transient(plan, current, page_number, error)
                    return None
                self._block(str(plan["plan_fingerprint"]), "playlist_item_reconciliation_failed", current)
                raise error
            self.store.update_write_attempt(attempt_id, "succeeded", updated_at=_timestamp(current))
            values.extend(page_items)
            if next_token is None:
                return values
            if next_token in seen_tokens:
                self._block(str(plan["plan_fingerprint"]), "playlist_item_reconciliation_repeated_page", current)
                raise WriterBlockedError("playlist-item reconciliation returned a repeated page token")
            seen_tokens.add(next_token)
            page_token = next_token
            page_number += 1

    def _insert_item(self, plan: Mapping[str, Any], item: Mapping[str, Any], current: datetime) -> str:
        ordinal = int(item["ordinal"])
        attempt_number = int(item.get("attempt_count", 0)) + 1
        attempt_id = self._reserve(
            plan,
            "playlistItems.insert",
            PLAYLIST_INSERT_QUOTA_UNITS,
            current,
            ordinal=ordinal,
            attempt_number=attempt_number,
        )
        if attempt_id is None:
            return "paused"
        self.store.set_write_item_state(str(plan["plan_fingerprint"]), ordinal, "pending", increment_attempt=True, updated_at=_timestamp(current))
        self.store.update_write_attempt(attempt_id, "dispatched", updated_at=_timestamp(current))
        try:
            response = _adapter_call(self.adapter, "insert_playlist_item", "playlist_items_insert", str(plan["playlist_id"]), str(item["video_id"]))
            remote_id = _response_id(response)
            self.store.update_write_attempt(attempt_id, "succeeded", remote_id=remote_id, updated_at=_timestamp(current))
            self.store.set_write_item_state(str(plan["plan_fingerprint"]), ordinal, "inserted", remote_item_id=remote_id, updated_at=_timestamp(current))
            return "inserted"
        except Exception as raw_error:
            error = _classify_adapter_error(raw_error)
            if isinstance(error, WriterQuotaExceededError):
                self.store.update_write_attempt(attempt_id, "failed", reason="quota_exhausted", updated_at=_timestamp(current))
                self.store.set_write_plan_state(str(plan["plan_fingerprint"]), "paused", next_run_at=next_quota_day(current), block_reason="quota_exhausted", updated_at=_timestamp(current))
                return "paused"
            if isinstance(error, WriterTransientError) and not error.ambiguous:
                self.store.update_write_attempt(attempt_id, "failed", reason="transient", updated_at=_timestamp(current))
                self._pause_transient(plan, current, attempt_number, error)
                return "paused"
            if isinstance(error, WriterTerminalError) and error.unavailable:
                self.store.update_write_attempt(attempt_id, "failed", reason=error.reason or "unavailable", updated_at=_timestamp(current))
                self.store.set_write_item_state(str(plan["plan_fingerprint"]), ordinal, "skipped", reason=error.reason or "unavailable", updated_at=_timestamp(current))
                return "skipped"
            if not isinstance(error, WriterTransientError) or not error.ambiguous:
                self.store.update_write_attempt(attempt_id, "failed", reason=error.reason if isinstance(error, WriterTerminalError) else "terminal", updated_at=_timestamp(current))
                self._block(str(plan["plan_fingerprint"]), "playlist_item_insert_failed", current)
                raise error
            self.store.update_write_attempt(attempt_id, "ambiguous", reason="post_outcome_unknown", updated_at=_timestamp(current))
            try:
                remote = self._list_items(plan, current)
            except WriterTransientError as reconcile_error:
                self._pause_transient(plan, current, attempt_number, reconcile_error)
                return "paused"
            except WriterTerminalError as reconcile_error:
                self._block(str(plan["plan_fingerprint"]), "playlist_item_reconciliation_failed", current)
                raise reconcile_error
            if remote is None:
                return "paused"
            expected = [value["video_id"] for value in plan["items"] if value["state"] != "skipped"]
            remote_ids = [str(value.get("video_id", "")) for value in remote]
            if remote_ids != expected[: len(remote_ids)]:
                self._block(str(plan["plan_fingerprint"]), "playlist_item_order_diverged", current)
                raise WriterBlockedError("remote playlist items diverge from the frozen ordered prefix")
            target_index = expected.index(str(item["video_id"]))
            if target_index < len(remote_ids) and remote_ids[target_index] == str(item["video_id"]):
                remote_item = remote[target_index]
                remote_id = str(remote_item.get("id")) if remote_item.get("id") else None
                self.store.update_write_attempt(attempt_id, "reconciled", remote_id=remote_id, updated_at=_timestamp(current))
                self.store.set_write_item_state(str(plan["plan_fingerprint"]), ordinal, "inserted", remote_item_id=remote_id, updated_at=_timestamp(current))
                return "inserted"
            self.store.update_write_attempt(attempt_id, "reconciled", updated_at=_timestamp(current))
            if attempt_number >= 2:
                self._block(str(plan["plan_fingerprint"]), "playlist_item_absent_after_retry", current)
                raise WriterBlockedError("playlist item remained absent after one safe retry")
            retry_attempt = self._reserve(
                plan,
                "playlistItems.insert",
                PLAYLIST_INSERT_QUOTA_UNITS,
                current,
                ordinal=ordinal,
                attempt_number=attempt_number + 1,
            )
            if retry_attempt is None:
                return "paused"
            self.store.set_write_item_state(
                str(plan["plan_fingerprint"]),
                ordinal,
                "pending",
                increment_attempt=True,
                updated_at=_timestamp(current),
            )
            self.store.update_write_attempt(retry_attempt, "dispatched", updated_at=_timestamp(current))
            try:
                retry_response = _adapter_call(self.adapter, "insert_playlist_item", "playlist_items_insert", str(plan["playlist_id"]), str(item["video_id"]))
                retry_id = _response_id(retry_response)
            except Exception as retry_raw_error:
                retry_error = _classify_adapter_error(retry_raw_error)
                if isinstance(retry_error, WriterQuotaExceededError):
                    self.store.update_write_attempt(retry_attempt, "failed", reason="quota_exhausted", updated_at=_timestamp(current))
                    self.store.set_write_plan_state(
                        str(plan["plan_fingerprint"]),
                        "paused",
                        next_run_at=next_quota_day(current),
                        block_reason="quota_exhausted",
                        updated_at=_timestamp(current),
                    )
                    return "paused"
                if isinstance(retry_error, WriterTransientError) and not retry_error.ambiguous:
                    self.store.update_write_attempt(retry_attempt, "failed", reason="transient", updated_at=_timestamp(current))
                    self._pause_transient(plan, current, attempt_number + 1, retry_error)
                    return "paused"
                self.store.update_write_attempt(
                    retry_attempt,
                    "ambiguous" if isinstance(retry_error, WriterTransientError) and retry_error.ambiguous else "failed",
                    reason="retry_failed",
                    updated_at=_timestamp(current),
                )
                if isinstance(retry_error, WriterTerminalError) and retry_error.unavailable:
                    self.store.set_write_item_state(
                        str(plan["plan_fingerprint"]),
                        ordinal,
                        "skipped",
                        reason=retry_error.reason or "unavailable",
                        updated_at=_timestamp(current),
                    )
                    return "skipped"
                self._block(str(plan["plan_fingerprint"]), "playlist_item_retry_failed", current)
                raise retry_error
            self.store.update_write_attempt(retry_attempt, "succeeded", remote_id=retry_id, updated_at=_timestamp(current))
            self.store.set_write_item_state(str(plan["plan_fingerprint"]), ordinal, "inserted", remote_item_id=retry_id, updated_at=_timestamp(current))
            return "inserted"

    def _pause_transient(self, plan: Mapping[str, Any], current: datetime, attempt_number: int, error: WriterTransientError) -> None:
        delay = error.retry_after if error.retry_after is not None else min(3600, 2 ** max(0, attempt_number - 1))
        self.store.set_write_plan_state(
            str(plan["plan_fingerprint"]),
            "paused",
            next_run_at=_timestamp(current + timedelta(seconds=delay)),
            block_reason="transient_backoff",
            updated_at=_timestamp(current),
        )

    def _block(self, plan_fingerprint: str, reason: str, current: datetime) -> None:
        self.store.set_write_plan_state(plan_fingerprint, "blocked", block_reason=reason, updated_at=_timestamp(current))


__all__ = [
    "BUDAPEST",
    "DEFAULT_DAILY_QUOTA_LIMIT",
    "DEFAULT_QUOTA_RESERVE",
    "PACIFIC",
    "PLAYLIST_CREATE_QUOTA_UNITS",
    "PLAYLIST_INSERT_QUOTA_UNITS",
    "PLAYLIST_READ_QUOTA_UNITS",
    "PlaylistWriterAdapter",
    "QuotaAwarePlaylistWriter",
    "WRITE_PROFILE",
    "WRITE_SCOPE",
    "WriterApprovalError",
    "WriterBlockedError",
    "WriterError",
    "WriterQuotaExceededError",
    "WriterTerminalError",
    "WriterTransientError",
    "description_marker",
    "next_quota_day",
    "playlist_title",
    "quota_day",
]
