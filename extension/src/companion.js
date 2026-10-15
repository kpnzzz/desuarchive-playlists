/* One-shot authenticated sender for the local companion.  It validates the
 * frozen manifest before performing exactly one fetch and never retries. */
(function (root, factory) {
  const pairingDependency = typeof module !== "undefined" && module.exports
    ? require("./pairing.js")
    : root.DesuArchivePairing;
  const manifestDependency = typeof module !== "undefined" && module.exports
    ? require("./manifest.js")
    : root.DesuArchiveManifest;
  const api = factory(root, pairingDependency, manifestDependency);
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.DesuArchiveCompanion = api;
}(typeof globalThis === "object" ? globalThis : this, function (root, pairing, manifestApi) {
  "use strict";

  const MANIFESTS_PATH = "/v1/manifests";

  class CompanionTransferError extends Error {
    constructor(message, status = 0) {
      super(message);
      this.name = "CompanionTransferError";
      this.status = status;
    }
  }

  function manifestUrl(endpoint) {
    return `${pairing.validateEndpoint(endpoint)}${MANIFESTS_PATH}`;
  }

  async function sendManifest(pairingRecord, manifest, options = {}) {
    const validatedPairing = pairing.validatePairing(pairingRecord, options.extensionOrigin);
    if (!manifestApi || typeof manifestApi.validateFrozenManifest !== "function") {
      throw new CompanionTransferError("manifest validation is unavailable");
    }
    await manifestApi.validateFrozenManifest(manifest);
    const fetchImpl = options.fetchImpl || root.fetch;
    if (typeof fetchImpl !== "function") {
      throw new CompanionTransferError("the local companion is unavailable");
    }

    let response;
    try {
      response = await fetchImpl(manifestUrl(validatedPairing.endpoint), {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${validatedPairing.secret}`,
        },
        body: manifestApi.canonicalJson(manifest),
        credentials: "omit",
        cache: "no-store",
        redirect: "error",
        referrerPolicy: "no-referrer",
      });
    } catch (_error) {
      throw new CompanionTransferError("the local companion could not be reached");
    }
    if (!response || response.redirected || response.type === "opaqueredirect") {
      throw new CompanionTransferError("the local companion returned a redirect");
    }
    let payload = null;
    try {
      if (typeof response.json === "function") payload = await response.json();
    } catch (_error) {
      payload = null;
    }
    if (!response.ok) {
      throw new CompanionTransferError(statusMessage(response.status), response.status || 0);
    }
    if (!payload || payload.fingerprint !== manifest.fingerprint) {
      throw new CompanionTransferError("the local companion returned the wrong manifest fingerprint", response.status || 0);
    }
    return payload;
  }

  function statusMessage(status) {
    if (status === 409) return "the local companion already has a different frozen manifest";
    if (status === 401 || status === 403) return "the local companion rejected pairing";
    if (status === 400 || status === 413 || status === 415) return "the local companion rejected the manifest";
    return "the local companion rejected the transfer";
  }

  return { CompanionTransferError, MANIFESTS_PATH, manifestUrl, sendManifest };
}));
