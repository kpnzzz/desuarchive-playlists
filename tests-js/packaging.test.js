const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const root = path.join(__dirname, "..");

test("Firefox manifest has a stable UUID-style ID and explicit version", () => {
  const manifest = JSON.parse(fs.readFileSync(path.join(root, "extension", "manifest.json"), "utf8"));
  assert.match(manifest.version, /^\d+\.\d+\.\d+$/);
  assert.match(manifest.browser_specific_settings.gecko.id, /^\{[0-9a-f-]{36}\}$/);
});

test("unlisted wizard preserves the shared library and has a confirm-gated secret-safe flow", () => {
  const template = fs.readFileSync(path.join("/root", ".codex", "skills", "wizard", "template.sh"), "utf8");
  const wizard = fs.readFileSync(path.join(root, "scripts", "setup-firefox-unlisted.sh"), "utf8");
  const marker = "# STAGES: author this section.";
  assert.equal(wizard.split(marker, 1)[0], template.split(marker, 1)[0]);
  assert.match(wizard, /TOTAL_STAGES=8/);
  assert.match(wizard, /ask_secret WEB_EXT_API_KEY/);
  assert.match(wizard, /ask_secret WEB_EXT_API_SECRET/);
  assert.match(wizard, /confirm .*unlisted XPI/);
  assert.match(wizard, /run sign:unlisted/);
  assert.match(wizard, /BASH_SOURCE\[0\]/);
  assert.doesNotMatch(wizard, /\\\$\{BASH_SOURCE\[0\]\}/);
  assert.match(wizard, /local checks\/build failed; refusing to continue/);
  assert.match(wizard, /run build -- --overwrite-dest/);
  assert.match(wizard, /export WEB_EXT_API_KEY WEB_EXT_API_SECRET/);
  assert.match(wizard, /_validate_packages/);
  assert.match(wizard, /unzip -Z1/);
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
  assert.match(sign, /--artifacts-dir \.artifacts\/web-ext/);
  const makefile = fs.readFileSync(path.join(root, "Makefile"), "utf8");
  assert.match(makefile, /extension-sign-unlisted:/);
  assert.match(makefile, /WEB_EXT_API_KEY/);
  assert.match(makefile, /WEB_EXT_API_SECRET/);
  assert.match(fs.readFileSync(path.join(root, ".gitignore"), "utf8"), /\.firefox-unlisted\.env/);
});
