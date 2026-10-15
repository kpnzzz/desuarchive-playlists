"""Versioned manifest construction, validation, and deterministic fingerprints."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import copy
import hashlib
import json
import re
from typing import Any

from .media import MediaLink, YOUTUBE_VIDEO_ID_RE


MANIFEST_SCHEMA_VERSION = 1
_FINGERPRINT_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_PRIVACIES = frozenset({"private", "unlisted", "public"})
_APPROVAL_STATES = frozenset({"unapproved"})
_ROOT_FIELDS = frozenset(
    {
        "schema_version",
        "thread_number",
        "subject",
        "source_url",
        "extracted_at",
        "extractor_version",
        "post_order",
        "youtube",
        "export_only",
        "rejected",
        "playlist",
        "approval",
        "complete",
        "expected_post_count",
        "incompleteness_reasons",
        "fingerprint",
    }
)
_PLAYLIST_FIELDS = frozenset({"title", "privacy"})
_APPROVAL_FIELDS = frozenset({"state"})
_YOUTUBE_FIELDS = frozenset({"video_id", "original_url", "canonical_url", "post_number"})
_EXPORT_FIELDS = frozenset({"kind", "url", "disposition", "post_number"})
_REJECTED_FIELDS = frozenset({"url", "reason", "post_number"})


class ManifestValidationError(ValueError):
    """Raised when a manifest is malformed or its fingerprint is stale."""


def build_manifest(
    *,
    thread_number: str,
    subject: str,
    source_url: str,
    extracted_at: str,
    extractor_version: str,
    post_order: Sequence[str],
    youtube: Sequence[Mapping[str, Any] | MediaLink],
    export_only: Sequence[Mapping[str, Any] | MediaLink],
    rejected: Sequence[Mapping[str, Any] | MediaLink],
    playlist_title: str,
    privacy: str = "private",
    approval_state: str = "unapproved",
    complete: bool = True,
    expected_post_count: int | None = None,
    incompleteness_reasons: Sequence[str] = (),
) -> dict[str, Any]:
    """Build and fingerprint one immutable manifest-shaped mapping.

    The function copies all input sequences, preserving their order while
    preventing later caller mutation from changing the object used for the
    fingerprint.
    """

    if not isinstance(complete, bool):
        raise ManifestValidationError("complete must be a boolean")
    if not isinstance(approval_state, str):
        raise ManifestValidationError("approval_state must be a string")
    if not isinstance(privacy, str):
        raise ManifestValidationError("privacy must be a string")
    if approval_state.lower() != "unapproved":
        raise ManifestValidationError("extractor manifests must start unapproved")
    manifest: dict[str, Any] = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "thread_number": str(thread_number),
        "subject": str(subject),
        "source_url": str(source_url),
        "extracted_at": str(extracted_at),
        "extractor_version": str(extractor_version),
        "post_order": [str(number) for number in post_order],
        "youtube": [_item_dict(item) for item in youtube],
        "export_only": [_item_dict(item) for item in export_only],
        "rejected": [_item_dict(item) for item in rejected],
        "playlist": {
            "title": str(playlist_title),
            "privacy": str(privacy).lower(),
        },
        "approval": {"state": str(approval_state).lower()},
        "complete": complete,
        "expected_post_count": expected_post_count,
        "incompleteness_reasons": [str(reason) for reason in incompleteness_reasons],
    }
    manifest["fingerprint"] = fingerprint_manifest(manifest)
    validate_manifest(manifest)
    return manifest


def canonical_json(value: Mapping[str, Any] | Sequence[Any] | Any) -> str:
    """Serialize JSON with stable ordering and no insignificant whitespace."""

    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as exc:
        raise ManifestValidationError(f"value cannot be canonicalized as JSON: {exc}") from exc


def fingerprint_manifest(manifest: Mapping[str, Any]) -> str:
    """Return SHA-256 over canonical manifest content excluding its fingerprint."""

    if not isinstance(manifest, Mapping):
        raise ManifestValidationError("manifest must be a mapping")
    unsigned = copy.deepcopy(dict(manifest))
    unsigned.pop("fingerprint", None)
    digest = hashlib.sha256(canonical_json(unsigned).encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def validate_manifest(manifest: Mapping[str, Any]) -> None:
    """Validate schema v1 and the self-consistency of its fingerprint."""

    if not isinstance(manifest, Mapping):
        raise ManifestValidationError("manifest must be a mapping")
    _reject_additional_properties(manifest, _ROOT_FIELDS, "manifest")
    required = {
        "schema_version",
        "thread_number",
        "subject",
        "source_url",
        "extracted_at",
        "extractor_version",
        "post_order",
        "youtube",
        "export_only",
        "rejected",
        "playlist",
        "approval",
        "complete",
        "expected_post_count",
        "incompleteness_reasons",
        "fingerprint",
    }
    missing = sorted(required - set(manifest))
    if missing:
        raise ManifestValidationError(f"missing required fields: {', '.join(missing)}")
    if manifest["schema_version"] != MANIFEST_SCHEMA_VERSION:
        raise ManifestValidationError("unsupported manifest schema version")
    for field in ("thread_number", "subject", "source_url", "extracted_at", "extractor_version"):
        if not isinstance(manifest[field], str):
            raise ManifestValidationError(f"{field} must be a string")
    if not manifest["thread_number"] or not manifest["thread_number"].isdigit():
        raise ManifestValidationError("thread_number must contain digits")
    if not isinstance(manifest["post_order"], list) or not all(
        isinstance(number, str) and number.isdigit() for number in manifest["post_order"]
    ):
        raise ManifestValidationError("post_order must be a list of numeric strings")
    if len(set(manifest["post_order"])) != len(manifest["post_order"]):
        raise ManifestValidationError("post_order must not contain duplicate post numbers")
    if not isinstance(manifest["complete"], bool):
        raise ManifestValidationError("complete must be a boolean")
    expected = manifest["expected_post_count"]
    if expected is not None and (not isinstance(expected, int) or isinstance(expected, bool) or expected < 0):
        raise ManifestValidationError("expected_post_count must be a non-negative integer or null")
    reasons = manifest["incompleteness_reasons"]
    if not isinstance(reasons, list) or not all(isinstance(reason, str) for reason in reasons):
        raise ManifestValidationError("incompleteness_reasons must be a list of strings")
    if manifest["complete"] and reasons:
        raise ManifestValidationError("a complete manifest cannot contain incompleteness reasons")
    if not manifest["complete"] and not reasons:
        raise ManifestValidationError("an incomplete manifest must include evidence reasons")

    playlist = manifest["playlist"]
    if isinstance(playlist, Mapping):
        _reject_additional_properties(playlist, _PLAYLIST_FIELDS, "playlist")
    if not isinstance(playlist, Mapping) or not isinstance(playlist.get("title"), str) or not playlist["title"]:
        raise ManifestValidationError("playlist.title must be a non-empty string")
    if playlist.get("privacy") not in _PRIVACIES:
        raise ManifestValidationError("playlist.privacy must be private, unlisted, or public")
    approval = manifest["approval"]
    if isinstance(approval, Mapping):
        _reject_additional_properties(approval, _APPROVAL_FIELDS, "approval")
    if not isinstance(approval, Mapping) or approval.get("state") not in _APPROVAL_STATES:
        raise ManifestValidationError("approval.state must be unapproved for extractor manifests")

    _validate_youtube_items(manifest["youtube"])
    _validate_export_items(manifest["export_only"])
    _validate_rejected_items(manifest["rejected"])

    fingerprint = manifest["fingerprint"]
    if not isinstance(fingerprint, str) or not _FINGERPRINT_RE.fullmatch(fingerprint):
        raise ManifestValidationError("fingerprint must be a sha256-prefixed hexadecimal digest")
    expected_fingerprint = fingerprint_manifest(manifest)
    if fingerprint != expected_fingerprint:
        raise ManifestValidationError("manifest fingerprint does not match canonical content")


def _item_dict(item: Mapping[str, Any] | MediaLink) -> dict[str, Any]:
    if isinstance(item, MediaLink):
        return item.as_item()
    if not isinstance(item, Mapping):
        raise ManifestValidationError("media items must be mappings or MediaLink values")
    return copy.deepcopy(dict(item))


def _validate_youtube_items(items: Any) -> None:
    if not isinstance(items, list):
        raise ManifestValidationError("youtube must be a list")
    ids: set[str] = set()
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise ManifestValidationError(f"youtube[{index}] must be an object")
        _reject_additional_properties(item, _YOUTUBE_FIELDS, f"youtube[{index}]")
        video_id = item.get("video_id")
        canonical = item.get("canonical_url")
        original = item.get("original_url")
        if not isinstance(video_id, str) or not YOUTUBE_VIDEO_ID_RE.fullmatch(video_id):
            raise ManifestValidationError(f"youtube[{index}].video_id is invalid")
        if video_id in ids:
            raise ManifestValidationError("youtube video IDs must be deduplicated")
        ids.add(video_id)
        if canonical != f"https://www.youtube.com/watch?v={video_id}":
            raise ManifestValidationError(f"youtube[{index}].canonical_url is not canonical")
        if not isinstance(original, str) or not original:
            raise ManifestValidationError(f"youtube[{index}].original_url is required")
        _validate_optional_post_number(item, index, "youtube")


def _validate_export_items(items: Any) -> None:
    if not isinstance(items, list):
        raise ManifestValidationError("export_only must be a list")
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise ManifestValidationError(f"export_only[{index}] must be an object")
        _reject_additional_properties(item, _EXPORT_FIELDS, f"export_only[{index}]")
        if item.get("kind") not in {"bandcamp", "soundcloud"}:
            raise ManifestValidationError(f"export_only[{index}].kind is invalid")
        if item.get("disposition") != "export_only":
            raise ManifestValidationError(f"export_only[{index}] must be marked export_only")
        if not isinstance(item.get("url"), str) or not item["url"]:
            raise ManifestValidationError(f"export_only[{index}].url is required")
        _validate_optional_post_number(item, index, "export_only")


def _validate_rejected_items(items: Any) -> None:
    if not isinstance(items, list):
        raise ManifestValidationError("rejected must be a list")
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise ManifestValidationError(f"rejected[{index}] must be an object")
        _reject_additional_properties(item, _REJECTED_FIELDS, f"rejected[{index}]")
        if not isinstance(item.get("url"), str) or not item["url"]:
            raise ManifestValidationError(f"rejected[{index}].url is required")
        if not isinstance(item.get("reason"), str) or not item["reason"]:
            raise ManifestValidationError(f"rejected[{index}].reason is required")
        _validate_optional_post_number(item, index, "rejected")


def _validate_optional_post_number(item: Mapping[str, Any], index: int, section: str) -> None:
    if "post_number" in item and (
        not isinstance(item["post_number"], str) or not item["post_number"].isdigit()
    ):
        raise ManifestValidationError(f"{section}[{index}].post_number is invalid")


def _reject_additional_properties(
    value: Mapping[str, Any], allowed: frozenset[str], path: str
) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ManifestValidationError(
            f"{path} contains unknown properties: {', '.join(unknown)}"
        )
