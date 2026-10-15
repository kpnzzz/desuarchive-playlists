"""YouTube OAuth-adjacent primitives and narrow authorized API adapters.

Read-only channel/video operations remain allowlisted, while Slice 6 adds the
separate explicit write profile and the two playlist write/read-reconciliation
operations required by the writer.  The HTTP client has a small allowlist so
an AuthorizedSession cannot become a general-purpose remote client by
accident.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import math
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

from .manifest import canonical_json, validate_manifest


YOUTUBE_API_BASE = "https://www.googleapis.com/youtube/v3"
YOUTUBE_API_HOST = "www.googleapis.com"
GOOGLE_TOKEN_REVOCATION_ENDPOINT = "https://oauth2.googleapis.com/revoke"
YOUTUBE_READONLY_SCOPE = "https://www.googleapis.com/auth/youtube.readonly"
YOUTUBE_WRITE_SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"
OAUTH_PROFILE_READ = "read"
OAUTH_PROFILE_WRITE = "write"
OAUTH_PROFILE_SCOPES = {
    OAUTH_PROFILE_READ: (YOUTUBE_READONLY_SCOPE,),
    OAUTH_PROFILE_WRITE: (YOUTUBE_WRITE_SCOPE,),
}
MAX_VIDEO_IDS_PER_REQUEST = 50
CHANNEL_LIST_QUOTA_UNITS = 1
VIDEO_LIST_QUOTA_UNITS = 1
CHANNEL_REVIEW_SCHEMA_VERSION = 1
APPROVAL_SCOPE_CHANNEL_BOUND = "channel_bound"
# Public aliases keep the scope vocabulary explicit for callers while the
# persisted migration uses one stable value.
APPROVAL_SCOPE_CHANNEL_ONLY = APPROVAL_SCOPE_CHANNEL_BOUND
APPROVAL_SCOPE_YOUTUBE_CHANNEL = APPROVAL_SCOPE_CHANNEL_BOUND

VIDEO_ACCEPTED = "accepted"
VIDEO_UNAVAILABLE = "unavailable"
VIDEO_PENDING = "pending"
USABLE_UPLOAD_STATUSES = frozenset({"uploaded", "processed"})


def scopes_for_profile(profile: str) -> tuple[str, ...]:
    """Return the one predefined OAuth scope for a named profile."""

    try:
        return tuple(OAUTH_PROFILE_SCOPES[profile])
    except (KeyError, TypeError) as exc:
        raise YouTubeConfigurationError("OAuth profile is not allowlisted") from exc


def profile_for_scopes(scopes: Iterable[str]) -> str:
    """Return the predefined profile for one exact granted scope."""

    normalized = tuple(sorted({str(scope) for scope in scopes}))
    for profile, allowed in OAUTH_PROFILE_SCOPES.items():
        if normalized == tuple(sorted(allowed)):
            return profile
    raise YouTubeConfigurationError("OAuth scopes are not allowlisted")


class YouTubeError(RuntimeError):
    """Base class for read-only YouTube integration failures."""


class YouTubeConfigurationError(YouTubeError):
    """Raised when an OAuth/client configuration is unsafe or incomplete."""


class YouTubeAllowlistError(YouTubeError):
    """Raised when a request is outside the deliberately narrow allowlist."""


class ChannelSelectionError(YouTubeError):
    """Raised when a channel cannot be selected by exact confirmation."""


class VideoValidationError(YouTubeError):
    """Raised when a video validation response is malformed."""


class YouTubeHTTPError(YouTubeError):
    """A sanitized HTTP/API failure with no response body or secret material."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        reason: str | None = None,
        retry_after: float | None = None,
        ambiguous: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.reason = reason
        self.retry_after = retry_after
        self.ambiguous = ambiguous


