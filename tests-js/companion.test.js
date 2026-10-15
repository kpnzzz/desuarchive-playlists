const test = require("node:test");
const assert = require("node:assert/strict");

const pairing = require("../extension/src/pairing.js");
const manifestApi = require("../extension/src/manifest.js");
const companion = require("../extension/src/companion.js");

const SECRET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmno_12".slice(0, 43);
const ORIGIN = "moz-extension://example-extension";

async function makeManifest() {
  return manifestApi.buildManifest({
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
  });
}

test("companion sender posts one frozen manifest with strict fetch policy", async () => {
  const value = pairing.makePairing("http://127.0.0.1:8765", SECRET, ORIGIN);
  const manifest = await makeManifest();
  const calls = [];
  const reply = await companion.sendManifest(value, manifest, {
    extensionOrigin: ORIGIN,
    fetchImpl: async (url, options) => {
      calls.push({ url, options });
      return {
        ok: true,
        status: 201,
        redirected: false,
        json: async () => ({ status: "accepted", fingerprint: manifest.fingerprint }),
      };
    },
  });
  assert.equal(reply.status, "accepted");
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, "http://127.0.0.1:8765/v1/manifests");
  assert.deepEqual(calls[0].options, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${SECRET}`,
    },
    body: manifestApi.canonicalJson(manifest),
    credentials: "omit",
    cache: "no-store",
    redirect: "error",
    referrerPolicy: "no-referrer",
  });
});

test("companion sender fails on redirects or a bad fingerprint without retry", async () => {
  const value = pairing.makePairing("http://127.0.0.1:8765", SECRET, ORIGIN);
  const manifest = await makeManifest();
  let calls = 0;
  await assert.rejects(
    companion.sendManifest(value, manifest, {
      extensionOrigin: ORIGIN,
      fetchImpl: async () => {
        calls += 1;
        return { ok: true, status: 200, redirected: true, json: async () => ({}) };
      },
    }),
    /redirect/i,
  );
  assert.equal(calls, 1);

  calls = 0;
  await assert.rejects(
    companion.sendManifest(value, manifest, {
      extensionOrigin: ORIGIN,
      fetchImpl: async () => {
        calls += 1;
        return { ok: true, status: 200, redirected: false, json: async () => ({ fingerprint: "sha256:" + "0".repeat(64) }) };
      },
    }),
    /fingerprint/i,
  );
  assert.equal(calls, 1);
});
