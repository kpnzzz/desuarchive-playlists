import json
import unittest

from desuarchive_playlists.review import (
    APPROVAL_SCOPE_MANIFEST_ONLY,
    DEFAULT_TARGET_CHANNEL,
    REVIEW_SCHEMA_VERSION,
    build_review,
    estimate_quota,
)
from desuarchive_playlists.manifest import canonical_json
from tests.test_storage import make_manifest


class ReviewTests(unittest.TestCase):
    def test_review_is_full_deterministic_and_local_only(self):
        manifest = make_manifest()
        manifest["youtube"] = [
            {
                "video_id": "abcdefghijk",
                "original_url": "https://youtu.be/abcdefghijk",
                "canonical_url": "https://www.youtube.com/watch?v=abcdefghijk",
                "post_number": "1",
            },
            {
                "video_id": "lmnopqrstuv",
                "original_url": "https://youtu.be/lmnopqrstuv",
                "canonical_url": "https://www.youtube.com/watch?v=lmnopqrstuv",
                "post_number": "2",
            },
        ]
        # This is a test fixture mutation, so recalculate its independent
        # manifest fingerprint before passing it through the public boundary.
        from desuarchive_playlists.manifest import fingerprint_manifest

        manifest["fingerprint"] = fingerprint_manifest(manifest)
        first = build_review(manifest)
        second = build_review(json.loads(json.dumps(manifest)))

        self.assertEqual(first, second)
        self.assertEqual(canonical_json(first), canonical_json(second))
        self.assertEqual(first["review_version"], REVIEW_SCHEMA_VERSION)
        self.assertEqual(first["fingerprint"], manifest["fingerprint"])
        self.assertEqual(first["thread_number"], manifest["thread_number"])
        self.assertEqual(first["playlist"], manifest["playlist"])
        self.assertEqual(first["youtube"], manifest["youtube"])
        self.assertEqual(first["export_only"], manifest["export_only"])
        self.assertEqual(first["rejected"], manifest["rejected"])
        self.assertEqual(first["target_channel"], DEFAULT_TARGET_CHANNEL)
        self.assertEqual(first["approval_scope"], APPROVAL_SCOPE_MANIFEST_ONLY)
        self.assertFalse(first["write_eligible"])
        self.assertEqual(first["quota"]["estimated_units"], 150)
        self.assertEqual(first["quota"]["budget_status"], "unconfigured")
        self.assertIsNone(first["quota"]["daily_budget_units"])
        self.assertTrue(first["quota"]["caveats"])

    def test_quota_estimate_is_exact_creation_plus_insertion_cost(self):
        self.assertEqual(estimate_quota(0), 50)
        self.assertEqual(estimate_quota(169), 8500)

    def test_review_rejects_incomplete_or_tampered_manifest(self):
        manifest = make_manifest()
        manifest["complete"] = False
        manifest["incompleteness_reasons"] = ["fixture is incomplete"]
        from desuarchive_playlists.manifest import fingerprint_manifest

        manifest["fingerprint"] = fingerprint_manifest(manifest)
        with self.assertRaises(ValueError):
            build_review(manifest)


if __name__ == "__main__":
    unittest.main()
