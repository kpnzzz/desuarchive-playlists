import json
from pathlib import Path
import unittest

from desuarchive_playlists.extraction import extract_thread_file


FIXTURE_DIR = Path(__file__).parents[1] / "fixtures" / "sanitized"
HTML_FIXTURE = FIXTURE_DIR / "foolfuuka_typical_thread.html"
EXPECTED_FIXTURE = FIXTURE_DIR / "foolfuuka_typical_thread.expected.json"


class SanitizedFoolFuukaFixtureTests(unittest.TestCase):
    def test_portable_fixture_has_no_capture_secrets(self):
        source = HTML_FIXTURE.read_text(encoding="utf-8").casefold()
        for forbidden in ("csrf_token", "g-recaptcha", "recaptcha", "captcha"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, source)

    def test_extraction_matches_golden_result_without_raw_capture(self):
        expected = json.loads(EXPECTED_FIXTURE.read_text(encoding="utf-8"))
        result = extract_thread_file(HTML_FIXTURE, extracted_at="2026-01-01T00:00:00Z")

        actual = {
            "thread_number": result.thread_number,
            "subject": result.subject,
            "source_url": result.source_url,
            "post_order": list(result.post_order),
            "expected_post_count": result.expected_post_count,
            "complete": result.complete,
            "youtube": [item.as_item() for item in result.youtube],
            "export_only": [item.as_item() for item in result.export_only],
            "rejected": [item.as_item() for item in result.rejected],
        }
        self.assertEqual(actual, expected)


if __name__ == "__main__":
    unittest.main()
