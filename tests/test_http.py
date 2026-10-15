import http.client
import json
from pathlib import Path
import socket
import tempfile
import threading
import unittest

from desuarchive_playlists.http_server import (
    INTAKE_PATH,
    MANIFESTS_PATH,
    CompanionHTTPServer,
)
from desuarchive_playlists.pairing import Pairing
from desuarchive_playlists.storage import ManifestStore
from tests.test_storage import make_manifest


class CompanionHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.store = ManifestStore(Path(cls.directory.name) / "state.sqlite3")
        # Reserve a port before constructing the strict endpoint pairing.
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        cls.port = probe.getsockname()[1]
        probe.close()
        cls.origin = "moz-extension://example-extension"
        cls.pairing = Pairing.generate(
            endpoint=f"http://127.0.0.1:{cls.port}",
            extension_origin=cls.origin,
        )
        cls.server = CompanionHTTPServer(("127.0.0.1", cls.port), cls.store, cls.pairing)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.store.close()
        cls.directory.cleanup()

    def request(self, method="POST", path=INTAKE_PATH, *, manifest=None, headers=None, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        default_headers = {
            "Origin": self.origin,
            "X-Desuarchive-Pairing-Version": "1",
            "X-Desuarchive-Pairing-Secret": self.pairing.secret,
            "Content-Type": "application/json",
        }
        default_headers.update(headers or {})
        for key in [key for key, value in default_headers.items() if value is None]:
            del default_headers[key]
        if body is None and manifest is not None:
            body = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
        connection.request(method, path, body=body, headers=default_headers)
        response = connection.getresponse()
        response_body = response.read()
        connection.close()
        parsed = json.loads(response_body) if response_body else None
        return response, parsed

    def test_accepts_once_and_replays_idempotently(self):
        manifest = make_manifest()
        response, body = self.request(manifest=manifest)
        self.assertEqual(response.status, 201)
        self.assertEqual(body["status"], "accepted")
        self.assertEqual(body["fingerprint"], manifest["fingerprint"])
        response, body = self.request(manifest=manifest)
        self.assertEqual(response.status, 200)
        self.assertEqual(body["status"], "duplicate")

    def test_accepts_version_one_bearer_auth_without_legacy_headers(self):
        manifest = make_manifest(thread_number="900000010")
        response, body = self.request(
            manifest=manifest,
            headers={
                "X-Desuarchive-Pairing-Version": None,
                "X-Desuarchive-Pairing-Secret": None,
                "Authorization": f"Bearer {self.pairing.secret}",
            },
        )
        self.assertEqual(response.status, 201)
        self.assertEqual(body["fingerprint"], manifest["fingerprint"])
        response, body = self.request(
            manifest=make_manifest(thread_number="900000011"),
            headers={
                "X-Desuarchive-Pairing-Version": None,
                "X-Desuarchive-Pairing-Secret": None,
                "Authorization": f"Basic {self.pairing.secret}",
            },
        )
        self.assertEqual(response.status, 401)
        self.assertNotIn(self.pairing.secret, json.dumps(body))

    def test_exact_endpoint_and_security_headers_are_enforced(self):
        manifest = make_manifest(thread_number="900000002")
        for path in (INTAKE_PATH + "/", INTAKE_PATH + "?x=1", "/v1/other"):
            with self.subTest(path=path):
                response, _ = self.request(path=path, manifest=manifest)
                self.assertEqual(response.status, 404)
        for headers in (
            {"Origin": "moz-extension://other"},
            {"X-Desuarchive-Pairing-Version": "2"},
            {"X-Desuarchive-Pairing-Secret": self.pairing.secret + "x"},
            {"Host": f"localhost:{self.port}"},
        ):
            with self.subTest(headers=headers):
                response, _ = self.request(manifest=manifest, headers=headers)
                self.assertIn(response.status, {401, 403})

    def test_manifest_route_is_literal_and_legacy_intake_is_not_an_alias(self):
        self.assertEqual(MANIFESTS_PATH, "/v1/manifests")
        self.assertEqual(INTAKE_PATH, MANIFESTS_PATH)
        response, body = self.request(path="/v1/intake", manifest=make_manifest(thread_number="900000006"))
        self.assertEqual(response.status, 404)
        self.assertEqual(body, {"error": "not_found"})
        self.assertIsNone(response.getheader("Location"))
        self.assertEqual(response.getheader("Cache-Control"), "no-store")

    def test_methods_and_routes_are_exact(self):
        response, _ = self.request(method="GET", path=INTAKE_PATH)
        self.assertEqual(response.status, 405)
        response, _ = self.request(method="GET", path="/v1/other")
        self.assertEqual(response.status, 404)
        response, body = self.request(method="HEAD", path=INTAKE_PATH)
        self.assertEqual(response.status, 405)
        self.assertIsNone(body)
        response, body = self.request(method="DELETE", path=INTAKE_PATH)
        self.assertEqual(response.status, 501)
        self.assertEqual(body, {"error": "not_implemented"})
        self.assertEqual(response.getheader("Cache-Control"), "no-store")

    def test_preflight_is_exact_and_cors_is_not_wildcard(self):
        response, _ = self.request(
            method="OPTIONS",
            headers={
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,x-desuarchive-pairing-version,x-desuarchive-pairing-secret",
            },
        )
        self.assertEqual(response.status, 204)
        self.assertEqual(response.getheader("Access-Control-Allow-Origin"), self.origin)
        self.assertNotEqual(response.getheader("Access-Control-Allow-Origin"), "*")

        response, _ = self.request(
            method="OPTIONS",
            headers={
                "X-Desuarchive-Pairing-Version": None,
                "X-Desuarchive-Pairing-Secret": None,
                "Authorization": None,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,authorization",
            },
        )
        self.assertEqual(response.status, 204)
        self.assertEqual(response.getheader("Access-Control-Allow-Headers"), "authorization, content-type")

    def test_body_size_content_type_and_manifest_errors_are_rejected(self):
        response, _ = self.request(
            manifest=make_manifest(thread_number="900000003"),
            headers={"Content-Type": "text/plain"},
        )
        self.assertEqual(response.status, 415)
        response, _ = self.request(
            manifest=make_manifest(thread_number="900000004"),
            body=b"{not-json",
        )
        self.assertEqual(response.status, 400)

        response, body = self.request(
            manifest=make_manifest(thread_number="900000007"),
            headers={"Content-Encoding": "gzip"},
        )
        self.assertEqual(response.status, 415)
        self.assertEqual(body, {"error": "content_encoding_not_supported"})
        self.assertNotIn("900000007", json.dumps(body))

    def test_body_framing_and_duplicate_content_headers_fail_closed(self):
        def raw_request(*headers):
            connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            connection.putrequest("POST", MANIFESTS_PATH, skip_host=True, skip_accept_encoding=True)
            connection.putheader("Host", f"127.0.0.1:{self.port}")
            connection.putheader("Origin", self.origin)
            connection.putheader("X-Desuarchive-Pairing-Version", "1")
            connection.putheader("X-Desuarchive-Pairing-Secret", self.pairing.secret)
            for name, value in headers:
                connection.putheader(name, value)
            connection.endheaders()
            response = connection.getresponse()
            body = response.read()
            connection.close()
            return response, json.loads(body)

        response, body = raw_request(("Content-Type", "application/json"))
        self.assertEqual(response.status, 400)
        self.assertEqual(body["error"], "content_length_required")
        response, body = raw_request(
            ("Content-Type", "application/json"),
            ("Content-Length", "0"),
            ("Transfer-Encoding", "chunked"),
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(body["error"], "transfer_encoding_not_supported")
        response, body = raw_request(
            ("Content-Type", "application/json"),
            ("Content-Type", "application/json"),
            ("Content-Length", "0"),
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(body["error"], "content_type_required")

    def test_replies_are_not_wildcard_cors_and_are_not_redirects(self):
        response, _ = self.request(
            path="/v1/manifests/",
            manifest=make_manifest(thread_number="900000008"),
        )
        self.assertEqual(response.status, 404)
        self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
        self.assertIsNone(response.getheader("Location"))
        self.assertEqual(response.getheader("Cache-Control"), "no-store")

    def test_server_rejects_nonliteral_bind_host(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        pairing = Pairing.generate(
            endpoint=f"http://127.0.0.1:{port}",
            extension_origin=self.origin,
        )
        with self.assertRaises(ValueError):
            CompanionHTTPServer(("localhost", port), self.store, pairing)

    def test_rejected_responses_do_not_echo_pairing_secret(self):
        response, body = self.request(
            manifest=make_manifest(thread_number="900000005"),
            headers={"X-Desuarchive-Pairing-Secret": "wrong"},
        )
        self.assertEqual(response.status, 401)
        self.assertNotIn(self.pairing.secret, json.dumps(body))


if __name__ == "__main__":
    unittest.main()
