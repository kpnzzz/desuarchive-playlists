const test = require("node:test");
const assert = require("node:assert/strict");
const crypto = require("node:crypto");

const manifest = require("../extension/src/manifest.js");

function input() {
  return {
    threadNumber: "900000001",
    subject: "/fixture/",
    sourceUrl: "https://desuarchive.org/mu/thread/900000001/",
    extractedAt: "2026-01-01T00:00:00Z",
    extractorVersion: "1.0.0",
    postOrder: ["900000001"],
    youtube: [],
    exportOnly: [],
    rejected: [],
    playlistTitle: "/fixture/",
  };
}

test("canonical JSON recursively sorts object keys", () => {
  assert.equal(manifest.canonicalJson({ z: 1, a: { d: 2, c: 3 }, list: [{ b: 1, a: 2 }] }),
    '{"a":{"c":3,"d":2},"list":[{"a":2,"b":1}],"z":1}');
});

test("manifest fingerprint is deterministic SHA-256 and starts unapproved", async () => {
  const previousCrypto = globalThis.crypto;
  globalThis.crypto = crypto.webcrypto;
  try {
    const result = await manifest.buildManifest(input());
    assert.equal(result.approval.state, "unapproved");
    assert.match(result.fingerprint, /^sha256:[0-9a-f]{64}$/);
    const unsigned = { ...result };
    delete unsigned.fingerprint;
    const expected = `sha256:${crypto.createHash("sha256").update(manifest.canonicalJson(unsigned)).digest("hex")}`;
    assert.equal(result.fingerprint, expected);
    assert.equal(result.fingerprint, "sha256:368296172550e2d08b9b6a888b8c3ddbb4b280551d7a0fbac7daa14f7ab9ff36");
    assert.doesNotThrow(() => manifest.validateManifest(result));
  } finally {
    globalThis.crypto = previousCrypto;
  }
});

test("manifest builder refuses approved extractor output and extra fields fail validation", async () => {
  const previousCrypto = globalThis.crypto;
  globalThis.crypto = crypto.webcrypto;
  try {
    await assert.rejects(() => manifest.buildManifest({ ...input(), approvalState: "approved" }), /unapproved/);
    const result = await manifest.buildManifest(input());
    result.unexpected = true;
    assert.throws(() => manifest.validateManifest(result), /unknown properties/);
  } finally {
    globalThis.crypto = previousCrypto;
  }
});
