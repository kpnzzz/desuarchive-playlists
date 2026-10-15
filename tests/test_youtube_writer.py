from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from desuarchive_playlists.storage import ManifestStore, WriteLeaseError, WritePlanError
from desuarchive_playlists.youtube import (
    ChannelCandidate,
    VideoValidation,
    YOUTUBE_WRITE_SCOPE,
    YouTubeHTTPError,
    YouTubePage,
)
from desuarchive_playlists.youtube_writer import (
    QuotaAwarePlaylistWriter,
    WriterBlockedError,
    WriterTransientError,
    WriterTerminalError,
    next_quota_day,
    playlist_title,
)
from tests.test_youtube import manifest_with_videos


NOW = datetime(2026, 9, 19, 17, 45, tzinfo=timezone.utc)


class FakePlaylistAdapter:
    profile = "write"
    scope = YOUTUBE_WRITE_SCOPE

    def __init__(self):
        self.calls = []
        self.playlist = None
        self.items = []
        self.create_errors = []
        self.insert_errors = []
        self.item_errors = []
        self.playlist_matches = None
        self.remote_items_override = None

    def create_playlist(self, title, description, *, privacy_status="private"):
        self.calls.append(("create", title, description, privacy_status))
        error = self.create_errors.pop(0) if self.create_errors else None
        if self.playlist is None:
            self.playlist = {"id": "PL-test", "title": title, "description": description, "privacy_status": privacy_status}
        if error is not None:
            raise error
        return {"id": self.playlist["id"]}

    def list_playlists(self, *, marker=None):
        self.calls.append(("list_playlists", marker))
        if self.playlist_matches is not None:
            return list(self.playlist_matches)
        return [self.playlist] if self.playlist is not None else []

    def insert_playlist_item(self, playlist_id, video_id):
        self.calls.append(("insert", playlist_id, video_id))
        error = self.insert_errors.pop(0) if self.insert_errors else None
        item = {"id": f"PI-{len(self.items)}", "video_id": video_id}
        if error is not None and getattr(error, "ambiguous", False):
            self.items.append(item)
        if error is not None:
            raise error
        self.items.append(item)
        return item

    def list_playlist_items(self, playlist_id, *, page_token=None):
        self.calls.append(("list_items", playlist_id))
        error = self.item_errors.pop(0) if self.item_errors else None
        if error is not None:
            raise error
        if self.remote_items_override is not None:
            return list(self.remote_items_override)
        return list(self.items)


class PagedPlaylistAdapter(FakePlaylistAdapter):
    """Deterministic page-aware adapter for quota-accounting tests."""

    def __init__(self):
        super().__init__()
        self.playlist_pages = {}
        self.item_pages = {}

    def list_playlists(self, *, marker=None, page_token=None):
        self.calls.append(("list_playlists", marker, page_token))
        return self.playlist_pages.get(page_token, YouTubePage((), None))

    def list_playlist_items(self, playlist_id, *, page_token=None):
        self.calls.append(("list_items", playlist_id, page_token))
        return self.item_pages.get(page_token, YouTubePage((), None))


