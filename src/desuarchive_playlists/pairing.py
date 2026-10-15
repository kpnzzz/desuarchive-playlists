"""Versioned, exact-loopback pairing credentials for the local companion."""

from __future__ import annotations

from dataclasses import dataclass
import base64
import binascii
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
from urllib.parse import urlsplit


PAIRING_VERSION = 1
PAIRING_VERSION_HEADER = "X-Desuarchive-Pairing-Version"
PAIRING_SECRET_HEADER = "X-Desuarchive-Pairing-Secret"
_PAIRING_FIELDS = frozenset({"version", "endpoint", "extension_origin", "secret"})
_ENDPOINT_RE = re.compile(r"^http://127\.0\.0\.1:([1-9][0-9]{0,4})$")
_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_ORIGIN_FULL_RE = re.compile(r"^moz-extension://([A-Za-z0-9._@-]+)$")
_ORIGIN_RE = re.compile(r"^[A-Za-z0-9._@-]+$")


class PairingError(ValueError):
    """Raised when a pairing record is malformed or insecure."""


@dataclass(frozen=True, repr=False)
class Pairing:
    """The only credential accepted by the companion HTTP intake.

    The secret is intentionally omitted from ``repr`` so accidental exception
    or debug output cannot disclose it.
    """

    version: int
    endpoint: str
    extension_origin: str
    secret: str

    def __post_init__(self) -> None:
        _validate_version(self.version)
        object.__setattr__(self, "endpoint", validate_loopback_endpoint(self.endpoint))
        object.__setattr__(self, "extension_origin", validate_extension_origin(self.extension_origin))
        object.__setattr__(self, "secret", validate_secret(self.secret))

    def __repr__(self) -> str:
        return (
            "Pairing(version={!r}, endpoint={!r}, extension_origin={!r}, secret='<redacted>')"
        ).format(self.version, self.endpoint, self.extension_origin)

    @classmethod
    def generate(cls, endpoint: str, extension_origin: str) -> "Pairing":
        return cls(
            version=PAIRING_VERSION,
            endpoint=endpoint,
            extension_origin=extension_origin,
            secret=secrets.token_urlsafe(32),
        )

    @classmethod
    def from_dict(cls, value: object) -> "Pairing":
        if not isinstance(value, dict):
            raise PairingError("pairing record must be an object")
        unknown = sorted(set(value) - _PAIRING_FIELDS)
        missing = sorted(_PAIRING_FIELDS - set(value))
        if unknown:
            raise PairingError(f"pairing record has unknown fields: {', '.join(unknown)}")
        if missing:
            raise PairingError(f"pairing record is missing fields: {', '.join(missing)}")
        return cls(
            version=value["version"],
            endpoint=value["endpoint"],
            extension_origin=value["extension_origin"],
            secret=value["secret"],
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "version": self.version,
            "endpoint": self.endpoint,
            "extension_origin": self.extension_origin,
            "secret": self.secret,
        }

    def validate_request(self, version_header: str | None, secret_header: str | None, origin: str | None) -> bool:
        """Return whether all request credentials match exactly.

        Constant-time comparison is used for the secret.  A malformed value is
        simply unauthorized, keeping the HTTP layer from disclosing detail.
        """

        if version_header != str(self.version) or origin != self.extension_origin:
            return False
        if not isinstance(secret_header, str) or not _SECRET_RE.fullmatch(secret_header):
            return False
        return hmac.compare_digest(secret_header.encode("ascii"), self.secret.encode("ascii"))


def validate_loopback_endpoint(value: object) -> str:
    if not isinstance(value, str) or not value or not _ENDPOINT_RE.fullmatch(value):
        raise PairingError("pairing endpoint must be a string")
    port_text = _ENDPOINT_RE.fullmatch(value).group(1)
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise PairingError("pairing endpoint port must be between 1 and 65535")
    parsed = urlsplit(value)
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise PairingError("pairing endpoint must be exact http://127.0.0.1:<port>")
    # The regular expression above is intentionally stricter than URL
    # parsing: it prevents aliases, leading-zero ports, and alternate URL
    # spellings from producing a pairing record the server cannot reproduce.
    if parsed.port != port:
        raise PairingError("pairing endpoint port is invalid")
    return value


def _validate_version(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value != PAIRING_VERSION:
        raise PairingError(f"unsupported pairing version: {value!r}")
    return PAIRING_VERSION


def validate_extension_origin(value: object) -> str:
    if not isinstance(value, str) or not value or not _ORIGIN_FULL_RE.fullmatch(value):
        raise PairingError("extension origin must be a string")
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError as exc:
        raise PairingError("extension origin has an invalid port") from exc
    if (
        parsed.scheme != "moz-extension"
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or port is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or not _ORIGIN_RE.fullmatch(parsed.netloc)
    ):
        raise PairingError("extension origin must be an exact moz-extension origin")
    return value


def validate_secret(value: object) -> str:
    if not isinstance(value, str) or not _SECRET_RE.fullmatch(value):
        raise PairingError("pairing secret has an invalid format")
    try:
        decoded = base64.urlsafe_b64decode(value + "=")
    except (ValueError, binascii.Error) as exc:
        raise PairingError("pairing secret is not valid base64url") from exc
    if len(decoded) != 32:
        raise PairingError("pairing secret must encode 32 bytes")
    return value


def _ensure_private_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    _check_private_directory(path)


def _check_private_directory(path: Path) -> None:
    if not path.is_dir():
        raise PairingError(f"pairing directory does not exist: {path}")
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise PairingError(f"pairing directory is not private: {path}")


def _ensure_private_file(path: Path) -> None:
    if path.exists() and stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise PairingError(f"pairing file is not private: {path}")


def write_pairing(path: str | Path, pairing: Pairing) -> None:
    """Atomically write one mode-0600 pairing record."""

    if not isinstance(pairing, Pairing):
        raise PairingError("pairing must be a Pairing instance")
    destination = Path(path)
    _ensure_private_directory(destination.parent)
    _ensure_private_file(destination)
    payload = json.dumps(pairing.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    temporary: Path | None = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{destination.name}.", dir=destination.parent
        )
        temporary = Path(temporary_name)
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        temporary = None
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass


def read_pairing(path: str | Path) -> Pairing:
    destination = Path(path)
    if not destination.is_file():
        raise PairingError(f"pairing file does not exist: {destination}")
    _check_private_directory(destination.parent)
    _ensure_private_file(destination)
    try:
        value = json.loads(
            destination.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        raise PairingError("pairing file is not valid UTF-8 JSON") from exc
    return Pairing.from_dict(value)


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate pairing field: {key}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON constant is not permitted: {value}")
