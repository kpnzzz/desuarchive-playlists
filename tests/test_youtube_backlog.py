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
    BacklogBlockedError,
    QuotaWindowBacklog,
    maximum_window_videos,
    required_window_units,
)
from desuarchive_playlists.youtube_writer import QuotaAwarePlaylistWriter, WriterBlockedError
from tests.test_youtube import manifest_with_videos


NOW = datetime(2026, 9, 19, 17, 45, tzinfo=timezone.utc)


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
    def test_threshold_calculation_is_not_hardcoded(self):
        self.assertEqual(required_window_units(178), 8954)
        self.assertEqual(maximum_window_videos(9_000), 178)
        self.assertEqual(maximum_window_videos(9_000, validation_freshness="prior_accepted"), 179)

    def test_partial_day_does_not_lower_full_window_threshold(self):
        with tempfile.TemporaryDirectory() as directory:
            store, manifest = _ready_store(Path(directory) / "state.sqlite3", 1, thread_number="920000000")
            try:
                adapter = FakeBacklogAdapter()
                manager = QuotaWindowBacklog(store, adapter, worker_id="test", clock=lambda: NOW)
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
                manager = QuotaWindowBacklog(store, adapter, worker_id="test", clock=lambda: NOW)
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
                manager = QuotaWindowBacklog(store, adapter, worker_id="test", clock=lambda: NOW)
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
                manager = QuotaWindowBacklog(store, adapter, worker_id="test", clock=lambda: NOW)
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
                manager = QuotaWindowBacklog(store, adapter, worker_id="test", clock=lambda: NOW)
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
                manager = QuotaWindowBacklog(store, adapter, worker_id="test", clock=lambda: NOW)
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
                manager = QuotaWindowBacklog(store, adapter, worker_id="test", clock=lambda: NOW)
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
