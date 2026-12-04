"""Private, durable handoff receipts for accepted manifests.

Receipts are not proof of SQLite acceptance: consumers must check the store.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
import re
import stat
import uuid
from collections.abc import Iterator, Mapping
from typing import Any

from .intake import MAX_MANIFEST_BYTES, IntakeValidationError, parse_manifest_payload, validate_intake_manifest
from .manifest import canonical_json

_LOG = logging.getLogger(__name__)
_FINAL_NAME = re.compile(r"^[0-9a-f]{64}\.json$")


class ManifestInbox:
    """Store one immutable JSON receipt per fingerprint in a private directory."""

    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(os.path.abspath(path))
        if self.path == Path("/"):
            raise ValueError("inbox must be a dedicated directory")

    def _directory(self) -> int:
        # Walk each component without following links, including existing parents.
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open("/", flags)
        try:
            for part in self.path.parts[1:]:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                    os.fsync(fd)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise PermissionError("inbox directory must be private and owned by the current user")
            return fd
        except BaseException:
            os.close(fd)
            raise

    @staticmethod
    def _read(fd: int, name: str) -> dict[str, Any]:
        file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
        try:
            info = os.fstat(file_fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise OSError("receipt is not a private, owned regular file")
            if info.st_size > MAX_MANIFEST_BYTES:
                raise OSError("receipt exceeds the size limit")
            with os.fdopen(file_fd, "rb", closefd=False) as receipt:
                payload = receipt.read(MAX_MANIFEST_BYTES + 1)
            manifest = parse_manifest_payload(payload)
            if name != manifest["fingerprint"][7:] + ".json":
                raise OSError("receipt filename does not match fingerprint")
            return manifest
        finally:
            os.close(file_fd)

    def write(self, manifest: Mapping[str, Any]) -> None:
        value = validate_intake_manifest(manifest)
        payload = canonical_json(value).encode("utf-8")
        if len(payload) > MAX_MANIFEST_BYTES:
            raise IntakeValidationError("manifest payload exceeds the size limit")
        name = value["fingerprint"][7:] + ".json"
        directory = self._directory()
        temporary = "." + uuid.uuid4().hex + ".tmp"
        created = False
        try:
            file_fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=directory)
            created = True
            with os.fdopen(file_fd, "wb") as receipt:
                os.fchmod(receipt.fileno(), 0o600)
                receipt.write(payload)
                receipt.flush()
                os.fsync(receipt.fileno())
            try:
                # link is atomic and never replaces an existing receipt.
                os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
            except FileExistsError:
                existing = self._read(directory, name)
                if canonical_json(existing) != canonical_json(value):
                    raise OSError("conflicting inbox receipt")
            os.unlink(temporary, dir_fd=directory)
            created = False
            os.fsync(directory)
        finally:
            if created:
                try:
                    os.unlink(temporary, dir_fd=directory)
                except FileNotFoundError:
                    pass
            os.close(directory)

    def initialize(self) -> None:
        """Create or verify the private inbox at application startup."""
        os.close(self._directory())

    def scan(self) -> Iterator[dict[str, Any]]:
        """Yield validated final receipts; report and skip unsafe or corrupt files."""
        directory = self._directory()
        try:
            for name in sorted(os.listdir(directory)):
                if not _FINAL_NAME.fullmatch(name):
                    continue
                try:
                    yield self._read(directory, name)
                except (OSError, ValueError, RecursionError):
                    _LOG.warning("Skipping invalid inbox receipt %s", name)
        finally:
            os.close(directory)