@dataclass(frozen=True)
class ChannelCandidate:
    """Non-secret channel metadata returned by ``channels.list``."""

    channel_id: str
    title: str
    thumbnail_url: str | None = None

    def __post_init__(self) -> None:
        channel_id = str(self.channel_id)
        if not channel_id or len(channel_id) > 256 or any(ch.isspace() for ch in channel_id):
            raise ChannelSelectionError("channel ID is not a valid immutable identifier")
        object.__setattr__(self, "channel_id", channel_id)
        object.__setattr__(self, "title", str(self.title))
        if self.thumbnail_url is not None:
            object.__setattr__(self, "thumbnail_url", str(self.thumbnail_url))

    @classmethod
    def from_api_item(cls, item: Mapping[str, Any]) -> "ChannelCandidate":
        if not isinstance(item, Mapping):
            raise YouTubeError("channel response item is not an object")
        channel_id = item.get("id")
        snippet = item.get("snippet")
        if not isinstance(channel_id, str) or not channel_id:
            raise YouTubeError("channel response item has no ID")
        if not isinstance(snippet, Mapping):
            snippet = {}
        thumbnails = snippet.get("thumbnails")
        thumbnail_url: str | None = None
        if isinstance(thumbnails, Mapping):
            # Prefer the stable/highest available representation without
            # making the channel identity depend on a presentation detail.
            for size in ("high", "medium", "default"):
                value = thumbnails.get(size)
                if isinstance(value, Mapping) and isinstance(value.get("url"), str):
                    thumbnail_url = value["url"]
                    break
        return cls(channel_id, str(snippet.get("title", "")), thumbnail_url)

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ChannelCandidate":
        if "snippet" in value:
            return cls.from_api_item(value)
        if "channel_id" in value:
            return cls(value["channel_id"], value.get("title", ""), value.get("thumbnail_url"))
        return cls(value["id"], value.get("title", ""), value.get("thumbnail_url"))

    def as_dict(self) -> dict[str, Any]:
        return {
            "channel_id": self.channel_id,
            "title": self.title,
            "thumbnail_url": self.thumbnail_url,
        }

    @property
    def id(self) -> str:
        return self.channel_id


@dataclass(frozen=True)
class VideoValidation:
    """Conservative observed outcome for one requested video ID."""

    video_id: str
    outcome: str
    reason: str
    privacy_status: str | None = None
    upload_status: str | None = None

    @property
    def status(self) -> str:
        return self.outcome

    def as_dict(self) -> dict[str, Any]:
        return {
            "video_id": self.video_id,
            "outcome": self.outcome,
            "reason": self.reason,
            "privacy_status": self.privacy_status,
            "upload_status": self.upload_status,
        }


@dataclass(frozen=True)
class YouTubePage:
    """One sanitized page from a paginated playlist-list endpoint."""

    items: tuple[dict[str, Any], ...]
    next_page_token: str | None = None

    def __post_init__(self) -> None:
        if self.next_page_token is not None and not isinstance(self.next_page_token, str):
            raise YouTubeError("YouTube page token is invalid")


