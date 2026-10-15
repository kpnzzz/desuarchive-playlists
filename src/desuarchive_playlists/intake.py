"""Security and shape validation at the companion intake boundary."""

from __future__ import annotations

import json
import re
from typing import Any, Mapping
from urllib.parse import urlsplit

from .manifest import ManifestValidationError, validate_manifest


MAX_MANIFEST_BYTES = 1024 * 1024
_THREAD_SOURCE_RE = re.compile(r"^/mu/thread/([0-9]+)/$")


class IntakeValidationError(ValueError):
    """Raised when an HTTP payload is unsafe or not an accepted manifest."""


def parse_manifest_payload(payload: bytes, *, max_bytes: int = MAX_MANIFEST_BYTES) -> dict[str, Any]:
    if not isinstance(payload, bytes):
        raise IntakeValidationError("manifest payload must be bytes")
    if len(payload) > max_bytes:
        raise IntakeValidationError("manifest payload exceeds the size limit")
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise IntakeValidationError("manifest payload must be UTF-8") from exc
    try:
        value = json.loads(text, object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise IntakeValidationError("manifest payload is not valid JSON") from exc
    if not isinstance(value, dict):
        raise IntakeValidationError("manifest payload must be a JSON object")
    return validate_intake_manifest(value)


def validate_intake_manifest(manifest: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(manifest, Mapping):
        raise IntakeValidationError("manifest must be an object")
    try:
        validate_manifest(manifest)
    except ManifestValidationError as exc:
        raise IntakeValidationError(str(exc)) from exc
    if not manifest["complete"]:
        raise IntakeValidationError("incomplete manifests cannot be submitted")
    source_url = manifest["source_url"]
    try:
        parsed = urlsplit(source_url)
        source_port = parsed.port
    except ValueError as exc:
        raise IntakeValidationError("source_url is not a valid URL") from exc
    if (
        parsed.scheme != "https"
        or parsed.netloc != "desuarchive.org"
        or parsed.username is not None
        or parsed.password is not None
        or source_port is not None
        or parsed.query
        or parsed.fragment
    ):
        raise IntakeValidationError("source_url must be the exact Desuarchive origin")
    match = _THREAD_SOURCE_RE.fullmatch(parsed.path)
    if not match or match.group(1) != manifest["thread_number"]:
        raise IntakeValidationError("source_url must match the manifest /mu/ thread identity")
    # Return an ordinary detached dictionary so callers cannot mutate a
    # caller-owned mapping while it is being persisted.
    return json.loads(json.dumps(dict(manifest), ensure_ascii=False))


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key: {key}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON constant is not permitted: {value}")
