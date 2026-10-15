const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const popupSource = fs.readFileSync(path.join(__dirname, "..", "extension", "popup.js"), "utf8");
const companionSource = fs.readFileSync(path.join(__dirname, "..", "extension", "src", "companion.js"), "utf8");
const extensionManifest = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "extension", "manifest.json"), "utf8"));
const popup = require("../extension/popup.js");

test("route gate accepts only the exact Desuarchive mu thread origin/path", () => {
  assert.equal(popup.isAllowedThreadUrl("https://desuarchive.org/mu/thread/123456789/"), true);
  assert.equal(popup.isAllowedThreadUrl("https://desuarchive.org/mu/thread/123456789/?x=1"), true);
  for (const url of [
    "http://desuarchive.org/mu/thread/123456789/",
    "https://www.desuarchive.org/mu/thread/123456789/",
    "https://desuarchive.org/mu/thread/123456789/extra",
    "https://desuarchive.org/mu/thread/not-a-number/",
    "https://desuarchive.org/b/thread/123456789/",
    "https://evil.example/mu/thread/123456789/",
  ]) assert.equal(popup.isAllowedThreadUrl(url), false, url);
});

test("popup readiness gate requires tabs.status complete", () => {
  assert.equal(popup.isLoadedThreadTab({ status: "complete", url: "https://desuarchive.org/mu/thread/1/" }), true);
  assert.equal(popup.isLoadedThreadTab({ status: "loading", url: "https://desuarchive.org/mu/thread/1/" }), false);
  assert.equal(popup.isLoadedThreadTab({ status: "complete", url: "https://desuarchive.org/mu/thread/1/" , documentReadyState: "loading" }), false);
});

test("popup uses explicit top-frame injection and delegates one strict transfer", () => {
  assert.match(popupSource, /frameIds:\s*\[0\]/);
  assert.doesNotMatch(popupSource, /allFrames\s*:/);
  assert.match(popupSource, /sendManifest/);
  assert.match(companionSource, /Authorization:\s*`Bearer/);
  assert.match(companionSource, /credentials:\s*"omit"/);
  assert.match(companionSource, /cache:\s*"no-store"/);
  assert.match(companionSource, /redirect:\s*"error"/);
  assert.match(companionSource, /referrerPolicy:\s*"no-referrer"/);
  assert.match(popupSource, /extract-loaded-document/);
});

test("manifest keeps permissions minimal and does not grant archive-wide access", () => {
  assert.deepEqual(extensionManifest.permissions, ["activeTab", "scripting", "storage"]);
  assert.deepEqual(extensionManifest.host_permissions, ["http://127.0.0.1/*"]);
  assert.equal(Object.hasOwn(extensionManifest, "content_scripts"), false);
});
