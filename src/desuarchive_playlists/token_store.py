"""Compatibility exports for fail-closed OS keyring token storage."""

from .oauth import (  # noqa: F401
    DEFAULT_KEYRING_SERVICE,
    DEFAULT_KEYRING_USERNAME,
    KeyringUnavailableError,
    OSKeyringTokenStore,
    TokenStore,
)

__all__ = [
    "DEFAULT_KEYRING_SERVICE",
    "DEFAULT_KEYRING_USERNAME",
    "KeyringUnavailableError",
    "OSKeyringTokenStore",
    "TokenStore",
]
