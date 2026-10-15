import unittest

from desuarchive_playlists.media import (
    MediaClassification,
    classify_url,
    normalize_youtube_id,
)


class YouTubeNormalizationTests(unittest.TestCase):
    def test_supported_youtube_url_forms_have_one_canonical_url(self):
        cases = {
            "https://www.youtube.com/watch?v=abcdefghijk": "abcdefghijk",
            "https://music.youtube.com/watch?v=abcdefghijk&si=tracking": "abcdefghijk",
            "https://m.youtube.com/watch?v=abcdefghijk": "abcdefghijk",
            "https://youtu.be/abcdefghijk?si=tracking": "abcdefghijk",
            "https://www.youtube.com/shorts/abcdefghijk?feature=share": "abcdefghijk",
            "https://www.youtube.com/live/abcdefghijk?si=tracking": "abcdefghijk",
            "https://www.youtube.com/embed/abcdefghijk": "abcdefghijk",
            "//youtu.be/abcdefghijk": "abcdefghijk",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                result = normalize_youtube_id(url)
                self.assertIsNotNone(result)
                self.assertEqual(result.video_id, expected)
                self.assertEqual(
                    result.canonical_url,
                    "https://www.youtube.com/watch?v=abcdefghijk",
                )

    def test_invalid_or_ambiguous_youtube_urls_are_rejected_with_reasons(self):
        for url, reason in (
            ("https://www.youtube.com/watch", "missing_video_id"),
            ("https://www.youtube.com/watch?v=too-short", "invalid_video_id"),
            ("https://www.youtube.com/watch/abcdefghijk?v=abcdefghijk", "unsupported_path"),
            ("https://www.youtube.com/watch/?v=abcdefghijk", "unsupported_path"),
            ("https://www.youtube.com/watch?v=&v=abcdefghijk", "ambiguous_video_id"),
            ("https://www.youtube.com/watch?v=abcdefghijk&v=lmnopqrstuv", "ambiguous_video_id"),
            ("https://www.youtube.com/watch?v=abcdefghijk&v=abcdefghijk", "ambiguous_video_id"),
            ("https://www.youtube.com/playlist?list=abcdefghijk", "unsupported_path"),
            ("https://youtube.com.evil.example/watch?v=abcdefghijk", "unsupported_host"),
            ("javascript:alert(1)", "unsupported_scheme"),
        ):
            with self.subTest(url=url):
                result = classify_url(url)
                self.assertEqual(result.classification, MediaClassification.REJECTED)
                self.assertEqual(result.reason, reason)

    def test_export_only_hosts_are_classified_without_network_access(self):
        for url, kind in (
            ("https://artist.bandcamp.com/track/song", "bandcamp"),
            ("https://bandcamp.com/album/release", "bandcamp"),
            ("https://soundcloud.com/artist/song", "soundcloud"),
            ("https://m.soundcloud.com/artist/song", "soundcloud"),
        ):
            with self.subTest(url=url):
                result = classify_url(url)
                self.assertEqual(result.classification, MediaClassification.EXPORT_ONLY)
                self.assertEqual(result.kind, kind)

    def test_archive_asset_ignore_is_exact_or_dot_boundary(self):
        for url in (
            "https://desu-usergeneratedcontent.xyz/file.jpg",
            "https://cdn.desu-usergeneratedcontent.xyz/file.jpg",
        ):
            with self.subTest(url=url):
                self.assertEqual(classify_url(url).classification, MediaClassification.IGNORED)
        self.assertEqual(
            classify_url("https://evildesu-usergeneratedcontent.xyz/file.jpg").classification,
            MediaClassification.REJECTED,
        )


if __name__ == "__main__":
    unittest.main()
