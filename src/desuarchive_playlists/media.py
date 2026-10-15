"""Pure URL classification and canonicalisation.

This module deliberately does not resolve URLs.  A saved archive document is
the only input to slice 1, so classification must be deterministic and must
never perform a network lookup.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re
from urllib.parse import parse_qs, urlsplit


YOUTUBE_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
YOUTUBE_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
    }
)


class MediaClassification(str, Enum):
    """The manifest disposition for a candidate link."""

    YOUTUBE = "youtube"
    EXPORT_ONLY = "export_only"
    REJECTED = "rejected"
    IGNORED = "ignored"


@dataclass(frozen=True)
class YouTubeNormalization:
    """A successful video-ID normalization result."""

    video_id: str
    canonical_url: str


@dataclass(frozen=True)
class MediaLink:
    """A deterministic classification of one URL from a post."""

    classification: MediaClassification
    url: str
    kind: str | None = None
    video_id: str | None = None
    canonical_url: str | None = None
    reason: str | None = None
    post_number: str | None = None

    @property
    def is_media(self) -> bool:
        return self.classification in {
            MediaClassification.YOUTUBE,
            MediaClassification.EXPORT_ONLY,
            MediaClassification.REJECTED,
        }

    def as_item(self, *, post_number: str | None = None) -> dict[str, str]:
        """Return the stable manifest representation for this link.

        ``post_number`` is supplied by the HTML extractor rather than the URL
        classifier.  Keeping the classifier independent makes URL behavior
        easy to test and reuse for browser-side extraction later.
        """

        item: dict[str, str] = {}
        if self.classification is MediaClassification.YOUTUBE:
            if self.video_id is None or self.canonical_url is None:
                raise ValueError("a YouTube item requires an ID and canonical URL")
            item.update(
                {
                    "video_id": self.video_id,
                    "original_url": self.url,
                    "canonical_url": self.canonical_url,
                }
            )
        elif self.classification is MediaClassification.EXPORT_ONLY:
            if self.kind is None:
                raise ValueError("an export-only item requires a kind")
            item.update(
                {
                    "kind": self.kind,
                    "url": self.url,
                    "disposition": "export_only",
                }
            )
        elif self.classification is MediaClassification.REJECTED:
            item.update(
                {
                    "url": self.url,
                    "reason": self.reason or "rejected",
                }
            )
        else:
            raise ValueError("ignored links do not belong in a manifest")
        item_post_number = post_number if post_number is not None else self.post_number
        if item_post_number is not None:
            item["post_number"] = str(item_post_number)
        return item


def normalize_youtube_id(url: str) -> YouTubeNormalization | None:
    """Normalize a supported YouTube URL, returning ``None`` on failure.

    Use :func:`classify_url` when the rejection reason is needed.  This small
    helper is intentionally permissive about a URL's query tracking fields but
    strict about hosts, paths, and YouTube's eleven-character video IDs.
    """

    result = _youtube_result(_parseable_url(url.strip()))
    return result[0] if result[0] is not None else None


def classify_url(url: str) -> MediaLink:
    """Classify a URL without opening it or consulting a remote service."""

    original = url.strip() if isinstance(url, str) else ""
    if not original:
        return MediaLink(
            MediaClassification.REJECTED,
            original,
            reason="empty_url",
        )

    parse_value = _parseable_url(original)
    try:
        parsed = urlsplit(parse_value)
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return MediaLink(
            MediaClassification.REJECTED,
            original,
            reason="malformed_url",
        )

    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        return MediaLink(
            MediaClassification.REJECTED,
            original,
            reason="unsupported_scheme",
        )
    if not host:
        return MediaLink(
            MediaClassification.REJECTED,
            original,
            reason="malformed_url",
        )

    youtube, youtube_reason = _youtube_result(parse_value)
    if host in YOUTUBE_HOSTS:
        if youtube is None:
            return MediaLink(
                MediaClassification.REJECTED,
                original,
                kind="youtube",
                reason=youtube_reason or "invalid_youtube_url",
            )
        return MediaLink(
            MediaClassification.YOUTUBE,
            original,
            kind="youtube",
            video_id=youtube.video_id,
            canonical_url=youtube.canonical_url,
        )

    kind = _export_only_kind(host)
    if kind is not None:
        return MediaLink(
            MediaClassification.EXPORT_ONLY,
            original,
            kind=kind,
        )

    # Archive navigation, image links, and challenge resources are not media
    # candidates.  The extractor additionally restricts candidates to post
    # text, but ignoring the archive host here prevents accidental rejection of
    # quote/backlink anchors when the classifier is used independently.
    if host == "desuarchive.org" or host.endswith(".desuarchive.org"):
        return MediaLink(MediaClassification.IGNORED, original, reason="archive_link")
    if host == "desu-usergeneratedcontent.xyz" or host.endswith(".desu-usergeneratedcontent.xyz"):
        return MediaLink(MediaClassification.IGNORED, original, reason="archive_asset")

    return MediaLink(
        MediaClassification.REJECTED,
        original,
        reason="unsupported_host",
    )


def _youtube_result(url: str) -> tuple[YouTubeNormalization | None, str | None]:
    """Return a normalization and a stable reason for a YouTube failure."""

    try:
        parsed = urlsplit(url.strip())
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return None, "malformed_url"

    if parsed.scheme.lower() not in {"http", "https"}:
        return None, "unsupported_scheme"
    if host not in YOUTUBE_HOSTS:
        return None, "unsupported_host"

    path_parts = [part for part in parsed.path.split("/") if part]
    video_id: str | None = None
    if host == "youtu.be":
        if len(path_parts) != 1:
            return None, "unsupported_path"
        video_id = path_parts[0]
    elif parsed.path == "/watch":
        query = parse_qs(parsed.query, keep_blank_values=True)
        values = query.get("v", [])
        if len(values) != 1:
            if len(values) > 1:
                return None, "ambiguous_video_id"
            return None, "missing_video_id"
        if not values[0]:
            return None, "missing_video_id"
        video_id = values[0]
    elif path_parts and path_parts[0].lower() in {"shorts", "live", "embed", "v"}:
        if len(path_parts) != 2:
            return None, "unsupported_path"
        video_id = path_parts[1]
    else:
        return None, "unsupported_path"

    if not YOUTUBE_VIDEO_ID_RE.fullmatch(video_id or ""):
        return None, "invalid_video_id"
    return (
        YouTubeNormalization(
            video_id=video_id,
            canonical_url=f"https://www.youtube.com/watch?v={video_id}",
        ),
        None,
    )


def _parseable_url(url: str) -> str:
    """Give protocol-relative HTML links an explicit, non-network scheme."""

    return "https:" + url if url.startswith("//") else url


def _export_only_kind(host: str) -> str | None:
    if host == "bandcamp.com" or host.endswith(".bandcamp.com"):
        return "bandcamp"
    if host == "soundcloud.com" or host.endswith(".soundcloud.com"):
        return "soundcloud"
    return None
