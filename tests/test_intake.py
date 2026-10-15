import json
import unittest

from desuarchive_playlists.intake import (
    MAX_MANIFEST_BYTES,
    IntakeValidationError,
    parse_manifest_payload,
    validate_intake_manifest,
)
from tests.test_storage import make_manifest


class IntakeValidationTests(unittest.TestCase):
    def test_valid_manifest_payload_is_parsed_and_canonicalized(self):
        manifest = make_manifest()
        payload = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
        parsed = parse_manifest_payload(payload)
        self.assertEqual(parsed, manifest)
        self.assertEqual(validate_intake_manifest(parsed), manifest)

    def test_intake_requires_complete_exact_archive_source(self):
        manifest = make_manifest()
        for mutation in (
            lambda value: value.update(source_url="https://www.desuarchive.org/mu/thread/900000001/"),
            lambda value: value.update(source_url="https://desuarchive.org/mu/thread/900000001/?x=1"),
            lambda value: value.update(source_url="https://desuarchive.org:bad/mu/thread/900000001/"),
            lambda value: value.update(source_url="https://[desuarchive.org/mu/thread/900000001/"),
            lambda value: value.update(source_url="https://desuarchive.org/x/thread/900000001/"),
            lambda value: value.update(complete=False, incompleteness_reasons=["not complete"]),
        ):
            with self.subTest(mutation=mutation):
                candidate = json.loads(json.dumps(manifest))
                mutation(candidate)
                # Recompute only for the purpose of producing a well-shaped
                # candidate; intake must still reject the changed identity.
                from desuarchive_playlists.manifest import fingerprint_manifest
                candidate["fingerprint"] = fingerprint_manifest(candidate)
                with self.assertRaises(IntakeValidationError):
                    validate_intake_manifest(candidate)

    def test_payload_rejects_duplicate_json_keys_extra_bytes_and_bad_fingerprint(self):
        with self.assertRaises(IntakeValidationError):
            parse_manifest_payload(b'{"schema_version":1,"schema_version":1}')
        with self.assertRaises(IntakeValidationError):
            parse_manifest_payload(b"{}" + b" " * (MAX_MANIFEST_BYTES + 1))
        manifest = make_manifest()
        manifest["fingerprint"] = "sha256:" + "0" * 64
        with self.assertRaises(IntakeValidationError):
            validate_intake_manifest(manifest)

    def test_payload_rejects_non_utf8_and_non_object_json(self):
        with self.assertRaises(IntakeValidationError):
            parse_manifest_payload(b"\xff")
        with self.assertRaises(IntakeValidationError):
            parse_manifest_payload(b"[]")


if __name__ == "__main__":
    unittest.main()