class WriterTests(unittest.TestCase):
    def _ready(self, count=3, *, thread_number="900000501"):
        directory = tempfile.TemporaryDirectory()
        store = ManifestStore(Path(directory.name) / "state.sqlite3")
        manifest = manifest_with_videos(count, thread_number=thread_number)
        store.accept_manifest(manifest)
        store.approve_manifest(manifest["fingerprint"], manifest["fingerprint"])
        store.store_oauth_metadata([YOUTUBE_WRITE_SCOPE])
        store.replace_channel_candidates([ChannelCandidate("UC-write", "Write")])
        store.select_channel("UC-write", "UC-write")
        store.save_video_validations(
            manifest["fingerprint"],
            [VideoValidation(item["video_id"], "accepted", "usable", "public", "processed") for item in manifest["youtube"]],
        )
        return directory, store, manifest

    def test_prepare_freezes_budapest_title_marker_policy_and_private_queue(self):
        directory, store, manifest = self._ready(2)
        try:
            adapter = FakePlaylistAdapter()
            writer = QuotaAwarePlaylistWriter(store, adapter, worker_id="test", clock=lambda: NOW)
            plan = writer.prepare(manifest["fingerprint"], "UC-write", "UC-write", daily_quota_limit=500, quota_reserve=50)
            self.assertEqual(plan["playlist_title"], playlist_title("/fixture/", NOW))
            self.assertEqual(plan["privacy_status"], "private")
            self.assertIn(manifest["fingerprint"], plan["description_marker"] or "")
            self.assertEqual(plan["policy"]["quota_timezone"], "America/Los_Angeles")
            self.assertEqual([item["state"] for item in plan["items"]], ["pending", "pending"])
            self.assertEqual(plan["state"], "prepared")
            self.assertEqual(plan["approval_state"], "unapproved")
            self.assertEqual(adapter.calls, [])
        finally:
            store.close()
            directory.cleanup()

    def test_prepare_requires_exact_active_write_oauth_metadata(self):
        directory, store, manifest = self._ready(1, thread_number="900000513")
        try:
            writer = QuotaAwarePlaylistWriter(store, FakePlaylistAdapter(), worker_id="test", clock=lambda: NOW)
            store.store_oauth_metadata(["https://www.googleapis.com/auth/youtube.readonly"])
            with self.assertRaises(WritePlanError):
                writer.prepare(manifest["fingerprint"], "UC-write", "UC-write")
            store.store_oauth_metadata([YOUTUBE_WRITE_SCOPE], reauthorization_required=True)
            with self.assertRaises(WritePlanError):
                writer.prepare(manifest["fingerprint"], "UC-write", "UC-write")
            store.store_oauth_metadata([YOUTUBE_WRITE_SCOPE], reauthorization_required=False)
            self.assertEqual(
                writer.prepare(manifest["fingerprint"], "UC-write", "UC-write")["approval_state"],
                "unapproved",
            )
        finally:
            store.close()
            directory.cleanup()

    def test_prepare_requires_manifest_approval_channel_confirmation_and_fresh_validation(self):
        directory = tempfile.TemporaryDirectory()
        store = ManifestStore(Path(directory.name) / "state.sqlite3")
        manifest = manifest_with_videos(1, thread_number="900000502")
        store.accept_manifest(manifest)
        store.replace_channel_candidates([ChannelCandidate("UC-write", "Write")])
        store.select_channel("UC-write", "UC-write")
        writer = QuotaAwarePlaylistWriter(store, FakePlaylistAdapter(), worker_id="test", clock=lambda: NOW)
        try:
            with self.assertRaises(Exception):
                writer.prepare(manifest["fingerprint"], "UC-write", "wrong")
            with self.assertRaises(Exception):
                writer.prepare(manifest["fingerprint"], "UC-write", "UC-write")
        finally:
            store.close()
            directory.cleanup()

    def test_exact_approval_required_before_run(self):
        directory, store, manifest = self._ready(1, thread_number="900000503")
        try:
            writer = QuotaAwarePlaylistWriter(store, FakePlaylistAdapter(), worker_id="test", clock=lambda: NOW)
            plan = writer.prepare(manifest["fingerprint"], "UC-write", "UC-write")
            with self.assertRaises(Exception):
                writer.run_chunk(plan["plan_fingerprint"], max_insertions=1)
            with self.assertRaises(Exception):
                writer.approve(plan["plan_fingerprint"], "sha256:" + "0" * 64)
            approved = writer.approve(plan["plan_fingerprint"], plan["plan_fingerprint"])
            self.assertEqual(approved["approval_state"], "approved")
        finally:
            store.close()
            directory.cleanup()

    def test_remote_playlist_and_item_ids_are_immutable(self):
        directory, store, manifest = self._ready(1, thread_number="900000514")
        try:
            writer = QuotaAwarePlaylistWriter(store, FakePlaylistAdapter(), worker_id="test", clock=lambda: NOW)
            plan = writer.prepare(manifest["fingerprint"], "UC-write", "UC-write")
            store.set_write_plan_state(plan["plan_fingerprint"], "running", playlist_id="PL-fixed")
            store.set_write_plan_state(plan["plan_fingerprint"], "running", playlist_id="PL-fixed")
            with self.assertRaises(WritePlanError):
                store.set_write_plan_state(plan["plan_fingerprint"], "running", playlist_id="PL-other")
            store.set_write_item_state(plan["plan_fingerprint"], 0, "inserted", remote_item_id="PI-fixed")
            store.set_write_item_state(plan["plan_fingerprint"], 0, "inserted", remote_item_id="PI-fixed")
            with self.assertRaises(WritePlanError):
                store.set_write_item_state(plan["plan_fingerprint"], 0, "inserted", remote_item_id="PI-other")
        finally:
            store.close()
            directory.cleanup()

    def test_successful_chunks_keep_pending_items_and_same_playlist(self):
        directory, store, manifest = self._ready(3, thread_number="900000504")
        try:
            adapter = FakePlaylistAdapter()
            writer = QuotaAwarePlaylistWriter(store, adapter, worker_id="test", clock=lambda: NOW)
            plan = writer.prepare(manifest["fingerprint"], "UC-write", "UC-write", daily_quota_limit=1000, quota_reserve=100)
            writer.approve(plan["plan_fingerprint"], plan["plan_fingerprint"])
            first = writer.run_chunk(plan["plan_fingerprint"], max_insertions=2)
            self.assertEqual(first["playlist_id"], "PL-test")
            self.assertEqual([item["state"] for item in first["items"]], ["inserted", "inserted", "pending"])
            second = writer.run_chunk(plan["plan_fingerprint"], max_insertions=2, now=NOW + timedelta(minutes=1))
            self.assertEqual(second["state"], "completed")
            self.assertEqual([item["state"] for item in second["items"]], ["inserted"] * 3)
            self.assertEqual([call[0] for call in adapter.calls].count("create"), 1)
        finally:
            store.close()
            directory.cleanup()

    def test_temporary_playlist_not_found_pauses_then_resumes_same_playlist(self):
        directory, store, manifest = self._ready(1, thread_number="900000518")
        try:
            adapter = FakePlaylistAdapter()
            adapter.item_errors = [YouTubeHTTPError("temporary playlist lookup failure", status_code=404, reason="playlistNotFound")]
            writer = QuotaAwarePlaylistWriter(store, adapter, worker_id="test", clock=lambda: NOW)
            plan = writer.prepare(manifest["fingerprint"], "UC-write", "UC-write")
            writer.approve(plan["plan_fingerprint"], plan["plan_fingerprint"])

            paused = writer.run_chunk(plan["plan_fingerprint"], max_insertions=1)
            self.assertEqual(paused["state"], "paused")
            self.assertEqual(paused["block_reason"], "transient_backoff")
            self.assertEqual(paused["playlist_id"], "PL-test")
            self.assertEqual([call[0] for call in adapter.calls].count("create"), 1)
            self.assertEqual(
                [(attempt["operation"], attempt["status"]) for attempt in paused["attempts"]],
                [("playlists.insert", "succeeded"), ("playlistItems.list", "failed")],
            )
            self.assertEqual(paused["attempts"][-1]["reason"], "playlistNotFound")

            resumed = writer.run_chunk(
                plan["plan_fingerprint"],
                max_insertions=1,
                now=NOW + timedelta(seconds=2),
            )
            self.assertEqual(resumed["state"], "completed")
            self.assertEqual(resumed["playlist_id"], "PL-test")
            self.assertEqual([call[0] for call in adapter.calls].count("create"), 1)
            self.assertEqual(
                [call for call in adapter.calls if call[0] == "insert"],
                [("insert", "PL-test", manifest["youtube"][0]["video_id"])],
            )
            self.assertEqual(
                [attempt["operation"] for attempt in resumed["attempts"]],
                ["playlists.insert", "playlistItems.list", "playlistItems.list", "playlistItems.insert"],
            )
            self.assertEqual(store.write_quota_used("2026-09-19"), 102)
        finally:
            store.close()
            directory.cleanup()

    def test_blocked_item_reconciliation_recovers_private_existing_playlist(self):
        directory, store, manifest = self._ready(1, thread_number="900000519")
        try:
            adapter = FakePlaylistAdapter()
            writer = QuotaAwarePlaylistWriter(store, adapter, worker_id="test", clock=lambda: NOW)
            plan = writer.prepare(manifest["fingerprint"], "UC-write", "UC-write")
            writer.approve(plan["plan_fingerprint"], plan["plan_fingerprint"])
            adapter.playlist = {
                "id": "PL-recover",
                "title": plan["playlist_title"],
                "description": plan["description"],
                "privacy_status": "private",
            }
            store.set_write_plan_state(
                plan["plan_fingerprint"],
                "blocked",
                playlist_id="PL-recover",
                block_reason="playlist_item_reconciliation_failed",
            )

            result = writer.run_chunk(plan["plan_fingerprint"], max_insertions=1)
            self.assertEqual(result["state"], "completed")
            self.assertEqual(result["playlist_id"], "PL-recover")
            self.assertEqual([call[0] for call in adapter.calls].count("create"), 0)
            self.assertEqual([call[0] for call in adapter.calls].count("insert"), 1)
            self.assertEqual(
                [attempt["operation"] for attempt in result["attempts"]],
                ["playlists.list", "playlistItems.list", "playlistItems.insert"],
            )
            self.assertEqual(store.write_quota_used("2026-09-19"), 52)
        finally:
            store.close()
            directory.cleanup()

    def test_blocked_item_reconciliation_public_playlist_fails_closed(self):
        directory, store, manifest = self._ready(1, thread_number="900000520")
        try:
            adapter = FakePlaylistAdapter()
            writer = QuotaAwarePlaylistWriter(store, adapter, worker_id="test", clock=lambda: NOW)
            plan = writer.prepare(manifest["fingerprint"], "UC-write", "UC-write")
            writer.approve(plan["plan_fingerprint"], plan["plan_fingerprint"])
            adapter.playlist = {
                "id": "PL-public",
                "title": plan["playlist_title"],
                "description": plan["description"],
                "privacy_status": "public",
            }
            store.set_write_plan_state(
                plan["plan_fingerprint"],
                "blocked",
                playlist_id="PL-public",
                block_reason="playlist_item_reconciliation_failed",
            )

            with self.assertRaisesRegex(WriterBlockedError, "private"):
                writer.run_chunk(plan["plan_fingerprint"], max_insertions=1)
            blocked = store.get_write_plan(plan["plan_fingerprint"])
            self.assertEqual(blocked["state"], "blocked")
            self.assertEqual(blocked["block_reason"], "playlist_item_reconciliation_failed")
            self.assertEqual([call[0] for call in adapter.calls].count("create"), 0)
            self.assertEqual([call[0] for call in adapter.calls].count("insert"), 0)
            self.assertEqual(blocked["attempts"][-1]["reason"], "playlist_not_private")

            adapter.playlist["privacy_status"] = "private"
            result = writer.run_chunk(plan["plan_fingerprint"], max_insertions=1)
            self.assertEqual(result["state"], "completed")
            self.assertEqual([call[0] for call in adapter.calls].count("create"), 0)
            self.assertEqual([call[0] for call in adapter.calls].count("insert"), 1)
        finally:
            store.close()
            directory.cleanup()

    def test_nonrecoverable_blocked_plan_stays_blocked_without_remote_calls(self):
        directory, store, manifest = self._ready(1, thread_number="900000521")
        try:
            adapter = FakePlaylistAdapter()
            writer = QuotaAwarePlaylistWriter(store, adapter, worker_id="test", clock=lambda: NOW)
            plan = writer.prepare(manifest["fingerprint"], "UC-write", "UC-write")
            writer.approve(plan["plan_fingerprint"], plan["plan_fingerprint"])
            store.set_write_plan_state(
                plan["plan_fingerprint"],
                "blocked",
                playlist_id="PL-blocked",
                block_reason="playlist_create_failed",
            )

            with self.assertRaises(WriterBlockedError):
                writer.run_chunk(plan["plan_fingerprint"], max_insertions=1)
            self.assertEqual(adapter.calls, [])
            self.assertEqual(store.get_write_plan(plan["plan_fingerprint"])["state"], "blocked")
        finally:
            store.close()
            directory.cleanup()

    def test_resume_adopts_remote_prefix_before_inserting_next_pending_item(self):
        directory, store, manifest = self._ready(2, thread_number="900000512")
        try:
            adapter = FakePlaylistAdapter()
            adapter.playlist = {"id": "PL-test", "title": "frozen", "description": "marker", "privacy_status": "private"}
            adapter.items = [{"id": "PI-crashed", "video_id": manifest["youtube"][0]["video_id"]}]
            writer = QuotaAwarePlaylistWriter(store, adapter, worker_id="test", clock=lambda: NOW)
            plan = writer.prepare(manifest["fingerprint"], "UC-write", "UC-write")
            writer.approve(plan["plan_fingerprint"], plan["plan_fingerprint"])
            store.set_write_plan_state(plan["plan_fingerprint"], "running", playlist_id="PL-test")
            result = writer.run_chunk(plan["plan_fingerprint"], max_insertions=1)
            self.assertEqual([item["state"] for item in result["items"]], ["inserted", "inserted"])
            self.assertEqual([call[2] for call in adapter.calls if call[0] == "insert"], [manifest["youtube"][1]["video_id"]])
        finally:
            store.close()
            directory.cleanup()

    def test_quota_reservation_preserves_pending_and_rolls_over_pacific_day(self):
        directory, store, manifest = self._ready(2, thread_number="900000505")
        try:
            adapter = FakePlaylistAdapter()
            writer = QuotaAwarePlaylistWriter(store, adapter, worker_id="test", clock=lambda: NOW)
            plan = writer.prepare(manifest["fingerprint"], "UC-write", "UC-write", daily_quota_limit=102, quota_reserve=1)
            writer.approve(plan["plan_fingerprint"], plan["plan_fingerprint"])
            paused = writer.run_chunk(plan["plan_fingerprint"], max_insertions=2)
            self.assertEqual(paused["state"], "paused")
            self.assertEqual(paused["next_run_at"], next_quota_day(NOW))
            self.assertEqual([item["state"] for item in paused["items"]], ["inserted", "pending"])
            self.assertEqual(store.write_quota_used("2026-09-19"), 101)
            resumed = writer.run_chunk(plan["plan_fingerprint"], max_insertions=1, now=NOW + timedelta(days=1, minutes=1))
            self.assertEqual(resumed["state"], "completed")
            self.assertEqual(store.write_quota_used("2026-09-20"), 51)
        finally:
            store.close()
            directory.cleanup()

    def test_ambiguous_create_adopts_one_marker_match_without_duplicate(self):
        directory, store, manifest = self._ready(1, thread_number="900000506")
        try:
            adapter = FakePlaylistAdapter()
            adapter.create_errors = [WriterTransientError("ambiguous", ambiguous=True)]
            writer = QuotaAwarePlaylistWriter(store, adapter, worker_id="test", clock=lambda: NOW)
            plan = writer.prepare(manifest["fingerprint"], "UC-write", "UC-write")
            writer.approve(plan["plan_fingerprint"], plan["plan_fingerprint"])
            result = writer.run_chunk(plan["plan_fingerprint"], max_insertions=1)
            self.assertEqual(result["playlist_id"], "PL-test")
            self.assertEqual([call[0] for call in adapter.calls].count("create"), 1)
            self.assertEqual([call[0] for call in adapter.calls].count("list_playlists"), 1)
        finally:
            store.close()
            directory.cleanup()

    def test_playlist_reconciliation_reserves_each_page_and_stops_before_unbudgeted_page(self):
        directory, store, manifest = self._ready(1, thread_number="900000515")
        try:
            adapter = PagedPlaylistAdapter()
            adapter.create_errors = [WriterTransientError("ambiguous", ambiguous=True)]
            adapter.playlist_pages = {
                None: YouTubePage((), "page-2"),
                "page-2": YouTubePage(({"id": "PL-test", "privacy_status": "private"},), None),
            }
            writer = QuotaAwarePlaylistWriter(store, adapter, worker_id="test", clock=lambda: NOW)
            plan = writer.prepare(
                manifest["fingerprint"],
                "UC-write",
                "UC-write",
                daily_quota_limit=52,
                quota_reserve=1,
            )
            writer.approve(plan["plan_fingerprint"], plan["plan_fingerprint"])
            paused = writer.run_chunk(plan["plan_fingerprint"], max_insertions=1)
            self.assertEqual(paused["state"], "paused")
            playlist_calls = [call for call in adapter.calls if call[0] == "list_playlists"]
            self.assertEqual(len(playlist_calls), 1)
            self.assertEqual(playlist_calls[0][1], paused["description_marker"])
            self.assertIsNone(playlist_calls[0][2])
            self.assertEqual(
                [attempt["operation"] for attempt in paused["attempts"]],
                ["playlists.insert", "playlists.list"],
            )
            self.assertEqual(store.write_quota_used("2026-09-19"), 51)
        finally:
            store.close()
            directory.cleanup()

    def test_playlist_reconciliation_reserves_every_dispatched_page(self):
        directory, store, manifest = self._ready(1, thread_number="900000517")
        try:
            adapter = PagedPlaylistAdapter()
            adapter.create_errors = [WriterTransientError("ambiguous", ambiguous=True)]
            adapter.playlist_pages = {
                None: YouTubePage((), "page-2"),
                "page-2": YouTubePage(({"id": "PL-test", "privacy_status": "private"},), None),
            }
            writer = QuotaAwarePlaylistWriter(store, adapter, worker_id="test", clock=lambda: NOW)
            plan = writer.prepare(
                manifest["fingerprint"],
                "UC-write",
                "UC-write",
                daily_quota_limit=104,
                quota_reserve=1,
            )
            writer.approve(plan["plan_fingerprint"], plan["plan_fingerprint"])
            result = writer.run_chunk(plan["plan_fingerprint"], max_insertions=1)
            self.assertEqual(result["state"], "completed")
            self.assertEqual(
                [call for call in adapter.calls if call[0] == "list_playlists"],
                [
                    ("list_playlists", result["description_marker"], None),
                    ("list_playlists", result["description_marker"], "page-2"),
                ],
            )
            self.assertEqual(
                [attempt["operation"] for attempt in result["attempts"]],
                ["playlists.insert", "playlists.list", "playlists.list", "playlistItems.list", "playlistItems.insert"],
            )
        finally:
            store.close()
            directory.cleanup()

    def test_playlist_item_reconciliation_reserves_each_page_and_stops_before_unbudgeted_page(self):
        directory, store, manifest = self._ready(1, thread_number="900000516")
        try:
            adapter = PagedPlaylistAdapter()
            adapter.item_pages = {
                None: YouTubePage((), "page-2"),
                "page-2": YouTubePage((), None),
            }
            writer = QuotaAwarePlaylistWriter(store, adapter, worker_id="test", clock=lambda: NOW)
            plan = writer.prepare(
                manifest["fingerprint"],
                "UC-write",
                "UC-write",
                daily_quota_limit=2,
                quota_reserve=1,
            )
            writer.approve(plan["plan_fingerprint"], plan["plan_fingerprint"])
            store.set_write_plan_state(plan["plan_fingerprint"], "running", playlist_id="PL-test")
            paused = writer.run_chunk(plan["plan_fingerprint"], max_insertions=1)
            self.assertEqual(paused["state"], "paused")
            self.assertEqual(
                [call for call in adapter.calls if call[0] == "list_items"],
                [("list_items", "PL-test", None)],
            )
            self.assertEqual([attempt["operation"] for attempt in paused["attempts"]], ["playlistItems.list"])
            self.assertEqual(store.write_quota_used("2026-09-19"), 1)
        finally:
            store.close()
            directory.cleanup()

    def test_ambiguous_item_reconciles_prefix_and_divergence_blocks(self):
        directory, store, manifest = self._ready(1, thread_number="900000507")
        try:
            adapter = FakePlaylistAdapter()
            adapter.insert_errors = [WriterTransientError("ambiguous", ambiguous=True)]
            writer = QuotaAwarePlaylistWriter(store, adapter, worker_id="test", clock=lambda: NOW)
            plan = writer.prepare(manifest["fingerprint"], "UC-write", "UC-write")
            writer.approve(plan["plan_fingerprint"], plan["plan_fingerprint"])
            result = writer.run_chunk(plan["plan_fingerprint"], max_insertions=1)
            self.assertEqual(result["state"], "completed")
            self.assertEqual(result["items"][0]["state"], "inserted")

            directory2, store2, manifest2 = self._ready(1, thread_number="900000508")
            try:
                adapter2 = FakePlaylistAdapter()
                writer2 = QuotaAwarePlaylistWriter(store2, adapter2, worker_id="test", clock=lambda: NOW)
                plan2 = writer2.prepare(manifest2["fingerprint"], "UC-write", "UC-write")
                writer2.approve(plan2["plan_fingerprint"], plan2["plan_fingerprint"])
                adapter2.remote_items_override = [{"id": "foreign", "video_id": "foreign-video"}]
                with self.assertRaises(WriterBlockedError):
                    writer2.run_chunk(plan2["plan_fingerprint"], max_insertions=1)
                self.assertEqual(store2.get_write_plan(plan2["plan_fingerprint"])["state"], "blocked")
            finally:
                store2.close()
                directory2.cleanup()
        finally:
            store.close()
            directory.cleanup()

    def test_multiple_create_matches_and_lease_are_safe_failures(self):
        directory, store, manifest = self._ready(1, thread_number="900000509")
        try:
            adapter = FakePlaylistAdapter()
            adapter.create_errors = [WriterTransientError("ambiguous", ambiguous=True)]
            adapter.playlist_matches = [{"id": "one", "privacy_status": "private"}, {"id": "two", "privacy_status": "private"}]
            writer = QuotaAwarePlaylistWriter(store, adapter, worker_id="test", clock=lambda: NOW)
            plan = writer.prepare(manifest["fingerprint"], "UC-write", "UC-write")
            writer.approve(plan["plan_fingerprint"], plan["plan_fingerprint"])
            with self.assertRaises(WriterBlockedError):
                writer.run_chunk(plan["plan_fingerprint"], max_insertions=1)
            self.assertEqual(store.get_write_plan(plan["plan_fingerprint"])["state"], "blocked")

            store2 = ManifestStore(Path(directory.name) / "other.sqlite3")
            store2.close()
        finally:
            store.close()
            directory.cleanup()

    def test_terminal_unavailable_is_retained_as_skipped(self):
        directory, store, manifest = self._ready(1, thread_number="900000510")
        try:
            adapter = FakePlaylistAdapter()
            adapter.insert_errors = [WriterTerminalError("gone", reason="videoNotFound", unavailable=True)]
            writer = QuotaAwarePlaylistWriter(store, adapter, worker_id="test", clock=lambda: NOW)
            plan = writer.prepare(manifest["fingerprint"], "UC-write", "UC-write")
            writer.approve(plan["plan_fingerprint"], plan["plan_fingerprint"])
            result = writer.run_chunk(plan["plan_fingerprint"], max_insertions=1)
            self.assertEqual(result["state"], "completed")
            self.assertEqual(result["items"][0]["state"], "skipped")
            self.assertEqual(result["items"][0]["reason"], "videoNotFound")
        finally:
            store.close()
            directory.cleanup()

    def test_lease_rejects_second_worker_without_network(self):
        directory, store, manifest = self._ready(1, thread_number="900000511")
        try:
            adapter = FakePlaylistAdapter()
            writer = QuotaAwarePlaylistWriter(store, adapter, worker_id="worker-a", clock=lambda: NOW)
            plan = writer.prepare(manifest["fingerprint"], "UC-write", "UC-write")
            writer.approve(plan["plan_fingerprint"], plan["plan_fingerprint"])
            store.acquire_write_lease(plan["plan_fingerprint"], "worker-b", now="2026-09-19T17:00:00Z", leased_until="2026-09-19T18:00:00Z")
            with self.assertRaises(WriteLeaseError):
                writer.run_chunk(plan["plan_fingerprint"], max_insertions=1)
            self.assertEqual(adapter.calls, [])
        finally:
            store.close()
            directory.cleanup()


if __name__ == "__main__":
    unittest.main()
