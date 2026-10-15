import copy
import sqlite3
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
import unittest

from desuarchive_playlists.manifest import build_manifest
from desuarchive_playlists.storage import (
    ApprovalConfirmationError,
    ManifestConflictError,
    ManifestStore,
    MigrationError,
    StorageError,
)


def make_manifest(*, extracted_at="2026-01-01T00:00:00Z", thread_number="900000001"):
    return build_manifest(
        thread_number=thread_number,
        subject="/fixture/",
        source_url=f"https://desuarchive.org/mu/thread/{thread_number}/",
        extracted_at=extracted_at,
        extractor_version="1.0.0",
        post_order=[thread_number],
        youtube=[],
        export_only=[],
        rejected=[],
        playlist_title="/fixture/",
    )


class ManifestStoreTests(unittest.TestCase):
    def test_store_accepts_immutable_manifest_and_idempotent_duplicate(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite3"
            store = ManifestStore(path)
            try:
                manifest = make_manifest()
                first = store.accept_manifest(manifest)
                duplicate = store.accept_manifest(copy.deepcopy(manifest))
                self.assertFalse(first.duplicate)
                self.assertTrue(duplicate.duplicate)
                self.assertEqual(first.fingerprint, manifest["fingerprint"])
                stored = store.get_manifest(manifest["fingerprint"])
                self.assertEqual(stored, manifest)
                stored["subject"] = "mutated outside storage"
                self.assertEqual(store.get_manifest(manifest["fingerprint"])["subject"], "/fixture/")
                self.assertEqual(len(store.list_manifests()), 1)
                self.assertGreaterEqual(len(store.list_audit_events()), 2)
            finally:
                store.close()

    def test_one_thread_cannot_accept_two_different_frozen_manifests(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ManifestStore(Path(directory) / "state.sqlite3")
            try:
                store.accept_manifest(make_manifest())
                with self.assertRaises(ManifestConflictError):
                    store.accept_manifest(make_manifest(extracted_at="2026-01-02T00:00:00Z"))
            finally:
                store.close()

    def test_concurrent_replays_are_one_insert_and_remaining_duplicates(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ManifestStore(Path(directory) / "state.sqlite3")
            manifest = make_manifest()
            try:
                with ThreadPoolExecutor(max_workers=8) as executor:
                    results = list(executor.map(lambda _: store.accept_manifest(manifest), range(16)))
                self.assertEqual(sum(not result.duplicate for result in results), 1)
                self.assertEqual(sum(result.duplicate for result in results), 15)
                self.assertEqual(len(store.list_manifests()), 1)
            finally:
                store.close()

    def test_migrations_are_recorded_with_checksums_and_tampering_blocks_open(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite3"
            store = ManifestStore(path)
            store.close()
            with sqlite3.connect(path) as connection:
                connection.execute("UPDATE schema_migrations SET checksum = 'tampered'")
            connection.close()
            with self.assertRaises(MigrationError):
                ManifestStore(path)

    def test_concurrent_first_open_applies_migrations_once(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite3"

            def open_and_close(_index):
                store = ManifestStore(path)
                store.close()
                return True

            with ThreadPoolExecutor(max_workers=8) as executor:
                self.assertEqual(sum(executor.map(open_and_close, range(16))), 16)

    def test_state_database_is_private(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite3"
            store = ManifestStore(path)
            store.close()
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_store_rejects_manifest_outside_exact_intake_source_route(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ManifestStore(Path(directory) / "state.sqlite3")
            try:
                manifest = make_manifest()
                manifest["source_url"] = "https://www.desuarchive.org/mu/thread/900000001/"
                from desuarchive_playlists.manifest import fingerprint_manifest
                manifest["fingerprint"] = fingerprint_manifest(manifest)
                with self.assertRaises(StorageError):
                    store.accept_manifest(manifest)
            finally:
                store.close()

    def test_v1_database_migrates_to_local_approval_table_without_changing_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite3"
            manifest = make_manifest()
            from desuarchive_playlists.storage import MIGRATIONS

            with sqlite3.connect(path) as connection:
                for statement in MIGRATIONS[0].sql.split(";"):
                    if statement.strip():
                        connection.execute(statement)
                connection.execute(
                    "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, checksum TEXT NOT NULL, applied_at TEXT NOT NULL)"
                )
                connection.execute(
                    "INSERT INTO schema_migrations (version, name, checksum, applied_at) VALUES (?, ?, ?, ?)",
                    (1, MIGRATIONS[0].name, MIGRATIONS[0].checksum, "2026-01-01T00:00:00Z"),
                )
                from desuarchive_playlists.manifest import canonical_json

                connection.execute(
                    "INSERT INTO manifests (fingerprint, thread_number, canonical_json, received_at, approval_state, complete) VALUES (?, ?, ?, ?, 'unapproved', 1)",
                    (manifest["fingerprint"], manifest["thread_number"], canonical_json(manifest), "2026-01-01T00:00:00Z"),
                )
            connection.close()
            os.chmod(path, 0o600)

            with ManifestStore(path) as store:
                self.assertEqual(store.get_canonical_json(manifest["fingerprint"]), canonical_json(manifest))
                tables = {
                    row[0]
                    for row in store.connection.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    )
                }
                self.assertIn("manifest_approvals", tables)
                versions = [row[0] for row in store.connection.execute("SELECT version FROM schema_migrations ORDER BY version")]
                self.assertEqual(versions, [1, 2, 3, 4, 5])

    def test_real_v2_database_migrates_to_v3_without_losing_approved_slice4_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite3"
            manifest = make_manifest(thread_number="900000024")
            with ManifestStore(path) as store:
                store.accept_manifest(manifest)
                approved = store.approve_manifest(manifest["fingerprint"], manifest["fingerprint"])
                self.assertEqual(approved.state, "approved")
            with sqlite3.connect(path) as connection:
                connection.execute("PRAGMA foreign_keys = OFF")
                for table in (
                    "youtube_channel_approvals",
                    "youtube_selected_channel",
                    "youtube_channels",
                    "youtube_video_validations",
                    "youtube_api_journal",
                    "youtube_data_retention",
                    "oauth_metadata",
                ):
                    connection.execute(f"DROP TABLE {table}")
                connection.execute("DELETE FROM schema_migrations WHERE version = 3")
            connection.close()
            with ManifestStore(path) as store:
                self.assertEqual(store.get_approval_state(manifest["fingerprint"]), "approved")
                self.assertEqual(store.get_review(manifest["fingerprint"])["fingerprint"], manifest["fingerprint"])
                self.assertEqual(
                    [row[0] for row in store.connection.execute("SELECT version FROM schema_migrations ORDER BY version")],
                    [1, 2, 3, 4, 5],
                )

    def test_review_approval_cancellation_lifecycle_is_local_and_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite3"
            manifest = make_manifest()
            with ManifestStore(path) as store:
                store.accept_manifest(manifest)
                original = store.get_canonical_json(manifest["fingerprint"])
                self.assertEqual(store.get_approval_state(manifest["fingerprint"]), "unapproved")
                audit_before = store.list_audit_events()
                approval_rows_before = store.connection.execute(
                    "SELECT fingerprint, review_json, state, scope FROM manifest_approvals"
                ).fetchall()
                database_before = path.read_bytes()
                review = store.review_manifest(manifest["fingerprint"])
                self.assertEqual(review["fingerprint"], manifest["fingerprint"])
                self.assertEqual(store.list_audit_events(), audit_before)
                self.assertEqual(
                    store.connection.execute(
                        "SELECT fingerprint, review_json, state, scope FROM manifest_approvals"
                    ).fetchall(),
                    approval_rows_before,
                )
                self.assertEqual(path.read_bytes(), database_before)
                self.assertEqual(store.get_approval(manifest["fingerprint"]).state, "unapproved")
                with self.assertRaises(ApprovalConfirmationError):
                    store.approve_manifest(manifest["fingerprint"], "sha256:" + "0" * 64)
                approved = store.approve_manifest(manifest["fingerprint"], manifest["fingerprint"])
                self.assertEqual(approved.state, "approved")
                self.assertFalse(approved.write_eligible)
                self.assertEqual(store.approve_manifest(manifest["fingerprint"], manifest["fingerprint"]).state, "approved")
                cancelled = store.cancel_manifest(manifest["fingerprint"], manifest["fingerprint"])
                self.assertEqual(cancelled.state, "cancelled")
                self.assertEqual(store.cancel_manifest(manifest["fingerprint"], manifest["fingerprint"]).state, "cancelled")
                # Approval itself is a fresh review/display/decision and can
                # move a previously cancelled local approval back to approved.
                self.assertEqual(
                    store.approve_manifest(manifest["fingerprint"], manifest["fingerprint"]).state,
                    "approved",
                )
                store.review_manifest(manifest["fingerprint"])
                self.assertEqual(store.get_approval_state(manifest["fingerprint"]), "approved")
                self.assertEqual(store.get_canonical_json(manifest["fingerprint"]), original)

                events = [event["event_type"] for event in store.list_audit_events()]
                self.assertEqual(events.count("manifest_reviewed"), 0)
                self.assertEqual(events.count("manifest_approved"), 2)
                self.assertEqual(events.count("manifest_cancelled"), 1)

    def test_approval_is_bound_to_fingerprint_and_review_json(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ManifestStore(Path(directory) / "state.sqlite3")
            first = make_manifest(thread_number="900000021")
            second = make_manifest(thread_number="900000022")
            try:
                store.accept_manifest(first)
                store.accept_manifest(second)
                store.review_manifest(first["fingerprint"])
                with self.assertRaises(ApprovalConfirmationError):
                    store.approve_manifest(second["fingerprint"], first["fingerprint"])
                store.approve_manifest(first["fingerprint"], first["fingerprint"])
                with store.connection:
                    store.connection.execute(
                        "UPDATE manifest_approvals SET review_json = ? WHERE fingerprint = ?",
                        ('{"fingerprint":"' + second["fingerprint"] + '"}', first["fingerprint"]),
                    )
                with self.assertRaises(StorageError):
                    store.approve_manifest(first["fingerprint"], first["fingerprint"])
            finally:
                store.close()

    def test_concurrent_review_and_approval_replays_have_one_state_change_each(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite3"
            manifest = make_manifest(thread_number="900000023")
            seed = ManifestStore(path)
            seed.accept_manifest(manifest)
            seed.close()

            def review_once(_index):
                store = ManifestStore(path)
                try:
                    return store.review_manifest(manifest["fingerprint"])
                finally:
                    store.close()

            with ThreadPoolExecutor(max_workers=8) as executor:
                reviews = list(executor.map(review_once, range(16)))
            self.assertEqual({review["fingerprint"] for review in reviews}, {manifest["fingerprint"]})

            def approve_once(_index):
                store = ManifestStore(path)
                try:
                    return store.approve_manifest(manifest["fingerprint"], manifest["fingerprint"]).state
                finally:
                    store.close()

            with ThreadPoolExecutor(max_workers=8) as executor:
                states = list(executor.map(approve_once, range(16)))
            self.assertEqual(set(states), {"approved"})
            with ManifestStore(path) as store:
                self.assertEqual(
                    [event["event_type"] for event in store.list_audit_events()].count("manifest_reviewed"),
                    0,
                )
                self.assertEqual(
                    [event["event_type"] for event in store.list_audit_events()].count("manifest_approved"),
                    1,
                )


if __name__ == "__main__":
    unittest.main()
