const test = require("node:test");
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const { spawnSync } = require("node:child_process");

const root = path.join(__dirname, "..");

test("Firefox manifest has a stable UUID-style ID and explicit version", () => {
  const manifest = JSON.parse(fs.readFileSync(path.join(root, "extension", "manifest.json"), "utf8"));
  assert.match(manifest.version, /^\d+\.\d+\.\d+$/);
  assert.match(manifest.browser_specific_settings.gecko.id, /^\{[0-9a-f-]{36}\}$/);
});

test("unlisted wizard preserves the shared library and has a confirm-gated secret-safe flow", () => {
  const wizard = fs.readFileSync(path.join(root, "scripts", "setup-firefox-unlisted.sh"), "utf8");
  const library = wizard.split("# STAGES:", 1)[0];
  assert.equal(
    crypto.createHash("sha256").update(library).digest("hex"),
    "36ddf7aa3a7da152768664bddc48451a6a738f44840eb94e1c5cb014c531c02d",
  );
  assert.match(wizard, /TOTAL_STAGES=8/);
  assert.match(wizard, /ask_secret WEB_EXT_API_KEY/);
  assert.match(wizard, /ask_secret WEB_EXT_API_SECRET/);
  assert.match(wizard, /confirm .*unlisted XPI/);
  assert.match(wizard, /exec -- web-ext sign/);
  assert.match(wizard, /BASH_SOURCE\[0\]/);
  assert.doesNotMatch(wizard, /\\\$\{BASH_SOURCE\[0\]\}/);
  assert.match(wizard, /local checks\/build failed; refusing to continue/);
  assert.match(wizard, /exec -- web-ext build/);
  assert.match(wizard, /export WEB_EXT_API_KEY WEB_EXT_API_SECRET/);
  assert.doesNotMatch(wizard, /--api-(?:key|secret)/);
  assert.match(wizard, /_validate_packages/);
  assert.match(wizard, /unzip -Z1/);
  assert.match(wizard, /BUILD_ARTIFACT_DIR=\$\(mktemp -d/);
  assert.match(wizard, /SIGN_ARTIFACT_DIR=\$\(mktemp -d/);
  assert.match(wizard, /XPI identity or version does not match/);
  assert.match(wizard, /XPI is missing Mozilla META-INF signing entries/);
  assert.match(wizard, /REPO_ROOT\/\.tools\/node/);
  assert.match(wizard, /NPM_BIN/);
  assert.match(wizard, /NODE_BIN_DIR:\$PATH/);
  assert.match(wizard, /command -v node/);
  assert.match(wizard, /command -v npm/);
  assert.ok(wizard.indexOf('REPO_ROOT/.tools/node') < wizard.indexOf('command -v node'));
  assert.doesNotMatch(wizard, /set -x/);
});

test("sign command is fail-closed on both AMO environment variables and uses ignored artifacts", () => {
  const packageJson = JSON.parse(fs.readFileSync(path.join(root, "package.json"), "utf8"));
  const sign = packageJson.scripts["sign:unlisted"];
  assert.match(sign, /WEB_EXT_API_KEY/);
  assert.match(sign, /WEB_EXT_API_SECRET/);
  assert.match(sign, /--channel=unlisted/);
  assert.doesNotMatch(sign, /--api-(?:key|secret)/);
  assert.match(sign, /--artifacts-dir \.artifacts\/web-ext/);
  const makefile = fs.readFileSync(path.join(root, "Makefile"), "utf8");
  assert.match(makefile, /extension-sign-unlisted:/);
  assert.match(makefile, /WEB_EXT_API_KEY/);
  assert.match(makefile, /WEB_EXT_API_SECRET/);
  assert.doesNotMatch(makefile, /--api-(?:key|secret)/);
  assert.match(fs.readFileSync(path.join(root, ".gitignore"), "utf8"), /\.firefox-unlisted\.env/);
});

test("direct signing commands require both credentials and pass them only through the environment", () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), "firefox-sign-test-"));
  try {
    const stub = path.join(temp, "web-ext");
    const marker = path.join(temp, "called");
    fs.writeFileSync(stub, `#!/bin/sh
case "$*" in *fake-key*|*fake-secret*|*--api-key*|*--api-secret*) exit 7;; esac
[ "$WEB_EXT_API_KEY" = fake-key ] && [ "$WEB_EXT_API_SECRET" = fake-secret ] || exit 8
printf ok > "$SIGN_TEST_MARKER"
`, { mode: 0o700 });
    const script = JSON.parse(fs.readFileSync(path.join(root, "package.json"), "utf8")).scripts["sign:unlisted"];
    const commands = [
      ["sh", ["-c", script]],
      ["make", ["-s", "extension-sign-unlisted", `NODE=${stub}`, "WEB_EXT=unused"]],
    ];
    for (const [command, args] of commands) {
      for (const [key, secret] of [["", "fake-secret"], ["fake-key", ""], ["fake-key", "fake-secret"]]) {
        fs.rmSync(marker, { force: true });
        const env = { ...process.env, PATH: `${temp}${path.delimiter}${process.env.PATH}`,
          WEB_EXT_API_KEY: key, WEB_EXT_API_SECRET: secret, SIGN_TEST_MARKER: marker };
        const result = spawnSync(command, args, { cwd: root, env, encoding: "utf8" });
        assert.equal(result.status === 0, Boolean(key && secret), result.stderr);
        assert.equal(fs.existsSync(marker), Boolean(key && secret));
        assert.doesNotMatch(result.stdout + result.stderr, /fake-key|fake-secret/);
      }
    }
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
});
