import hashlib
from pathlib import Path
import re
import stat
import sqlite3
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
WIZARD_PATH = REPO_ROOT / "scripts" / "publish-youtube-oauth.sh"


class YouTubePublishWizardTests(unittest.TestCase):
    def test_wizard_library_matches_the_shared_template(self):
        script = WIZARD_PATH.read_text(encoding="utf-8")
        library = script.split("# STAGES:", 1)[0]
        self.assertEqual(
            hashlib.sha256(library.encode("utf-8")).hexdigest(),
            "36ddf7aa3a7da152768664bddc48451a6a738f44840eb94e1c5cb014c531c02d",
        )

    def test_wizard_has_seven_stages_and_keeps_inputs_local(self):
        script = WIZARD_PATH.read_text(encoding="utf-8")
        stages = script.split("# STAGES:", 1)[1]
        declared = re.search(r"^TOTAL_STAGES=(\d+)$", stages, re.MULTILINE)
        self.assertIsNotNone(declared)
        self.assertEqual(int(declared.group(1)), len(re.findall(r"^stage \"", stages, re.MULTILINE)))
        self.assertIn("DEFAULT_STATE_DATABASE=${HOME}/.local/state/desuarchive-playlists/state.sqlite3", stages)
        self.assertIn("DEFAULT_CLIENT_CONFIG=${HOME}/.config/desuarchive-playlists/google-oauth-client.json", stages)
        self.assertIn("DEFAULT_CHANNEL_ID=", stages)
        self.assertIn("DEFAULT_MANIFEST_FINGERPRINT=", stages)
        self.assertIn("https://www.googleapis.com/auth/youtube.force-ssl", stages)
        self.assertIn("ENV_FILE=/dev/null", stages)
        self.assertNotRegex(stages, r"(?m)^\s*(?:write_env|ask_secret|set_secret|set_var)\s")

    def test_wizard_stops_before_playlist_writes_or_policy_execution(self):
        script = WIZARD_PATH.read_text(encoding="utf-8")
        self.assertNotIn("_run_cli youtube auth revoke", script)
        self.assertNotIn("_run_cli youtube write", script)
        self.assertNotIn("_run_cli youtube backlog policy", script)
        self.assertNotIn("_run_cli youtube backlog run-window", script)

    def test_reauthorization_has_sqlite_backup_and_explicit_safety_gate(self):
        script = WIZARD_PATH.read_text(encoding="utf-8")
        self.assertIn("source.backup(destination)", script)
        self.assertIn("os.chmod(temporary, 0o600", script)
        self.assertIn("os.link(temporary, final, follow_symlinks=False)", script)
        self.assertIn("no backlog writer or run-window is active", script)
        self.assertIn("no same-Pacific-day quota accounting must be retained", script)
        self.assertLess(
            script.index("BACKUP_PATH=$(_create_consistent_backup)"),
            script.index("_run_cli youtube auth reauthorize"),
        )
        self.assertLess(
            script.index('if ! confirm "Confirm no backlog writer or run-window'),
            script.index("_run_cli youtube auth reauthorize"),
        )

    def test_consistent_backup_is_private_unique_and_readable(self):
        script = WIZARD_PATH.read_text(encoding="utf-8")
        helper = re.search(
            r"_create_consistent_backup\(\) \{\n.*?<<'PY'\n(.*?)\nPY\n\}",
            script,
            re.DOTALL,
        )
        self.assertIsNotNone(helper)
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "state.sqlite3"
            with sqlite3.connect(database) as connection:
                connection.execute("CREATE TABLE sample (value TEXT NOT NULL)")
                connection.execute("INSERT INTO sample VALUES ('preserved')")
            outputs = []
            for _ in range(2):
                result = subprocess.run(
                    [sys.executable, "-", str(database)],
                    input=helper.group(1),
                    text=True,
                    capture_output=True,
                    check=True,
                )
                outputs.append(Path(result.stdout.strip()))
            self.assertNotEqual(outputs[0], outputs[1])
            for backup in outputs:
                self.assertEqual(backup.parent, database.parent)
                self.assertTrue(backup.name.startswith("state.sqlite3.before-oauth-reauthorize-"))
                self.assertFalse(backup.is_symlink())
                self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
                with sqlite3.connect(f"file:{backup}?mode=ro", uri=True) as connection:
                    row = connection.execute("SELECT value FROM sample").fetchone()
                self.assertEqual(row, ("preserved",))

    def test_wizard_is_executable(self):
        mode = WIZARD_PATH.stat().st_mode
        self.assertTrue(mode & stat.S_IXUSR)


if __name__ == "__main__":
    unittest.main()
