"""Run Firefox intake, the local dashboard, and one standby worker."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import math
import os
from pathlib import Path
import re
import secrets
import signal
import stat
from threading import Event, Thread, current_thread, main_thread
from urllib.parse import urlsplit

from .automation import LocalPlaylistWorker
from .automation_inbox import ManifestInbox
from .automation_ui import DashboardServer
from .http_server import CompanionHTTPServer
from .oauth import DesktopOAuth, TokenStore
from .pairing import read_pairing
from .storage import ManifestStore, StorageError
from .youtube import AuthorizedYouTubeClient, OAUTH_PROFILE_WRITE


class _AppIntakeServer(CompanionHTTPServer):
    # Drain authenticated requests before closing their SQLite connection.
    daemon_threads = False

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(10)
        return connection, address


@contextmanager
def _single_worker(database: Path):
    """Keep local-app instances sharing a database from polling concurrently."""
    try:
        import fcntl
    except ImportError as exc:
        raise StorageError("local-app requires an operating system with flock support") from exc

    database.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    parent = database.parent.stat()
    if parent.st_uid != os.getuid() or parent.st_mode & 0o077:
        raise StorageError("local-app requires a private, user-owned state directory")
    lock_path = database.with_name(f"{database.name}.automation.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise StorageError("local-app requires a private, user-owned worker lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise StorageError("another local-app is already using this database") from exc
        yield
    finally:
        os.close(fd)


def _terminate(_signum, _frame):
    raise KeyboardInterrupt


def _dashboard_password(path: Path) -> str:
    """Keep localhost dashboard access tied to the desktop account."""
    flags = os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(path, os.O_RDONLY | flags)
    except FileNotFoundError:
        value = secrets.token_urlsafe(32)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | flags, 0o600)
        with os.fdopen(fd, "wb") as target:
            os.fchmod(target.fileno(), 0o600)
            target.write((value + "\n").encode("ascii"))
            target.flush()
            os.fsync(target.fileno())
        return value
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise StorageError("dashboard password file must be private and owned by the current user")
        data = source.read(64)
        if re.fullmatch(rb"[A-Za-z0-9_-]{43}\n", data) is None:
            raise StorageError("dashboard password file is invalid")
        return data[:-1].decode("ascii")


def _start_server(stack: ExitStack, server, name: str) -> None:
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, name=name, daemon=True)
    thread.start()

    def stop():
        server.shutdown()
        thread.join()

    stack.callback(stop)


def run_local_app(
    *,
    database: Path,
    pairing_file: Path,
    inbox_dir: Path,
    policy_fingerprint: str | None,
    writes_enabled: bool,
    dashboard_port: int = 8766,
    poll_seconds: float = 2,
    keyring_service: str = "desuarchive-playlists.youtube",
    stop: Event | None = None,
) -> None:
    """Serve the local interfaces while the single worker waits for new work."""
    if writes_enabled and not policy_fingerprint:
        raise StorageError("unattended writes require an exact approved --policy-fingerprint")
    if not 0 <= dashboard_port <= 65535:
        raise StorageError("dashboard port must be between 0 and 65535")
    if not math.isfinite(poll_seconds) or poll_seconds < 0.1:
        raise StorageError("poll interval must be finite and at least 0.1 seconds")
    if writes_enabled and hasattr(os, "geteuid") and os.geteuid() == 0:
        raise StorageError("run unattended writes as your desktop user to use that user's keyring")

    stop = stop if stop is not None else Event()
    pairing = read_pairing(pairing_file)
    intake_port = urlsplit(pairing.endpoint).port
    if intake_port == dashboard_port:
        raise StorageError("dashboard and Firefox intake must use different ports")

    with ExitStack() as stack:
        stack.enter_context(_single_worker(database.resolve()))
        inbox = ManifestInbox(inbox_dir)
        inbox.initialize()
        password_path = database.resolve().parent / "dashboard-password"
        dashboard_password = _dashboard_password(password_path)
        store = stack.enter_context(ManifestStore(database))
        oauth = DesktopOAuth(TokenStore(service=keyring_service))
        client = None
        client_key = None

        def close_adapter():
            if client is not None:
                client.session.close()

        stack.callback(close_adapter)

        def get_adapter():
            nonlocal client, client_key
            metadata = store.get_oauth_metadata() or {}
            key = (metadata.get("authorized_at"), tuple(metadata.get("scopes", ())))
            if client is None or client_key != key:
                session = oauth.authorized_session(profile=OAUTH_PROFILE_WRITE, store=store)
                try:
                    replacement = AuthorizedYouTubeClient(session, profile=OAUTH_PROFILE_WRITE)
                except Exception:
                    session.close()
                    raise
                close_adapter()
                client, client_key = replacement, key
            return client

        worker = LocalPlaylistWorker(store, inbox, policy_fingerprint, get_adapter, writes_enabled=writes_enabled)
        intake = stack.enter_context(_AppIntakeServer(("127.0.0.1", intake_port), store, pairing, inbox=inbox))
        dashboard = stack.enter_context(
            DashboardServer(
                ("127.0.0.1", dashboard_port), worker.snapshot, worker.set_paused,
                access_token=dashboard_password,
            )
        )
        if current_thread() is main_thread():
            previous = signal.signal(signal.SIGTERM, _terminate)
            stack.callback(signal.signal, signal.SIGTERM, previous)
        _start_server(stack, intake, "firefox-intake")
        _start_server(stack, dashboard, "playlist-dashboard")
        print(f"Dashboard: http://127.0.0.1:{dashboard.server_port}/", flush=True)
        print(f"Dashboard user: local. Password file: {password_path}", flush=True)
        print(f"Firefox intake: {pairing.endpoint}", flush=True)
        if writes_enabled:
            print(f"Unattended private playlist writes enabled for policy {policy_fingerprint}.", flush=True)
        while not stop.is_set():
            worker.tick()
            stop.wait(poll_seconds)
