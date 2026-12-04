"""Behavior checks for the interactive Firefox setup wizard."""

import hashlib
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import textwrap
import unittest
import zipfile


REPO_ROOT = Path(__file__).resolve().parents[1]
WIZARD = REPO_ROOT / "scripts" / "setup-firefox-unlisted.sh"
SHARED_LIBRARY_SHA256 = "36ddf7aa3a7da152768664bddc48451a6a738f44840eb94e1c5cb014c531c02d"


class FirefoxUnlistedWizardTests(unittest.TestCase):
    def test_shared_library_prefix_is_unchanged(self):
        script = WIZARD.read_bytes()
        library = script.split(b"# STAGES:", 1)[0]
        self.assertEqual(hashlib.sha256(library).hexdigest(), SHARED_LIBRARY_SHA256)

    def test_blocking_browser_opener_does_not_block_account_stage_prompt(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo = root / "repo"
            scripts = repo / "scripts"
            scripts.mkdir(parents=True)
            wizard = scripts / WIZARD.name
            wizard.write_bytes(WIZARD.read_bytes())
            stub_bin = root / "bin"
            stub_bin.mkdir()
            opener_pid = root / "opener.pid"
            opener = stub_bin / "xdg-open"
            opener.write_text(
                "#!/bin/sh\n"
                f"printf '%s\\n' \"$$\" >> {str(opener_pid)!r}\n"
                "exec sleep 30\n",
                encoding="utf-8",
            )
            opener.chmod(0o700)
            (stub_bin / "node").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (stub_bin / "node").chmod(0o700)
            npm = stub_bin / "npm"
            npm.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            npm.chmod(0o700)
            env = os.environ.copy()
            env["PATH"] = f"{stub_bin}{os.pathsep}{env['PATH']}"
            process = subprocess.Popen(
                ["/bin/bash", str(wizard)],
                cwd=repo,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            output = error = ""
            try:
                output, error = process.communicate("\n\napi-key-test\napi-secret-test\n", timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                output, error = process.communicate()
                self.fail("the account stage prompt remained blocked by xdg-open")
            finally:
                if opener_pid.exists():
                    for pid in opener_pid.read_text(encoding="utf-8").splitlines():
                        try:
                            os.kill(int(pid), signal.SIGTERM)
                        except ProcessLookupError:
                            pass
            self.assertNotEqual(process.returncode, 0, error)
            self.assertIn("Stage 2/8", output)
            self.assertIn("AMO API key:", output)
            self.assertIn("Stage 3/8", output)
            self.assertNotIn("api-key-test", output + error)
            self.assertNotIn("api-secret-test", output + error)
            env_file = repo / ".firefox-unlisted.env"
            self.assertEqual(
                env_file.read_text(encoding="utf-8").splitlines(),
                ["WEB_EXT_API_KEY=api-key-test", "WEB_EXT_API_SECRET=api-secret-test"],
            )
            self.assertEqual(env_file.stat().st_mode & 0o777, 0o600)

    def test_eof_or_empty_secret_never_writes_blank_credentials(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo = root / "repo"
            scripts = repo / "scripts"
            scripts.mkdir(parents=True)
            wizard = scripts / WIZARD.name
            wizard.write_bytes(WIZARD.read_bytes())
            stub_bin = root / "bin"
            stub_bin.mkdir()
            for name in ("node", "npm", "xdg-open"):
                tool = stub_bin / name
                tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                tool.chmod(0o700)
            env = os.environ.copy()
            env["PATH"] = f"{stub_bin}{os.pathsep}{env['PATH']}"
            result = subprocess.run(
                ["/bin/bash", str(wizard)],
                cwd=repo,
                env=env,
                input="\n\n\n",
                text=True,
                capture_output=True,
                timeout=5,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("this credential cannot be blank", result.stdout)
            self.assertIn("Input ended while AMO API key", result.stderr)
            self.assertFalse((repo / ".firefox-unlisted.env").exists())

    def test_empty_secret_keeps_existing_saved_credentials(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo = root / "repo"
            scripts = repo / "scripts"
            scripts.mkdir(parents=True)
            wizard = scripts / WIZARD.name
            wizard.write_bytes(WIZARD.read_bytes())
            env_file = repo / ".firefox-unlisted.env"
            env_file.write_text(
                "WEB_EXT_API_KEY=existing-key-$(touch SHOULD_NOT_EXIST)\n"
                "WEB_EXT_API_SECRET=existing-secret\n",
                encoding="utf-8",
            )
            env_file.chmod(0o600)
            stub_bin = root / "bin"
            stub_bin.mkdir()
            for name in ("node", "xdg-open"):
                tool = stub_bin / name
                tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                tool.chmod(0o700)
            npm = stub_bin / "npm"
            npm.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            npm.chmod(0o700)
            env = os.environ.copy()
            env["PATH"] = f"{stub_bin}{os.pathsep}{env['PATH']}"
            result = subprocess.run(
                ["/bin/bash", str(wizard)],
                cwd=repo,
                env=env,
                input="\n\n\n\n",
                text=True,
                capture_output=True,
                timeout=5,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(
                env_file.read_text(encoding="utf-8").splitlines(),
                [
                    "WEB_EXT_API_KEY=existing-key-$(touch SHOULD_NOT_EXIST)",
                    "WEB_EXT_API_SECRET=existing-secret",
                ],
            )
            self.assertEqual(env_file.stat().st_mode & 0o777, 0o600)
            self.assertFalse((repo / "SHOULD_NOT_EXIST").exists())

    def test_resume_validates_artifacts_and_reuses_stages_without_amo_or_npm(self):
        for scenario in ("valid", "payload", "missing_signature", "bad_build", "secret_path", "secret_content", "missing"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                repo = root / "repo"
                (repo / "scripts").mkdir(parents=True)
                (repo / "extension").mkdir()
                wizard = repo / "scripts" / WIZARD.name
                wizard.write_bytes(WIZARD.read_bytes())
                manifest = b'{"version":"1.0.0","browser_specific_settings":{"gecko":{"id":"test@example"}}}'
                (repo / "extension" / "manifest.json").write_bytes(manifest)
                build = repo / "-inspected build.zip"
                signed = repo / "signed result.xpi"
                with zipfile.ZipFile(build, "w") as archive:
                    archive.writestr("manifest.json", manifest)
                    archive.writestr("script.js", "refresh_token" if scenario == "secret_content" else "original")
                    if scenario == "secret_path":
                        archive.writestr(".env", "private")
                with zipfile.ZipFile(signed, "w") as archive:
                    archive.writestr("manifest.json", manifest)
                    archive.writestr("script.js", "changed" if scenario == "payload" else "original")
                    for entry in ("manifest.mf", "mozilla.sf", "mozilla.rsa"):
                        if scenario != "missing_signature" or entry != "mozilla.rsa":
                            archive.writestr("META-INF/" + entry, "signature")
                if scenario == "bad_build":
                    build.write_bytes(b"not a zip")
                if scenario == "missing":
                    signed.unlink()
                stub_bin = root / "bin"
                stub_bin.mkdir()
                for name in ("node", "npm", "xdg-open", "wslview", "explorer.exe", "open"):
                    tool = stub_bin / name
                    tool.write_text(f"#!/bin/sh\ntouch '{root / 'unexpected-call'}'\nexit 1\n")
                    tool.chmod(0o700)
                python = repo / ".venv" / "bin" / "python"
                python.parent.mkdir(parents=True)
                python.write_text(
                    "#!/bin/sh\n"
                    f"if [ \"$1\" = -m ]; then touch '{root / 'pairing-mocked'}'; exit 0; fi\n"
                    "exec /usr/bin/python3 \"$@\"\n"
                )
                python.chmod(0o700)
                env = os.environ.copy()
                env.update(PATH=f"{stub_bin}{os.pathsep}{env['PATH']}", HOME=str(root))
                result = subprocess.run(
                    ["/bin/bash", str(wizard), "--resume-stage-5", build.name, signed.name],
                    cwd=repo, env=env,
                    input=f"\n\n\nmoz-extension://example\n\n{root}/pairing.json\n\n\n",
                    text=True, capture_output=True, timeout=10, check=False,
                )
                output = result.stdout + result.stderr
                self.assertFalse((root / "unexpected-call").exists(), output)
                self.assertNotIn("Stage 1/8", output)
                self.assertNotIn("Stage 4/8", output)
                if scenario == "valid":
                    self.assertEqual(result.returncode, 0, output)
                    for stage in range(5, 9):
                        self.assertIn(f"Stage {stage}/8", output)
                    self.assertIn(str(signed), output)
                    self.assertTrue((root / "pairing-mocked").exists())
                    self.assertNotIn("SIGNED_XPI=", (repo / ".firefox-unlisted.env").read_text())
                else:
                    self.assertNotEqual(result.returncode, 0, output)
                    self.assertNotIn("Stage 5/8", output)
                    self.assertFalse((repo / ".firefox-unlisted.env").exists())
                    self.assertFalse((root / "pairing-mocked").exists())

    def test_resume_does_not_write_before_install_and_usage_rejects_bad_arguments(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            (repo / "scripts").mkdir()
            (repo / "extension").mkdir()
            wizard = repo / "scripts" / WIZARD.name
            wizard.write_bytes(WIZARD.read_bytes())
            manifest = b'{"version":"1","browser_specific_settings":{"gecko":{"id":"test"}}}'
            (repo / "extension" / "manifest.json").write_bytes(manifest)
            for name in ("build.zip", "signed.xpi"):
                with zipfile.ZipFile(repo / name, "w") as archive:
                    archive.writestr("manifest.json", manifest)
                    if name.endswith(".xpi"):
                        for entry in ("manifest.mf", "mozilla.sf", "mozilla.rsa"):
                            archive.writestr("META-INF/" + entry, "signature")
            result = subprocess.run(
                ["/bin/bash", str(wizard), "--resume-stage-5", "build.zip", "signed.xpi"],
                cwd=repo, input="\n", text=True, capture_output=True, timeout=10,
            )
            self.assertIn("Stage 5/8", result.stdout)
            self.assertFalse((repo / ".firefox-unlisted.env").exists())
            for args in (["--resume-stage-5"], ["--unknown"], ["--resume-stage-5", "a", "b", "c"]):
                result = subprocess.run(["/bin/bash", str(wizard), *args], cwd=repo, text=True, capture_output=True)
                self.assertEqual(result.returncode, 2)
                self.assertIn("Usage:", result.stderr)

    def test_api_credentials_use_direct_amo_credentials_page(self):
        script = WIZARD.read_text(encoding="utf-8")
        self.assertIn('open_url "https://addons.mozilla.org/developers/addon/api/key/"', script)
        self.assertIn("When your AMO account is ready, press Enter to continue to API credentials.", script)

    def test_build_and_signing_outputs_are_isolated_and_signed_xpi_is_checked(self):
        script = WIZARD.read_text(encoding="utf-8")
        self.assertIn('BUILD_ARTIFACT_DIR=$(mktemp -d "$ARTIFACTS_ROOT/build.XXXXXX")', script)
        self.assertIn('SIGN_ARTIFACT_DIR=$(mktemp -d "$REPO_ROOT/.artifacts/web-ext/signing.XXXXXX")', script)
        self.assertIn('find "$SIGN_ARTIFACT_DIR" -maxdepth 1 -type f -name \'*.xpi\' -print0', script)
        self.assertIn('if (( ${#SIGNED_XPIS[@]} != 1 )); then', script)
        self.assertIn('same_json(manifest.get("version"), expected_version)', script)
        self.assertIn('"meta-inf/mozilla.rsa"', script)
        self.assertIn('"meta-inf/mozilla.sf"', script)
        self.assertIn('"meta-inf/manifest.mf"', script)

    def test_signing_uses_environment_and_rejects_payload_changes(self):
        for scenario in (
            "valid", "cose_reformatted", "cose_manifest_only", "cose_sig_only",
            "cose_wrong_case", "manifest_changed", "manifest_type_changed", "manifest_float_changed",
            "manifest_duplicate", "manifest_invalid", "manifest_nan",
            "built_manifest_duplicate", "source_manifest_duplicate",
            "changed", "extra", "missing", "extra_meta", "duplicate",
            "missing_signature", "changed_build",
        ):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                repo = root / "repo"
                (repo / "scripts").mkdir(parents=True)
                (repo / "extension").mkdir()
                wizard = repo / "scripts" / WIZARD.name
                wizard.write_bytes(WIZARD.read_bytes())
                (repo / "extension" / "manifest.json").write_text(
                    '{"version":"1.0.0","test_flag":1,"precision":0.123456789012345678901,"browser_specific_settings":{"gecko":{"id":"test@example"}}}',
                    encoding="utf-8",
                )
                if scenario == "source_manifest_duplicate":
                    (repo / "extension" / "manifest.json").write_text(
                        '{"version":"1.0.0","version":"1.0.0",'
                        '"browser_specific_settings":{"gecko":{"id":"test@example"}}}',
                        encoding="utf-8",
                    )
                stub_bin = root / "bin"
                stub_bin.mkdir()
                for name in ("node", "xdg-open", "wslview", "explorer.exe", "open"):
                    tool = stub_bin / name
                    tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                    tool.chmod(0o700)
                npm = stub_bin / "npm"
                npm.write_text(textwrap.dedent('''\
                    #!/usr/bin/python3
                    import json, os, pathlib, sys, zipfile
                    args = sys.argv[1:]
                    if 'build' in args:
                        directory = pathlib.Path(args[args.index('--artifacts-dir') + 1])
                        with zipfile.ZipFile(directory / 'build.zip', 'w') as archive:
                            manifest = pathlib.Path('extension/manifest.json').read_bytes()
                            if os.environ['TEST_SCENARIO'] == 'built_manifest_duplicate':
                                manifest = manifest.replace(b'"version":"1.0.0"', b'"version":"1.0.0","version":"1.0.0"')
                            archive.writestr('manifest.json', manifest)
                            archive.writestr('script.js', 'original')
                    if 'sign' in args:
                        ok = (os.environ.get('WEB_EXT_API_KEY') == 'fake-key' and
                              os.environ.get('WEB_EXT_API_SECRET') == 'fake-secret' and
                              not any('fake-key' in arg or 'fake-secret' in arg or
                                      arg in ('--api-key', '--api-secret') for arg in args))
                        pathlib.Path('sign-env-ok').write_text(str(ok))
                        mode = os.environ['TEST_SCENARIO']
                        built = next(pathlib.Path('.artifacts/web-ext').glob('build.*/build.zip'))
                        with zipfile.ZipFile(built) as archive:
                            files = {name: archive.read(name) for name in archive.namelist()}
                        if mode == 'cose_reformatted':
                            files['manifest.json'] = files['manifest.json'].replace(b',', b',\\n  ').replace(b':', b': ')
                        if mode == 'manifest_changed':
                            files['manifest.json'] = files['manifest.json'].replace(b'1.0.0', b'1.0.1')
                        if mode == 'manifest_type_changed':
                            files['manifest.json'] = files['manifest.json'].replace(b'"test_flag":1', b'"test_flag":true')
                        if mode == 'manifest_float_changed':
                            files['manifest.json'] = files['manifest.json'].replace(b'0.123456789012345678901', b'0.123456789012345678902')
                        if mode == 'manifest_duplicate':
                            files['manifest.json'] = files['manifest.json'].replace(b'"version":"1.0.0"', b'"version":"1.0.0","version":"1.0.0"')
                        if mode == 'manifest_invalid': files['manifest.json'] = b'{invalid'
                        if mode == 'manifest_nan': files['manifest.json'] = files['manifest.json'][:-1] + b',"bad":NaN}'
                        if mode == 'changed': files['script.js'] = b'changed'
                        if mode == 'extra': files['extra.js'] = b'extra'
                        if mode == 'missing': del files['script.js']
                        if mode == 'extra_meta': files['META-INF/other.txt'] = b'extra'
                        directory = pathlib.Path(args[args.index('--artifacts-dir') + 1])
                        with zipfile.ZipFile(directory / 'signed.xpi', 'w', compression=zipfile.ZIP_DEFLATED) as archive:
                            for name, value in reversed(list(files.items())): archive.writestr(name, value)
                            for name in ('manifest.mf', 'mozilla.sf', 'mozilla.rsa'):
                                if mode != 'missing_signature' or name != 'mozilla.rsa':
                                    archive.writestr('META-INF/' + name, b'signature')
                            if mode in ('cose_reformatted', 'cose_manifest_only', 'cose_wrong_case'):
                                archive.writestr('META-INF/cose.manifest' if mode != 'cose_wrong_case' else 'META-INF/COSE.manifest', b'cose')
                            if mode in ('cose_reformatted', 'cose_sig_only', 'cose_wrong_case'):
                                archive.writestr('META-INF/cose.sig', b'cose')
                            if mode == 'duplicate': archive.writestr('script.js', b'original')
                        if mode == 'changed_build': built.write_bytes(b'changed')
                '''), encoding="utf-8")
                npm.chmod(0o700)
                env = os.environ.copy()
                env.update(PATH=f"{stub_bin}{os.pathsep}{env['PATH']}", TEST_SCENARIO=scenario)
                result = subprocess.run(
                    ["/bin/bash", str(wizard)], cwd=repo, env=env,
                    input="\n\nfake-key\nfake-secret\n\ny\n", text=True,
                    capture_output=True, timeout=10, check=False,
                )
                output = result.stdout + result.stderr
                self.assertEqual((repo / "sign-env-ok").read_text(), "True", output)
                self.assertNotIn("fake-key", output)
                self.assertNotIn("fake-secret", output)
                if scenario in ("valid", "cose_reformatted"):
                    self.assertIn("Stage 5/8", output)
                    self.assertIn("SIGNED_XPI=", (repo / ".firefox-unlisted.env").read_text())
                else:
                    self.assertNotIn("Stage 5/8", output)
                    self.assertIn("Signed XPI validation failed", output)
                    self.assertNotIn("SIGNED_XPI=", (repo / ".firefox-unlisted.env").read_text())


if __name__ == "__main__":
    unittest.main()
