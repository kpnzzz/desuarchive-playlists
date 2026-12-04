"""Authenticated loopback HTTP intake for the Firefox companion seam."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
from urllib.parse import urlsplit

from .automation_inbox import ManifestInbox
from .intake import IntakeValidationError, MAX_MANIFEST_BYTES, parse_manifest_payload
from .pairing import (
    PAIRING_SECRET_HEADER,
    PAIRING_VERSION_HEADER,
    Pairing,
)
from .storage import ManifestConflictError, ManifestStore, StorageError


# The public intake route is intentionally a single literal path.  Keep the
# old symbol as a name-level compatibility alias; the old URL is not routed.
MANIFESTS_PATH = "/v1/manifests"
MANIFEST_PATH = MANIFESTS_PATH
INTAKE_PATH = MANIFESTS_PATH
_REQUIRED_PREFLIGHT_HEADERS = frozenset({
    "authorization",
    "content-type",
})
_LEGACY_PREFLIGHT_HEADERS = frozenset({
    "content-type",
    PAIRING_SECRET_HEADER.lower(),
    PAIRING_VERSION_HEADER.lower(),
})


class CompanionHTTPServer(ThreadingHTTPServer):
    """A server that can only be constructed on IPv4 loopback."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], store: ManifestStore, pairing: Pairing, *, inbox: ManifestInbox | None = None):
        host, port = server_address
        if host != "127.0.0.1":
            raise ValueError("companion server must bind exactly to 127.0.0.1")
        expected_endpoint = f"http://127.0.0.1:{port}"
        if pairing.endpoint != expected_endpoint:
            raise ValueError("pairing endpoint does not match the exact server endpoint")
        self.store = store
        self.pairing = pairing
        self.inbox = inbox
        super().__init__(server_address, CompanionRequestHandler)


class CompanionRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "DesuarchiveCompanion/1"

    def do_OPTIONS(self) -> None:
        if not self._valid_endpoint_request(require_auth=False):
            return
        if self._single_header("Access-Control-Request-Method") != "POST":
            self._respond(HTTPStatus.FORBIDDEN, {"error": "forbidden"}, cors=True)
            return
        requested = self._header_values("Access-Control-Request-Headers")
        if requested not in {_REQUIRED_PREFLIGHT_HEADERS, _LEGACY_PREFLIGHT_HEADERS}:
            self._respond(HTTPStatus.FORBIDDEN, {"error": "forbidden"}, cors=True)
            return
        self._respond(HTTPStatus.NO_CONTENT, None, cors=True, extra_headers={
            "Access-Control-Allow-Methods": "POST, OPTIONS",
            "Access-Control-Allow-Headers": ", ".join(sorted(requested)),
            "Access-Control-Max-Age": "300",
        })

    def do_POST(self) -> None:
        if not self._valid_endpoint_request(require_auth=True):
            return
        content_types = self.headers.get_all("Content-Type", [])
        if len(content_types) != 1:
            self._respond(HTTPStatus.BAD_REQUEST, {"error": "content_type_required"}, cors=True)
            return
        content_type = content_types[0]
        if not _is_json_content_type(content_type):
            self._respond(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "content_type_required"}, cors=True)
            return
        encodings = self.headers.get_all("Content-Encoding", [])
        if len(encodings) > 1:
            self._respond(HTTPStatus.BAD_REQUEST, {"error": "content_encoding_required"}, cors=True)
            return
        if encodings and encodings[0].lower() not in {"", "identity"}:
            self._respond(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "content_encoding_not_supported"}, cors=True)
            return
        if self.headers.get_all("Transfer-Encoding", []):
            self._respond(HTTPStatus.BAD_REQUEST, {"error": "transfer_encoding_not_supported"}, cors=True)
            return
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1:
            self._respond(HTTPStatus.BAD_REQUEST, {"error": "content_length_required"}, cors=True)
            return
        if not re.fullmatch(r"[0-9]+", lengths[0]):
            length = -1
        else:
            length = int(lengths[0])
        if length < 0:
            self._respond(HTTPStatus.BAD_REQUEST, {"error": "content_length_invalid"}, cors=True)
            return
        if length > MAX_MANIFEST_BYTES:
            self._respond(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "payload_too_large"}, cors=True)
            return
        payload = self.rfile.read(length)
        if len(payload) != length:
            self._respond(HTTPStatus.BAD_REQUEST, {"error": "body_truncated"}, cors=True)
            return
        try:
            manifest = parse_manifest_payload(payload)
        except IntakeValidationError:
            self._respond(HTTPStatus.BAD_REQUEST, {"error": "invalid_manifest"}, cors=True)
            return
        try:
            result = self.server.store.accept_manifest(manifest)
        except ManifestConflictError:
            if self.server.inbox is not None:
                # The signed extension verifies the submitted fingerprint even
                # when this thread already has a different frozen capture.
                # Do not publish a receipt for the unaccepted capture.
                self._respond(HTTPStatus.OK, {
                    "status": "duplicate",
                    "fingerprint": manifest["fingerprint"],
                    "thread_number": manifest["thread_number"],
                    "reason": "thread_already_exported",
                }, cors=True)
                return
            self._respond(HTTPStatus.CONFLICT, {"error": "thread_already_frozen"}, cors=True)
            return
        except StorageError:
            self._respond(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "storage_error"}, cors=True)
            return
        if self.server.inbox is not None:
            try:
                self.server.inbox.write(manifest)
            except (OSError, IntakeValidationError):
                self._respond(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "storage_error"}, cors=True)
                return
        self._respond(
            HTTPStatus.OK if result.duplicate else HTTPStatus.CREATED,
            {
                "status": "duplicate" if result.duplicate else "accepted",
                "fingerprint": result.fingerprint,
                "thread_number": result.thread_number,
            },
            cors=True,
        )

    def do_GET(self) -> None:
        try:
            parsed = urlsplit(self.path)
        except ValueError:
            self._respond(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        if parsed.path != INTAKE_PATH or parsed.query or parsed.fragment:
            self._respond(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        self._respond(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method_not_allowed"}, extra_headers={"Allow": "POST, OPTIONS"})

    do_HEAD = do_GET

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """Keep parser-level errors JSON, bounded, and cache-free."""

        try:
            status = HTTPStatus(code)
        except ValueError:
            status = HTTPStatus.INTERNAL_SERVER_ERROR
        self._respond(status, {"error": status.phrase.lower().replace(" ", "_")})

    def log_message(self, _format: str, *args: object) -> None:
        # Default BaseHTTPRequestHandler logging can include a URL or header.
        # Intake security events are deliberately recorded without credentials.
        return

    def _valid_endpoint_request(self, *, require_auth: bool) -> bool:
        try:
            parsed = urlsplit(self.path)
        except ValueError:
            self._respond(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return False
        if parsed.path != INTAKE_PATH or parsed.query or parsed.fragment:
            self._respond(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return False
        if self.client_address[0] != "127.0.0.1":
            self._respond(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
            return False
        expected_host = f"127.0.0.1:{self.server.server_port}"
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0] != expected_host:
            self._respond(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
            return False
        origins = self.headers.get_all("Origin", [])
        origin = origins[0] if len(origins) == 1 else None
        if origin != self.server.pairing.extension_origin:
            self._respond(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
            return False
        if require_auth:
            versions = self.headers.get_all(PAIRING_VERSION_HEADER, [])
            secrets = self.headers.get_all(PAIRING_SECRET_HEADER, [])
            authorizations = self.headers.get_all("Authorization", [])
            valid_legacy = (
                not authorizations
                and len(versions) == 1
                and len(secrets) == 1
                and self.server.pairing.validate_request(versions[0], secrets[0], origin)
            )
            valid_bearer = False
            if len(authorizations) == 1 and not versions and not secrets:
                scheme, separator, token = authorizations[0].partition(" ")
                valid_bearer = (
                    scheme == "Bearer"
                    and separator == " "
                    and bool(token)
                    and self.server.pairing.validate_request(str(self.server.pairing.version), token, origin)
                )
            if not (valid_legacy or valid_bearer):
                self._respond(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"}, cors=True)
                return False
        return True

    def _respond(
        self,
        status: HTTPStatus,
        payload: dict[str, object] | None,
        *,
        cors: bool = False,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        encoded_body = b"" if payload is None else json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        body = b"" if self.command == "HEAD" else encoded_body
        self.send_response(status.value)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded_body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        if cors:
            self.send_header("Access-Control-Allow-Origin", self.server.pairing.extension_origin)
            self.send_header("Vary", "Origin")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)
        self.close_connection = True

    def _respond_status(self, status: HTTPStatus) -> None:
        self._respond(status, {"error": status.phrase.lower().replace(" ", "_")})

    def _header_values(self, name: str) -> set[str]:
        values = self.headers.get_all(name, [])
        if len(values) != 1:
            return set()
        parts = [part.strip().lower() for part in values[0].split(",") if part.strip()]
        if len(parts) != len(set(parts)):
            return set()
        return set(parts)

    def _single_header(self, name: str) -> str | None:
        values = self.headers.get_all(name, [])
        return values[0] if len(values) == 1 else None


def _is_json_content_type(value: str) -> bool:
    parts = [part.strip().lower() for part in value.split(";")]
    parameters = parts[1:]
    return bool(parts) and parts[0] == "application/json" and len(parameters) <= 1 and all(
        part in {"charset=utf-8", "charset=utf8"} for part in parameters
    )
