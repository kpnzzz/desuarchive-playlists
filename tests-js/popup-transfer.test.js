const test = require("node:test");
const assert = require("node:assert/strict");

const popup = require("../extension/popup.js");
const manifestApi = require("../extension/src/manifest.js");

class FakeElement {
  constructor() {
    this.disabled = false;
    this.textContent = "";
    this.value = "";
    this.listeners = new Map();
  }

  addEventListener(name, callback) {
    this.listeners.set(name, callback);
  }

  async click() {
    if (this.disabled) return;
    return this.listeners.get("click")?.({ preventDefault() {} });
  }
}

test("transfer is one-shot, explicit, paired, and sends the frozen fingerprint", async () => {
  const elements = new Map(["extract", "transfer", "status", "preview"].map((id) => [id, new FakeElement()]));
  const calls = [];
  const secret = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmno_12".slice(0, 43);
  const pairing = {
    version: 1,
    endpoint: "http://127.0.0.1:8765",
    extension_origin: "moz-extension://example-extension",
    secret,
  };
  let currentPairing = pairing;
  let pairingReads = 0;
  const extraction = {
    thread_number: "900000001",
    subject: "/fixture/",
    source_url: "https://desuarchive.org/mu/thread/900000001/",
    extracted_at: "2026-01-01T00:00:00Z",
    extractor_version: "1.0.0",
    post_order: ["900000001"],
    youtube: [],
    export_only: [],
    rejected: [],
    complete: true,
    expected_post_count: 1,
    incompleteness_reasons: [],
  };
  const previous = {
    browser: globalThis.browser,
    document: globalThis.document,
    manifest: globalThis.DesuArchiveManifest,
    fetch: globalThis.fetch,
  };
  globalThis.document = { getElementById: (id) => elements.get(id) };
  globalThis.DesuArchiveManifest = manifestApi;
  globalThis.browser = {
    runtime: { getURL: () => "moz-extension://example-extension/" },
    storage: { local: { get: async () => { pairingReads += 1; return { companionPairing: currentPairing }; } } },
    tabs: {
      query: async () => [{ id: 7, status: "complete", url: "https://desuarchive.org/mu/thread/900000001/" }],
      sendMessage: async () => extraction,
    },
    scripting: { executeScript: async (value) => calls.push({ type: "inject", value }) },
  };
  globalThis.fetch = async (url, options) => {
    calls.push({ type: "fetch", url, options });
    const body = JSON.parse(options.body);
    return { ok: true, status: 201, json: async () => ({ status: "accepted", fingerprint: body.fingerprint }) };
  };
  try {
    popup.init();
    await elements.get("extract").click();
    assert.equal(elements.get("transfer").disabled, false);
    currentPairing = { ...pairing, endpoint: "http://127.0.0.1:8766" };
    await elements.get("transfer").click();
    await elements.get("transfer").click();
    const requests = calls.filter((call) => call.type === "fetch");
    assert.equal(requests.length, 1);
    assert.equal(requests[0].url, "http://127.0.0.1:8766/v1/manifests");
    assert.equal(pairingReads >= 2, true);
    assert.equal(requests[0].options.method, "POST");
    assert.equal(requests[0].options.headers.Authorization, `Bearer ${secret}`);
    assert.equal(requests[0].options.credentials, "omit");
    assert.equal(requests[0].options.cache, "no-store");
    assert.equal(requests[0].options.redirect, "error");
    assert.equal(requests[0].options.referrerPolicy, "no-referrer");
    assert.equal(JSON.parse(requests[0].options.body).fingerprint.startsWith("sha256:"), true);
  } finally {
    globalThis.browser = previous.browser;
    globalThis.document = previous.document;
    globalThis.DesuArchiveManifest = previous.manifest;
    globalThis.fetch = previous.fetch;
  }
});

test("missing extraction response reports a communication failure", async () => {
  const elements = new Map(["extract", "transfer", "status", "preview"].map((id) => [id, new FakeElement()]));
  const previous = {
    browser: globalThis.browser,
    document: globalThis.document,
    manifest: globalThis.DesuArchiveManifest,
  };
  globalThis.document = { getElementById: (id) => elements.get(id) };
  globalThis.DesuArchiveManifest = manifestApi;
  globalThis.browser = {
    runtime: { getURL: () => "moz-extension://example-extension/" },
    storage: { local: { get: async () => ({}) } },
    tabs: {
      query: async () => [{ id: 7, status: "complete", url: "https://desuarchive.org/mu/thread/900000001/" }],
      sendMessage: async () => undefined,
    },
    scripting: { executeScript: async () => {} },
  };
  try {
    popup.init();
    await elements.get("extract").click();
    assert.match(elements.get("status").textContent, /communication/i);
    assert.match(elements.get("preview").textContent, /communication failed/i);
    assert.doesNotMatch(elements.get("status").textContent, /incomplete/i);
    assert.doesNotMatch(elements.get("preview").textContent, /incomplete/i);
  } finally {
    globalThis.browser = previous.browser;
    globalThis.document = previous.document;
    globalThis.DesuArchiveManifest = previous.manifest;
  }
});

test("incomplete extraction response remains blocked", async () => {
  const elements = new Map(["extract", "transfer", "status", "preview"].map((id) => [id, new FakeElement()]));
  const previous = {
    browser: globalThis.browser,
    document: globalThis.document,
    manifest: globalThis.DesuArchiveManifest,
  };
  globalThis.document = { getElementById: (id) => elements.get(id) };
  globalThis.DesuArchiveManifest = manifestApi;
  globalThis.browser = {
    runtime: { getURL: () => "moz-extension://example-extension/" },
    storage: { local: { get: async () => ({}) } },
    tabs: {
      query: async () => [{ id: 7, status: "complete", url: "https://desuarchive.org/mu/thread/900000001/" }],
      sendMessage: async () => ({ complete: false, incompleteness_reasons: [] }),
    },
    scripting: { executeScript: async () => {} },
  };
  try {
    popup.init();
    await elements.get("extract").click();
    assert.match(elements.get("status").textContent, /^Extraction blocked: the loaded thread could not be verified as complete$/);
    assert.match(elements.get("preview").textContent, /incomplete or ambiguous/);
  } finally {
    globalThis.browser = previous.browser;
    globalThis.document = previous.document;
    globalThis.DesuArchiveManifest = previous.manifest;
  }
});
