"""Pure, deterministic dry-run reviews for immutable manifests.

The review layer deliberately has no network, OAuth, clock, filesystem, or
SQLite dependency.  It turns one validated manifest into the exact local
operation that a later writer *could* perform.  Slice 4 cannot select a
YouTube channel or write remotely, so every review is explicitly marked
``write_eligible=False`` and scoped to local manifest approval only.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from .manifest import validate_manifest


REVIEW_SCHEMA_VERSION = 1
PLAYLIST_CREATE_QUOTA_UNITS = 50
VIDEO_INSERT_QUOTA_UNITS = 50
DEFAULT_TARGET_CHANNEL = "not_configured"
APPROVAL_SCOPE_MANIFEST_ONLY = "manifest_only"


def estimate_quota(video_count: int) -> int:
    """Return the deterministic write estimate for one playlist operation.

    YouTube playlist creation costs 50 units and each playlist-item insertion
    costs 50 units.  Validation reads, retries, and other future operations
    are deliberately not included in this dry-run estimate.
    """

    if isinstance(video_count, bool) or not isinstance(video_count, int) or video_count < 0:
        raise ValueError("video_count must be a non-negative integer")
    return PLAYLIST_CREATE_QUOTA_UNITS + VIDEO_INSERT_QUOTA_UNITS * video_count


def build_quota_summary(video_count: int) -> dict[str, Any]:
    """Build the stable quota section used by :func:`build_review`."""

    return {
        "playlist_create_units": PLAYLIST_CREATE_QUOTA_UNITS,
        "video_insert_units": VIDEO_INSERT_QUOTA_UNITS,
        "video_count": video_count,
        "estimated_units": estimate_quota(video_count),
        "daily_budget_units": None,
        "budget_status": "unconfigured",
        "caveats": [
            "estimate covers one playlist creation and one insertion per YouTube video",
            "validation reads, retries, and other future API requests are not included",
            "daily quota safety budget is not configured",
        ],
    }


def build_review(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Return a full deterministic dry-run review for one complete manifest.

    The returned mapping contains detached copies of every operation-relevant
    manifest section.  It is safe for callers to mutate their copy; persisted
    approval code stores the canonical JSON representation of this result and
    never writes it back into the canonical manifest.
    """

    validate_manifest(manifest)
    if not manifest["complete"]:
        raise ValueError("only complete manifests can be reviewed")

    youtube = copy.deepcopy(list(manifest["youtube"]))
    return {
        "review_version": REVIEW_SCHEMA_VERSION,
        "fingerprint": str(manifest["fingerprint"]),
        "thread_number": str(manifest["thread_number"]),
        "subject": str(manifest["subject"]),
        "source_url": str(manifest["source_url"]),
        "playlist": copy.deepcopy(dict(manifest["playlist"])),
        "target_channel": DEFAULT_TARGET_CHANNEL,
        "youtube": youtube,
        "export_only": copy.deepcopy(list(manifest["export_only"])),
        "rejected": copy.deepcopy(list(manifest["rejected"])),
        "quota": build_quota_summary(len(youtube)),
        "approval_scope": APPROVAL_SCOPE_MANIFEST_ONLY,
        "write_eligible": False,
    }


# Naming aliases make the pure seam explicit to callers that prefer a verb
# matching the CLI command.
create_review = build_review
generate_review = build_review
review_manifest = build_review

# Slice 5 keeps channel-bound review construction separate from the
# manifest-only review, while re-exporting the public builder here for callers
# that already import the review module.
from .youtube import (  # noqa: E402
    APPROVAL_SCOPE_CHANNEL_BOUND,
    build_channel_review,
    channel_review_fingerprint,
)
calculate_quota_estimate = estimate_quota
quota_estimate = estimate_quota


__all__ = [
    "APPROVAL_SCOPE_MANIFEST_ONLY",
    "DEFAULT_TARGET_CHANNEL",
    "PLAYLIST_CREATE_QUOTA_UNITS",
    "REVIEW_SCHEMA_VERSION",
    "VIDEO_INSERT_QUOTA_UNITS",
    "build_quota_summary",
    "build_review",
    "calculate_quota_estimate",
    "create_review",
    "estimate_quota",
    "generate_review",
    "quota_estimate",
    "review_manifest",
    "APPROVAL_SCOPE_CHANNEL_BOUND",
    "build_channel_review",
    "channel_review_fingerprint",
]
