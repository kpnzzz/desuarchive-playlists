/* Browser-side validation for the versioned companion pairing record. */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.DesuArchivePairing = api;
}(typeof globalThis === "object" ? globalThis : this, function () {
  "use strict";

  const VERSION = 1;
  const FIELDS = new Set(["version", "endpoint", "extension_origin", "secret"]);
  const SECRET_RE = /^[A-Za-z0-9_-]{43}$/;

  function validatePairing(value, expectedOrigin) {
    if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("pairing must be an object");
    const unknown = Object.keys(value).filter((key) => !FIELDS.has(key));
    if (unknown.length || Object.keys(value).length !== FIELDS.size) throw new Error("pairing fields are invalid");
    if (value.version !== VERSION) throw new Error("unsupported pairing version");
    const endpoint = validateEndpoint(value.endpoint);
    const extensionOrigin = validateExtensionOrigin(value.extension_origin);
    if (expectedOrigin && extensionOrigin !== expectedOrigin) throw new Error("pairing origin does not belong to this extension");
    if (typeof value.secret !== "string" || !SECRET_RE.test(value.secret)) throw new Error("pairing secret is invalid");
    return { version: VERSION, endpoint, extension_origin: extensionOrigin, secret: value.secret };
  }

  function validateEndpoint(value) {
    if (typeof value !== "string" || !value) throw new Error("pairing endpoint is invalid");
    const match = value.match(/^http:\/\/127\.0\.0\.1:([1-9][0-9]{0,4})$/);
    if (!match) {
      throw new Error("pairing endpoint must be exact http://127.0.0.1:<port>");
    }
    const port = Number(match[1]);
    if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error("pairing endpoint port is invalid");
    return value;
  }

  function validateExtensionOrigin(value) {
    if (typeof value !== "string" || !value) throw new Error("extension origin is invalid");
    const match = value.match(/^moz-extension:\/\/([A-Za-z0-9._@-]+)$/);
    if (!match) {
      throw new Error("extension origin must be exact");
    }
    return value;
  }

  function makePairing(endpoint, secret, extensionOrigin) {
    return validatePairing({ version: VERSION, endpoint, extension_origin: extensionOrigin, secret }, extensionOrigin);
  }

  function manifestUrl(endpoint) {
    return `${validateEndpoint(endpoint)}/v1/manifests`;
  }

  // Keep the old API name as a function alias while using the single public
  // manifests route; no old URL is accepted or generated.
  const intakeUrl = manifestUrl;
  return { VERSION, intakeUrl, makePairing, manifestUrl, validateEndpoint, validateExtensionOrigin, validatePairing };
}));
