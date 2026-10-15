const test = require("node:test");
const assert = require("node:assert/strict");

const pairing = require("../extension/src/pairing.js");

const SECRET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmno_12".slice(0, 43);
const ORIGIN = "moz-extension://example-extension";

test("browser pairing validator accepts only versioned exact loopback records", () => {
  const value = pairing.makePairing("http://127.0.0.1:8765", SECRET, ORIGIN);
  assert.deepEqual(value, {
    version: 1,
    endpoint: "http://127.0.0.1:8765",
    extension_origin: ORIGIN,
    secret: SECRET,
  });
  assert.equal(pairing.manifestUrl(value.endpoint), "http://127.0.0.1:8765/v1/manifests");
  assert.equal(pairing.intakeUrl(value.endpoint), "http://127.0.0.1:8765/v1/manifests");
});

test("browser pairing validator rejects aliases, paths, versions, and origin confusion", () => {
  for (const endpoint of [
    "http://localhost:8765",
    "http://127.0.0.1.evil:8765",
    "http://127.0.0.1:8765/",
    "http://127.0.0.1:08765",
    "https://127.0.0.1:8765",
  ]) assert.throws(() => pairing.makePairing(endpoint, SECRET, ORIGIN), /endpoint/);
  for (const origin of ["https://example", "moz-extension://example/", "moz-extension://*"]) {
    assert.throws(() => pairing.makePairing("http://127.0.0.1:8765", SECRET, origin), /origin/);
  }
  assert.throws(() => pairing.validatePairing({ version: 2, endpoint: "http://127.0.0.1:8765", extension_origin: ORIGIN, secret: SECRET }), /version/);
});
