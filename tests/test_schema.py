import copy
import json
from pathlib import Path
import unittest

from desuarchive_playlists.manifest import build_manifest
from tests.schema_support import SchemaValidationError, validate_json_schema


SCHEMA_PATH = Path(__file__).parents[1] / "schemas" / "manifest-v1.schema.json"


class ManifestSchemaConformanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))

    def _manifest(self):
        return build_manifest(
            thread_number="900000001",
            subject="/fixture/",
            source_url="https://desuarchive.org/mu/thread/900000001/",
            extracted_at="2026-01-01T00:00:00Z",
            extractor_version="1.0.0",
            post_order=["900000001"],
            youtube=[],
            export_only=[],
            rejected=[],
            playlist_title="/fixture/",
        )

    def test_runtime_manifest_instance_conforms_to_checked_in_json_schema(self):
        validate_json_schema(self._manifest(), self.schema)

    def test_schema_rejects_extra_properties_and_non_extension_approval(self):
        for mutation in (
            lambda manifest: manifest.update(unexpected=True),
            lambda manifest: manifest["playlist"].update(unexpected=True),
            lambda manifest: manifest["youtube"].append({"unexpected": True}),
            lambda manifest: manifest["approval"].update(state="approved"),
        ):
            with self.subTest(mutation=mutation):
                manifest = copy.deepcopy(self._manifest())
                mutation(manifest)
                with self.assertRaises(SchemaValidationError):
                    validate_json_schema(manifest, self.schema)


if __name__ == "__main__":
    unittest.main()
