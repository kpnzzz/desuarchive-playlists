import base64
import http.client
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from desuarchive_playlists import automation_app, cli
from desuarchive_playlists.automation_inbox import ManifestInbox
from desuarchive_playlists.http_server import MANIFESTS_PATH
from desuarchive_playlists.pairing import Pairing, write_pairing
from desuarchive_playlists.storage import ManifestStore, StorageError
from tests.test_storage import make_manifest


def _free_ports():
    # Hold both reservations until they have distinct assigned ports.
    with socket.socket() as first, socket.socket() as second:
        first.bind(("127.0.0.1", 0))
        second.bind(("127.0.0.1", 0))
        return first.getsockname()[1], second.getsockname()[1]


def _request(port, method, path, *, body=None, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


class LocalAppIntegrationTests(unittest.TestCase):
    def test_cli_disabled_intake_dashboard_and_singleton(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            database = root / "state.sqlite3"
            pairing_file = root / "pairing.json"
            inbox_dir = root / "inbox"
            intake_port, dashboard_port = _free_ports()
            pairing = Pairing.generate(
                endpoint=f"http://127.0.0.1:{intake_port}",
                extension_origin="moz-extension://test-local-app",
            )
            write_pairing(pairing_file, pairing)
            stop = threading.Event()
            results = []
            failures = []
            forbidden = []
            run_app = automation_app.run_local_app
            real_connect = socket.socket.connect

            def guarded_connect(sock, address):
                if not isinstance(address, tuple) or address[0] != "127.0.0.1":
                    forbidden.append("outbound connection")
                    raise AssertionError("only IPv4 loopback connections are allowed")
                return real_connect(sock, address)

            def forbidden_oauth(*args, **kwargs):
                forbidden.append("OAuth or keyring access")
                raise AssertionError("write-disabled startup must not access OAuth or keyring")

            def run_with_stop(**kwargs):
                return run_app(**kwargs, stop=stop)

            def run_cli():
                try:
                    results.append(cli.main([
                        "local-app", "--database", str(database),
                        "--pairing-file", str(pairing_file),
                        "--inbox", str(inbox_dir),
                        "--dashboard-port", str(dashboard_port),
                        "--poll-seconds", "0.1",
                    ]))
                except BaseException as exc:
                    failures.append(exc)

            with patch.object(automation_app, "run_local_app", side_effect=run_with_stop), \
                    patch.object(socket.socket, "connect", new=guarded_connect), \
                    patch("desuarchive_playlists.oauth.DesktopOAuth.authorized_session", side_effect=forbidden_oauth), \
                    patch("desuarchive_playlists.oauth.TokenStore._get_backend", side_effect=forbidden_oauth):
                thread = threading.Thread(target=run_cli, daemon=True)
                thread.start()
                try:
                    password_file = root / "dashboard-password"
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        if failures or not thread.is_alive():
                            self.fail(f"local app exited during startup: {failures!r}")
                        try:
                            token = password_file.read_text(encoding="utf-8").strip()
                            authorization = "Basic " + base64.b64encode(f"local:{token}".encode()).decode()
                            status, page = _request(dashboard_port, "GET", "/", headers={"Authorization": authorization})
                            if status == 200:
                                break
                        except (OSError, http.client.HTTPException):
                            pass
                        time.sleep(0.05)
                    else:
                        self.fail("authenticated dashboard did not start")
                    self.assertIn(b"Playlist companion", page)
                    self.assertEqual(_request(dashboard_port, "GET", "/api/status")[0], 401)
                    dashboard_headers = {"Authorization": authorization}
                    deadline = time.monotonic() + 5
                    while True:
                        status, data = _request(dashboard_port, "GET", "/api/status", headers=dashboard_headers)
                        self.assertEqual(status, 200)
                        snapshot = json.loads(data)
                        if snapshot["state"] == "disabled":
                            break
                        if time.monotonic() >= deadline:
                            self.fail("worker did not report disabled state")
                        time.sleep(0.05)
                    self.assertFalse(snapshot["writes_enabled"])
                    self.assertFalse(snapshot["paused"])
                    self.assertEqual(snapshot["waiting_distinct_videos"], 0)

                    manifest = make_manifest()
                    status, data = _request(intake_port, "POST", MANIFESTS_PATH,
                        body=json.dumps(manifest), headers={
                            "Origin": pairing.extension_origin,
                            "Authorization": f"Bearer {pairing.secret}",
                            "Content-Type": "application/json",
                        })
                    self.assertEqual(status, 201)
                    self.assertEqual(json.loads(data)["status"], "accepted")
                    self.assertEqual(list(ManifestInbox(inbox_dir).scan()), [manifest])
                    with self.assertRaisesRegex(StorageError, "another local-app"):
                        with automation_app._single_worker(database):
                            pass
                    status, data = _request(dashboard_port, "GET", "/api/status", headers=dashboard_headers)
                    self.assertEqual(status, 200)
                    self.assertFalse(json.loads(data)["writes_enabled"])
                finally:
                    stop.set()
                    thread.join(timeout=5)
                self.assertFalse(thread.is_alive(), "local app did not stop")
                self.assertEqual(failures, [])
                self.assertEqual(results, [0])
                self.assertEqual(forbidden, [])
                with automation_app._single_worker(database):
                    pass
                with ManifestStore(database) as store:
                    self.assertEqual(store.get_manifest(manifest["fingerprint"]), manifest)
                for port in (intake_port, dashboard_port):
                    with self.assertRaises(OSError):
                        _request(port, "GET", "/")


if __name__ == "__main__":
    unittest.main()
