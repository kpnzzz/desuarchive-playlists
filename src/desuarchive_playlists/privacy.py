"""The local companion's YouTube API privacy notice."""

from __future__ import annotations

GOOGLE_PRIVACY_POLICY_URL = "https://policies.google.com/privacy"
GOOGLE_SECURITY_URL = "https://myaccount.google.com/permissions"
YOUTUBE_API_SERVICES_URL = "https://developers.google.com/youtube/terms/api-services-terms-of-service"


def build_privacy_notice(*, channel_id: str | None = None, visibility: str = "private") -> str:
    """Return the notice shown before YouTube read access and later writes."""

    channel = channel_id or "not yet selected"
    return (
        "This local companion uses YouTube API Services with the youtube.readonly "
        "scope to discover channels owned by the authorized Google identity and "
        "to validate requested video IDs. It stores OAuth credentials only in "
        "the operating system keyring, and stores selected channel metadata, "
        "validation outcomes, and quota/read audit records locally. A separate "
        "explicit youtube.force-ssl profile is required for the opt-in writer; "
        "this read-only grant cannot create or modify playlists.\n\n"
        f"Target channel: {channel}\n"
        f"Planned playlist visibility: {visibility}\n\n"
        "Manual writes require review and exact approval. Unattended operation "
        "requires an express opt-in to a standing policy for the selected channel. "
        "It stores manually triggered captures in a private local inbox and "
        "creates private playlists and adds videos under that policy. The local "
        "dashboard can pause unattended processing. Revoke access from this "
        "companion when finished; local "
        "deletion alone does not revoke Google's grant.\n\n"
        f"Google Privacy Policy: {GOOGLE_PRIVACY_POLICY_URL}\n"
        f"Google account security and connected-app permissions: {GOOGLE_SECURITY_URL}\n"
        f"YouTube API Services terms: {YOUTUBE_API_SERVICES_URL}"
    )


PRIVACY_NOTICE = build_privacy_notice()


__all__ = [
    "GOOGLE_PRIVACY_POLICY_URL",
    "GOOGLE_SECURITY_URL",
    "PRIVACY_NOTICE",
    "YOUTUBE_API_SERVICES_URL",
    "build_privacy_notice",
]
