const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const optionsSource = fs.readFileSync(path.join(__dirname, "..", "extension", "options.js"), "utf8");
const optionsHtml = fs.readFileSync(path.join(__dirname, "..", "extension", "options.html"), "utf8");

test("options page stores only a validated version-1 pairing record", () => {
  assert.match(optionsSource, /validatePairing/);
  assert.match(optionsSource, /makePairing/);
  assert.match(optionsSource, /companionPairing/);
  assert.match(optionsSource, /version-1/);
  assert.match(optionsHtml, /id="extension-origin"[^>]+readonly/);
  assert.match(optionsHtml, /id="endpoint"/);
  assert.match(optionsHtml, /id="secret"[^>]+type="password"/);
});
