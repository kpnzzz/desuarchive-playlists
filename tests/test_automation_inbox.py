import concurrent.futures
import http.client
import json
import os
from pathlib import Path
import socket
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

from desuarchive_playlists.automation_inbox import ManifestInbox
from desuarchive_playlists.http_server import CompanionHTTPServer, MANIFESTS_PATH
from desuarchive_playlists.intake import IntakeValidationError, MAX_MANIFEST_BYTES
from desuarchive_playlists.pairing import Pairing
from desuarchive_playlists.storage import ManifestStore
from tests.test_storage import make_manifest


class InboxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "inbox"
        self.inbox = ManifestInbox(self.path)
        self.manifest = make_manifest()
        self.name = self.manifest["fingerprint"][7:] + ".json"

    def test_write_replay_permissions_and_scan(self):
        self.inbox.write(self.manifest)
        self.inbox.write(self.manifest)
        self.assertEqual(list(self.inbox.scan()), [self.manifest])
        self.assertEqual([p.name for p in self.path.iterdir()], [self.name])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.path / self.name).stat().st_mode), 0o600)

    def test_concurrent_replays_are_safe(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(self.inbox.write, [self.manifest] * 16))
        self.assertEqual(list(self.inbox.scan()), [self.manifest])
        self.assertEqual(len(list(self.path.iterdir())), 1)

    def test_invalid_and_incomplete_manifest_rejected(self):
        self.manifest["subject"] = "tampered"
        with self.assertRaises(IntakeValidationError):
            self.inbox.write(self.manifest)
        self.assertFalse(self.path.exists())

    def test_conflicting_corrupt_file_is_never_overwritten(self):
        self.path.mkdir(mode=0o700)
        target = self.path / self.name
        target.write_text('broken')
        with self.assertRaises((OSError, IntakeValidationError)):
            self.inbox.write(self.manifest)
        self.assertEqual(target.read_text(), 'broken')
        self.assertEqual(list(self.path.iterdir()), [target])

    def test_scan_skips_corrupt_oversized_symlink_and_fifo(self):
        self.inbox.write(self.manifest)
        (self.path / ("a" * 64 + ".json")).write_text("no")
        (self.path / ("b" * 64 + ".json")).write_bytes(b"x" * (MAX_MANIFEST_BYTES + 1))
        (self.path / ("c" * 64 + ".json")).symlink_to(self.path / self.name)
        os.mkfifo(self.path / ("d" * 64 + ".json"))
        (self.path / ("e" * 64 + ".json")).write_text("[" * 2000 + "]" * 2000)
        with self.assertLogs("desuarchive_playlists.automation_inbox", level="WARNING") as logs:
            self.assertEqual(list(self.inbox.scan()), [self.manifest])
        self.assertEqual(len(logs.output), 5)

    def test_symlink_directory_and_destination_are_rejected(self):
        other = Path(self.temp.name) / "other"
        other.mkdir()
        self.path.symlink_to(other, target_is_directory=True)
        with self.assertRaises(OSError):
            self.inbox.write(self.manifest)
        self.path.unlink()
        self.path.mkdir(mode=0o700)
        outside = other / "outside"
        outside.write_text("untouched")
        (self.path / self.name).symlink_to(outside)
        with self.assertRaises(OSError):
            self.inbox.write(self.manifest)
        self.assertEqual(outside.read_text(), "untouched")

    def test_existing_directory_permissions_are_preserved(self):
        self.path.mkdir(mode=0o755)
        self.path.chmod(0o755)
        with self.assertRaises(PermissionError):
            self.inbox.initialize()
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o755)

    def test_replay_repairs_after_directory_sync_failure(self):
        real_fsync = os.fsync
        def fail_final(fd):
            # After publication, leave the durable file in place but fail the response.
            if self.path.exists() and (self.path / self.name).exists():
                raise OSError("sync failed")
            real_fsync(fd)
        with patch("desuarchive_playlists.automation_inbox.os.fsync", side_effect=fail_final):
            with self.assertRaises(OSError):
                self.inbox.write(self.manifest)
        self.inbox.write(self.manifest)
        self.assertEqual(list(self.inbox.scan()), [self.manifest])


