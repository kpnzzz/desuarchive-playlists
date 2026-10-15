import socket
import unittest
import urllib.request
from unittest.mock import patch

from desuarchive_playlists.extraction import extract_thread


COMPLETE_HTML = """<!doctype html>
<html><head>
  <title>/mu/ - Music » Thread #123456789</title>
  <link rel="canonical" href="https://desuarchive.org/mu/thread/123456789/">
</head><body>
  <div class="thread stub" data-thread-num="123456789"></div>
  <article class="clearfix thread post_is_op" id="123456789"
      data-board="mu" data-doc-id="doc-op" data-thread-num="123456789">
    <div class="pull-right" title="Post Count / File Count / Posters">[3 / 0 / 1]</div>
    <header><h2 class="post_title">A test subject</h2></header>
    <div class="text">Opening post. <a href="https://www.youtube.com/watch?v=abcdefghijk">video</a></div>
    <aside class="posts">
      <div class="post stub" data-doc-id="stub-1"></div>
      <article class="post" id="123456790" data-board="mu" data-doc-id="doc-1">
        <header><h2 class="post_title"></h2></header>
        <div class="text">
          <a href="https://youtu.be/lmnopqrstuv?si=abc">https://youtu.be/lmnopqrstuv?si=abc</a>
          <a href="https://artist.bandcamp.com/track/song">Bandcamp</a>
          <a href="https://soundcloud.com/artist/song">SoundCloud</a>
          <a href="https://example.com/unknown">unknown</a>
        </div>
      </article>
      <article class="post" id="123456791" data-board="mu" data-doc-id="doc-2">
        <div class="post_wrapper">
          <div class="text">A duplicate <a href="https://www.youtube.com/watch?v=abcdefghijk">video</a>.</div>
        </div>
      </article>
    </aside>
  </article>
  <nav><a href="https://www.youtube.com/watch?v=should-not-be-seen">navigation</a></nav>
</body></html>"""


class ThreadExtractionTests(unittest.TestCase):
    def test_extracts_identity_posts_and_media_from_post_text_only(self):
        result = extract_thread(COMPLETE_HTML, extracted_at="2026-01-01T00:00:00Z")

        self.assertTrue(result.complete)
        self.assertEqual(result.thread_number, "123456789")
        self.assertEqual(result.subject, "A test subject")
        self.assertEqual(result.source_url, "https://desuarchive.org/mu/thread/123456789/")
        self.assertEqual(result.post_order, ("123456789", "123456790", "123456791"))
        self.assertEqual([item.video_id for item in result.youtube], ["abcdefghijk", "lmnopqrstuv"])
        self.assertEqual([item.post_number for item in result.youtube], ["123456789", "123456790"])
        self.assertEqual([item.kind for item in result.export_only], ["bandcamp", "soundcloud"])
        self.assertEqual(len(result.rejected), 1)
        self.assertEqual(result.rejected[0].reason, "unsupported_host")

    def test_export_only_links_keep_repeated_raw_occurrences_in_post_order(self):
        html = COMPLETE_HTML.replace(
            '<div class="text">A duplicate ',
            '<div class="text"><a href="https://artist.bandcamp.com/track/song">again</a>A duplicate ',
        )
        result = extract_thread(html)

        self.assertEqual([item.url for item in result.export_only], [
            "https://artist.bandcamp.com/track/song",
            "https://soundcloud.com/artist/song",
            "https://artist.bandcamp.com/track/song",
        ])

    def test_declares_count_mismatch_incomplete(self):
        html = COMPLETE_HTML.replace("[3 / 0 / 1]", "[4 / 0 / 1]")
        result = extract_thread(html)

        self.assertFalse(result.complete)
        self.assertIn("expected 4 posts but found 3", " ".join(result.incompleteness_reasons))

    def test_declares_ghost_posts_incomplete(self):
        html = COMPLETE_HTML.replace(
            '<article class="post" id="123456791"',
            '<article class="post post_ghost" id="123456791"',
        )
        result = extract_thread(html)

        self.assertFalse(result.complete)
        self.assertTrue(any("ghost" in reason for reason in result.incompleteness_reasons))

    def test_missing_op_marker_is_incomplete_without_using_first_reply_as_op(self):
        html = COMPLETE_HTML.replace("post_is_op", "thread_without_op")
        result = extract_thread(html)

        self.assertFalse(result.complete)
        self.assertEqual(result.subject, "")
        self.assertTrue(any("post_is_op" in reason for reason in result.incompleteness_reasons))

    def test_multiple_op_markers_are_incomplete_and_identity_is_ambiguous(self):
        html = COMPLETE_HTML.replace(
            'class="post" id="123456790"',
            'class="post post_is_op" id="123456790"',
        )
        result = extract_thread(html)

        self.assertFalse(result.complete)
        self.assertTrue(any("multiple" in reason or "ambiguous" in reason for reason in result.incompleteness_reasons))

    def test_thread_identity_mismatch_is_incomplete(self):
        html = COMPLETE_HTML.replace('data-thread-num="123456789"', 'data-thread-num="999999999"')
        result = extract_thread(html)

        self.assertFalse(result.complete)
        self.assertTrue(any("identity" in reason for reason in result.incompleteness_reasons))

    def test_posts_require_mu_data_board(self):
        for replacement in (
            ('data-board="mu"', 'data-board="x"'),
            (' data-board="mu"', ''),
        ):
            with self.subTest(replacement=replacement):
                result = extract_thread(COMPLETE_HTML.replace(*replacement, 1))
                self.assertFalse(result.complete)
                self.assertTrue(any("data-board" in reason or "board" in reason for reason in result.incompleteness_reasons))

    def test_declares_archive_error_page_incomplete(self):
        result = extract_thread(
            "<html><head><title>Error</title></head><body>Thread not found</body></html>"
        )

        self.assertFalse(result.complete)
        self.assertTrue(any("error" in reason or "not found" in reason for reason in result.incompleteness_reasons))

    def test_extraction_makes_no_network_requests(self):
        def fail_connect(*args, **kwargs):
            raise AssertionError("network access is forbidden during extraction")

        with patch.object(socket.socket, "connect", fail_connect), patch(
            "socket.create_connection", side_effect=AssertionError("network access is forbidden")
        ), patch.object(
            urllib.request, "urlopen", side_effect=AssertionError("network access is forbidden")
        ):
            result = extract_thread(COMPLETE_HTML)
        self.assertEqual(result.thread_number, "123456789")


if __name__ == "__main__":
    unittest.main()