def _video_ids(video_ids: Iterable[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in video_ids:
        video_id = str(value)
        if not video_id or video_id in seen:
            continue
        seen.add(video_id)
        result.append(video_id)
    return result


def _chunks(values: Sequence[str], size: int) -> Iterable[list[str]]:
    for start in range(0, len(values), size):
        yield list(values[start : start + size])


def _validation_from_item(video_id: str, item: Mapping[str, Any]) -> VideoValidation:
    status = item.get("status")
    if not isinstance(status, Mapping):
        return VideoValidation(video_id, VIDEO_UNAVAILABLE, "unavailable")
    privacy_status = status.get("privacyStatus")
    upload_status = status.get("uploadStatus")
    privacy = str(privacy_status) if privacy_status is not None else None
    upload = str(upload_status) if upload_status is not None else None
    if privacy == "private":
        return VideoValidation(video_id, VIDEO_UNAVAILABLE, "private", privacy, upload)
    if upload not in USABLE_UPLOAD_STATUSES:
        return VideoValidation(video_id, VIDEO_UNAVAILABLE, "unusable_upload_status", privacy, upload)
    return VideoValidation(video_id, VIDEO_ACCEPTED, "usable", privacy, upload)


def validate_video_response(video_ids: Iterable[str], payload: Mapping[str, Any]) -> list[VideoValidation]:
    """Map a ``videos.list`` response by ID, never by response position.

    A requested ID missing from the response is intentionally reported only as
    ``unavailable``.  The API does not promise enough information to infer
    whether that means invalid, deleted, private, or region blocked.
    """

    requested = _video_ids(video_ids)
    if not isinstance(payload, Mapping):
        raise VideoValidationError("videos.list response is not an object")
    items = payload.get("items", [])
    if not isinstance(items, list):
        raise VideoValidationError("videos.list response items is not an array")
    by_id: dict[str, Mapping[str, Any]] = {}
    for item in items:
        if not isinstance(item, Mapping) or not isinstance(item.get("id"), str):
            continue
        by_id.setdefault(item["id"], item)
    result: list[VideoValidation] = []
    for video_id in requested:
        item = by_id.get(video_id)
        if item is None:
            result.append(VideoValidation(video_id, VIDEO_UNAVAILABLE, "unavailable"))
        else:
            result.append(_validation_from_item(video_id, item))
    return result


def calculate_channel_read_quota(video_count: int) -> int:
    """Estimate one channel read plus conservative 50-ID validation reads."""

    if not isinstance(video_count, int) or video_count < 0:
        raise ValueError("video count must be a non-negative integer")
    return CHANNEL_LIST_QUOTA_UNITS + math.ceil(video_count / MAX_VIDEO_IDS_PER_REQUEST) * VIDEO_LIST_QUOTA_UNITS


channel_quota_estimate = calculate_channel_read_quota


class AuthorizedYouTubeClient:
    """An allowlisted client over a Google ``AuthorizedSession``.

    ``base_url`` and ``revoke_url`` accept loopback URLs solely as an explicit
    local-test seam.  Production defaults are fixed to Google's hosts.  There
    is intentionally no generic request method.
    """

    def __init__(
        self,
        session: Any,
        *,
        base_url: str = YOUTUBE_API_BASE,
        revoke_url: str = GOOGLE_TOKEN_REVOCATION_ENDPOINT,
        timeout: float = 20.0,
        profile: str = OAUTH_PROFILE_READ,
    ) -> None:
        self.session = session
        self.base_url = self._validate_endpoint(base_url, "/youtube/v3", YOUTUBE_API_HOST)
        self.revoke_url = self._validate_endpoint(revoke_url, "/revoke", "oauth2.googleapis.com")
        self.timeout = timeout
        self.profile = profile
        self.scope = scopes_for_profile(profile)[0]
        if self.base_url == YOUTUBE_API_BASE:
            try:
                from google.auth.transport.requests import AuthorizedSession  # type: ignore[import-not-found]
            except ImportError as exc:
                raise YouTubeConfigurationError("google-auth AuthorizedSession is required for YouTube API access") from exc
            if not isinstance(session, AuthorizedSession):
                raise YouTubeConfigurationError("YouTube API access requires google AuthorizedSession")

    @classmethod
    def from_credentials(cls, credentials: Any, **kwargs: Any) -> "AuthorizedYouTubeClient":
        """Construct the production client only through AuthorizedSession."""

        try:
            from google.auth.transport.requests import AuthorizedSession  # type: ignore[import-not-found]
        except ImportError as exc:
            raise YouTubeConfigurationError("google-auth AuthorizedSession is required for YouTube API access") from exc
        return cls(AuthorizedSession(credentials), **kwargs)

    @staticmethod
    def _validate_endpoint(value: str, required_path: str, production_host: str) -> str:
        parsed = urlsplit(value)
        if parsed.scheme not in {"https", "http"} or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise YouTubeConfigurationError("YouTube endpoint must be a simple URL")
        try:
            port = parsed.port
        except ValueError as exc:
            raise YouTubeConfigurationError("YouTube endpoint has an invalid port") from exc
        if parsed.scheme == "https" and parsed.hostname == production_host and port is None:
            pass
        elif parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}:
            # Local HTTP is accepted only for deterministic tests using a
            # loopback server; the CLI never supplies a custom endpoint.
            pass
        else:
            raise YouTubeConfigurationError("remote endpoint is not allowlisted")
        path = parsed.path.rstrip("/")
        if path != required_path.rstrip("/"):
            raise YouTubeConfigurationError("endpoint path is not allowlisted")
        return f"{parsed.scheme}://{parsed.netloc}{path}"

    def _get_json(self, path: str, params: Mapping[str, str]) -> Mapping[str, Any]:
        if path not in {"channels", "videos", "playlists", "playlistItems"}:
            raise YouTubeAllowlistError("the requested YouTube method is not allowlisted")
        url = f"{self.base_url}/{path}"
        try:
            response = self.session.get(url, params=dict(params), timeout=self.timeout)
        except Exception as exc:
            # Requests exceptions may include URLs or server-provided text.
            # Keep the user-facing error deliberately non-sensitive.
            raise YouTubeHTTPError("YouTube read request failed") from exc
        return _response_json(response)

    def list_channels(self) -> list[ChannelCandidate]:
        payload = self._get_json(
            "channels",
            {"part": "id,snippet", "mine": "true"},
        )
        items = payload.get("items", [])
        if not isinstance(items, list):
            raise YouTubeError("channels.list response items is not an array")
        return [ChannelCandidate.from_api_item(item) for item in items]

    # The name mirrors the API method and is convenient for callers/tests.
    channels_list = list_channels

    def list_videos(self, video_ids: Sequence[str]) -> Mapping[str, Any]:
        ids = _video_ids(video_ids)
        if not ids:
            return {"items": []}
        if len(ids) > MAX_VIDEO_IDS_PER_REQUEST:
            raise YouTubeAllowlistError("videos.list batches are limited to 50 IDs")
        return self._get_json(
            "videos",
            {"part": "id,status", "id": ",".join(ids)},
        )

    videos_list = list_videos

    def _require_write_profile(self) -> None:
        if self.profile != OAUTH_PROFILE_WRITE or self.scope != YOUTUBE_WRITE_SCOPE:
            raise YouTubeAllowlistError("playlist writes require the explicit youtube.force-ssl profile")

    def create_playlist(self, title: str, description: str, *, privacy_status: str = "private") -> Mapping[str, Any]:
        """Create exactly one explicitly private playlist through the allowlist."""

        self._require_write_profile()
        if not isinstance(title, str) or not title or not isinstance(description, str) or not description:
            raise YouTubeConfigurationError("playlist title and description are required")
        if privacy_status != "private":
            raise YouTubeConfigurationError("playlist creation is restricted to private visibility")
        payload = {
            "snippet": {"title": title, "description": description},
            "status": {"privacyStatus": "private"},
        }
        return self._post_json("playlists", {"part": "snippet,status"}, payload)

    playlists_insert = create_playlist

    def list_playlists(
        self,
        *,
        marker: str | None = None,
        page_token: str | None = None,
    ) -> YouTubePage:
        """Return one owned-playlist page for the writer to quota-account."""

        self._require_write_profile()
        params: dict[str, str] = {"part": "id,snippet,status", "mine": "true", "maxResults": "50"}
        if page_token:
            params["pageToken"] = page_token
        payload = self._get_json("playlists", params)
        raw_items = payload.get("items", [])
        if not isinstance(raw_items, list):
            raise YouTubeError("playlists.list response items is not an array")
        result: list[dict[str, Any]] = []
        for item in raw_items:
            if not isinstance(item, Mapping) or not isinstance(item.get("id"), str):
                continue
            snippet = item.get("snippet") if isinstance(item.get("snippet"), Mapping) else {}
            status = item.get("status") if isinstance(item.get("status"), Mapping) else {}
            description = str(snippet.get("description", ""))
            if marker is not None and marker not in description:
                continue
            result.append(
                {
                    "id": str(item["id"]),
                    "title": str(snippet.get("title", "")),
                    "description": description,
                    "privacy_status": str(status.get("privacyStatus", "")),
                }
            )
        next_token = payload.get("nextPageToken")
        if not isinstance(next_token, str) or not next_token:
            next_token = None
        return YouTubePage(tuple(result), next_token)

    playlists_list = list_playlists

    def insert_playlist_item(self, playlist_id: str, video_id: str) -> Mapping[str, Any]:
        """Insert one existing video into a private playlist."""

        self._require_write_profile()
        if not isinstance(playlist_id, str) or not playlist_id or not isinstance(video_id, str) or not video_id:
            raise YouTubeConfigurationError("playlist and video IDs are required")
        payload = {
            "snippet": {
                "playlistId": playlist_id,
                "resourceId": {"kind": "youtube#video", "videoId": video_id},
            }
        }
        return self._post_json("playlistItems", {"part": "snippet"}, payload)

    playlist_items_insert = insert_playlist_item

    def list_playlist_items(self, playlist_id: str, *, page_token: str | None = None) -> YouTubePage:
        """Return one ordered playlist-item page for quota-accounted reconciliation."""

        self._require_write_profile()
        if not isinstance(playlist_id, str) or not playlist_id:
            raise YouTubeConfigurationError("playlist ID is required")
        params: dict[str, str] = {
            "part": "id,snippet",
            "playlistId": playlist_id,
            "maxResults": "50",
        }
        if page_token:
            params["pageToken"] = page_token
        payload = self._get_json("playlistItems", params)
        raw_items = payload.get("items", [])
        if not isinstance(raw_items, list):
            raise YouTubeError("playlistItems.list response items is not an array")
        result: list[dict[str, Any]] = []
        for item in raw_items:
            if not isinstance(item, Mapping) or not isinstance(item.get("id"), str):
                continue
            snippet = item.get("snippet") if isinstance(item.get("snippet"), Mapping) else {}
            resource = snippet.get("resourceId") if isinstance(snippet.get("resourceId"), Mapping) else {}
            video_id = resource.get("videoId")
            if not isinstance(video_id, str):
                continue
            position = snippet.get("position")
            result.append(
                {
                    "id": str(item["id"]),
                    "video_id": video_id,
                    "position": int(position) if isinstance(position, int) else len(result),
                }
            )
        next_token = payload.get("nextPageToken")
        if not isinstance(next_token, str) or not next_token:
            next_token = None
        return YouTubePage(tuple(result), next_token)

    playlist_items_list = list_playlist_items

    def revoke(self, token: str) -> None:
        if not isinstance(token, str) or not token:
            raise YouTubeConfigurationError("a token is required for revocation")
        # The token is form data, never a URL query parameter.  Do not include
        # the response/body in an exception or journal record.
        try:
            response = self.session.post(
                self.revoke_url,
                data={"token": token},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=self.timeout,
            )
        except Exception as exc:
            raise YouTubeError("Google token revocation request failed") from exc
        try:
            _raise_for_status(response)
        except Exception:
            # Google's revocation endpoint reports an already-invalid or
            # already-revoked token as HTTP 400.  Treat that as an idempotent
            # successful end state; other failures retain local credentials
            # so the caller can retry explicitly.
            if getattr(response, "status_code", None) == 400:
                return
            raise

    def _post_json(self, path: str, params: Mapping[str, str], payload: Mapping[str, Any]) -> Mapping[str, Any]:
        if path not in {"playlists", "playlistItems"}:
            raise YouTubeAllowlistError("only playlist write methods are allowed")
        url = f"{self.base_url}/{path}"
        try:
            response = self.session.post(url, params=dict(params), json=dict(payload), timeout=self.timeout)
        except Exception as exc:
            raise YouTubeHTTPError("YouTube write request failed", ambiguous=True) from exc
        _raise_http_error(response, ambiguous=True)
        try:
            value = response.json()
        except Exception as exc:
            raise YouTubeHTTPError("YouTube write response was not JSON", ambiguous=True) from exc
        if not isinstance(value, Mapping):
            raise YouTubeHTTPError("YouTube write response was not an object", ambiguous=True)
        return value


def _raise_for_status(response: Any) -> None:
    method = getattr(response, "raise_for_status", None)
    try:
        if callable(method):
            method()
        elif getattr(response, "status_code", 200) >= 400:
            raise YouTubeError(f"YouTube request failed with status {response.status_code}")
    except YouTubeError:
        raise
    except Exception as exc:
        # Never relay a requests/body exception, which can contain response
        # text or URL material, to the CLI or audit caller.
        raise YouTubeError("YouTube request failed") from exc


def _raise_http_error(response: Any, *, ambiguous: bool) -> None:
    """Raise a sanitized error while extracting only stable API metadata."""

    status = getattr(response, "status_code", 200)
    try:
        status_code = int(status)
    except (TypeError, ValueError):
        status_code = None
    if status_code is None or status_code < 400:
        return
    reason: str | None = None
    try:
        payload = response.json()
        error = payload.get("error") if isinstance(payload, Mapping) else None
        errors = error.get("errors") if isinstance(error, Mapping) else None
        candidate = errors[0].get("reason") if isinstance(errors, list) and errors and isinstance(errors[0], Mapping) else None
        if isinstance(candidate, str) and candidate.replace("_", "").replace("-", "").isalnum() and len(candidate) <= 96:
            reason = candidate
    except Exception:
        pass
    retry_after: float | None = None
    headers = getattr(response, "headers", {})
    try:
        value = headers.get("Retry-After") if hasattr(headers, "get") else None
        if value is not None:
            retry_after = float(value)
            if retry_after < 0:
                retry_after = None
    except (TypeError, ValueError):
        retry_after = None
    raise YouTubeHTTPError(
        "YouTube request failed",
        status_code=status_code,
        reason=reason,
        retry_after=retry_after,
        ambiguous=ambiguous and (status_code == 429 or status_code >= 500),
    )


def _response_json(response: Any) -> Mapping[str, Any]:
    _raise_http_error(response, ambiguous=False)
    try:
        payload = response.json()
    except Exception as exc:  # pragma: no cover - concrete requests handles this
        raise YouTubeError("YouTube response was not JSON") from exc
    if not isinstance(payload, Mapping):
        raise YouTubeError("YouTube response was not an object")
    return payload


def _channel_dict(channel: ChannelCandidate | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(channel, ChannelCandidate):
        return channel.as_dict()
    return ChannelCandidate.from_mapping(channel).as_dict()


def _validation_dict(value: VideoValidation | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(value, VideoValidation):
        return value.as_dict()
    video_id = str(value.get("video_id", ""))
    return {
        "video_id": video_id,
        "outcome": str(value.get("outcome", VIDEO_PENDING)),
        "reason": str(value.get("reason", "pending")),
        "privacy_status": value.get("privacy_status"),
        "upload_status": value.get("upload_status"),
    }


def build_channel_review(
    manifest: Mapping[str, Any],
    channel: ChannelCandidate | Mapping[str, Any],
    validations: Mapping[str, VideoValidation | Mapping[str, Any]] | Sequence[VideoValidation | Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Build a deterministic, channel-bound, non-writing review.

    The fingerprint covers the immutable manifest fingerprint, selected
    channel identity/metadata, and every observed validation outcome.  The
    manifest's own fingerprint and canonical JSON are never rewritten.
    """

    validate_manifest(manifest)
    channel_value = _channel_dict(channel)
    if isinstance(validations, Mapping):
        by_id = {str(key): _validation_dict(value) for key, value in validations.items()}
    else:
        by_id = {}
        for value in validations:
            item = _validation_dict(value)
            by_id[item["video_id"]] = item

    youtube: list[dict[str, Any]] = []
    accepted = 0
    unavailable = 0
    for item in manifest["youtube"]:
        value = dict(item)
        validation = by_id.get(str(item["video_id"]))
        if validation is None:
            validation = {
                "video_id": str(item["video_id"]),
                "outcome": VIDEO_PENDING,
                "reason": "pending",
                "privacy_status": None,
                "upload_status": None,
            }
        else:
            validation = dict(validation)
            validation["video_id"] = str(item["video_id"])
        value["validation"] = validation
        youtube.append(value)
        if validation["outcome"] == VIDEO_ACCEPTED:
            accepted += 1
        elif validation["outcome"] == VIDEO_UNAVAILABLE:
            unavailable += 1

    requested_count = len(youtube)
    pending = requested_count - accepted - unavailable
    validation_calls = math.ceil(requested_count / MAX_VIDEO_IDS_PER_REQUEST) if requested_count else 0
    read_units = CHANNEL_LIST_QUOTA_UNITS + validation_calls * VIDEO_LIST_QUOTA_UNITS
    write_units = 50 + 50 * accepted
    review: dict[str, Any] = {
        "review_version": CHANNEL_REVIEW_SCHEMA_VERSION,
        "manifest_fingerprint": str(manifest["fingerprint"]),
        "thread_number": str(manifest["thread_number"]),
        "subject": str(manifest["subject"]),
        "playlist": dict(manifest["playlist"]),
        "target_channel": channel_value["channel_id"],
        "channel": channel_value,
        "youtube": youtube,
        "accepted_count": accepted,
        "unavailable_count": unavailable,
        "pending_count": pending,
        "export_only": list(manifest["export_only"]),
        "rejected": list(manifest["rejected"]),
        "quota": {
            "channels_list_units": CHANNEL_LIST_QUOTA_UNITS,
            "videos_list_units": validation_calls * VIDEO_LIST_QUOTA_UNITS,
            "validation_batch_size": MAX_VIDEO_IDS_PER_REQUEST,
            "validation_batches": validation_calls,
            # Keep the established top-level estimate for the prospective
            # playlist operation, while making read cost explicit and
            # separately journaled.  This slice never executes that write.
            "estimated_units": write_units,
            "write_estimated_units": write_units,
            "read_estimated_units": read_units,
            "playlist_create_units": 50,
            "playlist_insert_units": 50 * accepted,
            "budget": "unconfigured",
            "budget_status": "unconfigured",
            "caveat": "Read validation is separate from the later playlist-write estimate; quota can change before use.",
            "caveats": ["Read validation is separate from the later playlist-write estimate; quota can change before use."],
        },
        "read_quota": {
            "estimated_units": read_units,
            "channels_list_units": CHANNEL_LIST_QUOTA_UNITS,
            "videos_list_units": validation_calls * VIDEO_LIST_QUOTA_UNITS,
        },
        "write_quota": {"estimated_units": write_units, "write_eligible": False},
        "authorization_scope": YOUTUBE_READONLY_SCOPE,
        "approval_scope": APPROVAL_SCOPE_CHANNEL_BOUND,
        "write_eligible": False,
    }
    unsigned = dict(review)
    review["fingerprint"] = "sha256:" + sha256(canonical_json(unsigned).encode("utf-8")).hexdigest()
    return review


def channel_review_fingerprint(review: Mapping[str, Any]) -> str:
    """Recompute a channel-review fingerprint without trusting its field."""

    unsigned = dict(review)
    unsigned.pop("fingerprint", None)
    return "sha256:" + sha256(canonical_json(unsigned).encode("utf-8")).hexdigest()


class YouTubeReadService:
    """Coordinate allowlisted reads with local journaling and retention."""

    def __init__(self, store: Any, client: AuthorizedYouTubeClient):
        self.store = store
        self.client = client

    def discover_channels(self) -> list[ChannelCandidate]:
        candidates = self.client.list_channels()
        self.store.replace_channel_candidates(candidates)
        self.store.record_youtube_api_read("channels.list", CHANNEL_LIST_QUOTA_UNITS)
        self.store.track_youtube_data("channel_candidates")
        return candidates

    def select_channel(self, channel_id: str, confirmation: str) -> ChannelCandidate:
        candidate = self.store.select_channel(channel_id, confirmation)
        return candidate

    def validate_manifest(self, fingerprint: str) -> list[VideoValidation]:
        manifest = self.store.get_manifest(fingerprint)
        ids = [str(item["video_id"]) for item in manifest["youtube"]]
        outcomes: list[VideoValidation] = []
        for batch in _chunks(_video_ids(ids), MAX_VIDEO_IDS_PER_REQUEST):
            payload = self.client.list_videos(batch)
            outcomes.extend(validate_video_response(batch, payload))
            self.store.record_youtube_api_read("videos.list", VIDEO_LIST_QUOTA_UNITS, manifest_fingerprint=fingerprint)
        self.store.save_video_validations(fingerprint, outcomes)
        self.store.track_youtube_data("video_validation", manifest_fingerprint=fingerprint)
        return outcomes

    def build_review(self, fingerprint: str) -> dict[str, Any]:
        manifest = self.store.get_manifest(fingerprint)
        channel = self.store.get_selected_channel()
        if channel is None:
            raise ChannelSelectionError("select an exact returned YouTube channel before review")
        validations = self.store.get_video_validations(fingerprint)
        return build_channel_review(manifest, channel, validations)

    review = build_review

    def approve(self, fingerprint: str, review_fingerprint: str):
        return self.store.approve_channel(fingerprint, review_fingerprint)

    def cancel(self, fingerprint: str, review_fingerprint: str):
        return self.store.cancel_channel(fingerprint, review_fingerprint)


__all__ = [
    "APPROVAL_SCOPE_CHANNEL_BOUND",
    "APPROVAL_SCOPE_CHANNEL_ONLY",
    "APPROVAL_SCOPE_YOUTUBE_CHANNEL",
    "AuthorizedYouTubeClient",
    "ReadOnlyYouTubeClient",
    "YouTubeAPIClient",
    "YouTubeHTTPError",
    "CHANNEL_LIST_QUOTA_UNITS",
    "CHANNEL_REVIEW_SCHEMA_VERSION",
    "ChannelCandidate",
    "ChannelSelectionError",
    "GOOGLE_TOKEN_REVOCATION_ENDPOINT",
    "MAX_VIDEO_IDS_PER_REQUEST",
    "VIDEO_ACCEPTED",
    "VIDEO_LIST_QUOTA_UNITS",
    "VIDEO_PENDING",
    "VIDEO_UNAVAILABLE",
    "USABLE_UPLOAD_STATUSES",
    "VideoValidation",
    "VideoValidationError",
    "YouTubePage",
    "YouTubeAllowlistError",
    "YouTubeConfigurationError",
    "YouTubeError",
    "YouTubeReadService",
    "YOUTUBE_API_BASE",
    "YOUTUBE_READONLY_SCOPE",
    "YOUTUBE_WRITE_SCOPE",
    "OAUTH_PROFILE_READ",
    "OAUTH_PROFILE_WRITE",
    "OAUTH_PROFILE_SCOPES",
    "build_channel_review",
    "channel_review_fingerprint",
    "calculate_channel_read_quota",
    "channel_quota_estimate",
    "validate_video_response",
    "profile_for_scopes",
    "scopes_for_profile",
]


ReadOnlyYouTubeClient = AuthorizedYouTubeClient
YouTubeAPIClient = AuthorizedYouTubeClient
