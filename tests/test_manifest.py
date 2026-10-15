import hashlib
import json
import unittest

from desuarchive_playlists.manifest import (
    MANIFEST_SCHEMA_VERSION,
    ManifestValidationError,
    build_manifest,
    canonical_json,
    fingerprint_manifest,
    validate_manifest,
)
from desuarchive_playlists.media import classify_url


class ManifestTests(unittest.TestCase):
    def _manifest(self):
        youtube = [
            classify_url("https://youtu.be/abcdefghijk?si=one").as_item(
                post_number="10"
            ),
            classify_url("https://www.youtube.com/watch?v=lmnopqrstuv").as_item(
                post_number="11"
            ),
        ]
        export_only = [
            classify_url("https://artist.bandcamp.com/track/song").as_item(
                post_number="12"
            )
        ]
        rejected = [
            classify_url("https://example.com/unknown").as_item(post_number="13")
        ]
        return build_manifest(
            thread_number="123456789",
            subject="A test subject",
            source_url="https://desuarchive.org/mu/thread/123456789/",
            extracted_at="2026-01-01T00:00:00Z",
            extractor_version="1.0.0",
            post_order=["123456789", "10", "11", "12", "13"],
            youtube=youtube,
            export_only=export_only,
            rejected=rejected,
            playlist_title="/mu/ - A test subject",
        )

    def test_manifest_is_versioned_and_fingerprinted(self):
        manifest = self._manifest()

        self.assertEqual(manifest["schema_version"], MANIFEST_SCHEMA_VERSION)
        self.assertEqual(manifest["approval"]["state"], "unapproved")
        self.assertEqual(manifest["playlist"]["privacy"], "private")
        validate_manifest(manifest)
        self.assertRegex(manifest["fingerprint"], r"^sha256:[0-9a-f]{64}$")

        unsigned = dict(manifest)
        unsigned.pop("fingerprint")
        expected = "sha256:" + hashlib.sha256(canonical_json(unsigned).encode()).hexdigest()
        self.assertEqual(manifest["fingerprint"], expected)

    def test_fingerprint_is_stable_across_mapping_insertion_order(self):
        manifest = self._manifest()
        reordered = json.loads(json.dumps(manifest))
        reordered["playlist"] = {
            "privacy": reordered["playlist"]["privacy"],
            "title": reordered["playlist"]["title"],
        }
        self.assertEqual(fingerprint_manifest(manifest), fingerprint_manifest(reordered))
        self.assertEqual(canonical_json(manifest), canonical_json(reordered))

    def test_validation_rejects_tampered_fingerprint_and_bad_privacy(self):
        manifest = self._manifest()
        manifest["fingerprint"] = "sha256:" + "0" * 64
        with self.assertRaises(ManifestValidationError):
            validate_manifest(manifest)

        manifest = self._manifest()
        manifest["playlist"]["privacy"] = "public"
        with self.assertRaises(ManifestValidationError):
            validate_manifest(manifest)

    def test_validation_rejects_unknown_root_nested_and_item_properties(self):
        for location in ("root", "playlist", "approval", "youtube", "export_only", "rejected"):
            with self.subTest(location=location):
                manifest = self._manifest()
                if location == "root":
                    manifest["unexpected"] = True
                elif location == "playlist":
                    manifest["playlist"]["unexpected"] = True
                elif location == "approval":
                    manifest["approval"]["unexpected"] = True
                elif location == "youtube":
                    manifest["youtube"][0]["unexpected"] = True
                elif location == "export_only":
                    manifest["export_only"][0]["unexpected"] = True
                else:
                    manifest["rejected"][0]["unexpected"] = True
                manifest["fingerprint"] = fingerprint_manifest(manifest)
                with self.assertRaises(ManifestValidationError):
                    validate_manifest(manifest)

    def test_extractor_manifests_cannot_start_approved(self):
        with self.assertRaises(ManifestValidationError):
            build_manifest(
                thread_number="123456789",
                subject="A test subject",
                source_url="https://desuarchive.org/mu/thread/123456789/",
                extracted_at="2026-01-01T00:00:00Z",
                extractor_version="1.0.0",
                post_order=["123456789"],
                youtube=[],
                export_only=[],
                rejected=[],
                playlist_title="A test subject",
                approval_state="approved",
            )


if __name__ == "__main__":
    unittest.main()
