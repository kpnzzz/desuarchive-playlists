import json
import os
from pathlib import Path
import stat
import tempfile
import unittest

from desuarchive_playlists.pairing import (
    PAIRING_VERSION,
    Pairing,
    PairingError,
    read_pairing,
    write_pairing,
)


class PairingTests(unittest.TestCase):
    def test_generated_pairing_is_versioned_and_strictly_loopback(self):
        pairing = Pairing.generate(
            endpoint="http://127.0.0.1:8765",
            extension_origin="moz-extension://example-extension",
        )
        self.assertEqual(pairing.version, PAIRING_VERSION)
        self.assertEqual(pairing.to_dict().keys(), {"version", "endpoint", "extension_origin", "secret"})
        self.assertEqual(len(pairing.secret), 43)
        self.assertNotIn(pairing.secret, repr(pairing))
        self.assertEqual(
            pairing.validate_request(
                version_header="1",
                secret_header=pairing.secret,
                origin="moz-extension://example-extension",
            ),
            True,
        )

    def test_pairing_rejects_non_exact_loopback_endpoints_and_origins(self):
        for endpoint in (
            "http://localhost:8765",
            "http://127.0.0.1.evil.example:8765",
            "http://127.0.0.1:8765/",
            "http://127.0.0.1:08765",
            "HTTP://127.0.0.1:8765",
            "https://127.0.0.1:8765",
            "http://127.0.0.1:0",
            "http://user:pass@127.0.0.1:8765",
        ):
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(PairingError):
                    Pairing.generate(endpoint=endpoint, extension_origin="moz-extension://example")
        for origin in (
            "https://example.com",
            "moz-extension://",
            "moz-extension://example/path",
            "moz-extension://example?query",
            "moz-extension://*",
            "MOZ-EXTENSION://example",
        ):
            with self.subTest(origin=origin):
                with self.assertRaises(PairingError):
                    Pairing.generate(endpoint="http://127.0.0.1:8765", extension_origin=origin)
        with self.assertRaises(PairingError):
            Pairing(
                version=1.0,
                endpoint="http://127.0.0.1:8765",
                extension_origin="moz-extension://example",
                secret="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmno_12"[:43],
            )

    def test_request_validation_is_version_and_origin_exact(self):
        pairing = Pairing.generate(
            endpoint="http://127.0.0.1:8765",
            extension_origin="moz-extension://example-extension",
        )
        for version, secret, origin in (
            ("2", pairing.secret, pairing.extension_origin),
            ("1", pairing.secret + "x", pairing.extension_origin),
            ("1", pairing.secret, "moz-extension://other-extension"),
            ("1", pairing.secret, "moz-extension://example-extension/"),
        ):
            with self.subTest(version=version, origin=origin):
                self.assertFalse(pairing.validate_request(version, secret, origin))

    def test_pairing_file_is_atomic_private_and_strictly_round_trips(self):
        pairing = Pairing.generate(
            endpoint="http://127.0.0.1:8765",
            extension_origin="moz-extension://example-extension",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pairing.json"
            write_pairing(path, pairing)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(read_pairing(path), pairing)
            raw = json.loads(path.read_text(encoding="utf-8"))
            raw["unexpected"] = True
            path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaises(PairingError):
                read_pairing(path)

            path.write_text(
                '{"version":1,"version":1,"endpoint":"http://127.0.0.1:8765",'
                '"extension_origin":"moz-extension://example-extension",'
                f'"secret":"{pairing.secret}"}}',
                encoding="utf-8",
            )
            with self.assertRaises(PairingError):
                read_pairing(path)

    def test_pairing_file_rejects_existing_group_or_world_permissions(self):
        pairing = Pairing.generate(
            endpoint="http://127.0.0.1:8765",
            extension_origin="moz-extension://example-extension",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pairing.json"
            path.write_text(json.dumps(pairing.to_dict()), encoding="utf-8")
            os.chmod(path, 0o644)
            with self.assertRaises(PairingError):
                read_pairing(path)

    def test_pairing_file_requires_private_parent_directory(self):
        pairing = Pairing.generate(
            endpoint="http://127.0.0.1:8765",
            extension_origin="moz-extension://example-extension",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "pairing.json"
            os.chmod(root, 0o755)
            with self.assertRaises(PairingError):
                write_pairing(path, pairing)


if __name__ == "__main__":
    unittest.main()
