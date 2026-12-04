import json
from pathlib import Path
import stat
import socket
import tempfile
import unittest
from unittest.mock import Mock, patch

from desuarchive_playlists.cli import _print_backlog, _youtube_service, build_parser, main
from desuarchive_playlists.manifest import canonical_json
from desuarchive_playlists.pairing import read_pairing
from desuarchive_playlists.storage import ManifestStore
from desuarchive_playlists.youtube import ChannelCandidate
from tests.test_storage import make_manifest


class CompanionCLITests(unittest.TestCase):
    def test_standalone_serve_is_removed_and_local_app_defaults_to_intake_only(self):
        parser = build_parser()
        self.assertNotIn("    serve ", parser.format_help())
        with patch("sys.stderr"), self.assertRaises(SystemExit) as result:
            parser.parse_args(["serve", "--pairing-file", "/tmp/pairing", "--database", "/tmp/state"])
        self.assertEqual(result.exception.code, 2)
        args = parser.parse_args(["local-app", "--pairing-file", "/tmp/pairing", "--database", "/tmp/state"])
        self.assertFalse(args.enable_writes)
        self.assertIsNone(args.policy_fingerprint)

    def test_backlog_output_shows_paused_and_blocked_batches(self):
        status = {
            "ready": False,
            "batches": [
                {"batch_id": "batch:retry", "playlist_title": "/bleep/ test", "playlist_id": "PL123",
                 "state": "running", "next_run_at": "2026-12-04T12:00:00Z", "block_reason": "retry_wait"},
                {"batch_id": "batch:checkpoint", "state": "blocked", "block_reason": "retry_exhausted"},
                {"batch_id": "batch:old", "state": "completed"},
                {"state": "paused"},
            ],
        }
        with patch("builtins.print") as output:
            _print_backlog(status, "human")
        text = "\n".join(call.args[0] for call in output.call_args_list)
        for expected in ("batch:retry", "/bleep/ test", "PL123", "retry_wait", "2026-12-04T12:00:00Z",
                         "batch:checkpoint", "retry_exhausted", "Batch: unknown (state: paused)"):
            self.assertIn(expected, text)
        self.assertNotIn("batch:old", text)
        with patch("builtins.print") as output:
            _print_backlog(status, "json")
        self.assertEqual(json.loads(output.call_args.args[0]), status)
        with patch("builtins.print"):
            _print_backlog({"ready": True}, "human")

    def test_youtube_service_uses_active_metadata_profile_for_read_operations(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "state.sqlite3"
            oauth = Mock()
            oauth.authorized_profile.return_value = "write"
            session = object()
            oauth.authorized_session.return_value = session
            args = type("Args", (), {"keyring_service": None})()
            with ManifestStore(database_path) as store, patch(
                "desuarchive_playlists.cli.DesktopOAuth", return_value=oauth
            ), patch("desuarchive_playlists.cli.AuthorizedYouTubeClient") as client:
                _youtube_service(store, args)
            oauth.authorized_profile.assert_called_once_with(store=store)
            oauth.authorized_session.assert_called_once_with(profile="write", store=store)
            client.assert_called_once_with(session, profile="write")

    def test_pair_list_and_export_commands_have_stable_nonsecret_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pairing_path = root / "pairing.json"
            database_path = root / "state.sqlite3"
            output = []
            with patch("builtins.print", side_effect=lambda value="": output.append(str(value))):
                self.assertEqual(
                    main([
                        "pair",
                        "--pairing-file", str(pairing_path),
                        "--endpoint", "http://127.0.0.1:8765",
                        "--extension-origin", "moz-extension://example-extension",
                    ]),
                    0,
                )
                pairing_output = json.loads(output[-1])
                self.assertIn("secret", pairing_output)
                self.assertEqual(main(["list", "--database", str(database_path)]), 0)
                self.assertEqual(json.loads(output[-1]), [])
                with self.assertRaises(SystemExit):
                    main(["pair", "--pairing-file", str(pairing_path), "--endpoint", "http://127.0.0.1:8765", "--extension-origin", "moz-extension://example-extension"])

    def test_init_show_audit_and_exact_raw_export(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pairing_path = root / "state" / "pairing.json"
            database_path = root / "state" / "state.sqlite3"
            output = []
            with patch("builtins.print", side_effect=lambda value="": output.append(str(value))):
                self.assertEqual(main(["init", "--database", str(database_path)]), 0)
                self.assertTrue(database_path.exists())
                manifest = make_manifest()
                with ManifestStore(database_path) as store:
                    store.accept_manifest(manifest)

                self.assertEqual(main(["show", "--database", str(database_path), "--fingerprint", manifest["fingerprint"]]), 0)
                self.assertEqual(json.loads(output[-1]), manifest)
                self.assertEqual(main(["audit", "--database", str(database_path)]), 0)
                audit = json.loads(output[-1])
                self.assertEqual(audit[0]["event_type"], "manifest_accepted")

                with patch("sys.stdout.write") as write:
                    self.assertEqual(main(["export", "--database", str(database_path), "--fingerprint", manifest["fingerprint"]]), 0)
                write.assert_called_once_with(canonical_json(manifest))

                export_path = root / "exports" / "manifest.json"
                output.clear()
                self.assertEqual(main([
                    "export", "--database", str(database_path), "--fingerprint", manifest["fingerprint"],
                    "--output", str(export_path),
                ]), 0)
            self.assertEqual(export_path.read_text(encoding="utf-8"), canonical_json(manifest))
            self.assertEqual(stat.S_IMODE(export_path.stat().st_mode), 0o600)

    def test_pairing_rotate_replaces_secure_record_without_leaking_on_read_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pairing_path = root / "pairing.json"
            args = ["pairing", "rotate", "--pairing-file", str(pairing_path), "--endpoint", "http://127.0.0.1:8765", "--extension-origin", "moz-extension://example-extension"]
            output = []
            with patch("builtins.print", side_effect=lambda value="": output.append(str(value))):
                self.assertEqual(main(args), 0)
                first = read_pairing(pairing_path)
                self.assertEqual(main(args), 0)
                second = read_pairing(pairing_path)
                self.assertNotEqual(first.secret, second.secret)
                self.assertEqual(main(["pairing", "rotate", "--pairing-file", str(pairing_path), "--endpoint", "http://127.0.0.1:8765", "--extension-origin", "moz-extension://example-extension"]), 0)
            self.assertEqual(stat.S_IMODE(pairing_path.stat().st_mode), 0o600)

    def test_review_approve_cancel_are_explicit_local_json_operations(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database_path = root / "state.sqlite3"
            manifest = make_manifest(thread_number="900000030")
            manifest["youtube"] = [
                {
                    "video_id": "abcdefghijk",
                    "original_url": "https://youtu.be/abcdefghijk",
                    "canonical_url": "https://www.youtube.com/watch?v=abcdefghijk",
                    "post_number": "1",
                }
            ]
            from desuarchive_playlists.manifest import fingerprint_manifest

            manifest["fingerprint"] = fingerprint_manifest(manifest)
            with ManifestStore(database_path) as store:
                store.accept_manifest(manifest)
            database_before_review = database_path.read_bytes()
            with ManifestStore(database_path) as store:
                audit_before_review = store.list_audit_events()
                approval_rows_before_review = store.connection.execute(
                    "SELECT fingerprint, review_json, state, scope FROM manifest_approvals"
                ).fetchall()
            output = []
            with patch("builtins.print", side_effect=lambda value="": output.append(str(value))), patch(
                "socket.socket", side_effect=AssertionError("review must not use a network socket")
            ):
                self.assertEqual(
                    main([
                        "review",
                        "--database",
                        str(database_path),
                        "--fingerprint",
                        manifest["fingerprint"],
                        "--json",
                    ]),
                    0,
                )
                review = json.loads(output[-1])
                self.assertEqual(review["fingerprint"], manifest["fingerprint"])
                self.assertEqual(review["quota"]["estimated_units"], 100)
                self.assertEqual(review["target_channel"], "not_configured")
                self.assertFalse(review["write_eligible"])
            self.assertEqual(database_path.read_bytes(), database_before_review)
            with ManifestStore(database_path) as store:
                self.assertEqual(store.list_audit_events(), audit_before_review)
                self.assertEqual(
                    store.connection.execute(
                        "SELECT fingerprint, review_json, state, scope FROM manifest_approvals"
                    ).fetchall(),
                    approval_rows_before_review,
                )

            with patch("builtins.print", side_effect=lambda value="": output.append(str(value))):
                self.assertEqual(
                    main([
                        "approve",
                        "--database",
                        str(database_path),
                        "--fingerprint",
                        manifest["fingerprint"],
                        "--confirm-fingerprint",
                        manifest["fingerprint"],
                        "--json",
                    ]),
                    0,
                )
                review_record = json.loads(output[-2])
                self.assertEqual(review_record["type"], "review")
                self.assertEqual(review_record["review"], review)
                approved_record = json.loads(output[-1])
                self.assertEqual(approved_record["type"], "decision")
                approved = approved_record["decision"]
                self.assertEqual(approved["state"], "approved")
                self.assertEqual(approved["scope"], "manifest_only")
                self.assertFalse(approved["write_eligible"])

                self.assertEqual(
                    main([
                        "cancel",
                        "--database",
                        str(database_path),
                        "--fingerprint",
                        manifest["fingerprint"],
                        "--confirm-fingerprint",
                        manifest["fingerprint"],
                        "--json",
                    ]),
                    0,
                )
                self.assertEqual(json.loads(output[-2])["review"], review)
                self.assertEqual(json.loads(output[-1])["decision"]["state"], "cancelled")

                with patch("builtins.input", return_value=manifest["fingerprint"]):
                    self.assertEqual(
                        main([
                            "approve",
                            "--database",
                            str(database_path),
                            "--fingerprint",
                            manifest["fingerprint"],
                            "--json",
                        ]),
                        0,
                    )
                self.assertEqual(json.loads(output[-2])["review"], review)
                self.assertEqual(json.loads(output[-1])["decision"]["state"], "approved")

                self.assertEqual(main(["list", "--database", str(database_path)]), 0)
                summary = json.loads(output[-1])[0]
                self.assertEqual(summary["approval_state"], "approved")
                self.assertTrue(summary["reviewed"])

            with ManifestStore(database_path) as store:
                # Approval/cancellation never changes canonical manifest bytes.
                self.assertEqual(store.get_canonical_json(manifest["fingerprint"]), canonical_json(manifest))

    def test_review_human_output_and_exact_confirmation_error(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "state.sqlite3"
            manifest = make_manifest(thread_number="900000031")
            with ManifestStore(database_path) as store:
                store.accept_manifest(manifest)
            output = []
            with patch("builtins.print", side_effect=lambda value="": output.append(str(value))):
                self.assertEqual(
                    main([
                        "review",
                        "--database",
                        str(database_path),
                        "--fingerprint",
                        manifest["fingerprint"],
                    ]),
                    0,
                )
            text = "\n".join(output)
            self.assertIn("Target channel: not_configured", text)
            self.assertIn("Write eligible: no", text)
            self.assertIn("Quota estimate: 50 units", text)
            output.clear()
            with patch("builtins.print", side_effect=lambda value="": output.append(str(value))):
                with self.assertRaises(SystemExit):
                    main([
                        "approve",
                        "--database",
                        str(database_path),
                        "--fingerprint",
                        manifest["fingerprint"],
                        "--confirm-fingerprint",
                        "wrong",
                    ])
            self.assertTrue(output)
            self.assertTrue(output[0].startswith("Fingerprint: "))

    def test_grouped_youtube_review_and_channel_selection_dispatch_to_same_local_seams(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "state.sqlite3"
            manifest = make_manifest(thread_number="900000032")
            with ManifestStore(database_path) as store:
                store.accept_manifest(manifest)
                store.replace_channel_candidates([ChannelCandidate("UC-grouped", "Grouped")])
                store.select_channel("UC-grouped", "UC-grouped")
            output = []
            with patch("builtins.print", side_effect=lambda value="": output.append(str(value))):
                self.assertEqual(
                    main([
                        "youtube", "channel", "confirm",
                        "--database", str(database_path),
                        "--channel-id", "UC-grouped",
                        "--confirm-channel-id", "UC-grouped",
                    ]),
                    0,
                )
                self.assertEqual(
                    main([
                        "youtube", "review",
                        "--database", str(database_path),
                        "--fingerprint", manifest["fingerprint"],
                        "--json",
                    ]),
                    0,
                )
            review = json.loads(output[-1])
            self.assertEqual(review["target_channel"], "UC-grouped")
            self.assertFalse(review["write_eligible"])

    def test_privacy_command_is_available_in_grouped_form(self):
        for argv in (["youtube", "privacy", "--channel-id", "UC-privacy"],):
            output = []
            with patch("builtins.print", side_effect=lambda value="": output.append(str(value))):
                self.assertEqual(main(argv), 0)
            self.assertIn("UC-privacy", output[-1])
            self.assertIn("https://policies.google.com/privacy", output[-1])

    def test_status_is_read_only_under_grouped_auth_form(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "state.sqlite3"
            manifest = make_manifest(thread_number="900000033")
            with ManifestStore(database_path) as store:
                store.accept_manifest(manifest)
                store.store_oauth_metadata(
                    ["https://www.googleapis.com/auth/youtube.readonly"],
                    authorized_at="2026-01-01T00:00:00Z",
                )
                store.replace_channel_candidates([ChannelCandidate("UC-status", "Status")])
                store.select_channel("UC-status", "UC-status")
                store.record_youtube_api_read("channels.list", 1)
            output = []
            with patch("builtins.print", side_effect=lambda value="": output.append(str(value))):
                self.assertEqual(main(["youtube", "auth", "status", "--database", str(database_path), "--json"]), 0)
                status = json.loads(output[-1])
                self.assertEqual(status["channel"]["selected"]["channel_id"], "UC-status")
                self.assertEqual(status["quota"]["units_used"], 1)
                self.assertEqual(main(["youtube", "auth", "status", "--database", str(database_path), "--json"]), 0)
                self.assertEqual(json.loads(output[-1]), status)
                self.assertEqual(main(["youtube", "auth", "status", "--database", str(database_path)]), 0)
            self.assertIn("OAuth configured: yes", "\n".join(output))

    def test_grouped_youtube_command_shape_is_stable(self):
        parser = build_parser()
        database = "/tmp/state.sqlite3"
        cases = {
            ("youtube", "privacy"): "youtube-privacy",
            ("youtube", "auth", "authorize"): "youtube-auth-authorize",
            ("youtube", "auth", "status"): "youtube-auth-status",
            ("youtube", "auth", "revoke"): "youtube-auth-revoke",
            ("youtube", "auth", "delete-local"): "youtube-auth-delete-local",
            ("youtube", "auth", "reauthorize"): "youtube-auth-reauthorize",
            ("youtube", "channel", "list"): "youtube-channel-list",
            ("youtube", "channel", "confirm"): "youtube-channel-confirm",
            ("youtube", "validate"): "youtube-validate",
            ("youtube", "review"): "youtube-review",
            ("youtube", "approve-review"): "youtube-approve-review",
            ("youtube", "cancel-review"): "youtube-cancel-review",
            ("youtube", "write", "prepare"): "youtube-write-prepare",
            ("youtube", "write", "approve"): "youtube-write-approve",
            ("youtube", "write", "run-chunk"): "youtube-write-run-chunk",
            ("youtube", "write", "status"): "youtube-write-status",
        }
        for command, target in cases.items():
            argv = list(command)
            if target == "youtube-privacy":
                argv.extend(["--channel-id", "UC-help"])
            elif target in {"youtube-auth-authorize", "youtube-auth-reauthorize"}:
                argv.extend(["--database", database, "--client-config", "/tmp/client.json"])
            elif target == "youtube-auth-status":
                argv.extend(["--database", database, "--json"])
            elif target in {"youtube-auth-revoke", "youtube-auth-delete-local"}:
                argv.extend(["--database", database])
            elif target == "youtube-channel-list":
                argv.extend(["--database", database])
            elif target == "youtube-channel-confirm":
                argv.extend(["--database", database, "--channel-id", "UC-help"])
            elif target == "youtube-write-prepare":
                argv.extend(["--database", database, "--fingerprint", "sha256:" + "0" * 64, "--channel-id", "UC-help", "--confirm-channel-id", "UC-help"])
            elif target == "youtube-write-approve":
                argv.extend(["--database", database, "--plan-fingerprint", "sha256:" + "0" * 64, "--confirm-fingerprint", "sha256:" + "0" * 64])
            elif target == "youtube-write-run-chunk":
                argv.extend(["--database", database, "--plan-fingerprint", "sha256:" + "0" * 64, "--max-insertions", "1"])
            elif target == "youtube-write-status":
                argv.extend(["--database", database, "--json"])
            else:
                argv.extend(["--database", database, "--fingerprint", "sha256:" + "0" * 64])
            parsed = parser.parse_args(argv)
            self.assertEqual(parsed.grouped_command, target)


if __name__ == "__main__":
    unittest.main()