class HTTPInboxTests(unittest.TestCase):
    def test_same_thread_recapture_is_acknowledged_without_a_new_receipt(self):
        with tempfile.TemporaryDirectory() as temp:
            store = ManifestStore(Path(temp) / "state.sqlite3")
            self.addCleanup(store.close)
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            pairing = Pairing.generate(endpoint=f"http://127.0.0.1:{port}", extension_origin="moz-extension://example")
            inbox = ManifestInbox(Path(temp) / "inbox")
            server = CompanionHTTPServer(("127.0.0.1", port), store, pairing, inbox=inbox)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 5)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

            def post(manifest):
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                connection.request("POST", MANIFESTS_PATH, body=json.dumps(manifest), headers={
                    "Origin": pairing.extension_origin,
                    "Authorization": f"Bearer {pairing.secret}",
                    "Content-Type": "application/json",
                })
                response = connection.getresponse()
                result = response.status, json.loads(response.read()), response.getheader("Access-Control-Allow-Origin")
                connection.close()
                return result

            first = make_manifest()
            recapture = make_manifest(extracted_at="2026-01-02T00:00:00Z")
            other = make_manifest(thread_number="900000002")
            self.assertNotEqual(first["fingerprint"], recapture["fingerprint"])
            self.assertEqual(post(first)[0], 201)
            status, body, origin = post(recapture)
            self.assertEqual(status, 200)
            self.assertEqual(origin, pairing.extension_origin)
            self.assertEqual(body, {
                "status": "duplicate",
                "fingerprint": recapture["fingerprint"],
                "thread_number": recapture["thread_number"],
                "reason": "thread_already_exported",
            })
            self.assertEqual(post(other)[0], 201)
            self.assertEqual(store.get_manifest(first["fingerprint"]), first)
            self.assertCountEqual(store.list_manifests(), [first, other])
            self.assertCountEqual(list(inbox.scan()), [first, other])
            self.assertEqual(len(list(inbox.path.iterdir())), 2)
            server.inbox = None
            status, body, _ = post(recapture)
            self.assertEqual((status, body), (409, {"error": "thread_already_frozen"}))

    def test_receipt_failure_then_duplicate_replay_repairs(self):
        with tempfile.TemporaryDirectory() as temp:
            store = ManifestStore(Path(temp) / "state.sqlite3")
            self.addCleanup(store.close)
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            pairing = Pairing.generate(endpoint=f"http://127.0.0.1:{port}", extension_origin="moz-extension://example")
            inbox = ManifestInbox(Path(temp) / "inbox")
            server = CompanionHTTPServer(("127.0.0.1", port), store, pairing, inbox=inbox)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 5)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            manifest = make_manifest()
            def post():
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                connection.request("POST", MANIFESTS_PATH, body=json.dumps(manifest), headers={
                    "Origin": pairing.extension_origin,
                    "Authorization": f"Bearer {pairing.secret}",
                    "Content-Type": "application/json",
                })
                response = connection.getresponse()
                result = response.status, json.loads(response.read())
                connection.close()
                return result
            with patch.object(inbox, "write", side_effect=OSError("failure")):
                status, body = post()
            self.assertEqual((status, body), (500, {"error": "storage_error"}))
            self.assertEqual(store.get_manifest(manifest["fingerprint"]), manifest)
            self.assertEqual(list(inbox.scan()), [])
            status, body = post()
            self.assertEqual(status, 200)
            self.assertEqual(body["status"], "duplicate")
            self.assertEqual(list(inbox.scan()), [manifest])


if __name__ == "__main__":
    unittest.main()
