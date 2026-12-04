"""Local companion command line interface for read and explicitly approved writes."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

from .manifest import canonical_json
from .oauth import DesktopOAuth, OAuthError, TokenStore
from .pairing import Pairing, PairingError, write_pairing
from .privacy import build_privacy_notice
from .storage import ApprovalRecord, ChannelApprovalRecord, ManifestStore, StorageError
from .youtube import AuthorizedYouTubeClient, OAUTH_PROFILE_READ, OAUTH_PROFILE_WRITE, YouTubeError, YouTubeReadService
from .youtube_backlog import QuotaWindowBacklog
from .youtube_writer import QuotaAwarePlaylistWriter, WriterError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="desuarchive-companion")
    subparsers = parser.add_subparsers(dest="command", required=True)

    init = subparsers.add_parser("init", help="initialize private local SQLite state")
    init.add_argument("--database", type=Path)
    init.add_argument("--state-dir", type=Path)

    pair = subparsers.add_parser("pair", help="create a versioned extension pairing record")
    _add_pairing_arguments(pair)
    pair.add_argument("--replace", action="store_true")

    pairing = subparsers.add_parser("pairing", help="manage extension pairing records")
    pairing_commands = pairing.add_subparsers(dest="pairing_command", required=True)
    rotate = pairing_commands.add_parser("rotate", help="atomically rotate the pairing secret")
    _add_pairing_arguments(rotate)

    app = subparsers.add_parser("local-app", help="run the Firefox inbox, standby worker, and local dashboard")
    app.add_argument("--pairing-file", type=Path, required=True)
    _add_database_argument(app)
    app.add_argument("--inbox", type=Path, help="private folder (default: inbox next to the database)")
    app.add_argument("--dashboard-port", type=int, default=8766)
    app.add_argument("--poll-seconds", type=float, default=2)
    app.add_argument("--policy-fingerprint", help="exact approved standing policy for unattended writes")
    app.add_argument("--enable-writes", action="store_true", help="enable unattended writes under the selected standing policy")
    app.add_argument("--keyring-service", default="desuarchive-playlists.youtube")

    listing = subparsers.add_parser("list", help="list stored immutable manifests")
    listing.add_argument("--database", type=Path, required=True)

    show = subparsers.add_parser("show", help="show one immutable manifest")
    show.add_argument("--database", type=Path, required=True)
    show.add_argument("--fingerprint", required=True)

    audit = subparsers.add_parser("audit", help="list local intake audit events")
    audit.add_argument("--database", type=Path, required=True)
    audit.add_argument("--fingerprint")

    export = subparsers.add_parser("export", help="export one exact canonical manifest")
    export.add_argument("--database", type=Path, required=True)
    export.add_argument("--fingerprint", required=True)
    export.add_argument("--output", type=Path)

    review = subparsers.add_parser("review", help="display a deterministic local dry-run review")
    review.add_argument("--database", type=Path, required=True)
    review.add_argument("--fingerprint", required=True)
    _add_output_arguments(review)

    approve = subparsers.add_parser("approve", help="approve one exact fingerprint for local manifest-only use")
    approve.add_argument("--database", type=Path, required=True)
    approve.add_argument("--fingerprint", required=True)
    approve.add_argument("--confirm-fingerprint", "--confirm", dest="confirm_fingerprint")
    approve.add_argument("confirmation", nargs="?")
    _add_output_arguments(approve)

    cancel = subparsers.add_parser("cancel", help="cancel one exact local manifest approval")
    cancel.add_argument("--database", type=Path, required=True)
    cancel.add_argument("--fingerprint", required=True)
    cancel.add_argument("--confirm-fingerprint", "--confirm", dest="confirm_fingerprint")
    cancel.add_argument("confirmation", nargs="?")
    _add_output_arguments(cancel)

    youtube = subparsers.add_parser("youtube", help="YouTube authorization, validation, and explicit playlist writes")
    youtube_commands = youtube.add_subparsers(dest="youtube_command", required=True)

    privacy = youtube_commands.add_parser("privacy", help="display the YouTube API privacy notice")
    privacy.set_defaults(grouped_command="youtube-privacy")
    privacy.add_argument("--channel-id")
    privacy.add_argument("--visibility", default="private", choices=("private", "unlisted", "public"))

    auth = youtube_commands.add_parser("auth", help="manage predefined installed-app read/write grants")
    auth_commands = auth.add_subparsers(dest="auth_command", required=True)
    authorize = auth_commands.add_parser("authorize", help="authorize one predefined installed-app grant")
    authorize.set_defaults(grouped_command="youtube-auth-authorize")
    _add_database_argument(authorize)
    _add_client_config_argument(authorize, required=True)
    authorize.add_argument("--keyring-service", default=None)
    authorize.add_argument("--browser")
    authorize.add_argument("--profile", choices=(OAUTH_PROFILE_READ, OAUTH_PROFILE_WRITE), default=OAUTH_PROFILE_READ)
    reauthorize = auth_commands.add_parser("reauthorize", help="replace one predefined installed-app grant")
    reauthorize.set_defaults(grouped_command="youtube-auth-reauthorize")
    _add_database_argument(reauthorize)
    _add_client_config_argument(reauthorize, required=True)
    reauthorize.add_argument("--keyring-service", default=None)
    reauthorize.add_argument("--browser")
    reauthorize.add_argument("--profile", choices=(OAUTH_PROFILE_READ, OAUTH_PROFILE_WRITE), default=OAUTH_PROFILE_READ)
    auth_status = auth_commands.add_parser("status", help="inspect local authorization and YouTube state")
    auth_status.set_defaults(grouped_command="youtube-auth-status")
    _add_database_argument(auth_status)
    _add_output_arguments(auth_status)
    revoke = auth_commands.add_parser("revoke", help="revoke Google access and delete local API data")
    revoke.set_defaults(grouped_command="youtube-auth-revoke")
    _add_database_argument(revoke)
    revoke.add_argument("--keyring-service", default=None)
    delete_local = auth_commands.add_parser("delete-local", help="delete local credentials and API-derived data")
    delete_local.set_defaults(grouped_command="youtube-auth-delete-local")
    _add_database_argument(delete_local)
    delete_local.add_argument("--keyring-service", default=None)

    channel = youtube_commands.add_parser("channel", help="discover and confirm the target YouTube channel")
    channel_commands = channel.add_subparsers(dest="channel_command", required=True)
    channel_list = channel_commands.add_parser("list", help="list channels owned by the authorized identity")
    channel_list.set_defaults(grouped_command="youtube-channel-list")
    _add_database_argument(channel_list)
    channel_confirm = channel_commands.add_parser("confirm", help="confirm one returned channel by exact ID")
    channel_confirm.set_defaults(grouped_command="youtube-channel-confirm")
    _add_database_argument(channel_confirm)
    channel_confirm.add_argument("--channel-id", required=True)
    channel_confirm.add_argument("--confirm-channel-id", "--confirm", dest="confirm_channel_id")
    channel_confirm.add_argument("confirmation", nargs="?")

    validate = youtube_commands.add_parser("validate", help="validate manifest videos with read-only YouTube calls")
    validate.set_defaults(grouped_command="youtube-validate")
    _add_database_argument(validate)
    validate.add_argument("--fingerprint", required=True)
    _add_output_arguments(validate)

    channel_review = youtube_commands.add_parser("review", help="display the deterministic channel-bound review")
    channel_review.set_defaults(grouped_command="youtube-review")
    _add_database_argument(channel_review)
    channel_review.add_argument("--fingerprint", required=True)
    _add_output_arguments(channel_review)

    channel_approve = youtube_commands.add_parser("approve-review", help="approve one exact channel-bound review locally")
    channel_approve.set_defaults(grouped_command="youtube-approve-review")
    _add_database_argument(channel_approve)
    channel_approve.add_argument("--fingerprint", required=True)
    channel_approve.add_argument("--confirm-fingerprint", "--confirm", dest="confirm_fingerprint")
    channel_approve.add_argument("confirmation", nargs="?")
    _add_output_arguments(channel_approve)

    channel_cancel = youtube_commands.add_parser("cancel-review", help="cancel one exact channel-bound review locally")
    channel_cancel.set_defaults(grouped_command="youtube-cancel-review")
    _add_database_argument(channel_cancel)
    channel_cancel.add_argument("--fingerprint", required=True)
    channel_cancel.add_argument("--confirm-fingerprint", "--confirm", dest="confirm_fingerprint")
    channel_cancel.add_argument("confirmation", nargs="?")
    _add_output_arguments(channel_cancel)

    write = youtube_commands.add_parser("write", help="prepare, approve, run, and inspect private playlist write plans")
    write_commands = write.add_subparsers(dest="write_command", required=True)
    write_prepare = write_commands.add_parser("prepare", help="freeze one private playlist write plan without network calls")
    write_prepare.set_defaults(grouped_command="youtube-write-prepare")
    _add_database_argument(write_prepare)
    write_prepare.add_argument("--fingerprint", required=True)
    write_prepare.add_argument("--channel-id", required=True)
    write_prepare.add_argument("--confirm-channel-id", required=True)
    write_prepare.add_argument("--daily-quota-limit", type=int, default=10_000)
    write_prepare.add_argument("--quota-reserve", type=int, default=1_000)
    _add_output_arguments(write_prepare)

    write_approve = write_commands.add_parser("approve", help="approve one exact frozen write plan locally")
    write_approve.set_defaults(grouped_command="youtube-write-approve")
    _add_database_argument(write_approve)
    write_approve.add_argument("--plan-fingerprint", required=True)
    write_approve.add_argument("--confirm-fingerprint", "--confirm", dest="confirm_fingerprint")
    write_approve.add_argument("confirmation", nargs="?")
    _add_output_arguments(write_approve)

    write_run = write_commands.add_parser("run-chunk", help="run one bounded quota-aware insertion chunk")
    write_run.set_defaults(grouped_command="youtube-write-run-chunk")
    _add_database_argument(write_run)
    write_run.add_argument("--plan-fingerprint", required=True)
    write_run.add_argument("--max-insertions", type=int, required=True)
    write_run.add_argument("--keyring-service", default=None)
    write_run.add_argument("--output", choices=("human", "json"), default="human")

    write_status = write_commands.add_parser("status", help="inspect durable write plans without network calls")
    write_status.set_defaults(grouped_command="youtube-write-status")
    _add_database_argument(write_status)
    write_status.add_argument("--plan-fingerprint")
    _add_output_arguments(write_status)

    backlog = youtube_commands.add_parser("backlog", help="enqueue manifests and run sealed quota-window playlists")
    backlog_commands = backlog.add_subparsers(dest="backlog_command", required=True)
    backlog_policy = backlog_commands.add_parser("policy", help="prepare or approve the standing quota policy")
    backlog_policy_commands = backlog_policy.add_subparsers(dest="backlog_policy_command", required=True)
    backlog_policy_prepare = backlog_policy_commands.add_parser("prepare", help="prepare a private /bleep/ standing policy without network calls")
    backlog_policy_prepare.set_defaults(grouped_command="youtube-backlog-policy-prepare")
    _add_database_argument(backlog_policy_prepare)
    backlog_policy_prepare.add_argument("--channel-id", required=True)
    backlog_policy_prepare.add_argument("--confirm-channel-id", required=True)
    backlog_policy_prepare.add_argument("--daily-quota-limit", type=int, default=10_000)
    backlog_policy_prepare.add_argument("--quota-reserve", type=int, default=1_000)
    backlog_policy_prepare.add_argument("--validation-freshness", choices=("same_window", "prior_accepted"), default="same_window")
    _add_output_arguments(backlog_policy_prepare)

    backlog_policy_approve = backlog_policy_commands.add_parser("approve", help="approve one exact standing policy locally")
    backlog_policy_approve.set_defaults(grouped_command="youtube-backlog-policy-approve")
    _add_database_argument(backlog_policy_approve)
    backlog_policy_approve.add_argument("--policy-fingerprint", required=True)
    backlog_policy_approve.add_argument("--confirm-fingerprint", "--confirm", dest="confirm_fingerprint")
    backlog_policy_approve.add_argument("confirmation", nargs="?")
    _add_output_arguments(backlog_policy_approve)

    backlog_enqueue = backlog_commands.add_parser("enqueue", help="enqueue one exactly approved manifest")
    backlog_enqueue.set_defaults(grouped_command="youtube-backlog-enqueue")
    _add_database_argument(backlog_enqueue)
    backlog_enqueue.add_argument("--fingerprint", required=True)
    _add_output_arguments(backlog_enqueue)

    backlog_status = backlog_commands.add_parser("status", help="inspect backlog, quota capacity, and batches")
    backlog_status.set_defaults(grouped_command="youtube-backlog-status")
    _add_database_argument(backlog_status)
    backlog_status.add_argument("--thread-number")
    backlog_status.add_argument("--policy-fingerprint")
    _add_output_arguments(backlog_status)

    backlog_run = backlog_commands.add_parser("run-window", help="run one bounded quota-window batch")
    backlog_run.set_defaults(grouped_command="youtube-backlog-run-window")
    _add_database_argument(backlog_run)
    backlog_run.add_argument("--policy-fingerprint")
    backlog_run.add_argument("--max-operations", type=int)
    backlog_run.add_argument("--keyring-service", default=None)
    backlog_run.add_argument("--output", choices=("human", "json"), default="human")

    backlog_playlists = backlog_commands.add_parser("playlists", help="list exact playlist IDs containing one thread's videos")
    backlog_playlists.set_defaults(grouped_command="youtube-backlog-playlists")
    _add_database_argument(backlog_playlists)
    backlog_playlists.add_argument("--thread-number", required=True)
    _add_output_arguments(backlog_playlists)
    return parser


def _add_database_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--database", type=Path, required=True)


def _add_client_config_argument(parser: argparse.ArgumentParser, *, required: bool) -> None:
    parser.add_argument("--client-config", type=Path, required=required, help="desktop OAuth client JSON outside the repository")


def _add_pairing_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--pairing-file", "--file", dest="pairing_file", type=Path, required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--extension-origin", required=True)


def _add_output_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        dest="output_format",
        action="store_const",
        const="json",
        default="human",
        help="emit machine-readable JSON instead of the default readable output",
    )


def _token_store(args: argparse.Namespace) -> TokenStore:
    service = getattr(args, "keyring_service", None)
    return TokenStore(service=service or "desuarchive-playlists.youtube")


def _youtube_service(store: ManifestStore, args: argparse.Namespace) -> YouTubeReadService:
    oauth = DesktopOAuth(_token_store(args))
    profile = oauth.authorized_profile(store=store)
    return YouTubeReadService(
        store,
        AuthorizedYouTubeClient(
            oauth.authorized_session(profile=profile, store=store),
            profile=profile,
        ),
    )


def _youtube_writer(store: ManifestStore, args: argparse.Namespace) -> QuotaAwarePlaylistWriter:
    oauth = DesktopOAuth(_token_store(args))
    client = AuthorizedYouTubeClient(
        oauth.authorized_session(profile=OAUTH_PROFILE_WRITE, store=store),
        profile=OAUTH_PROFILE_WRITE,
    )
    return QuotaAwarePlaylistWriter(store, client)


def _local_writer(store: ManifestStore) -> QuotaAwarePlaylistWriter:
    # Prepare/approve/status are deliberately local-only and never construct an
    # OAuth session.  The writer's narrow adapter seam is unused in these paths.
    return QuotaAwarePlaylistWriter(store, object())


def _youtube_backlog(store: ManifestStore, args: argparse.Namespace) -> QuotaWindowBacklog:
    oauth = DesktopOAuth(_token_store(args))
    client = AuthorizedYouTubeClient(
        oauth.authorized_session(profile=OAUTH_PROFILE_WRITE, store=store),
        profile=OAUTH_PROFILE_WRITE,
    )
    return QuotaWindowBacklog(store, client)


def _local_backlog(store: ManifestStore) -> QuotaWindowBacklog:
    return QuotaWindowBacklog(store, object())


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "youtube":
        args.command = args.grouped_command
    try:
        if args.command == "init":
            database = _resolve_database(args, parser)
            with ManifestStore(database):
                pass
            print(json.dumps({"database": str(database), "status": "initialized"}, sort_keys=True))
            return 0

        if args.command == "pair":
            if args.pairing_file.exists() and not args.replace:
                parser.error("pairing file already exists; use --replace to rotate it")
            return _rotate_pairing(args)

        if args.command == "pairing":
            if args.pairing_command == "rotate":
                return _rotate_pairing(args)
            parser.error("unknown pairing command")

        if args.command == "local-app":
            from .automation_app import run_local_app

            try:
                run_local_app(
                    database=args.database,
                    pairing_file=args.pairing_file,
                    inbox_dir=args.inbox if args.inbox is not None else args.database.parent / "inbox",
                    policy_fingerprint=args.policy_fingerprint,
                    writes_enabled=args.enable_writes,
                    dashboard_port=args.dashboard_port,
                    poll_seconds=args.poll_seconds,
                    keyring_service=args.keyring_service,
                )
            except KeyboardInterrupt:
                return 0
            return 0

        if args.command == "list":
            with ManifestStore(args.database) as store:
                summaries = store.list_manifest_summaries()
            print(json.dumps(summaries, ensure_ascii=False, sort_keys=True))
            return 0

        if args.command == "youtube-auth-status":
            with ManifestStore(args.database) as store:
                status = store.get_status()
            if args.output_format == "json":
                print(canonical_json(status))
            else:
                _print_status(status)
            return 0

        if args.command == "show":
            with ManifestStore(args.database) as store:
                raw = store.get_canonical_json(args.fingerprint)
            print(raw)
            return 0

        if args.command == "audit":
            with ManifestStore(args.database) as store:
                events = store.list_audit_events()
            if args.fingerprint:
                events = [event for event in events if event["fingerprint"] == args.fingerprint]
            print(json.dumps(events, ensure_ascii=False, sort_keys=True))
            return 0

        if args.command == "export":
            with ManifestStore(args.database) as store:
                raw = store.get_canonical_json(args.fingerprint)
            if args.output is None:
                # Keep stdout byte-for-byte equal to the stored canonical
                # representation; callers can redirect it without stripping
                # a presentation newline.
                sys.stdout.write(raw)
            else:
                _write_private_export(args.output, raw)
            return 0

        if args.command == "review":
            with ManifestStore(args.database) as store:
                review = store.review_manifest(args.fingerprint)
            _print_review(review, args.output_format)
            return 0

        if args.command == "approve":
            with ManifestStore(args.database) as store:
                review = store.review_manifest(args.fingerprint)
                _print_review(review, args.output_format, framed=True)
                confirmation = _resolve_confirmation(args, parser)
                record = store.approve_manifest(args.fingerprint, confirmation)
            _print_approval(record, args.output_format, action="approved")
            return 0

        if args.command == "cancel":
            with ManifestStore(args.database) as store:
                review = store.review_manifest(args.fingerprint)
                _print_review(review, args.output_format, framed=True)
                confirmation = _resolve_confirmation(args, parser)
                record = store.cancel_manifest(args.fingerprint, confirmation)
            _print_approval(record, args.output_format, action="cancelled")
            return 0

        if args.command == "youtube-privacy":
            print(build_privacy_notice(channel_id=args.channel_id, visibility=args.visibility))
            return 0

        if args.command in {"youtube-auth-authorize", "youtube-auth-reauthorize"}:
            with ManifestStore(args.database) as store:
                token_store = _token_store(args)
                oauth = DesktopOAuth(token_store)
                if args.command == "youtube-auth-reauthorize":
                    result = oauth.reauthorize(args.client_config, store=store, browser=args.browser, profile=args.profile)
                else:
                    result = oauth.authorize(args.client_config, browser=args.browser, profile=args.profile)
                store.store_oauth_metadata(result.scopes, authorized_at=result.authorized_at)
            print(json.dumps({"status": "authorized", "scopes": list(result.scopes)}, sort_keys=True))
            return 0

        if args.command == "youtube-auth-delete-local":
            with ManifestStore(args.database) as store:
                oauth = DesktopOAuth(_token_store(args))
                oauth.delete_local(store)
            print(json.dumps({"status": "deleted-local", "google_access_revoked": False}, sort_keys=True))
            return 0

        if args.command == "youtube-auth-revoke":
            with ManifestStore(args.database) as store:
                oauth = DesktopOAuth(_token_store(args))
                profile = oauth.authorized_profile(store=store)
                client = AuthorizedYouTubeClient(
                    oauth.authorized_session(profile=profile, store=store),
                    profile=profile,
                )
                oauth.revoke(client, store)
            print(json.dumps({"status": "revoked", "google_access_revoked": True}, sort_keys=True))
            return 0

        if args.command == "youtube-channel-list":
            with ManifestStore(args.database) as store:
                service = _youtube_service(store, args)
                candidates = service.discover_channels()
                if not candidates:
                    print("The authorized Google identity returned no YouTube channel; select a channel owner and reauthorize.", file=sys.stderr)
                print(canonical_json([candidate.as_dict() for candidate in candidates]))
                return 0

        if args.command == "youtube-channel-confirm":
            with ManifestStore(args.database) as store:
                confirmation = _resolve_channel_confirmation(args, parser)
                candidate = store.select_channel(args.channel_id, confirmation)
            print(canonical_json({"status": "selected", "channel": candidate.as_dict()}))
            return 0

        if args.command == "youtube-validate":
            with ManifestStore(args.database) as store:
                service = _youtube_service(store, args)
                outcomes = service.validate_manifest(args.fingerprint)
            if args.output_format == "json":
                print(canonical_json([outcome.as_dict() for outcome in outcomes]))
            else:
                for outcome in outcomes:
                    print(f"{outcome.video_id}: {outcome.outcome} ({outcome.reason})")
            return 0

        if args.command == "youtube-review":
            with ManifestStore(args.database) as store:
                review = store.review_channel(args.fingerprint)
            _print_review(review, args.output_format)
            return 0

        if args.command in {"youtube-approve-review", "youtube-cancel-review"}:
            decision = "approved" if args.command == "youtube-approve-review" else "cancelled"
            with ManifestStore(args.database) as store:
                review = store.review_channel(args.fingerprint)
                _print_review(review, args.output_format, framed=True)
                confirmation = _resolve_channel_confirmation(args, parser, review_fingerprint=str(review["fingerprint"]))
                record = (
                    store.approve_channel(args.fingerprint, confirmation)
                    if decision == "approved"
                    else store.cancel_channel(args.fingerprint, confirmation)
                )
            _print_channel_approval(record, args.output_format, action=decision)
            return 0
        if args.command == "youtube-write-prepare":
            with ManifestStore(args.database) as store:
                plan = _local_writer(store).prepare(
                    args.fingerprint,
                    args.channel_id,
                    args.confirm_channel_id,
                    daily_quota_limit=args.daily_quota_limit,
                    quota_reserve=args.quota_reserve,
                )
            _print_write_plan(plan, args.output_format)
            return 0

        if args.command == "youtube-write-approve":
            with ManifestStore(args.database) as store:
                confirmation = _resolve_confirmation(args, parser)
                plan = _local_writer(store).approve(args.plan_fingerprint, confirmation)
            _print_write_plan(plan, args.output_format)
            return 0

        if args.command == "youtube-write-run-chunk":
            with ManifestStore(args.database) as store:
                plan = _youtube_writer(store, args).run_chunk(
                    args.plan_fingerprint,
                    max_insertions=args.max_insertions,
                )
            _print_write_plan(plan, args.output)
            return 0

        if args.command == "youtube-write-status":
            with ManifestStore(args.database) as store:
                plans = _local_writer(store).status(args.plan_fingerprint)
            if args.output_format == "json":
                print(canonical_json(plans))
            elif isinstance(plans, list):
                for plan in plans:
                    _print_write_plan(plan, "human")
            else:
                _print_write_plan(plans, "human")
            return 0

        if args.command == "youtube-backlog-policy-prepare":
            with ManifestStore(args.database) as store:
                backlog_manager = _local_backlog(store)
                policy = backlog_manager.prepare_policy(
                    args.channel_id,
                    args.confirm_channel_id,
                    daily_quota_limit=args.daily_quota_limit,
                    quota_reserve=args.quota_reserve,
                    validation_freshness=args.validation_freshness,
                )
            _print_backlog(policy, args.output_format)
            return 0

        if args.command == "youtube-backlog-policy-approve":
            with ManifestStore(args.database) as store:
                confirmation = _resolve_confirmation(args, parser)
                policy = _local_backlog(store).approve_policy(args.policy_fingerprint, confirmation)
            _print_backlog(policy, args.output_format)
            return 0

        if args.command == "youtube-backlog-enqueue":
            with ManifestStore(args.database) as store:
                result = _local_backlog(store).enqueue_manifest(args.fingerprint)
            _print_backlog(result, args.output_format)
            return 0

        if args.command == "youtube-backlog-status":
            with ManifestStore(args.database) as store:
                result = _local_backlog(store).status(
                    thread_number=args.thread_number,
                    policy_fingerprint=args.policy_fingerprint,
                )
            _print_backlog(result, args.output_format)
            return 0

        if args.command == "youtube-backlog-run-window":
            with ManifestStore(args.database) as store:
                result = _youtube_backlog(store, args).run_window(
                    policy_fingerprint=args.policy_fingerprint,
                    max_operations=args.max_operations,
                )
            _print_backlog(result, args.output)
            return 0

        if args.command == "youtube-backlog-playlists":
            with ManifestStore(args.database) as store:
                result = _local_backlog(store).playlist_ids_for_thread(args.thread_number)
            _print_backlog({"thread_number": args.thread_number, "playlist_ids": result}, args.output_format)
            return 0
    except (PairingError, StorageError, OAuthError, YouTubeError, WriterError, KeyError, OSError) as exc:
        parser.error(_safe_error(exc))
    return 2


def _rotate_pairing(args: argparse.Namespace) -> int:
    pairing = Pairing.generate(endpoint=args.endpoint, extension_origin=args.extension_origin)
    write_pairing(args.pairing_file, pairing)
    # Pairing is an intentional user-directed secret handoff.  It is printed
    # only by this command; read-only commands never expose it.
    print(json.dumps(pairing.to_dict(), ensure_ascii=False, sort_keys=True))
    return 0


def _resolve_database(args: argparse.Namespace, parser: argparse.ArgumentParser) -> Path:
    database = getattr(args, "database", None)
    state_dir = getattr(args, "state_dir", None)
    if database is not None and state_dir is not None:
        parser.error("use either --database or --state-dir, not both")
    if database is not None:
        return database
    if state_dir is not None:
        return state_dir / "state.sqlite3"
    parser.error("one of --database or --state-dir is required")
    raise AssertionError("argparse.error does not return")


def _write_private_export(destination: Path, raw: str) -> None:
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if stat.S_IMODE(destination.parent.stat().st_mode) & 0o077:
        raise StorageError(f"export directory is not private: {destination.parent}")
    if destination.exists() and stat.S_IMODE(destination.stat().st_mode) & 0o077:
        raise StorageError(f"export file is not private: {destination}")
    temporary: Path | None = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
        temporary = Path(temporary_name)
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(raw.encode("utf-8"))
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


def _resolve_confirmation(args: argparse.Namespace, parser: argparse.ArgumentParser) -> str:
    option = getattr(args, "confirm_fingerprint", None)
    positional = getattr(args, "confirmation", None)
    if option is not None and positional is not None:
        parser.error("provide fingerprint confirmation once")
    confirmation = option if option is not None else positional
    if confirmation is not None:
        return confirmation
    try:
        return input("Type the exact manifest fingerprint to confirm: ")
    except (EOFError, OSError) as exc:
        parser.error(f"exact fingerprint confirmation is required: {exc}")
    raise AssertionError("argparse.error does not return")


def _resolve_channel_confirmation(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    *,
    review_fingerprint: str | None = None,
) -> str:
    option = getattr(args, "confirm_fingerprint", None)
    if option is None:
        option = getattr(args, "confirm_channel_id", None)
    positional = getattr(args, "confirmation", None)
    if option is not None and positional is not None:
        parser.error("provide the exact confirmation once")
    confirmation = option if option is not None else positional
    if confirmation is not None:
        return confirmation
    label = "channel-review fingerprint" if review_fingerprint is not None else "channel ID"
    try:
        return input(f"Type the exact {label} to confirm: ")
    except (EOFError, OSError) as exc:
        parser.error(f"exact {label} confirmation is required: {exc}")
    raise AssertionError("argparse.error does not return")


def _print_review(review: dict[str, object], output_format: str, *, framed: bool = False) -> None:
    if output_format == "human":
        _print_review_human(review)
    else:
        # A standalone review is the raw deterministic object.  Approve and
        # cancel emit two JSONL records, explicitly tagged so the review and
        # subsequent decision remain unambiguous and independently parseable.
        if framed:
            print(canonical_json({"type": "review", "review": review}))
        else:
            print(canonical_json(review))


def _print_review_human(review: dict[str, object]) -> None:
    playlist = review["playlist"]
    quota = review["quota"]
    assert isinstance(playlist, dict)
    assert isinstance(quota, dict)
    youtube = review["youtube"]
    export_only = review["export_only"]
    rejected = review["rejected"]
    assert isinstance(youtube, list)
    assert isinstance(export_only, list)
    assert isinstance(rejected, list)
    print(f"Fingerprint: {review['fingerprint']}")
    print(f"Thread: {review['thread_number']} — {review['subject']}")
    print(f"Playlist: {playlist['title']}")
    print(f"Privacy: {playlist['privacy']}")
    print(f"Target channel: {review['target_channel']}")
    print(f"YouTube videos: {len(youtube)}")
    for index, item in enumerate(youtube, 1):
        validation = item.get("validation") if isinstance(item, dict) else None
        suffix = ""
        if isinstance(validation, dict):
            suffix = f" [{validation.get('outcome', 'pending')}: {validation.get('reason', 'pending')}]"
        print(f"  {index}. {item['video_id']} — {item['canonical_url']}{suffix}")
    print(f"Export-only links: {len(export_only)}")
    for index, item in enumerate(export_only, 1):
        print(f"  export-only {index}. {item['kind']} — {item['url']}")
    print(f"Rejected links: {len(rejected)}")
    for index, item in enumerate(rejected, 1):
        print(f"  rejected {index}. {item['url']} — {item['reason']}")
    print(f"Quota estimate: {quota['estimated_units']} units")
    if "read_estimated_units" in quota:
        print(f"Read validation estimate: {quota['read_estimated_units']} units")
    print(f"Quota budget: {quota.get('budget_status', quota.get('budget', 'unconfigured'))}")
    print(f"Approval scope: {review['approval_scope']}")
    print(f"Write eligible: {'yes' if review['write_eligible'] else 'no'}")
    print("Caveats:")
    caveats = quota.get("caveats", quota.get("caveat", ()))
    if isinstance(caveats, str):
        caveats = (caveats,)
    for caveat in caveats:
        print(f"- {caveat}")


def _print_approval(record: ApprovalRecord, output_format: str, *, action: str) -> None:
    payload = record.as_dict()
    if output_format == "human":
        print(f"Fingerprint: {record.fingerprint}")
        print(f"State: {record.state}")
        print(f"Action: {action}")
        print(f"Scope: {record.scope}")
        print(f"Write eligible: {'yes' if record.write_eligible else 'no'}")
        print("Remote operation: none")
    else:
        print(json.dumps({"type": "decision", "action": action, "decision": payload}, ensure_ascii=False, sort_keys=True))


def _print_channel_approval(record: ChannelApprovalRecord, output_format: str, *, action: str) -> None:
    payload = record.as_dict()
    if output_format == "human":
        print(f"Review fingerprint: {record.review_fingerprint}")
        print(f"Manifest fingerprint: {record.manifest_fingerprint}")
        print(f"Channel: {record.channel_id}")
        print(f"State: {record.state}")
        print(f"Action: {action}")
        print(f"Scope: {record.scope}")
        print("Write eligible: no")
        print("Remote operation: none")
    else:
        print(json.dumps({"type": "decision", "action": action, "decision": payload}, ensure_ascii=False, sort_keys=True))


def _print_write_plan(plan: dict[str, object], output_format: str) -> None:
    if output_format == "json":
        print(canonical_json(plan))
        return
    items = plan.get("items", [])
    attempts = plan.get("attempts", [])
    policy = plan.get("policy", {})
    print(f"Plan fingerprint: {plan['plan_fingerprint']}")
    print(f"Manifest: {plan['manifest_fingerprint']}")
    print(f"Channel: {plan['channel_id']}")
    print(f"Playlist: {plan['playlist_title']}")
    print(f"Privacy: {plan['privacy_status']}")
    print(f"State: {plan['state']} (approval: {plan['approval_state']})")
    print(f"Playlist ID: {plan.get('playlist_id') or 'pending'}")
    if isinstance(items, list):
        counts = {state: sum(1 for item in items if isinstance(item, dict) and item.get("state") == state) for state in ("pending", "inserted", "skipped", "blocked")}
        print(f"Items: {len(items)} (pending {counts['pending']}, inserted {counts['inserted']}, skipped {counts['skipped']})")
    if isinstance(policy, dict):
        print(f"Quota policy: {policy.get('daily_limit_units')} limit, {policy.get('reserve_units')} reserve, {policy.get('quota_timezone')}")
    print(f"Attempts: {len(attempts) if isinstance(attempts, list) else 0}")
    if plan.get("next_run_at"):
        print(f"Next run: {plan['next_run_at']}")
    if plan.get("block_reason"):
        print(f"Blocked: {plan['block_reason']}")


def _print_backlog(value: object, output_format: str) -> None:
    if output_format == "json":
        print(canonical_json(value))
        return
    if not isinstance(value, dict):
        print(value)
        return
    if "policy_fingerprint" in value:
        print(f"Policy fingerprint: {value['policy_fingerprint']}")
        if "approval_state" in value:
            print(f"State: {value['approval_state']}")
        if "channel_id" in value:
            print(f"Channel: {value['channel_id']}")
        if "validation_freshness" in value:
            print(f"Validation freshness: {value['validation_freshness']}")
    if "manifest_fingerprint" in value and "enqueued" in value:
        print(f"Manifest: {value['manifest_fingerprint']}")
        print(f"Enqueued: {value['enqueued']} (unavailable {value.get('unavailable', 0)})")
    if "ready" in value:
        print(f"Ready: {'yes' if value['ready'] else 'no'} — {value.get('ready_reason', '')}")
        print(f"Waiting distinct videos: {value.get('waiting_distinct_videos', 0)}")
        print(f"Quota day: {value.get('quota_day')} ({value.get('quota_used_units', 0)} used)")
        print(f"Window capacity: {value.get('window_capacity', 0)}; required units: {value.get('window_required_units')}")
        if value.get("playlist_ids"):
            print(f"Playlist IDs: {', '.join(str(item) for item in value['playlist_ids'])}")
        if value.get("next_run_at"):
            print(f"Next eligible run: {value['next_run_at']}")
        for batch in value.get("batches") or []:
            if not isinstance(batch, dict) or not (
                batch.get("state") in {"blocked", "paused"}
                or batch.get("block_reason")
                or batch.get("next_run_at")
            ):
                continue
            print(f"Batch: {batch.get('batch_id') or 'unknown'} (state: {batch.get('state') or 'unknown'})")
            if batch.get("playlist_title"):
                print(f"  Playlist: {batch['playlist_title']}")
            if batch.get("playlist_id"):
                print(f"  Playlist ID: {batch['playlist_id']}")
            if batch.get("block_reason"):
                print(f"  Reason: {batch['block_reason']}")
            if batch.get("next_run_at"):
                print(f"  Next eligible run: {batch['next_run_at']}")
    if "playlist_ids" in value and "ready" not in value:
        print(f"Thread: {value.get('thread_number')}")
        print(f"Playlist IDs: {', '.join(str(item) for item in value['playlist_ids']) or 'none'}")


def _print_status(status: dict[str, object]) -> None:
    oauth = status["oauth"]
    channel = status["channel"]
    quota = status["quota"]
    retention = status["retention"]
    manifests = status["manifests"]
    assert isinstance(oauth, dict)
    assert isinstance(channel, dict)
    assert isinstance(quota, dict)
    assert isinstance(retention, list)
    assert isinstance(manifests, list)
    print(f"OAuth configured: {'yes' if oauth['configured'] else 'no'}")
    print(f"OAuth scopes: {', '.join(oauth['scopes']) if oauth['scopes'] else 'none'}")
    print(f"Reauthorization required: {'yes' if oauth['reauthorization_required'] else 'no'}")
    selected = channel["selected"]
    if isinstance(selected, dict):
        print(f"Selected channel: {selected['channel_id']} — {selected['title']}")
    else:
        print("Selected channel: none")
    candidates = channel["candidates"]
    assert isinstance(candidates, list)
    print(f"Channel candidates: {len(candidates)}")
    print(f"YouTube read quota used: {quota['units_used']} units")
    print(f"Retention records: {len(retention)}")
    print(f"Stored manifests: {len(manifests)}")


def _safe_error(error: BaseException) -> str:
    # Pairing and storage errors intentionally do not carry secret values, but
    # keep the CLI's error boundary generic in case a future implementation
    # adds a richer exception type.
    return str(error) or error.__class__.__name__


if __name__ == "__main__":
    sys.exit(main())
