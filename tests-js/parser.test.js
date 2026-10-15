const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const { parseFixtureHtml } = require("./dom-fixture.js");
const parser = require("../extension/src/parser.js");

const fixtureDir = path.join(__dirname, "..", "fixtures", "sanitized");
const html = fs.readFileSync(path.join(fixtureDir, "foolfuuka_typical_thread.html"), "utf8");
const expected = JSON.parse(fs.readFileSync(path.join(fixtureDir, "foolfuuka_typical_thread.expected.json"), "utf8"));

function comparable(result) {
  return {
    thread_number: result.thread_number,
    subject: result.subject,
    source_url: result.source_url,
    post_order: result.post_order,
    expected_post_count: result.expected_post_count,
    complete: result.complete,
    youtube: result.youtube,
    export_only: result.export_only,
    rejected: result.rejected,
  };
}

test("loaded-DOM parser matches the shared FoolFuuka fixture golden", () => {
  const document = parseFixtureHtml(html);
  const result = parser.extractThread(document, {
    sourceUrl: "https://desuarchive.org/mu/thread/900000001/",
    extractedAt: "2026-01-01T00:00:00Z",
  });
  assert.deepEqual(comparable(result), expected);
});

test("parser requires one OP marker and never promotes the first reply", () => {
  const document = parseFixtureHtml(html.replace("post_is_op", "thread_without_op"));
  const result = parser.extractThread(document, { extractedAt: "2026-01-01T00:00:00Z" });
  assert.equal(result.complete, false);
  assert.equal(result.subject, "");
  assert.match(result.incompleteness_reasons.join(" "), /missing post_is_op/);
});

test("parser detects count mismatch and identity disagreement", () => {
  const document = parseFixtureHtml(html
    .replace("[5 / 2 / 1]", "[6 / 2 / 1]")
    .replace('data-thread-num="900000001"', 'data-thread-num="999999999"'));
  const result = parser.extractThread(document, { extractedAt: "2026-01-01T00:00:00Z" });
  assert.equal(result.complete, false);
  assert.match(result.incompleteness_reasons.join(" "), /expected 6 posts|identity/);
});

test("parser never fetches while extracting the loaded DOM", () => {
  const previousFetch = globalThis.fetch;
  const previousXHR = globalThis.XMLHttpRequest;
  globalThis.fetch = () => { throw new Error("network access is forbidden"); };
  globalThis.XMLHttpRequest = class ForbiddenXHR { constructor() { throw new Error("network access is forbidden"); } };
  try {
    const result = parser.extractThread(parseFixtureHtml(html), { extractedAt: "2026-01-01T00:00:00Z" });
    assert.equal(result.post_order.length, 5);
  } finally {
    globalThis.fetch = previousFetch;
    globalThis.XMLHttpRequest = previousXHR;
  }
});

test("parser blocks a document that is not completely loaded", () => {
  const document = parseFixtureHtml(html);
  document.readyState = "loading";
  const result = parser.extractThread(document, { extractedAt: "2026-01-01T00:00:00Z" });
  assert.equal(result.complete, false);
  assert.match(result.incompleteness_reasons.join(" "), /readyState|fully loaded/);
});

test("parser requires every loaded post to identify the mu board", () => {
  const document = parseFixtureHtml(html.replace('id="900000001" data-board="mu"', 'id="900000001" data-board="x"'));
  const result = parser.extractThread(document, { extractedAt: "2026-01-01T00:00:00Z" });
  assert.equal(result.complete, false);
  assert.match(result.incompleteness_reasons.join(" "), /data-board/);
});
