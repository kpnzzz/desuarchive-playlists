"""Installed-desktop OAuth and fail-closed OS keyring storage.

Only the predefined read and write YouTube profiles are represented here.  The
module intentionally does not provide a filesystem token cache, a console/OOB
flow, or a web-client flow.  The Google libraries are imported lazily so
offline manifest tooling and its tests remain usable before optional runtime
dependencies are installed.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
from typing import Any, Callable, Mapping, Sequence

from .youtube import (
    OAUTH_PROFILE_READ,
    OAUTH_PROFILE_WRITE,
    profile_for_scopes,
    scopes_for_profile,
)


DEFAULT_KEYRING_SERVICE = "desuarchive-playlists.youtube"
DEFAULT_KEYRING_USERNAME = "oauth-credentials"
OAUTH_REFRESH_FAILURE = "reauthorization_required"


class OAuthError(RuntimeError):
    """Base class for local OAuth lifecycle failures."""


class KeyringUnavailableError(OAuthError):
    """Raised rather than falling back to plaintext token storage."""


class OAuthConfigurationError(OAuthError):
    """Raised for non-desktop, malformed, or over-scoped client data."""


class ReauthorizationRequired(OAuthError):
    """Raised when a refresh token is invalid or a grant is no longer usable."""


def _secure_backend(backend: Any) -> bool:
    """Return whether a keyring backend is one of the recognized OS stores."""

    module = str(getattr(type(backend), "__module__", ""))
    name = str(getattr(type(backend), "__name__", ""))
    # keyring's concrete backends have changed module capitalization over time;
    # these are the OS-backed implementations supported by the package.
    recognized = (
        "keyring.backends.SecretService" in module,
        "keyring.backends.kwallet" in module,
        "keyring.backends.macOS" in module,
        "keyring.backends.Windows" in module,
        "keyring.backends.libsecret" in module,
    )
    if any(recognized):
        return True
    # A configured ChainerBackend is safe only when all selected backends are
    # recognized OS stores.  Do not trust a generic class name on its own.
    if "ChainerBackend" in name:
        children = getattr(backend, "backends", None)
        return bool(children) and all(_secure_backend(child) for child in children)
    return False


class TokenStore:
    """Store credential JSON in a recognized OS keyring, never SQLite/files."""

    def __init__(
        self,
        *,
        service: str = DEFAULT_KEYRING_SERVICE,
        username: str = DEFAULT_KEYRING_USERNAME,
        backend: Any | None = None,
        keyring_backend: Any | None = None,
    ) -> None:
        if backend is not None and keyring_backend is not None:
            raise ValueError("provide only one keyring backend")
        self.service = str(service)
        self.username = str(username)
        self._backend = backend if backend is not None else keyring_backend
        self._checked = False

    def _get_backend(self) -> Any:
        if self._backend is not None:
            # Explicit backends are dependency-injection seams for tests.  A
            # production caller leaves this unset and gets the strict check.
            if not all(callable(getattr(self._backend, method, None)) for method in ("get_password", "set_password", "delete_password")):
                raise KeyringUnavailableError("configured keyring backend is incomplete")
            self._checked = True
            return self._backend
        if self._checked:
            return self._backend
        try:
            import keyring  # type: ignore[import-not-found]
        except ImportError as exc:
            raise KeyringUnavailableError("OS keyring support is unavailable; refusing plaintext token storage") from exc
        try:
            backend = keyring.get_keyring()
        except Exception as exc:
            raise KeyringUnavailableError("could not determine the OS keyring backend") from exc
        if not _secure_backend(backend):
            raise KeyringUnavailableError("no recognized secure OS keyring is configured")
        self._backend = backend
        self._checked = True
        return backend

    def get(self) -> dict[str, Any] | None:
        backend = self._get_backend()
        try:
            raw = backend.get_password(self.service, self.username)
        except Exception as exc:
            raise KeyringUnavailableError("could not read the OS keyring") from exc
        if raw is None:
            return None
        try:
            value = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            raise OAuthError("stored OAuth credential record is invalid") from exc
        if not isinstance(value, dict):
            raise OAuthError("stored OAuth credential record is not an object")
        return value

    def put(self, credentials: Mapping[str, Any] | Any) -> None:
        value = credentials_to_dict(credentials)
        _validate_credential_record(value)
        backend = self._get_backend()
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        try:
            backend.set_password(self.service, self.username, raw)
        except Exception as exc:
            raise KeyringUnavailableError("could not write the OS keyring") from exc

    set = put

    def delete(self) -> None:
        backend = self._get_backend()
        try:
            backend.delete_password(self.service, self.username)
        except Exception as exc:
            # keyring backends differ in their not-found exception classes.
            message = str(exc).lower()
            class_name = exc.__class__.__name__.lower()
            if (
                "not found" not in message
                and "no password" not in message
                and "no secret" not in message
                and "no such" not in message
                and "notfound" not in class_name
            ):
                raise KeyringUnavailableError("could not delete the OS keyring record") from exc

    clear = delete

    def access_token(self) -> str:
        value = self.get()
        if not value or not isinstance(value.get("token"), str) or not value["token"]:
            raise ReauthorizationRequired("no usable local OAuth access token is available")
        return value["token"]

    def refresh_token(self) -> str:
        value = self.get()
        if not value or not isinstance(value.get("refresh_token"), str) or not value["refresh_token"]:
            raise ReauthorizationRequired("no usable local OAuth refresh token is available")
        return value["refresh_token"]


def _validate_credential_record(value: Mapping[str, Any], *, expected_profile: str | None = None) -> str:
    if not isinstance(value.get("token"), str) or not value["token"]:
        raise OAuthError("OAuth credentials do not contain an access token")
    if not isinstance(value.get("refresh_token"), str) or not value["refresh_token"]:
        raise OAuthError("offline OAuth credentials do not contain a refresh token")
    scopes = value.get("scopes", value.get("scope"))
    if scopes is None:
        raise OAuthConfigurationError("OAuth credentials do not declare granted scopes")
    if isinstance(scopes, str):
        scopes = scopes.split()
    if not isinstance(scopes, (list, tuple, set)):
        raise OAuthConfigurationError("OAuth scopes must be one predefined profile")
    try:
        profile = profile_for_scopes(scopes)
    except Exception as exc:
        raise OAuthConfigurationError("OAuth scopes are not an accepted read or write profile") from exc
    if expected_profile is not None and profile != expected_profile:
        raise OAuthConfigurationError(f"OAuth credentials do not match the {expected_profile} profile")
    return profile


def _profile_from_store_metadata(store: Any) -> str:
    """Derive the only profile permitted by the local OAuth lifecycle record."""

    metadata = store.get_oauth_metadata()
    if metadata is None:
        raise OAuthConfigurationError("OAuth metadata is missing; authorize the requested profile")
    if bool(metadata.get("reauthorization_required")):
        raise ReauthorizationRequired("the stored OAuth grant requires explicit reauthorization")
    try:
        return profile_for_scopes(metadata["scopes"])
    except Exception as exc:
        raise OAuthConfigurationError("stored OAuth metadata has no accepted profile") from exc


def credentials_to_dict(credentials: Mapping[str, Any] | Any) -> dict[str, Any]:
    """Extract only serializable credential data without printing secrets."""

    if isinstance(credentials, Mapping):
        return dict(credentials)
    to_json = getattr(credentials, "to_json", None)
    if callable(to_json):
        try:
            value = json.loads(to_json())
        except (TypeError, json.JSONDecodeError) as exc:
            raise OAuthError("OAuth credentials could not be serialized") from exc
        if isinstance(value, dict):
            # Google credentials may expose scopes under either name.
            if "scopes" not in value:
                scopes = getattr(credentials, "scopes", None) or getattr(credentials, "granted_scopes", None)
                if scopes:
                    value["scopes"] = list(scopes) if not isinstance(scopes, str) else scopes.split()
            return value
    value: dict[str, Any] = {}
    for key in ("token", "refresh_token", "token_uri", "client_id", "client_secret", "scopes", "expiry"):
        item = getattr(credentials, key, None)
        if item is not None:
            if isinstance(item, datetime):
                item = item.isoformat()
            value[key] = item
    if value:
        return value
    raise OAuthError("OAuth credentials are not serializable")


def load_desktop_client_config(path: str | Path) -> dict[str, Any]:
    """Load and validate a Google installed-app client configuration."""

    path = Path(path)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise OAuthConfigurationError("could not read the desktop OAuth client configuration") from exc
    if not isinstance(value, dict) or "installed" not in value or "web" in value:
        raise OAuthConfigurationError("only an installed desktop OAuth client is accepted")
    installed = value["installed"]
    required = {"client_id", "auth_uri", "token_uri"}
    if not isinstance(installed, dict) or not required.issubset(installed):
        raise OAuthConfigurationError("desktop OAuth client configuration is incomplete")
    return value


@dataclass(frozen=True)
class AuthorizationResult:
    """Non-secret result of a completed authorization."""

    scopes: tuple[str, ...]
    authorized_at: str


class DesktopOAuth:
    """Run the Google installed-app loopback flow with explicit PKCE/state."""

    def __init__(
        self,
        token_store: TokenStore,
        *,
        flow_factory: Callable[..., Any] | None = None,
        state_factory: Callable[[], str] | None = None,
        verifier_factory: Callable[[], str] | None = None,
    ) -> None:
        self.token_store = token_store
        self.flow_factory = flow_factory
        self.state_factory = state_factory or (lambda: secrets.token_urlsafe(32))
        self.verifier_factory = verifier_factory or (lambda: secrets.token_urlsafe(64))

    def _factory(self) -> Callable[..., Any]:
        if self.flow_factory is not None:
            return self.flow_factory
        try:
            from google_auth_oauthlib.flow import InstalledAppFlow  # type: ignore[import-not-found]
        except ImportError as exc:
            raise OAuthError("google-auth-oauthlib is required for desktop authorization") from exc
        return InstalledAppFlow.from_client_secrets_file

    def authorize(
        self,
        client_config_path: str | Path,
        *,
        browser: str | None = None,
        profile: str = OAUTH_PROFILE_READ,
        request_fresh_offline_grant: bool = False,
    ) -> AuthorizationResult:
        load_desktop_client_config(client_config_path)
        expected_scopes = scopes_for_profile(profile)
        state = self.state_factory()
        verifier = self.verifier_factory()
        if not isinstance(state, str) or len(state) < 16 or not isinstance(verifier, str) or len(verifier) < 43:
            raise OAuthError("authorization state or PKCE verifier is too short")
        factory = self._factory()
        try:
            flow = factory(
                str(client_config_path),
                scopes=list(expected_scopes),
                code_verifier=verifier,
                autogenerate_code_verifier=False,
            )
            kwargs: dict[str, Any] = {
                "host": "127.0.0.1",
                "bind_addr": "127.0.0.1",
                "port": 0,
                "open_browser": True,
                "redirect_uri_trailing_slash": False,
                "state": state,
                "code_challenge_method": "S256",
            }
            if browser is not None:
                kwargs["browser"] = browser
            if request_fresh_offline_grant:
                # google-auth-oauthlib requests offline access by default, but
                # Google may omit a new refresh token when the user has already
                # granted this client.  Explicit consent is needed for the
                # reauthorization lifecycle to obtain and store a fresh one.
                kwargs["access_type"] = "offline"
                kwargs["prompt"] = "consent"
            credentials = flow.run_local_server(**kwargs)
        except Exception as exc:
            # Do not include exception text: OAuth libraries can echo a URL or
            # response containing a code/token.
            raise OAuthError("desktop OAuth authorization failed") from exc
        value = credentials_to_dict(credentials)
        _validate_credential_record(value, expected_profile=profile)
        self.token_store.put(value)
        scopes = value["scopes"]
        if isinstance(scopes, str):
            scopes = scopes.split()
        return AuthorizationResult(tuple(sorted(str(scope) for scope in scopes)), _now_utc())

    def delete_local(self, store: Any | None = None) -> None:
        self.token_store.delete()
        if store is not None:
            store.delete_youtube_data()

    def reauthorize(
        self,
        client_config_path: str | Path,
        *,
        store: Any | None = None,
        browser: str | None = None,
        profile: str = OAUTH_PROFILE_READ,
    ) -> AuthorizationResult:
        # A profile transition invalidates API-derived channel/validation
        # state, but the durable global backlog and its provenance are local
        # write state and must survive so quota windows can resume later.
        self.token_store.delete()
        if store is not None:
            store.delete_youtube_data(preserve_backlog=True)
        return self.authorize(
            client_config_path,
            browser=browser,
            profile=profile,
            request_fresh_offline_grant=True,
        )

    def revoke(self, client: Any, store: Any | None = None) -> None:
        token = self.token_store.refresh_token()
        try:
            client.revoke(token)
        except Exception as exc:
            # The local credential remains available for an explicit retry; do
            # not claim revocation succeeded when the endpoint was unreachable.
            raise OAuthError("Google token revocation failed; local credentials were retained") from exc
        self.delete_local(store)

    def mark_refresh_failure(self, store: Any | None = None) -> None:
        self.token_store.delete()
        if store is not None:
            store.mark_oauth_reauthorization_required()

    def authorized_profile(self, *, store: Any | None = None) -> str:
        """Validate the keyring grant and optionally bind it to local metadata."""

        value = self.token_store.get()
        if value is None:
            raise ReauthorizationRequired("authorize before using the YouTube API")
        actual_profile = _validate_credential_record(value)
        if store is not None:
            expected_profile = _profile_from_store_metadata(store)
            if actual_profile != expected_profile:
                raise OAuthConfigurationError("keyring OAuth grant does not match local OAuth metadata")
        return actual_profile

    def authorized_session(self, *, profile: str | None = None, store: Any | None = None) -> Any:
        value = self.token_store.get()
        if value is None:
            raise ReauthorizationRequired("authorize before using the YouTube API")
        actual_profile = self.authorized_profile(store=store)
        if profile is not None and actual_profile != profile:
            raise OAuthConfigurationError(f"OAuth credentials do not match the {profile} profile")
        try:
            from google.oauth2.credentials import Credentials  # type: ignore[import-not-found]
            from google.auth.transport.requests import AuthorizedSession  # type: ignore[import-not-found]
        except ImportError as exc:
            raise OAuthError("google-auth is required for YouTube API access") from exc
        try:
            credentials = Credentials(
                token=value["token"],
                refresh_token=value.get("refresh_token"),
                token_uri=value.get("token_uri"),
                client_id=value.get("client_id"),
                client_secret=value.get("client_secret"),
                scopes=list(scopes_for_profile(actual_profile)),
            )
            return AuthorizedSession(credentials)
        except Exception as exc:
            raise OAuthError("stored OAuth credentials could not create an authorized session") from exc

    def refresh(self, store: Any | None = None) -> dict[str, Any]:
        """Refresh once and fail closed on an invalid/revoked grant."""

        value = self.token_store.get()
        if value is None:
            raise ReauthorizationRequired("authorize before refreshing YouTube credentials")
        actual_profile = self.authorized_profile(store=store)
        try:
            from google.auth.transport.requests import Request  # type: ignore[import-not-found]
            from google.oauth2.credentials import Credentials  # type: ignore[import-not-found]
            credentials = Credentials(
                token=value["token"],
                refresh_token=value.get("refresh_token"),
                token_uri=value.get("token_uri"),
                client_id=value.get("client_id"),
                client_secret=value.get("client_secret"),
                scopes=list(scopes_for_profile(actual_profile)),
            )
            credentials.refresh(Request())
            refreshed = credentials_to_dict(credentials)
            refreshed.setdefault("refresh_token", value["refresh_token"])
            if "scopes" not in refreshed and "scopes" in value:
                refreshed["scopes"] = value["scopes"]
            _validate_credential_record(refreshed)
            self.token_store.put(refreshed)
            if store is not None:
                store.mark_oauth_refreshed()
            return refreshed
        except ReauthorizationRequired:
            raise
        except Exception as exc:
            self.mark_refresh_failure(store)
            raise ReauthorizationRequired("the Google grant is no longer usable; reauthorize explicitly") from exc


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


__all__ = [
    "AuthorizationResult",
    "DEFAULT_KEYRING_SERVICE",
    "DEFAULT_KEYRING_USERNAME",
    "DesktopOAuth",
    "OAuthManager",
    "KeyringUnavailableError",
    "OAuthConfigurationError",
    "OAuthError",
    "OSKeyringTokenStore",
    "ReauthorizationRequired",
    "TokenStore",
    "CredentialsStore",
    "credentials_to_dict",
    "load_desktop_client_config",
]


# Descriptive compatibility spelling for callers that want to make the
# fail-closed storage policy explicit at the call site.
OSKeyringTokenStore = TokenStore
OAuthManager = DesktopOAuth
CredentialsStore = TokenStore
