"""Private SQLite storage for immutable intake, local decisions, and audits."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import threading
import time
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

from .intake import IntakeValidationError, validate_intake_manifest
from .manifest import canonical_json
from .review import APPROVAL_SCOPE_MANIFEST_ONLY, build_review
from .youtube import (
    APPROVAL_SCOPE_CHANNEL_BOUND,
    ChannelCandidate,
    ChannelSelectionError,
    OAUTH_PROFILE_SCOPES,
    VideoValidation,
    YOUTUBE_WRITE_SCOPE,
    build_channel_review,
)


PACIFIC = ZoneInfo("America/Los_Angeles")


class StorageError(RuntimeError):
    """Base class for local state failures."""


class MigrationError(StorageError):
    """Raised when a migration is missing, changed, or cannot be applied."""


class ManifestConflictError(StorageError):
    """Raised when a different immutable manifest targets an existing thread."""


class ApprovalError(StorageError):
    """Base class for local review and approval failures."""


class ApprovalConfirmationError(ApprovalError):
    """Raised when a caller does not repeat the exact immutable fingerprint."""


class ApprovalStateError(ApprovalError):
    """Raised when a local approval transition is not valid for its state."""


class ChannelApprovalError(ApprovalError):
    """Raised when a channel-bound review or transition is invalid."""


class WritePlanError(StorageError):
    """Raised when a durable YouTube write plan is invalid or unavailable."""


class WritePlanApprovalError(WritePlanError):
    """Raised when a write plan cannot make an exact local approval transition."""


class WriteLeaseError(WritePlanError):
    """Raised when another worker currently owns a write-plan lease."""


class WriteQuotaError(WritePlanError):
    """Raised when a write attempt would consume the configured safety reserve."""

    def __init__(self, message: str, *, next_run_at: str | None = None):
        super().__init__(message)
        self.next_run_at = next_run_at


def _write_plan_fingerprint(
    *,
    manifest_fingerprint: str,
    channel_id: str,
    playlist_title: str,
    privacy_status: str,
    description_marker: str,
    items: Sequence[Mapping[str, Any]],
    policy: Mapping[str, Any],
) -> str:
    """Recompute the immutable Slice 6 plan identity from stored fields."""

    unsigned = {
        "plan_version": 1,
        "manifest_fingerprint": manifest_fingerprint,
        "channel_id": channel_id,
        "playlist_title": playlist_title,
        "privacy_status": privacy_status,
        "description_marker": description_marker,
        "items": [
            {"ordinal": int(item["ordinal"]), "video_id": str(item["video_id"]), "state": str(item["state"])}
            for item in items
        ],
        "policy": dict(policy),
    }
    return "sha256:" + hashlib.sha256(canonical_json(unsigned).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class IntakeRecord:
    fingerprint: str
    thread_number: str
    received_at: str
    duplicate: bool


@dataclass(frozen=True)
class ApprovalRecord:
    """The mutable local state associated with one immutable manifest."""

    fingerprint: str
    state: str
    scope: str | None
    reviewed: bool
    write_eligible: bool
    review_json: str | None = None
    created_at: str | None = None
    updated_at: str | None = None

    @property
    def approval_state(self) -> str:
        return self.state

    @property
    def approval_scope(self) -> str | None:
        return self.scope

    @property
    def review(self) -> dict[str, Any] | None:
        if self.review_json is None:
            return None
        return json.loads(self.review_json)

    def as_dict(self, *, include_review: bool = False) -> dict[str, Any]:
        value: dict[str, Any] = {
            "fingerprint": self.fingerprint,
            "state": self.state,
            "scope": self.scope,
            "reviewed": self.reviewed,
            "write_eligible": self.write_eligible,
        }
        if include_review:
            value["review"] = self.review
        return value


@dataclass(frozen=True)
class ChannelApprovalRecord:
    """Effective state for one channel-bound review fingerprint."""

    manifest_fingerprint: str
    review_fingerprint: str
    channel_id: str
    state: str
    scope: str
    reviewed: bool
    write_eligible: bool = False
    review_json: str | None = None
    created_at: str | None = None
    updated_at: str | None = None

    @property
    def approval_state(self) -> str:
        return self.state

    @property
    def approval_scope(self) -> str:
        return self.scope

    @property
    def review(self) -> dict[str, Any] | None:
        if self.review_json is None:
            return None
        return json.loads(self.review_json)

    def as_dict(self, *, include_review: bool = False) -> dict[str, Any]:
        value: dict[str, Any] = {
            "manifest_fingerprint": self.manifest_fingerprint,
            "review_fingerprint": self.review_fingerprint,
            "channel_id": self.channel_id,
            "state": self.state,
            "scope": self.scope,
            "reviewed": self.reviewed,
            "write_eligible": self.write_eligible,
        }
        if include_review:
            value["review"] = self.review
        return value


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()


MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        1,
        "immutable-intake",
        """
        CREATE TABLE manifests (
            fingerprint TEXT PRIMARY KEY,
            thread_number TEXT NOT NULL UNIQUE,
            canonical_json TEXT NOT NULL,
            received_at TEXT NOT NULL,
            approval_state TEXT NOT NULL CHECK (approval_state = 'unapproved'),
            complete INTEGER NOT NULL CHECK (complete = 1)
        );
        CREATE INDEX manifests_received_at_idx ON manifests(received_at);
        CREATE TABLE audit_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            fingerprint TEXT,
            created_at TEXT NOT NULL,
            detail_json TEXT NOT NULL,
            FOREIGN KEY (fingerprint) REFERENCES manifests(fingerprint)
        );
        """,
    ),
    Migration(
        2,
        "local-manifest-approval",
        """
        CREATE TABLE manifest_approvals (
            fingerprint TEXT PRIMARY KEY,
            review_json TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('unapproved', 'approved', 'cancelled')),
            scope TEXT NOT NULL CHECK (scope = 'manifest_only'),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (fingerprint) REFERENCES manifests(fingerprint)
        );
        CREATE INDEX manifest_approvals_state_idx ON manifest_approvals(state);
        """,
    ),
    Migration(
        3,
        "youtube-read-only-state",
        """
        CREATE TABLE youtube_channels (
            channel_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            thumbnail_url TEXT,
            discovered_at TEXT NOT NULL
        );
        CREATE TABLE youtube_selected_channel (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            channel_id TEXT NOT NULL,
            selected_at TEXT NOT NULL,
            FOREIGN KEY (channel_id) REFERENCES youtube_channels(channel_id)
        );
        CREATE TABLE youtube_video_validations (
            manifest_fingerprint TEXT NOT NULL,
            video_id TEXT NOT NULL,
            outcome TEXT NOT NULL CHECK (outcome IN ('accepted', 'unavailable', 'pending')),
            reason TEXT NOT NULL,
            privacy_status TEXT,
            upload_status TEXT,
            observed_at TEXT NOT NULL,
            PRIMARY KEY (manifest_fingerprint, video_id),
            FOREIGN KEY (manifest_fingerprint) REFERENCES manifests(fingerprint)
        );
        CREATE TABLE youtube_api_journal (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            operation TEXT NOT NULL CHECK (operation IN ('channels.list', 'videos.list')),
            manifest_fingerprint TEXT,
            quota_units INTEGER NOT NULL CHECK (quota_units >= 0),
            created_at TEXT NOT NULL,
            detail_json TEXT NOT NULL,
            FOREIGN KEY (manifest_fingerprint) REFERENCES manifests(fingerprint)
        );
        CREATE INDEX youtube_api_journal_created_at_idx ON youtube_api_journal(created_at);
        CREATE TABLE youtube_data_retention (
            data_key TEXT PRIMARY KEY,
            data_kind TEXT NOT NULL,
            manifest_fingerprint TEXT,
            refreshed_at TEXT NOT NULL,
            delete_after TEXT NOT NULL,
            deleted_at TEXT,
            FOREIGN KEY (manifest_fingerprint) REFERENCES manifests(fingerprint)
        );
        CREATE TABLE oauth_metadata (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            scopes_json TEXT NOT NULL,
            authorized_at TEXT,
            last_refreshed_at TEXT,
            reauthorization_required INTEGER NOT NULL CHECK (reauthorization_required IN (0, 1))
        );
        CREATE TABLE youtube_channel_approvals (
            review_fingerprint TEXT PRIMARY KEY,
            manifest_fingerprint TEXT NOT NULL,
            channel_id TEXT NOT NULL,
            review_json TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('unapproved', 'approved', 'cancelled')),
            scope TEXT NOT NULL CHECK (scope = 'channel_bound'),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (manifest_fingerprint) REFERENCES manifests(fingerprint),
            FOREIGN KEY (channel_id) REFERENCES youtube_channels(channel_id)
        );
        CREATE INDEX youtube_channel_approvals_manifest_idx ON youtube_channel_approvals(manifest_fingerprint);
        """,
    ),
    Migration(
        4,
        "youtube-write-plans",
        """
        CREATE TABLE youtube_write_quota_policy (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            daily_limit_units INTEGER NOT NULL CHECK (daily_limit_units > 0),
            reserve_units INTEGER NOT NULL CHECK (reserve_units >= 0),
            quota_timezone TEXT NOT NULL CHECK (quota_timezone = 'America/Los_Angeles'),
            updated_at TEXT NOT NULL
        );
        CREATE TABLE youtube_write_plans (
            plan_fingerprint TEXT PRIMARY KEY,
            manifest_fingerprint TEXT NOT NULL UNIQUE,
            channel_id TEXT NOT NULL,
            playlist_title TEXT NOT NULL,
            privacy_status TEXT NOT NULL CHECK (privacy_status = 'private'),
            description_marker TEXT NOT NULL UNIQUE,
            description TEXT NOT NULL,
            items_json TEXT NOT NULL,
            policy_json TEXT NOT NULL,
            approval_state TEXT NOT NULL CHECK (approval_state IN ('unapproved', 'approved', 'cancelled')),
            state TEXT NOT NULL CHECK (state IN ('prepared', 'approved', 'running', 'paused', 'completed', 'blocked')),
            playlist_id TEXT,
            next_run_at TEXT,
            block_reason TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (manifest_fingerprint) REFERENCES manifests(fingerprint),
            FOREIGN KEY (channel_id) REFERENCES youtube_channels(channel_id)
        );
        CREATE INDEX youtube_write_plans_state_idx ON youtube_write_plans(state);
        CREATE TABLE youtube_write_items (
            plan_fingerprint TEXT NOT NULL,
            ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
            video_id TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('pending', 'inserted', 'skipped', 'blocked')),
            remote_item_id TEXT,
            reason TEXT,
            attempt_count INTEGER NOT NULL CHECK (attempt_count >= 0),
            updated_at TEXT NOT NULL,
            PRIMARY KEY (plan_fingerprint, ordinal),
            UNIQUE (plan_fingerprint, video_id),
            FOREIGN KEY (plan_fingerprint) REFERENCES youtube_write_plans(plan_fingerprint)
        );
        CREATE TABLE youtube_write_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            plan_fingerprint TEXT NOT NULL,
            ordinal INTEGER,
            operation TEXT NOT NULL CHECK (operation IN ('playlists.insert', 'playlists.list', 'playlistItems.insert', 'playlistItems.list')),
            quota_day TEXT NOT NULL,
            quota_units INTEGER NOT NULL CHECK (quota_units > 0),
            status TEXT NOT NULL CHECK (status IN ('reserved', 'dispatched', 'succeeded', 'failed', 'ambiguous', 'reconciled')),
            attempt_number INTEGER NOT NULL CHECK (attempt_number >= 1),
            remote_id TEXT,
            reason TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (plan_fingerprint) REFERENCES youtube_write_plans(plan_fingerprint),
            FOREIGN KEY (plan_fingerprint, ordinal) REFERENCES youtube_write_items(plan_fingerprint, ordinal)
        );
        CREATE INDEX youtube_write_attempts_plan_idx ON youtube_write_attempts(plan_fingerprint, id);
        CREATE INDEX youtube_write_attempts_quota_idx ON youtube_write_attempts(quota_day);
        CREATE TABLE youtube_write_leases (
            plan_fingerprint TEXT PRIMARY KEY,
            owner TEXT NOT NULL,
            leased_until TEXT NOT NULL,
            acquired_at TEXT NOT NULL,
            FOREIGN KEY (plan_fingerprint) REFERENCES youtube_write_plans(plan_fingerprint)
        );
        """,
    ),
    Migration(
        5,
        "youtube-quota-window-backlog",
        """
        CREATE TABLE youtube_backlog_policies (
            policy_fingerprint TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            playlist_prefix TEXT NOT NULL CHECK (playlist_prefix = '/bleep/'),
            privacy_status TEXT NOT NULL CHECK (privacy_status = 'private'),
            quota_timezone TEXT NOT NULL CHECK (quota_timezone = 'America/Los_Angeles'),
            playlist_timezone TEXT NOT NULL CHECK (playlist_timezone = 'Europe/Budapest'),
            daily_limit_units INTEGER NOT NULL CHECK (daily_limit_units > 0),
            reserve_units INTEGER NOT NULL CHECK (reserve_units >= 0),
            validation_freshness TEXT NOT NULL,
            order_rule TEXT NOT NULL,
            dedup_rule TEXT NOT NULL,
            seal_rule TEXT NOT NULL,
            policy_json TEXT NOT NULL,
            approval_state TEXT NOT NULL CHECK (approval_state IN ('prepared', 'approved', 'cancelled')),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (channel_id) REFERENCES youtube_channels(channel_id)
        );
        CREATE INDEX youtube_backlog_policies_state_idx ON youtube_backlog_policies(approval_state);
        CREATE TABLE youtube_backlog_batches (
            batch_id TEXT PRIMARY KEY,
            policy_fingerprint TEXT,
            playlist_title TEXT NOT NULL,
            description_marker TEXT NOT NULL UNIQUE,
            description TEXT NOT NULL,
            privacy_status TEXT NOT NULL CHECK (privacy_status = 'private'),
            quota_day TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('allocated', 'running', 'sealed', 'completed', 'blocked')),
            playlist_id TEXT UNIQUE,
            seal_reason TEXT,
            next_run_at TEXT,
            block_reason TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (policy_fingerprint) REFERENCES youtube_backlog_policies(policy_fingerprint)
        );
        CREATE INDEX youtube_backlog_batches_state_idx ON youtube_backlog_batches(state);
        CREATE TABLE youtube_backlog_references (
            reference_id INTEGER PRIMARY KEY AUTOINCREMENT,
            manifest_fingerprint TEXT NOT NULL,
            source_ordinal INTEGER NOT NULL CHECK (source_ordinal >= 0),
            thread_number TEXT NOT NULL,
            video_id TEXT NOT NULL,
            enqueue_at TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('waiting', 'allocated', 'inserted', 'unavailable')),
            batch_id TEXT,
            remote_item_id TEXT,
            reason TEXT,
            allocated_at TEXT,
            inserted_at TEXT,
            UNIQUE (manifest_fingerprint, source_ordinal),
            FOREIGN KEY (manifest_fingerprint) REFERENCES manifests(fingerprint),
            FOREIGN KEY (batch_id) REFERENCES youtube_backlog_batches(batch_id)
        );
        CREATE INDEX youtube_backlog_references_fifo_idx
            ON youtube_backlog_references(state, enqueue_at, manifest_fingerprint, source_ordinal);
        CREATE INDEX youtube_backlog_references_video_idx
            ON youtube_backlog_references(state, video_id);
        CREATE TABLE youtube_backlog_provenance (
            batch_id TEXT NOT NULL,
            video_id TEXT NOT NULL,
            reference_id INTEGER NOT NULL,
            manifest_fingerprint TEXT NOT NULL,
            source_ordinal INTEGER NOT NULL,
            thread_number TEXT NOT NULL,
            remote_item_id TEXT,
            created_at TEXT NOT NULL,
            PRIMARY KEY (batch_id, reference_id),
            UNIQUE (batch_id, manifest_fingerprint, source_ordinal),
            FOREIGN KEY (batch_id) REFERENCES youtube_backlog_batches(batch_id),
            FOREIGN KEY (reference_id) REFERENCES youtube_backlog_references(reference_id),
            FOREIGN KEY (manifest_fingerprint) REFERENCES manifests(fingerprint)
        );
        CREATE INDEX youtube_backlog_provenance_thread_idx
            ON youtube_backlog_provenance(thread_number, batch_id);
        CREATE TABLE youtube_backlog_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id TEXT NOT NULL,
            reference_id INTEGER,
            operation TEXT NOT NULL CHECK (operation IN ('playlists.insert', 'playlists.list', 'playlistItems.insert', 'playlistItems.list', 'videos.list')),
            quota_day TEXT NOT NULL,
            quota_units INTEGER NOT NULL CHECK (quota_units > 0),
            status TEXT NOT NULL CHECK (status IN ('reserved', 'dispatched', 'succeeded', 'failed', 'ambiguous', 'reconciled')),
            attempt_number INTEGER NOT NULL CHECK (attempt_number >= 1),
            remote_id TEXT,
            reason TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (batch_id) REFERENCES youtube_backlog_batches(batch_id),
            FOREIGN KEY (reference_id) REFERENCES youtube_backlog_references(reference_id)
        );
        CREATE INDEX youtube_backlog_attempts_batch_idx ON youtube_backlog_attempts(batch_id, id);
        CREATE INDEX youtube_backlog_attempts_quota_idx ON youtube_backlog_attempts(quota_day);
        CREATE TABLE youtube_backlog_leases (
            batch_id TEXT PRIMARY KEY,
            owner TEXT NOT NULL,
            leased_until TEXT NOT NULL,
            acquired_at TEXT NOT NULL,
            FOREIGN KEY (batch_id) REFERENCES youtube_backlog_batches(batch_id)
        );
        CREATE TABLE youtube_legacy_seals (
            legacy_plan_fingerprint TEXT PRIMARY KEY,
            manifest_fingerprint TEXT NOT NULL,
            batch_id TEXT,
            playlist_id TEXT,
            reason TEXT NOT NULL,
            sealed_at TEXT NOT NULL,
            FOREIGN KEY (manifest_fingerprint) REFERENCES manifests(fingerprint),
            FOREIGN KEY (batch_id) REFERENCES youtube_backlog_batches(batch_id)
        );
        CREATE INDEX youtube_legacy_seals_manifest_idx ON youtube_legacy_seals(manifest_fingerprint);
        """,
    ),
)


class ManifestStore:
    """Thread-safe SQLite store with atomic, checksummed migrations."""

    def __init__(self, path: str | Path):
        self._memory = str(path) == ":memory:"
        self.path = Path(path) if not self._memory else Path(":memory:")
        if not self._memory:
            self._ensure_private_database_path(self.path)
        self._lock = threading.RLock()
        try:
            self.connection = sqlite3.connect(
                ":memory:" if self._memory else str(self.path),
                isolation_level=None,
                check_same_thread=False,
                timeout=5.0,
            )
            self.connection.row_factory = sqlite3.Row
            self.connection.execute("PRAGMA foreign_keys = ON")
            self.connection.execute("PRAGMA busy_timeout = 5000")
            if not self._memory:
                self._enable_wal()
            self.connection.execute("PRAGMA synchronous = FULL")
            self._apply_migrations()
        except sqlite3.Error as exc:
            connection = getattr(self, "connection", None)
            if connection is not None:
                connection.close()
            raise StorageError(f"could not open local state: {exc}") from exc
        except Exception:
            connection = getattr(self, "connection", None)
            if connection is not None:
                connection.close()
            raise

    def _enable_wal(self) -> None:
        """Set WAL mode, tolerating another process opening the same DB."""

        for attempt in range(100):
            try:
                self.connection.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == 99:
                    raise
                time.sleep(0.05)

    def close(self) -> None:
        with self._lock:
            self.connection.close()

    def __enter__(self) -> "ManifestStore":
        return self

    def __exit__(self, _type, _value, _traceback) -> None:
        self.close()

    def accept_manifest(self, manifest: Mapping[str, Any], *, received_at: str | None = None) -> IntakeRecord:
        """Insert one complete, unapproved manifest or return an idempotent replay."""

        try:
            # Storage is also a trust boundary for callers other than the
            # HTTP handler.  Re-run the exact intake checks here so a future
            # CLI/API seam cannot bypass source identity or completeness.
            manifest = validate_intake_manifest(manifest)
        except (IntakeValidationError, TypeError, ValueError) as exc:
            raise StorageError(f"manifest validation failed: {exc}") from exc
        canonical = canonical_json(manifest)
        fingerprint = str(manifest["fingerprint"])
        thread_number = str(manifest["thread_number"])
        timestamp = received_at or _now_utc()
        with self._lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                self.connection.execute(
                    "INSERT INTO manifests (fingerprint, thread_number, canonical_json, received_at, approval_state, complete) VALUES (?, ?, ?, ?, 'unapproved', 1)",
                    (fingerprint, thread_number, canonical, timestamp),
                )
                self._record_audit_locked("manifest_accepted", fingerprint, {"thread_number": thread_number})
                self.connection.commit()
                return IntakeRecord(fingerprint, thread_number, timestamp, False)
            except sqlite3.IntegrityError:
                self.connection.rollback()
                existing = self.connection.execute(
                    "SELECT fingerprint, thread_number, received_at, canonical_json FROM manifests WHERE fingerprint = ? OR thread_number = ?",
                    (fingerprint, thread_number),
                ).fetchall()
                if any(row["fingerprint"] == fingerprint and row["canonical_json"] == canonical for row in existing):
                    row = next(row for row in existing if row["fingerprint"] == fingerprint)
                    self.connection.execute("BEGIN IMMEDIATE")
                    self._record_audit_locked("manifest_duplicate", fingerprint, {"thread_number": thread_number})
                    self.connection.commit()
                    return IntakeRecord(fingerprint, thread_number, row["received_at"], True)
                conflict = next((row for row in existing if row["thread_number"] == thread_number), None)
                if conflict is not None:
                    raise ManifestConflictError(
                        f"thread {thread_number} already has immutable fingerprint {conflict['fingerprint']}"
                    )
                raise StorageError("manifest could not be stored")
            except Exception:
                self.connection.rollback()
                raise

    def get_manifest(self, fingerprint: str) -> dict[str, Any]:
        with self._lock:
            row = self.connection.execute(
                "SELECT canonical_json FROM manifests WHERE fingerprint = ?", (fingerprint,)
            ).fetchone()
        if row is None:
            raise KeyError(fingerprint)
        return json.loads(row["canonical_json"])

    def get_canonical_json(self, fingerprint: str) -> str:
        """Return the exact canonical bytes representation stored for a manifest."""

        with self._lock:
            row = self.connection.execute(
                "SELECT canonical_json FROM manifests WHERE fingerprint = ?", (fingerprint,)
            ).fetchone()
        if row is None:
            raise KeyError(fingerprint)
        return str(row["canonical_json"])

    def list_manifests(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.connection.execute(
                "SELECT canonical_json FROM manifests ORDER BY received_at, fingerprint"
            ).fetchall()
        return [json.loads(row["canonical_json"]) for row in rows]

    def list_manifest_summaries(self) -> list[dict[str, Any]]:
        """Return immutable manifest summaries with effective local state.

        The canonical manifest itself remains unchanged.  A manifest without
        a review row is effectively ``unapproved``; the separate approval
        table supplies the state after review, approval, or cancellation.
        """

        with self._lock:
            rows = self.connection.execute(
                """
                SELECT m.canonical_json,
                       COALESCE(a.state, 'unapproved') AS approval_state,
                       CASE WHEN a.fingerprint IS NULL THEN 0 ELSE 1 END AS reviewed
                FROM manifests AS m
                LEFT JOIN manifest_approvals AS a ON a.fingerprint = m.fingerprint
                ORDER BY m.received_at, m.fingerprint
                """
            ).fetchall()
        summaries: list[dict[str, Any]] = []
        selected_channel = self.get_selected_channel()
        for row in rows:
            manifest = json.loads(row["canonical_json"])
            channel_state = "unapproved"
            channel_reviewed = False
            channel_id: str | None = None
            if selected_channel is not None:
                channel_id = selected_channel.channel_id
                channel_review = build_channel_review(
                    manifest,
                    selected_channel,
                    self.get_video_validations(str(manifest["fingerprint"])),
                )
                with self._lock:
                    channel_row = self.connection.execute(
                        "SELECT state FROM youtube_channel_approvals WHERE review_fingerprint = ?",
                        (channel_review["fingerprint"],),
                    ).fetchone()
                if channel_row is not None:
                    channel_state = str(channel_row["state"])
                    channel_reviewed = True
            summaries.append(
                {
                    "fingerprint": manifest["fingerprint"],
                    "thread_number": manifest["thread_number"],
                    "subject": manifest["subject"],
                    "youtube_count": len(manifest["youtube"]),
                    "export_only_count": len(manifest["export_only"]),
                    "rejected_count": len(manifest["rejected"]),
                    "approval_state": str(row["approval_state"]),
                    "reviewed": bool(row["reviewed"]),
                    "channel_id": channel_id,
                    "channel_approval_state": channel_state,
                    "channel_reviewed": channel_reviewed,
                }
            )
        return summaries

    def review_manifest(self, fingerprint: str) -> dict[str, Any]:
        """Build a deterministic review without changing local state.

        This is intentionally a pure read seam: it reads the immutable
        manifest and performs no SQLite write, approval transition, or audit
        event.  ``approve`` and ``cancel`` call the same builder inside their
        atomic decision transaction when they persist ``review_json``.
        """

        return build_review(self.get_manifest(fingerprint))

    # ---- Slice 5: read-only YouTube state ---------------------------------

    def replace_channel_candidates(
        self, candidates: list[ChannelCandidate] | tuple[ChannelCandidate, ...], *, discovered_at: str | None = None
    ) -> list[ChannelCandidate]:
        """Replace the last API candidate set and clear the prior selection.

        Discovery is a new observation.  It never silently carries a previous
        channel selection across an account change, so selection always needs
        an exact confirmation of a returned immutable ID.
        """

        timestamp = discovered_at or _now_utc()
        normalized = [candidate if isinstance(candidate, ChannelCandidate) else ChannelCandidate.from_mapping(candidate) for candidate in candidates]
        with self._lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                if self.connection.execute("SELECT 1 FROM youtube_write_plans LIMIT 1").fetchone() is not None:
                    raise WritePlanError("refreshing channel candidates requires clearing existing write plans first")
                self.connection.execute("DELETE FROM youtube_channel_approvals")
                self.connection.execute("DELETE FROM youtube_selected_channel")
                self.connection.execute("DELETE FROM youtube_channels")
                for candidate in normalized:
                    self.connection.execute(
                        "INSERT INTO youtube_channels (channel_id, title, thumbnail_url, discovered_at) VALUES (?, ?, ?, ?)",
                        (candidate.channel_id, candidate.title, candidate.thumbnail_url, timestamp),
                    )
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise
        return normalized

    def list_channel_candidates(self) -> list[ChannelCandidate]:
        with self._lock:
            rows = self.connection.execute(
                "SELECT channel_id, title, thumbnail_url FROM youtube_channels ORDER BY channel_id"
            ).fetchall()
        return [ChannelCandidate(str(row["channel_id"]), str(row["title"]), row["thumbnail_url"]) for row in rows]

    get_channel_candidates = list_channel_candidates

    def select_channel(self, channel_id: str, confirmation: str) -> ChannelCandidate:
        if not isinstance(channel_id, str) or not isinstance(confirmation, str) or channel_id != confirmation:
            raise ChannelApprovalError("exact channel ID confirmation is required")
        with self._lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                row = self.connection.execute(
                    "SELECT channel_id, title, thumbnail_url FROM youtube_channels WHERE channel_id = ?",
                    (channel_id,),
                ).fetchone()
                if row is None:
                    raise ChannelSelectionError("channel ID was not returned by channels.list")
                current = self.connection.execute(
                    "SELECT channel_id FROM youtube_selected_channel WHERE singleton = 1"
                ).fetchone()
                if current is not None and str(current["channel_id"]) == channel_id:
                    self.connection.commit()
                    return ChannelCandidate(str(row["channel_id"]), str(row["title"]), row["thumbnail_url"])
                now = _now_utc()
                self.connection.execute("DELETE FROM youtube_selected_channel")
                self.connection.execute(
                    "INSERT INTO youtube_selected_channel (singleton, channel_id, selected_at) VALUES (1, ?, ?)",
                    (channel_id, now),
                )
                self._record_audit_locked("youtube_channel_selected", None, {"channel_id": channel_id})
                self.connection.commit()
                return ChannelCandidate(str(row["channel_id"]), str(row["title"]), row["thumbnail_url"])
            except Exception:
                self.connection.rollback()
                raise

    def get_selected_channel(self) -> ChannelCandidate | None:
        with self._lock:
            row = self.connection.execute(
                """
                SELECT c.channel_id, c.title, c.thumbnail_url
                FROM youtube_selected_channel AS s
                JOIN youtube_channels AS c ON c.channel_id = s.channel_id
                WHERE s.singleton = 1
                """
            ).fetchone()
        if row is None:
            return None
        return ChannelCandidate(str(row["channel_id"]), str(row["title"]), row["thumbnail_url"])

    selected_channel = get_selected_channel

    def save_video_validations(
        self,
        manifest_fingerprint: str,
        validations: Sequence[VideoValidation | Mapping[str, Any]],
        *,
        observed_at: str | None = None,
    ) -> None:
        # Verify the immutable foreign key and reject silently invented IDs.
        manifest = self.get_manifest(manifest_fingerprint)
        allowed = {str(item["video_id"]) for item in manifest["youtube"]}
        timestamp = observed_at or _now_utc()
        normalized_by_id: dict[str, VideoValidation] = {}
        for value in validations:
            if isinstance(value, VideoValidation):
                item = value
            else:
                item = VideoValidation(
                    str(value.get("video_id", "")),
                    str(value.get("outcome", "pending")),
                    str(value.get("reason", "pending")),
                    value.get("privacy_status"),
                    value.get("upload_status"),
                )
            if item.video_id not in allowed:
                raise StorageError("video validation is not bound to the immutable manifest")
            if item.outcome not in {"accepted", "unavailable", "pending"}:
                raise StorageError("video validation outcome is unsupported")
            normalized_by_id[item.video_id] = item
        normalized = list(normalized_by_id.values())
        with self._lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                self.connection.execute(
                    "DELETE FROM youtube_video_validations WHERE manifest_fingerprint = ?",
                    (manifest_fingerprint,),
                )
                for item in normalized:
                    self.connection.execute(
                        """
                        INSERT INTO youtube_video_validations
                            (manifest_fingerprint, video_id, outcome, reason, privacy_status, upload_status, observed_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            manifest_fingerprint,
                            item.video_id,
                            item.outcome,
                            item.reason,
                            item.privacy_status,
                            item.upload_status,
                            timestamp,
                        ),
                    )
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise

    def get_video_validations(self, manifest_fingerprint: str) -> list[VideoValidation]:
        with self._lock:
            rows = self.connection.execute(
                """
                SELECT video_id, outcome, reason, privacy_status, upload_status
                FROM youtube_video_validations
                WHERE manifest_fingerprint = ?
                ORDER BY video_id
                """,
                (manifest_fingerprint,),
            ).fetchall()
        return [
            VideoValidation(
                str(row["video_id"]),
                str(row["outcome"]),
                str(row["reason"]),
                row["privacy_status"],
                row["upload_status"],
            )
            for row in rows
        ]

    list_video_validations = get_video_validations

    def record_youtube_api_read(
        self,
        operation: str,
        quota_units: int,
        *,
        manifest_fingerprint: str | None = None,
        detail: Mapping[str, Any] | None = None,
        created_at: str | None = None,
    ) -> None:
        if operation not in {"channels.list", "videos.list"}:
            raise StorageError("only allowlisted YouTube read operations may be journaled")
        if not isinstance(quota_units, int) or quota_units < 0:
            raise StorageError("quota units must be a non-negative integer")
        if manifest_fingerprint is not None:
            self.get_manifest(manifest_fingerprint)
        timestamp = created_at or _now_utc()
        safe_detail = dict(detail or {})
        # The journal is not a general diagnostic sink.  Persist only a small
        # set of numeric counters so a future caller cannot accidentally put a
        # token, header, URL, or response body in SQLite or its audit trail.
        allowed_detail_fields = {
            "batch_size",
            "channel_count",
            "requested_count",
            "returned_count",
            "video_count",
        }
        if set(safe_detail) - allowed_detail_fields:
            raise StorageError("read journal detail fields are not allowlisted")
        if any(isinstance(value, (str, bytes, bytearray, Mapping, list, tuple, set)) for value in safe_detail.values()):
            raise StorageError("read journal details must be numeric counters")
        with self._lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                self.connection.execute(
                    """
                    INSERT INTO youtube_api_journal
                        (operation, manifest_fingerprint, quota_units, created_at, detail_json)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (operation, manifest_fingerprint, quota_units, timestamp, canonical_json(safe_detail)),
                )
                self._record_audit_locked(
                    "youtube_api_read",
                    manifest_fingerprint,
                    {"operation": operation, "quota_units": quota_units},
                )
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise

    def list_youtube_api_journal(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.connection.execute(
                "SELECT id, operation, manifest_fingerprint, quota_units, created_at, detail_json FROM youtube_api_journal ORDER BY id"
            ).fetchall()
        return [
            {
                "id": row["id"],
                "operation": row["operation"],
                "manifest_fingerprint": row["manifest_fingerprint"],
                "quota_units": row["quota_units"],
                "created_at": row["created_at"],
                "details": json.loads(row["detail_json"]),
            }
            for row in rows
        ]

    youtube_api_journal = list_youtube_api_journal
    record_api_read = record_youtube_api_read

    def youtube_quota_units(self, *, operation: str | None = None) -> int:
        query = "SELECT COALESCE(SUM(quota_units), 0) AS total FROM youtube_api_journal"
        parameters: tuple[Any, ...] = ()
        if operation is not None:
            if operation not in {"channels.list", "videos.list"}:
                raise StorageError("only allowlisted YouTube read operations may be queried")
            query += " WHERE operation = ?"
            parameters = (operation,)
        with self._lock:
            row = self.connection.execute(query, parameters).fetchone()
        return int(row["total"])

    quota_units_used = youtube_quota_units

    def track_youtube_data(
        self,
        data_kind: str,
        *,
        manifest_fingerprint: str | None = None,
        refreshed_at: str | None = None,
        retention_days: int = 30,
    ) -> None:
        if data_kind not in {"channel_candidates", "video_validation"} or retention_days < 1:
            raise StorageError("only allowlisted YouTube data kinds and a positive retention period are supported")
        if manifest_fingerprint is not None:
            self.get_manifest(manifest_fingerprint)
        refreshed = refreshed_at or _now_utc()
        try:
            due = (datetime.fromisoformat(refreshed.replace("Z", "+00:00")) + timedelta(days=retention_days)).isoformat(timespec="seconds").replace("+00:00", "Z")
        except ValueError as exc:
            raise StorageError("retention timestamp is not ISO-8601") from exc
        key = f"{data_kind}:{manifest_fingerprint or 'global'}"
        with self._lock:
            self.connection.execute(
                """
                INSERT INTO youtube_data_retention
                    (data_key, data_kind, manifest_fingerprint, refreshed_at, delete_after, deleted_at)
                VALUES (?, ?, ?, ?, ?, NULL)
                ON CONFLICT(data_key) DO UPDATE SET
                    refreshed_at = excluded.refreshed_at,
                    delete_after = excluded.delete_after,
                    deleted_at = NULL
                """,
                (key, data_kind, manifest_fingerprint, refreshed, due),
            )

    refresh_youtube_data = track_youtube_data

    def list_youtube_data_retention(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.connection.execute(
                "SELECT data_key, data_kind, manifest_fingerprint, refreshed_at, delete_after, deleted_at FROM youtube_data_retention ORDER BY data_key"
            ).fetchall()
        return [dict(row) for row in rows]

    def due_youtube_data(self, *, as_of: str | None = None) -> list[dict[str, Any]]:
        value = as_of or _now_utc()
        with self._lock:
            rows = self.connection.execute(
                """
                SELECT data_key, data_kind, manifest_fingerprint, refreshed_at, delete_after, deleted_at
                FROM youtube_data_retention
                WHERE deleted_at IS NULL AND delete_after <= ?
                ORDER BY data_key
                """,
                (value,),
            ).fetchall()
        return [dict(row) for row in rows]

    def delete_youtube_data(self, *, deleted_at: str | None = None, preserve_backlog: bool = False) -> None:
        """Delete API-derived local data while leaving immutable manifests."""

        timestamp = deleted_at or _now_utc()
        with self._lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                # Write plans retain API resource IDs and authorization-bound
                # channel identity, so local API-data deletion clears them in
                # dependency order rather than leaving dangling resumptions.
                if preserve_backlog:
                    # Reauthorization invalidates the old OAuth-bound policy
                    # and remote attempt ledger, but pending source
                    # references/provenance must survive so a later approved
                    # write profile can resume the global backlog.
                    self.connection.execute("DELETE FROM youtube_backlog_leases")
                    self.connection.execute("DELETE FROM youtube_backlog_attempts")
                    self.connection.execute("UPDATE youtube_backlog_batches SET policy_fingerprint = NULL WHERE policy_fingerprint IS NOT NULL")
                    self.connection.execute("DELETE FROM youtube_backlog_policies")
                else:
                    self.connection.execute("DELETE FROM youtube_backlog_leases")
                    self.connection.execute("DELETE FROM youtube_backlog_attempts")
                    self.connection.execute("DELETE FROM youtube_backlog_provenance")
                    self.connection.execute("DELETE FROM youtube_backlog_references")
                    self.connection.execute("DELETE FROM youtube_legacy_seals")
                    self.connection.execute("DELETE FROM youtube_backlog_batches")
                    self.connection.execute("DELETE FROM youtube_backlog_policies")
                self.connection.execute("DELETE FROM youtube_write_leases")
                self.connection.execute("DELETE FROM youtube_write_attempts")
                self.connection.execute("DELETE FROM youtube_write_items")
                self.connection.execute("DELETE FROM youtube_write_plans")
                self.connection.execute("DELETE FROM youtube_write_quota_policy")
                self.connection.execute("DELETE FROM youtube_channel_approvals")
                self.connection.execute("DELETE FROM youtube_video_validations")
                self.connection.execute("DELETE FROM youtube_selected_channel")
                self.connection.execute("DELETE FROM youtube_channels")
                self.connection.execute("DELETE FROM youtube_api_journal")
                self.connection.execute(
                    "UPDATE youtube_data_retention SET deleted_at = ? WHERE deleted_at IS NULL",
                    (timestamp,),
                )
                self.connection.execute("DELETE FROM oauth_metadata")
                self.connection.execute("DELETE FROM audit_events WHERE event_type LIKE 'youtube_%'")
                self._record_audit_locked("youtube_data_deleted", None, {"deleted_at": timestamp})
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise

    delete_local_youtube_data = delete_youtube_data

    def delete_expired_youtube_data(self, *, as_of: str | None = None) -> int:
        """Apply the 30-day delete rule without touching canonical manifests."""

        due = self.due_youtube_data(as_of=as_of)
        if not due:
            return 0
        self.delete_youtube_data(deleted_at=as_of or _now_utc())
        return len(due)

    # ---- Slice 6: durable write plans ------------------------------------

    def create_write_plan(
        self,
        *,
        plan_fingerprint: str,
        manifest_fingerprint: str,
        channel_id: str,
        playlist_title: str,
        privacy_status: str,
        description_marker: str,
        description: str,
        items: Sequence[Mapping[str, Any]],
        policy: Mapping[str, Any],
        created_at: str | None = None,
    ) -> dict[str, Any]:
        """Persist one immutable, locally approved-input write plan.

        This method is the storage seam for preparation.  It verifies that the
        manifest-only approval, selected channel, and complete validation set
        are still current before it freezes the ordered queue.  It performs no
        remote operation.
        """

        if not isinstance(plan_fingerprint, str) or not plan_fingerprint.startswith("sha256:"):
            raise WritePlanError("write plan fingerprint is invalid")
        if not isinstance(channel_id, str) or not channel_id:
            raise WritePlanError("a selected channel is required")
        if not isinstance(playlist_title, str) or not playlist_title:
            raise WritePlanError("playlist title is required")
        if privacy_status != "private":
            raise WritePlanError("write plans must create private playlists")
        if not isinstance(description_marker, str) or not description_marker:
            raise WritePlanError("description marker is required")
        if not isinstance(description, str) or not description:
            raise WritePlanError("playlist description is required")
        if not isinstance(policy, Mapping):
            raise WritePlanError("quota policy is required")
        try:
            daily_limit = int(policy["daily_limit_units"])
            reserve = int(policy["reserve_units"])
            quota_timezone = str(policy["quota_timezone"])
        except (KeyError, TypeError, ValueError) as exc:
            raise WritePlanError("quota policy is malformed") from exc
        if daily_limit <= 0 or reserve < 0 or reserve >= daily_limit:
            raise WritePlanError("quota policy must leave a positive writable budget")
        if quota_timezone != "America/Los_Angeles":
            raise WritePlanError("quota policy must use Pacific Time")
        normalized_items: list[dict[str, Any]] = []
        for index, item in enumerate(items):
            if not isinstance(item, Mapping):
                raise WritePlanError("write-plan items must be objects")
            try:
                ordinal = int(item["ordinal"])
                video_id = str(item["video_id"])
                state = str(item["state"])
            except (KeyError, TypeError, ValueError) as exc:
                raise WritePlanError("write-plan item is malformed") from exc
            if ordinal != index or not video_id or state not in {"pending", "skipped"}:
                raise WritePlanError("write-plan items must be contiguous pending/skipped entries")
            reason = item.get("reason")
            normalized_items.append(
                {
                    "ordinal": ordinal,
                    "video_id": video_id,
                    "state": state,
                    "reason": str(reason) if reason is not None else None,
                }
            )

        manifest = self.get_manifest(manifest_fingerprint)
        if not manifest.get("complete"):
            raise WritePlanError("only complete manifests can be written")
        with self._lock:
            try:
                oauth = self.connection.execute(
                    "SELECT scopes_json, reauthorization_required FROM oauth_metadata WHERE singleton = 1",
                ).fetchone()
                if oauth is None:
                    raise WritePlanError("exact youtube.force-ssl OAuth metadata is required before preparing a write plan")
                if bool(oauth["reauthorization_required"]):
                    raise WritePlanError("OAuth reauthorization is required before preparing a write plan")
                try:
                    oauth_scopes = tuple(sorted({str(scope) for scope in json.loads(str(oauth["scopes_json"]))}))
                except (TypeError, ValueError, json.JSONDecodeError) as exc:
                    raise WritePlanError("stored OAuth metadata is malformed") from exc
                if oauth_scopes != (YOUTUBE_WRITE_SCOPE,):
                    raise WritePlanError("the write plan requires exact youtube.force-ssl OAuth metadata")
                approval = self.connection.execute(
                    "SELECT state, scope FROM manifest_approvals WHERE fingerprint = ?",
                    (manifest_fingerprint,),
                ).fetchone()
                if approval is None or str(approval["state"]) != "approved" or str(approval["scope"]) != APPROVAL_SCOPE_MANIFEST_ONLY:
                    raise WritePlanApprovalError("manifest-only approval is required before preparing a write plan")
                selected = self.connection.execute(
                    "SELECT channel_id FROM youtube_selected_channel WHERE singleton = 1",
                ).fetchone()
                if selected is None or str(selected["channel_id"]) != channel_id:
                    raise WritePlanError("the selected channel must be reconfirmed before preparing a write plan")
                channel = self.connection.execute(
                    "SELECT channel_id FROM youtube_channels WHERE channel_id = ?",
                    (channel_id,),
                ).fetchone()
                if channel is None:
                    raise WritePlanError("the selected channel is not a returned channel candidate")
                validation_rows = self.connection.execute(
                    "SELECT video_id, outcome, reason FROM youtube_video_validations WHERE manifest_fingerprint = ?",
                    (manifest_fingerprint,),
                ).fetchall()
                expected_ids = [str(item["video_id"]) for item in manifest["youtube"]]
                validation_by_id = {str(row["video_id"]): row for row in validation_rows}
                if set(validation_by_id) != set(expected_ids) or any(
                    str(validation_by_id[video_id]["outcome"]) not in {"accepted", "unavailable"}
                    for video_id in expected_ids
                ):
                    raise WritePlanError("fresh complete video validation is required before preparing a write plan")
                expected_by_id = {video_id: index for index, video_id in enumerate(expected_ids)}
                if len(normalized_items) != len(expected_ids) or {
                    item["video_id"] for item in normalized_items
                } != set(expected_ids):
                    raise WritePlanError("write-plan items must cover the manifest video queue exactly")
                for item in normalized_items:
                    video_id = item["video_id"]
                    validation = validation_by_id[video_id]
                    expected_state = "pending" if str(validation["outcome"]) == "accepted" else "skipped"
                    if item["state"] != expected_state or expected_by_id[video_id] != item["ordinal"]:
                        raise WritePlanError("write-plan items do not match validated manifest order")
                    if expected_state == "skipped" and not item["reason"]:
                        item["reason"] = str(validation["reason"])
                now = created_at or _now_utc()
                items_json = canonical_json(normalized_items)
                policy_json = canonical_json(
                    {
                        "daily_limit_units": daily_limit,
                        "reserve_units": reserve,
                        "quota_timezone": quota_timezone,
                    }
                )
                expected_plan_fingerprint = _write_plan_fingerprint(
                    manifest_fingerprint=manifest_fingerprint,
                    channel_id=channel_id,
                    playlist_title=playlist_title,
                    privacy_status="private",
                    description_marker=description_marker,
                    items=normalized_items,
                    policy={
                        "daily_limit_units": daily_limit,
                        "reserve_units": reserve,
                        "quota_timezone": quota_timezone,
                    },
                )
                if expected_plan_fingerprint != plan_fingerprint:
                    raise WritePlanError("write plan fingerprint does not cover its immutable fields")
                self.connection.execute("BEGIN IMMEDIATE")
                self.connection.execute(
                    """
                    INSERT INTO youtube_write_quota_policy
                        (singleton, daily_limit_units, reserve_units, quota_timezone, updated_at)
                    VALUES (1, ?, ?, ?, ?)
                    ON CONFLICT(singleton) DO UPDATE SET
                        daily_limit_units = excluded.daily_limit_units,
                        reserve_units = excluded.reserve_units,
                        quota_timezone = excluded.quota_timezone,
                        updated_at = excluded.updated_at
                    """,
                    (daily_limit, reserve, quota_timezone, now),
                )
                self.connection.execute(
                    """
                    INSERT INTO youtube_write_plans
                        (plan_fingerprint, manifest_fingerprint, channel_id, playlist_title, privacy_status,
                         description_marker, description, items_json, policy_json, approval_state, state,
                         playlist_id, next_run_at, block_reason, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 'private', ?, ?, ?, ?, 'unapproved', 'prepared', NULL, NULL, NULL, ?, ?)
                    """,
                    (
                        plan_fingerprint,
                        manifest_fingerprint,
                        channel_id,
                        playlist_title,
                        description_marker,
                        description,
                        items_json,
                        policy_json,
                        now,
                        now,
                    ),
                )
                for item in normalized_items:
                    self.connection.execute(
                        """
                        INSERT INTO youtube_write_items
                            (plan_fingerprint, ordinal, video_id, state, remote_item_id, reason, attempt_count, updated_at)
                        VALUES (?, ?, ?, ?, NULL, ?, 0, ?)
                        """,
                        (
                            plan_fingerprint,
                            item["ordinal"],
                            item["video_id"],
                            item["state"],
                            item["reason"],
                            now,
                        ),
                    )
                self._record_audit_locked(
                    "youtube_write_plan_prepared",
                    manifest_fingerprint,
                    {"plan_fingerprint": plan_fingerprint, "channel_id": channel_id},
                )
                self.connection.commit()
            except sqlite3.IntegrityError as exc:
                self.connection.rollback()
                existing = self.connection.execute(
                    "SELECT plan_fingerprint FROM youtube_write_plans WHERE plan_fingerprint = ? OR manifest_fingerprint = ?",
                    (plan_fingerprint, manifest_fingerprint),
                ).fetchone()
                if existing is not None and str(existing["plan_fingerprint"]) == plan_fingerprint:
                    return self.get_write_plan(plan_fingerprint)
                raise WritePlanError("a different write plan already exists for this manifest") from exc
            except Exception:
                self.connection.rollback()
                raise
        return self.get_write_plan(plan_fingerprint)

    def approve_write_plan(self, plan_fingerprint: str, confirmation: str) -> dict[str, Any]:
        if not isinstance(confirmation, str) or confirmation != plan_fingerprint:
            raise WritePlanApprovalError("exact write-plan fingerprint confirmation is required")
        with self._lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                row = self.connection.execute(
                    "SELECT manifest_fingerprint, channel_id, approval_state, state FROM youtube_write_plans WHERE plan_fingerprint = ?",
                    (plan_fingerprint,),
                ).fetchone()
                if row is None:
                    raise KeyError(plan_fingerprint)
                selected = self.connection.execute(
                    "SELECT channel_id FROM youtube_selected_channel WHERE singleton = 1",
                ).fetchone()
                if selected is None or str(selected["channel_id"]) != str(row["channel_id"]):
                    raise WritePlanApprovalError("the selected channel changed; prepare a fresh write plan")
                if str(row["state"]) not in {"prepared", "approved"}:
                    raise WritePlanApprovalError("only a prepared write plan can receive approval")
                now = _now_utc()
                if str(row["approval_state"]) != "approved":
                    self.connection.execute(
                        "UPDATE youtube_write_plans SET approval_state = 'approved', state = 'approved', updated_at = ?, block_reason = NULL WHERE plan_fingerprint = ?",
                        (now, plan_fingerprint),
                    )
                    self._record_audit_locked(
                        "youtube_write_plan_approved",
                        str(row["manifest_fingerprint"]),
                        {"plan_fingerprint": plan_fingerprint, "channel_id": str(row["channel_id"])},
                    )
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise
        return self.get_write_plan(plan_fingerprint)

    def get_write_plan(self, plan_fingerprint: str) -> dict[str, Any]:
        with self._lock:
            row = self.connection.execute(
                "SELECT * FROM youtube_write_plans WHERE plan_fingerprint = ?",
                (plan_fingerprint,),
            ).fetchone()
            if row is None:
                raise KeyError(plan_fingerprint)
            item_rows = self.connection.execute(
                "SELECT ordinal, video_id, state, remote_item_id, reason, attempt_count, updated_at FROM youtube_write_items WHERE plan_fingerprint = ? ORDER BY ordinal",
                (plan_fingerprint,),
            ).fetchall()
            attempts = self.connection.execute(
                "SELECT id, ordinal, operation, quota_day, quota_units, status, attempt_number, remote_id, reason, created_at, updated_at FROM youtube_write_attempts WHERE plan_fingerprint = ? ORDER BY id",
                (plan_fingerprint,),
            ).fetchall()
            lease = self.connection.execute(
                "SELECT owner, leased_until, acquired_at FROM youtube_write_leases WHERE plan_fingerprint = ?",
                (plan_fingerprint,),
            ).fetchone()
        stored_items = [dict(item) for item in item_rows]
        try:
            fingerprint_items = json.loads(str(row["items_json"]))
            stored_policy = json.loads(str(row["policy_json"]))
            expected_fingerprint = _write_plan_fingerprint(
                manifest_fingerprint=str(row["manifest_fingerprint"]),
                channel_id=str(row["channel_id"]),
                playlist_title=str(row["playlist_title"]),
                privacy_status=str(row["privacy_status"]),
                description_marker=str(row["description_marker"]),
                items=fingerprint_items,
                policy=stored_policy,
            )
        except (TypeError, KeyError, ValueError, json.JSONDecodeError) as exc:
            raise WritePlanError("stored write plan immutable fields are malformed") from exc
        if expected_fingerprint != str(row["plan_fingerprint"]):
            raise WritePlanError("stored write plan fingerprint does not match its immutable fields")
        return {
            "plan_fingerprint": str(row["plan_fingerprint"]),
            "manifest_fingerprint": str(row["manifest_fingerprint"]),
            "channel_id": str(row["channel_id"]),
            "playlist_title": str(row["playlist_title"]),
            "privacy_status": str(row["privacy_status"]),
            "description_marker": str(row["description_marker"]),
            "description": str(row["description"]),
            "items": stored_items,
            "items_fingerprint_input": fingerprint_items,
            "policy": stored_policy,
            "approval_state": str(row["approval_state"]),
            "state": str(row["state"]),
            "playlist_id": row["playlist_id"],
            "next_run_at": row["next_run_at"],
            "block_reason": row["block_reason"],
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "attempts": [dict(attempt) for attempt in attempts],
            "lease": dict(lease) if lease is not None else None,
        }

    def get_legacy_write_seal(self, plan_fingerprint: str) -> dict[str, Any] | None:
        """Return the migration-5 seal for a legacy writer plan, if present."""

        with self._lock:
            row = self.connection.execute(
                "SELECT legacy_plan_fingerprint, manifest_fingerprint, batch_id, playlist_id, reason, sealed_at FROM youtube_legacy_seals WHERE legacy_plan_fingerprint = ?",
                (plan_fingerprint,),
            ).fetchone()
        return dict(row) if row is not None else None

    def set_backlog_batch_playlist_id(self, batch_id: str, playlist_id: str) -> None:
        """Record one immutable remote playlist ID for a quota batch."""

        if not isinstance(playlist_id, str) or not playlist_id:
            raise WritePlanError("playlist ID is invalid")
        with self._lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                row = self.connection.execute(
                    "SELECT playlist_id FROM youtube_backlog_batches WHERE batch_id = ?", (batch_id,)
                ).fetchone()
                if row is None:
                    raise KeyError(batch_id)
                if row["playlist_id"] is not None and str(row["playlist_id"]) != playlist_id:
                    raise WritePlanError("playlist ID is immutable once recorded")
                self.connection.execute(
                    "UPDATE youtube_backlog_batches SET playlist_id = ? WHERE batch_id = ?",
                    (playlist_id, batch_id),
                )
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise

    def set_backlog_reference_remote_item_id(self, reference_id: int, remote_item_id: str) -> None:
        """Record one immutable remote playlist-item ID for a reference."""

        if not isinstance(remote_item_id, str) or not remote_item_id:
            raise WritePlanError("playlist item ID is invalid")
        with self._lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                row = self.connection.execute(
                    "SELECT remote_item_id FROM youtube_backlog_references WHERE reference_id = ?",
                    (reference_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(reference_id)
                if row["remote_item_id"] is not None and str(row["remote_item_id"]) != remote_item_id:
                    raise WritePlanError("playlist item ID is immutable once recorded")
                self.connection.execute(
                    "UPDATE youtube_backlog_references SET remote_item_id = ? WHERE reference_id = ?",
                    (remote_item_id, reference_id),
                )
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise

    def list_write_plans(self) -> list[dict[str, Any]]:
        with self._lock:
            fingerprints = [
                str(row["plan_fingerprint"])
                for row in self.connection.execute(
                    "SELECT plan_fingerprint FROM youtube_write_plans ORDER BY created_at, plan_fingerprint"
                ).fetchall()
            ]
        return [self.get_write_plan(fingerprint) for fingerprint in fingerprints]

    def acquire_write_lease(
        self,
        plan_fingerprint: str,
        owner: str,
        *,
        now: str,
        leased_until: str,
    ) -> None:
        if not owner:
            raise WriteLeaseError("write worker owner is required")
        with self._lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                if self.connection.execute(
                    "SELECT 1 FROM youtube_write_plans WHERE plan_fingerprint = ?",
                    (plan_fingerprint,),
                ).fetchone() is None:
                    raise KeyError(plan_fingerprint)
                existing = self.connection.execute(
                    "SELECT owner, leased_until FROM youtube_write_leases WHERE plan_fingerprint = ?",
                    (plan_fingerprint,),
                ).fetchone()
                if existing is not None and str(existing["leased_until"]) > now and str(existing["owner"]) != owner:
                    raise WriteLeaseError("write plan is leased by another worker")
                self.connection.execute(
                    """
                    INSERT INTO youtube_write_leases (plan_fingerprint, owner, leased_until, acquired_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(plan_fingerprint) DO UPDATE SET owner = excluded.owner, leased_until = excluded.leased_until, acquired_at = excluded.acquired_at
                    """,
                    (plan_fingerprint, owner, leased_until, now),
                )
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise

    def release_write_lease(self, plan_fingerprint: str, owner: str) -> None:
        with self._lock:
            self.connection.execute(
                "DELETE FROM youtube_write_leases WHERE plan_fingerprint = ? AND owner = ?",
                (plan_fingerprint, owner),
            )

    def reserve_write_attempt(
        self,
        plan_fingerprint: str,
        *,
        operation: str,
        quota_day: str,
        quota_units: int,
        attempt_number: int,
        ordinal: int | None = None,
        now: str | None = None,
        next_run_at: str | None = None,
    ) -> int:
        if operation not in {"playlists.insert", "playlists.list", "playlistItems.insert", "playlistItems.list"}:
            raise WritePlanError("write operation is not allowlisted")
        if quota_units <= 0 or attempt_number < 1:
            raise WritePlanError("write attempt accounting is invalid")
        timestamp = now or _now_utc()
        with self._lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                plan = self.connection.execute(
                    "SELECT policy_json, approval_state, state, block_reason, playlist_id FROM youtube_write_plans WHERE plan_fingerprint = ?",
                    (plan_fingerprint,),
                ).fetchone()
                if plan is None:
                    raise KeyError(plan_fingerprint)
                if str(plan["approval_state"]) != "approved":
                    raise WritePlanApprovalError("exact approved write plan is required before running")
                recoverable_reconciliation = (
                    operation == "playlists.list"
                    and str(plan["state"]) == "blocked"
                    and str(plan["block_reason"] or "") == "playlist_item_reconciliation_failed"
                    and isinstance(plan["playlist_id"], str)
                    and bool(plan["playlist_id"])
                )
                if str(plan["state"]) not in {"approved", "paused", "running"} and not recoverable_reconciliation:
                    raise WritePlanError("write plan is not runnable in its current state")
                policy = json.loads(str(plan["policy_json"]))
                daily_limit = int(policy["daily_limit_units"])
                reserve = int(policy["reserve_units"])
                used_row = self.connection.execute(
                    "SELECT COALESCE(SUM(quota_units), 0) AS units FROM youtube_write_attempts WHERE quota_day = ?",
                    (quota_day,),
                ).fetchone()
                used = int(used_row["units"])
                read_rows = self.connection.execute(
                    "SELECT quota_units, created_at FROM youtube_api_journal"
                ).fetchall()
                for read_row in read_rows:
                    try:
                        observed_day = datetime.fromisoformat(str(read_row["created_at"]).replace("Z", "+00:00")).astimezone(PACIFIC).date().isoformat()
                    except (TypeError, ValueError):
                        continue
                    if observed_day == quota_day:
                        used += int(read_row["quota_units"])
                if used + quota_units > daily_limit - reserve:
                    raise WriteQuotaError(
                        "configured quota reserve would be consumed",
                        next_run_at=next_run_at,
                    )
                self.connection.execute(
                    """
                    INSERT INTO youtube_write_attempts
                        (plan_fingerprint, ordinal, operation, quota_day, quota_units, status, attempt_number, remote_id, reason, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 'reserved', ?, NULL, NULL, ?, ?)
                    """,
                    (plan_fingerprint, ordinal, operation, quota_day, quota_units, attempt_number, timestamp, timestamp),
                )
                attempt_id = int(self.connection.execute("SELECT last_insert_rowid()").fetchone()[0])
                self.connection.execute(
                    "UPDATE youtube_write_plans SET state = 'running', next_run_at = NULL, updated_at = ? WHERE plan_fingerprint = ? AND state IN ('approved', 'paused', 'running')",
                    (timestamp, plan_fingerprint),
                )
                self.connection.commit()
                return attempt_id
            except Exception:
                self.connection.rollback()
                raise

    def update_write_attempt(
        self,
        attempt_id: int,
        status: str,
        *,
        remote_id: str | None = None,
        reason: str | None = None,
        updated_at: str | None = None,
    ) -> None:
        if status not in {"reserved", "dispatched", "succeeded", "failed", "ambiguous", "reconciled"}:
            raise WritePlanError("write attempt status is invalid")
        timestamp = updated_at or _now_utc()
        with self._lock:
            self.connection.execute(
                "UPDATE youtube_write_attempts SET status = ?, remote_id = COALESCE(?, remote_id), reason = ?, updated_at = ? WHERE id = ?",
                (status, remote_id, reason, timestamp, attempt_id),
            )

    def set_write_plan_state(
        self,
        plan_fingerprint: str,
        state: str,
        *,
        next_run_at: str | None = None,
        block_reason: str | None = None,
        playlist_id: str | None = None,
        updated_at: str | None = None,
    ) -> None:
        if state not in {"prepared", "approved", "running", "paused", "completed", "blocked"}:
            raise WritePlanError("write plan state is invalid")
        if playlist_id is not None and (not isinstance(playlist_id, str) or not playlist_id):
            raise WritePlanError("playlist ID is invalid")
        timestamp = updated_at or _now_utc()
        with self._lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                row = self.connection.execute(
                    "SELECT playlist_id FROM youtube_write_plans WHERE plan_fingerprint = ?",
                    (plan_fingerprint,),
                ).fetchone()
                if row is None:
                    raise KeyError(plan_fingerprint)
                existing_playlist_id = row["playlist_id"]
                if playlist_id is not None and existing_playlist_id is not None and str(existing_playlist_id) != playlist_id:
                    raise WritePlanError("playlist ID is immutable once recorded")
                self.connection.execute(
                    """
                    UPDATE youtube_write_plans
                    SET state = ?, next_run_at = ?, block_reason = ?, playlist_id = COALESCE(?, playlist_id), updated_at = ?
                    WHERE plan_fingerprint = ?
                    """,
                    (state, next_run_at, block_reason, playlist_id, timestamp, plan_fingerprint),
                )
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise

    def set_write_item_state(
        self,
        plan_fingerprint: str,
        ordinal: int,
        state: str,
        *,
        remote_item_id: str | None = None,
        reason: str | None = None,
        increment_attempt: bool = False,
        updated_at: str | None = None,
    ) -> None:
        if state not in {"pending", "inserted", "skipped", "blocked"}:
            raise WritePlanError("write item state is invalid")
        if remote_item_id is not None and (not isinstance(remote_item_id, str) or not remote_item_id):
            raise WritePlanError("playlist item ID is invalid")
        timestamp = updated_at or _now_utc()
        with self._lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                row = self.connection.execute(
                    "SELECT remote_item_id FROM youtube_write_items WHERE plan_fingerprint = ? AND ordinal = ?",
                    (plan_fingerprint, ordinal),
                ).fetchone()
                if row is None:
                    raise KeyError((plan_fingerprint, ordinal))
                existing_remote_item_id = row["remote_item_id"]
                if remote_item_id is not None and existing_remote_item_id is not None and str(existing_remote_item_id) != remote_item_id:
                    raise WritePlanError("playlist item ID is immutable once recorded")
                self.connection.execute(
                    """
                    UPDATE youtube_write_items
                    SET state = ?, remote_item_id = COALESCE(?, remote_item_id), reason = ?,
                        attempt_count = attempt_count + ?, updated_at = ?
                    WHERE plan_fingerprint = ? AND ordinal = ?
                    """,
                    (state, remote_item_id, reason, int(increment_attempt), timestamp, plan_fingerprint, ordinal),
                )
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise

    def write_quota_used(self, quota_day: str) -> int:
        with self._lock:
            row = self.connection.execute(
                "SELECT COALESCE(SUM(quota_units), 0) AS units FROM youtube_write_attempts WHERE quota_day = ?",
                (quota_day,),
            ).fetchone()
        return int(row["units"])

    def store_oauth_metadata(
        self,
        scopes: Sequence[str],
        *,
        authorized_at: str | None = None,
        reauthorization_required: bool = False,
    ) -> None:
        normalized = tuple(sorted({str(scope) for scope in scopes}))
        if not any(normalized == tuple(sorted(allowed)) for allowed in OAUTH_PROFILE_SCOPES.values()):
            raise StorageError("only predefined read or write OAuth profile metadata may be recorded")
        timestamp = authorized_at or _now_utc()
        with self._lock:
            self.connection.execute(
                """
                INSERT INTO oauth_metadata (singleton, scopes_json, authorized_at, last_refreshed_at, reauthorization_required)
                VALUES (1, ?, ?, NULL, ?)
                ON CONFLICT(singleton) DO UPDATE SET
                    scopes_json = excluded.scopes_json,
                    authorized_at = excluded.authorized_at,
                    reauthorization_required = excluded.reauthorization_required
                """,
                (canonical_json(list(normalized)), timestamp, int(reauthorization_required)),
            )

    def mark_oauth_refreshed(self, *, refreshed_at: str | None = None) -> None:
        timestamp = refreshed_at or _now_utc()
        with self._lock:
            self.connection.execute(
                "UPDATE oauth_metadata SET last_refreshed_at = ?, reauthorization_required = 0 WHERE singleton = 1",
                (timestamp,),
            )

    def mark_oauth_reauthorization_required(self) -> None:
        with self._lock:
            self.connection.execute(
                "UPDATE oauth_metadata SET reauthorization_required = 1 WHERE singleton = 1"
            )

    def get_oauth_metadata(self) -> dict[str, Any] | None:
        with self._lock:
            row = self.connection.execute(
                "SELECT scopes_json, authorized_at, last_refreshed_at, reauthorization_required FROM oauth_metadata WHERE singleton = 1"
            ).fetchone()
        if row is None:
            return None
        return {
            "scopes": json.loads(row["scopes_json"]),
            "authorized_at": row["authorized_at"],
            "last_refreshed_at": row["last_refreshed_at"],
            "reauthorization_required": bool(row["reauthorization_required"]),
        }

    def get_status(self) -> dict[str, Any]:
        """Return a non-secret read-only snapshot for local status inspection.

        The status surface deliberately reads SQLite metadata only.  It does
        not touch the OS keyring, refresh credentials, call YouTube, or expose
        any credential material.  Canonical manifests remain represented by
        their existing effective-state summaries.
        """

        metadata = self.get_oauth_metadata()
        oauth = {
            "configured": metadata is not None,
            "scopes": list(metadata["scopes"]) if metadata is not None else [],
            "authorized_at": metadata["authorized_at"] if metadata is not None else None,
            "last_refreshed_at": metadata["last_refreshed_at"] if metadata is not None else None,
            "reauthorization_required": bool(metadata["reauthorization_required"]) if metadata is not None else False,
        }
        candidates = [candidate.as_dict() for candidate in self.list_channel_candidates()]
        selected = self.get_selected_channel()
        journal = self.list_youtube_api_journal()
        return {
            "oauth": oauth,
            "channel": {
                "selected": selected.as_dict() if selected is not None else None,
                "candidates": candidates,
            },
            "quota": {
                "units_used": self.youtube_quota_units(),
                "reads": journal,
            },
            "retention": self.list_youtube_data_retention(),
            "manifests": self.list_manifest_summaries(),
        }

    status = get_status
    youtube_status = get_status

    def review_channel(self, fingerprint: str) -> dict[str, Any]:
        manifest = self.get_manifest(fingerprint)
        channel = self.get_selected_channel()
        if channel is None:
            raise ChannelApprovalError("select an exact returned YouTube channel before review")
        return build_channel_review(manifest, channel, self.get_video_validations(fingerprint))

    channel_review = review_channel

    def get_channel_review(self, fingerprint: str) -> dict[str, Any]:
        return self.review_channel(fingerprint)

    def get_channel_review_json(self, fingerprint: str) -> str:
        return canonical_json(self.review_channel(fingerprint))

    def get_channel_approval(self, fingerprint: str) -> ChannelApprovalRecord:
        review = self.review_channel(fingerprint)
        review_fingerprint = str(review["fingerprint"])
        with self._lock:
            row = self.connection.execute(
                """
                SELECT review_fingerprint, manifest_fingerprint, channel_id, review_json, state, scope, created_at, updated_at
                FROM youtube_channel_approvals WHERE review_fingerprint = ?
                """,
                (review_fingerprint,),
            ).fetchone()
        if row is None:
            return ChannelApprovalRecord(
                manifest_fingerprint=fingerprint,
                review_fingerprint=review_fingerprint,
                channel_id=str(review["target_channel"]),
                state="unapproved",
                scope=APPROVAL_SCOPE_CHANNEL_BOUND,
                reviewed=False,
            )
        expected = canonical_json(review)
        if str(row["review_json"]) != expected or str(row["manifest_fingerprint"]) != fingerprint:
            raise ChannelApprovalError("stored channel review does not match the current immutable inputs")
        return ChannelApprovalRecord(
            manifest_fingerprint=str(row["manifest_fingerprint"]),
            review_fingerprint=str(row["review_fingerprint"]),
            channel_id=str(row["channel_id"]),
            state=str(row["state"]),
            scope=str(row["scope"]),
            reviewed=True,
            review_json=str(row["review_json"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def approve_channel(self, fingerprint: str, confirmation: str) -> ChannelApprovalRecord:
        return self._decide_channel(fingerprint, confirmation, "approved")

    def cancel_channel(self, fingerprint: str, confirmation: str) -> ChannelApprovalRecord:
        return self._decide_channel(fingerprint, confirmation, "cancelled")

    def _decide_channel(self, fingerprint: str, confirmation: str, decision: str) -> ChannelApprovalRecord:
        if decision not in {"approved", "cancelled"}:
            raise ChannelApprovalError("unsupported channel decision")
        if not isinstance(confirmation, str):
            raise ChannelApprovalError("exact channel-review fingerprint confirmation is required")
        with self._lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                row = self._approval_row_with_manifest_locked(fingerprint)
                manifest = json.loads(row["manifest_json"])
                selected_row = self.connection.execute(
                    """
                    SELECT c.channel_id, c.title, c.thumbnail_url
                    FROM youtube_selected_channel AS s
                    JOIN youtube_channels AS c ON c.channel_id = s.channel_id
                    WHERE s.singleton = 1
                    """
                ).fetchone()
                if selected_row is None:
                    raise ChannelApprovalError("select an exact returned YouTube channel before approval")
                channel = ChannelCandidate(str(selected_row["channel_id"]), str(selected_row["title"]), selected_row["thumbnail_url"])
                validations = self.get_video_validations(fingerprint)
                review = build_channel_review(manifest, channel, validations)
                review_fingerprint = str(review["fingerprint"])
                if confirmation != review_fingerprint:
                    raise ApprovalConfirmationError("exact channel-review fingerprint confirmation is required")
                if decision == "approved" and int(review.get("pending_count", 0)):
                    raise ChannelApprovalError("validate every manifest video before channel approval")
                review_json = canonical_json(review)
                existing = self.connection.execute(
                    "SELECT review_json, state, created_at FROM youtube_channel_approvals WHERE review_fingerprint = ?",
                    (review_fingerprint,),
                ).fetchone()
                now = _now_utc()
                changed = False
                if existing is None:
                    self.connection.execute(
                        """
                        INSERT INTO youtube_channel_approvals
                            (review_fingerprint, manifest_fingerprint, channel_id, review_json, state, scope, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            review_fingerprint,
                            fingerprint,
                            channel.channel_id,
                            review_json,
                            decision,
                            APPROVAL_SCOPE_CHANNEL_BOUND,
                            now,
                            now,
                        ),
                    )
                    changed = True
                else:
                    if str(existing["review_json"]) != review_json:
                        raise ChannelApprovalError("stored channel review does not match current inputs")
                    if str(existing["state"]) != decision:
                        self.connection.execute(
                            "UPDATE youtube_channel_approvals SET state = ?, updated_at = ? WHERE review_fingerprint = ?",
                            (decision, now, review_fingerprint),
                        )
                        changed = True
                if changed:
                    self._record_audit_locked(
                        f"youtube_channel_{decision}",
                        fingerprint,
                        {
                            "review_fingerprint": review_fingerprint,
                            "channel_id": channel.channel_id,
                            "scope": APPROVAL_SCOPE_CHANNEL_BOUND,
                            "write_eligible": False,
                        },
                    )
                self.connection.commit()
                current = self.connection.execute(
                    """
                    SELECT review_fingerprint, manifest_fingerprint, channel_id, review_json, state, scope, created_at, updated_at
                    FROM youtube_channel_approvals WHERE review_fingerprint = ?
                    """,
                    (review_fingerprint,),
                ).fetchone()
                return ChannelApprovalRecord(
                    manifest_fingerprint=str(current["manifest_fingerprint"]),
                    review_fingerprint=str(current["review_fingerprint"]),
                    channel_id=str(current["channel_id"]),
                    state=str(current["state"]),
                    scope=str(current["scope"]),
                    reviewed=True,
                    review_json=str(current["review_json"]),
                    created_at=str(current["created_at"]),
                    updated_at=str(current["updated_at"]),
                )
            except Exception:
                self.connection.rollback()
                raise

    # Keep a verb matching the CLI's public operation available to callers.
    create_review = review_manifest
    review = review_manifest

    def get_review(self, fingerprint: str) -> dict[str, Any]:
        """Return the persisted deterministic review for a manifest."""

        with self._lock:
            row = self.connection.execute(
                "SELECT review_json, scope FROM manifest_approvals WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
        if row is None:
            raise KeyError(fingerprint)
        if row["scope"] != APPROVAL_SCOPE_MANIFEST_ONLY:
            raise StorageError("stored review has an unsupported approval scope")
        review = self._parse_review_json(row["review_json"], fingerprint)
        # Check the persisted artifact against the immutable manifest on every
        # read.  This prevents a manually altered approval row from authorizing
        # a different operation.
        manifest = self.get_manifest(fingerprint)
        try:
            expected = canonical_json(build_review(manifest))
        except ValueError as exc:
            raise StorageError("immutable manifest is no longer valid") from exc
        if str(row["review_json"]) != expected:
            raise StorageError("stored review does not match immutable manifest")
        return review

    def get_review_json(self, fingerprint: str) -> str:
        """Return persisted review JSON in its deterministic canonical form."""

        # get_review performs the fingerprint and immutable-content checks;
        # fetch the original bytes only after that validation succeeds.
        self.get_review(fingerprint)
        with self._lock:
            row = self.connection.execute(
                "SELECT review_json FROM manifest_approvals WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
        if row is None:
            raise KeyError(fingerprint)
        return str(row["review_json"])

    def get_approval(self, fingerprint: str) -> ApprovalRecord:
        """Return effective local approval state without changing the manifest."""

        with self._lock:
            row = self.connection.execute(
                "SELECT fingerprint, review_json, state, scope, created_at, updated_at FROM manifest_approvals WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
        if row is None:
            # Verify that the fingerprint names a known immutable manifest.
            self.get_manifest(fingerprint)
            return ApprovalRecord(
                fingerprint=fingerprint,
                state="unapproved",
                scope=None,
                reviewed=False,
                write_eligible=False,
            )
        if row["scope"] != APPROVAL_SCOPE_MANIFEST_ONLY:
            raise StorageError("stored approval has an unsupported scope")
        self.get_review(fingerprint)
        return ApprovalRecord(
            fingerprint=str(row["fingerprint"]),
            state=str(row["state"]),
            scope=str(row["scope"]),
            reviewed=True,
            write_eligible=False,
            review_json=str(row["review_json"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def get_approval_state(self, fingerprint: str) -> str:
        return self.get_approval(fingerprint).state

    get_effective_state = get_approval

    def approve_manifest(
        self,
        fingerprint: str,
        confirmation: str,
        *,
        scope: str = APPROVAL_SCOPE_MANIFEST_ONLY,
    ) -> ApprovalRecord:
        """Approve one exact fingerprint and persist its current local review.

        Approval does not depend on a prior stateful review command.  The
        deterministic review is rebuilt inside the same SQLite transaction as
        the decision, allowing a cancelled manifest to be approved again as a
        fresh explicit decision.
        """

        self._require_exact_confirmation(fingerprint, confirmation)
        if scope != APPROVAL_SCOPE_MANIFEST_ONLY:
            raise ApprovalStateError("only manifest_only approval is supported")
        return self._decide_manifest(fingerprint, "approved")

    def cancel_manifest(self, fingerprint: str, confirmation: str) -> ApprovalRecord:
        """Cancel one exact fingerprint and persist its current local review.

        Cancellation also works without a prior review command.  It records a
        deterministic review alongside the cancelled state so a later approve
        command can make a fresh explicit decision without another review
        write.
        """

        self._require_exact_confirmation(fingerprint, confirmation)
        return self._decide_manifest(fingerprint, "cancelled")

    approve = approve_manifest
    cancel = cancel_manifest

    def list_audit_events(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.connection.execute(
                "SELECT id, event_type, fingerprint, created_at, detail_json FROM audit_events ORDER BY id"
            ).fetchall()
        return [
            {
                "id": row["id"],
                "event_type": row["event_type"],
                "fingerprint": row["fingerprint"],
                "created_at": row["created_at"],
                "details": json.loads(row["detail_json"]),
            }
            for row in rows
        ]

    def _record_audit_locked(self, event_type: str, fingerprint: str | None, details: Mapping[str, Any]) -> None:
        self.connection.execute(
            "INSERT INTO audit_events (event_type, fingerprint, created_at, detail_json) VALUES (?, ?, ?, ?)",
            (event_type, fingerprint, _now_utc(), canonical_json(dict(details))),
        )

    def _decide_manifest(self, fingerprint: str, decision: str) -> ApprovalRecord:
        """Atomically persist the deterministic review and one local decision."""

        if decision not in {"approved", "cancelled"}:
            raise ApprovalStateError(f"unsupported local decision: {decision}")
        with self._lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                row = self._approval_row_with_manifest_locked(fingerprint)
                manifest = json.loads(row["manifest_json"])
                try:
                    review = build_review(manifest)
                except ValueError as exc:
                    raise StorageError("immutable manifest is no longer valid") from exc
                review_json = canonical_json(review)
                existing_state = row["approval_state"]
                existing_scope = row["approval_scope"]
                if existing_scope is not None and existing_scope != APPROVAL_SCOPE_MANIFEST_ONLY:
                    raise StorageError("stored approval has an unsupported scope")
                if existing_state is not None and row["approval_review_json"] != review_json:
                    raise StorageError("stored review does not match immutable manifest")
                now = _now_utc()

                if existing_state is None:
                    self.connection.execute(
                        """
                        INSERT INTO manifest_approvals
                            (fingerprint, review_json, state, scope, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            fingerprint,
                            review_json,
                            decision,
                            APPROVAL_SCOPE_MANIFEST_ONLY,
                            now,
                            now,
                        ),
                    )
                    changed = True
                elif existing_state == decision:
                    # A replay is fully idempotent: both state and persisted
                    # deterministic review already match this decision.
                    changed = False
                else:
                    # Both cancelled→approved and approved→cancelled are
                    # explicit fresh decisions.  The displayed review is
                    # persisted with the transition in this same transaction.
                    self.connection.execute(
                        """
                        UPDATE manifest_approvals
                        SET review_json = ?, state = ?, scope = ?, updated_at = ?
                        WHERE fingerprint = ?
                        """,
                        (review_json, decision, APPROVAL_SCOPE_MANIFEST_ONLY, now, fingerprint),
                    )
                    changed = True

                if changed:
                    details: dict[str, Any] = {"scope": APPROVAL_SCOPE_MANIFEST_ONLY}
                    if decision == "approved":
                        details.update(
                            {
                                "write_eligible": False,
                                "estimated_quota_units": review["quota"]["estimated_units"],
                            }
                        )
                    self._record_audit_locked(f"manifest_{decision}", fingerprint, details)
                self.connection.commit()
                updated = self.connection.execute(
                    """
                    SELECT fingerprint AS approval_fingerprint,
                           review_json AS approval_review_json,
                           state AS approval_state,
                           scope AS approval_scope,
                           created_at AS approval_created_at,
                           updated_at AS approval_updated_at
                    FROM manifest_approvals WHERE fingerprint = ?
                    """,
                    (fingerprint,),
                ).fetchone()
                return self._approval_record_from_row(updated)
            except Exception:
                self.connection.rollback()
                raise

    def _approval_row_with_manifest_locked(self, fingerprint: str) -> sqlite3.Row:
        row = self.connection.execute(
            """
            SELECT m.canonical_json AS manifest_json,
                   a.fingerprint AS approval_fingerprint,
                   a.review_json AS approval_review_json,
                   a.state AS approval_state,
                   a.scope AS approval_scope,
                   a.created_at AS approval_created_at,
                   a.updated_at AS approval_updated_at
            FROM manifests AS m
            LEFT JOIN manifest_approvals AS a ON a.fingerprint = m.fingerprint
            WHERE m.fingerprint = ?
            """,
            (fingerprint,),
        ).fetchone()
        if row is None:
            raise KeyError(fingerprint)
        # The aliases keep manifest and approval columns distinct for the
        # transition helpers while retaining sqlite3.Row access semantics.
        return row

    @staticmethod
    def _parse_review_json(raw: str, fingerprint: str) -> dict[str, Any]:
        try:
            value = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            raise StorageError("stored review JSON is invalid") from exc
        if not isinstance(value, dict) or value.get("fingerprint") != fingerprint:
            raise StorageError("stored review fingerprint does not match manifest")
        return value

    @staticmethod
    def _approval_record_from_row(row: sqlite3.Row) -> ApprovalRecord:
        return ApprovalRecord(
            fingerprint=str(row["approval_fingerprint"] or row["fingerprint"]),
            state=str(row["approval_state"] or row["state"]),
            scope=str(row["approval_scope"] or row["scope"]),
            reviewed=True,
            write_eligible=False,
            review_json=str(row["approval_review_json"] or row["review_json"]),
            created_at=str(row["approval_created_at"] or row["created_at"]),
            updated_at=str(row["approval_updated_at"] or row["updated_at"]),
        )

    @staticmethod
    def _require_exact_confirmation(fingerprint: str, confirmation: str) -> None:
        if not isinstance(confirmation, str) or confirmation != fingerprint:
            raise ApprovalConfirmationError("exact manifest fingerprint confirmation is required")

    def _migrate_legacy_write_state_locked(self) -> None:
        """Project legacy Slice 6 plans into the global backlog atomically.

        Migration 5 deliberately keeps the old tables and their attempts.  A
        legacy plan is a sealed historical batch, never a resumable queue.  A
        pending old item therefore becomes a waiting global reference while
        inserted and skipped outcomes retain their historical outcome.
        """

        tables = {
            str(row["name"])
            for row in self.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        required = {"youtube_write_plans", "youtube_write_items", "youtube_legacy_seals"}
        if not required.issubset(tables):
            return
        plans = self.connection.execute(
            "SELECT plan_fingerprint, manifest_fingerprint, channel_id, playlist_title, privacy_status, description_marker, description, playlist_id, updated_at FROM youtube_write_plans ORDER BY created_at, plan_fingerprint"
        ).fetchall()
        for plan in plans:
            legacy_fingerprint = str(plan["plan_fingerprint"])
            if self.connection.execute(
                "SELECT 1 FROM youtube_legacy_seals WHERE legacy_plan_fingerprint = ?",
                (legacy_fingerprint,),
            ).fetchone() is not None:
                continue
            manifest_fingerprint = str(plan["manifest_fingerprint"])
            manifest_row = self.connection.execute(
                "SELECT canonical_json, thread_number FROM manifests WHERE fingerprint = ?",
                (manifest_fingerprint,),
            ).fetchone()
            if manifest_row is None:
                raise MigrationError("legacy write plan references an unknown manifest")
            try:
                manifest = json.loads(str(manifest_row["canonical_json"]))
            except (TypeError, json.JSONDecodeError) as exc:
                raise MigrationError("legacy write plan references malformed manifest JSON") from exc
            thread_number = str(manifest.get("thread_number", manifest_row["thread_number"]))
            playlist_id = str(plan["playlist_id"]) if plan["playlist_id"] else None
            batch_id: str | None = None
            if playlist_id is not None:
                batch_id = f"legacy:{legacy_fingerprint}"
                updated_at = str(plan["updated_at"] or _now_utc())
                try:
                    quota_day = datetime.fromisoformat(updated_at.replace("Z", "+00:00")).astimezone(PACIFIC).date().isoformat()
                except (TypeError, ValueError):
                    quota_day = datetime.now(timezone.utc).astimezone(PACIFIC).date().isoformat()
                marker = str(plan["description_marker"])
                self.connection.execute(
                    """
                    INSERT INTO youtube_backlog_batches
                        (batch_id, policy_fingerprint, playlist_title, description_marker,
                         description, privacy_status, quota_day, state, playlist_id,
                         seal_reason, created_at, updated_at)
                    VALUES (?, NULL, ?, ?, ?, ?, ?, 'sealed', ?, 'legacy_write_plan_migrated', ?, ?)
                    """,
                    (
                        batch_id,
                        str(plan["playlist_title"]),
                        marker,
                        str(plan["description"]),
                        str(plan["privacy_status"]),
                        quota_day,
                        playlist_id,
                        updated_at,
                        updated_at,
                    ),
                )

            item_rows = self.connection.execute(
                "SELECT ordinal, video_id, state, remote_item_id, reason, updated_at FROM youtube_write_items WHERE plan_fingerprint = ? ORDER BY ordinal",
                (legacy_fingerprint,),
            ).fetchall()
            inserted_count = 0
            unavailable_count = 0
            waiting_count = 0
            for item in item_rows:
                old_state = str(item["state"])
                if old_state == "inserted":
                    state = "inserted"
                    reference_batch = batch_id
                    inserted_count += 1
                elif old_state == "skipped":
                    state = "unavailable"
                    reference_batch = None
                    unavailable_count += 1
                else:
                    state = "waiting"
                    reference_batch = None
                    waiting_count += 1
                enqueue_at = str(item["updated_at"] or plan["updated_at"] or _now_utc())
                self.connection.execute(
                    """
                    INSERT INTO youtube_backlog_references
                        (manifest_fingerprint, source_ordinal, thread_number, video_id,
                         enqueue_at, state, batch_id, remote_item_id, reason,
                         allocated_at, inserted_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(manifest_fingerprint, source_ordinal) DO NOTHING
                    """,
                    (
                        manifest_fingerprint,
                        int(item["ordinal"]),
                        thread_number,
                        str(item["video_id"]),
                        enqueue_at,
                        state,
                        reference_batch,
                        str(item["remote_item_id"]) if item["remote_item_id"] else None,
                        str(item["reason"]) if item["reason"] else None,
                        enqueue_at if state == "inserted" else None,
                        enqueue_at if state == "inserted" else None,
                    ),
                )
                ref = self.connection.execute(
                    "SELECT reference_id FROM youtube_backlog_references WHERE manifest_fingerprint = ? AND source_ordinal = ?",
                    (manifest_fingerprint, int(item["ordinal"])),
                ).fetchone()
                if ref is None:
                    raise MigrationError("legacy backlog reference could not be recovered")
                if state == "inserted" and batch_id is not None:
                    self.connection.execute(
                        """
                        INSERT OR IGNORE INTO youtube_backlog_provenance
                            (batch_id, video_id, reference_id, manifest_fingerprint,
                             source_ordinal, thread_number, remote_item_id, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            batch_id,
                            str(item["video_id"]),
                            int(ref["reference_id"]),
                            manifest_fingerprint,
                            int(item["ordinal"]),
                            thread_number,
                            str(item["remote_item_id"]) if item["remote_item_id"] else None,
                            enqueue_at,
                        ),
                    )
            sealed_at = str(plan["updated_at"] or _now_utc())
            self.connection.execute(
                """
                INSERT INTO youtube_legacy_seals
                    (legacy_plan_fingerprint, manifest_fingerprint, batch_id,
                     playlist_id, reason, sealed_at)
                VALUES (?, ?, ?, ?, 'legacy_write_plan_migrated', ?)
                """,
                (legacy_fingerprint, manifest_fingerprint, batch_id, playlist_id, sealed_at),
            )
            self._record_audit_locked(
                "youtube_backlog_legacy_migrated",
                manifest_fingerprint,
                {
                    "legacy_plan_fingerprint": legacy_fingerprint,
                    "batch_id": batch_id,
                    "playlist_id": playlist_id,
                    "inserted_count": inserted_count,
                    "unavailable_count": unavailable_count,
                    "waiting_count": waiting_count,
                },
            )

    def _apply_migrations(self) -> None:
        with self._lock:
            try:
                # Acquire the write lock before reading the ledger.  This
                # makes first-open migration safe when two companion
                # processes start concurrently: the second reader observes
                # the committed ledger instead of replaying DDL.
                self.connection.execute("BEGIN IMMEDIATE")
                self.connection.execute(
                    "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, checksum TEXT NOT NULL, applied_at TEXT NOT NULL)"
                )
                rows = {
                    row["version"]: (row["name"], row["checksum"])
                    for row in self.connection.execute("SELECT version, name, checksum FROM schema_migrations")
                }
                expected_versions = {migration.version for migration in MIGRATIONS}
                unknown_versions = sorted(set(rows) - expected_versions)
                if unknown_versions:
                    raise MigrationError(f"database has unknown migrations: {unknown_versions}")
                for migration in MIGRATIONS:
                    applied = rows.get(migration.version)
                    if applied is not None:
                        if applied != (migration.name, migration.checksum):
                            raise MigrationError(f"migration {migration.version} checksum or name mismatch")
                        continue
                    for statement in migration.sql.split(";"):
                        statement = statement.strip()
                        if statement:
                            self.connection.execute(statement)
                    self.connection.execute(
                        "INSERT INTO schema_migrations (version, name, checksum, applied_at) VALUES (?, ?, ?, ?)",
                        (migration.version, migration.name, migration.checksum, _now_utc()),
                    )
                    if migration.version == 5:
                        self._migrate_legacy_write_state_locked()
                    rows[migration.version] = (migration.name, migration.checksum)
                self.connection.commit()
            except MigrationError:
                self.connection.rollback()
                raise
            except sqlite3.Error as exc:
                self.connection.rollback()
                raise MigrationError(f"migration setup failed: {exc}") from exc

    @staticmethod
    def _ensure_private_database_path(path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if stat.S_IMODE(path.parent.stat().st_mode) & 0o077:
            raise StorageError(f"state directory is not private: {path.parent}")
        if path.exists() and stat.S_IMODE(path.stat().st_mode) & 0o077:
            raise StorageError(f"state database is not private: {path}")
        if not path.exists():
            try:
                descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                # Another companion process won the create race.  Verify its
                # resulting mode below rather than treating that normal race
                # as a migration failure.
                pass
            else:
                os.close(descriptor)
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            raise StorageError(f"state database is not private: {path}")


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
