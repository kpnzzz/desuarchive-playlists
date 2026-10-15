/* Manifest v1 construction shared by the popup and companion seam. */
(function (root, factory) {
  const api = factory(root);
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.DesuArchiveManifest = api;
}(typeof globalThis === "object" ? globalThis : this, function (root) {
  "use strict";

  const ROOT_FIELDS = new Set([
    "schema_version", "thread_number", "subject", "source_url", "extracted_at",
    "extractor_version", "post_order", "youtube", "export_only", "rejected",
    "playlist", "approval", "complete", "expected_post_count", "incompleteness_reasons", "fingerprint",
  ]);
  const PLAYLIST_FIELDS = new Set(["title", "privacy"]);
  const APPROVAL_FIELDS = new Set(["state"]);
  const YOUTUBE_FIELDS = new Set(["video_id", "original_url", "canonical_url", "post_number"]);
  const EXPORT_FIELDS = new Set(["kind", "url", "disposition", "post_number"]);
  const REJECTED_FIELDS = new Set(["url", "reason", "post_number"]);

  async function buildManifest(input) {
    const approvalState = String(input.approvalState ?? "unapproved").toLowerCase();
    if (approvalState !== "unapproved") throw new Error("extractor manifests must start unapproved");
    const manifest = {
      schema_version: 1,
      thread_number: String(input.threadNumber ?? ""),
      subject: String(input.subject ?? ""),
      source_url: String(input.sourceUrl ?? ""),
      extracted_at: String(input.extractedAt ?? ""),
      extractor_version: String(input.extractorVersion ?? "1.0.0"),
      post_order: [...(input.postOrder || [])].map(String),
      youtube: cloneItems(input.youtube),
      export_only: cloneItems(input.exportOnly),
      rejected: cloneItems(input.rejected),
      playlist: {
        title: String(input.playlistTitle ?? input.subject ?? ""),
        privacy: String(input.privacy ?? "private").toLowerCase(),
      },
      approval: { state: approvalState },
      complete: Boolean(input.complete ?? true),
      expected_post_count: input.expectedPostCount ?? null,
      incompleteness_reasons: [...(input.incompletenessReasons || [])].map(String),
    };
    validateManifest(manifest);
    manifest.fingerprint = await fingerprintManifest(manifest);
    validateManifest(manifest);
    return manifest;
  }

  function cloneItems(items) {
    return JSON.parse(JSON.stringify(items || []));
  }

  function canonicalJson(value) {
    return JSON.stringify(sortValue(value));
  }

  function sortValue(value) {
    if (Array.isArray(value)) return value.map(sortValue);
    if (value && typeof value === "object") {
      const result = {};
      for (const key of Object.keys(value).sort()) result[key] = sortValue(value[key]);
      return result;
    }
    return value;
  }

  async function fingerprintManifest(value) {
    if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("manifest must be an object");
    const unsigned = { ...value };
    delete unsigned.fingerprint;
    const bytes = new TextEncoder().encode(canonicalJson(unsigned));
    const cryptoApi = root.crypto || (typeof globalThis !== "undefined" ? globalThis.crypto : null);
    if (!cryptoApi?.subtle) throw new Error("Web Crypto SHA-256 is unavailable");
    const digest = await cryptoApi.subtle.digest("SHA-256", bytes);
    const hex = [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
    return `sha256:${hex}`;
  }

  async function validateFrozenManifest(manifest) {
    validateManifest(manifest);
    if (typeof manifest.fingerprint !== "string") throw new Error("manifest fingerprint is required");
    const expected = await fingerprintManifest(manifest);
    if (expected !== manifest.fingerprint) throw new Error("manifest fingerprint does not match canonical content");
    return manifest;
  }

  function validateManifest(manifest) {
    assertObject(manifest, "manifest");
    rejectAdditional(manifest, ROOT_FIELDS, "manifest");
    for (const field of ["schema_version", "thread_number", "subject", "source_url", "extracted_at", "extractor_version", "post_order", "youtube", "export_only", "rejected", "playlist", "approval", "complete", "expected_post_count", "incompleteness_reasons"]) {
      if (!(field in manifest)) throw new Error(`missing required field: ${field}`);
    }
    if (manifest.schema_version !== 1) throw new Error("unsupported manifest schema version");
    for (const field of ["thread_number", "subject", "source_url", "extracted_at", "extractor_version"]) {
      if (typeof manifest[field] !== "string") throw new Error(`${field} must be a string`);
    }
    if (!/^\d+$/.test(manifest.thread_number)) throw new Error("thread_number must contain digits");
    if (!Array.isArray(manifest.post_order) || !manifest.post_order.every((value) => typeof value === "string" && /^\d+$/.test(value))) throw new Error("post_order is invalid");
    if (new Set(manifest.post_order).size !== manifest.post_order.length) throw new Error("post_order must not contain duplicate post numbers");
    if (typeof manifest.complete !== "boolean") throw new Error("complete must be a boolean");
    if (manifest.expected_post_count !== null && (!Number.isInteger(manifest.expected_post_count) || manifest.expected_post_count < 0)) throw new Error("expected_post_count is invalid");
    if (!Array.isArray(manifest.incompleteness_reasons) || !manifest.incompleteness_reasons.every((value) => typeof value === "string")) throw new Error("incompleteness_reasons is invalid");
    if (manifest.complete && manifest.incompleteness_reasons.length) throw new Error("complete manifest has incompleteness reasons");
    if (!manifest.complete && !manifest.incompleteness_reasons.length) throw new Error("incomplete manifest needs evidence reasons");

    assertObject(manifest.playlist, "playlist");
    rejectAdditional(manifest.playlist, PLAYLIST_FIELDS, "playlist");
    if (typeof manifest.playlist.title !== "string" || !manifest.playlist.title) throw new Error("playlist.title is required");
    if (!["private", "unlisted", "public"].includes(manifest.playlist.privacy)) throw new Error("playlist.privacy is invalid");
    assertObject(manifest.approval, "approval");
    rejectAdditional(manifest.approval, APPROVAL_FIELDS, "approval");
    if (manifest.approval.state !== "unapproved") throw new Error("approval.state must be unapproved");
    validateYouTube(manifest.youtube);
    validateExportOnly(manifest.export_only);
    validateRejected(manifest.rejected);
    if ("fingerprint" in manifest && !/^sha256:[0-9a-f]{64}$/.test(manifest.fingerprint)) throw new Error("fingerprint is invalid");
    return true;
  }

  function validateYouTube(items) {
    if (!Array.isArray(items)) throw new Error("youtube must be a list");
    const ids = new Set();
    items.forEach((item, index) => {
      assertObject(item, `youtube[${index}]`);
      rejectAdditional(item, YOUTUBE_FIELDS, `youtube[${index}]`);
      if (typeof item.video_id !== "string" || !/^[A-Za-z0-9_-]{11}$/.test(item.video_id)) throw new Error(`youtube[${index}].video_id is invalid`);
      if (ids.has(item.video_id)) throw new Error("youtube video IDs must be deduplicated");
      ids.add(item.video_id);
      if (item.canonical_url !== `https://www.youtube.com/watch?v=${item.video_id}`) throw new Error(`youtube[${index}].canonical_url is not canonical`);
      if (typeof item.original_url !== "string" || !item.original_url) throw new Error(`youtube[${index}].original_url is required`);
      validatePostNumber(item, `youtube[${index}]`);
    });
  }

  function validateExportOnly(items) {
    if (!Array.isArray(items)) throw new Error("export_only must be a list");
    items.forEach((item, index) => {
      assertObject(item, `export_only[${index}]`);
      rejectAdditional(item, EXPORT_FIELDS, `export_only[${index}]`);
      if (!["bandcamp", "soundcloud"].includes(item.kind) || item.disposition !== "export_only" || typeof item.url !== "string" || !item.url) throw new Error(`export_only[${index}] is invalid`);
      validatePostNumber(item, `export_only[${index}]`);
    });
  }

  function validateRejected(items) {
    if (!Array.isArray(items)) throw new Error("rejected must be a list");
    items.forEach((item, index) => {
      assertObject(item, `rejected[${index}]`);
      rejectAdditional(item, REJECTED_FIELDS, `rejected[${index}]`);
      if (typeof item.url !== "string" || !item.url || typeof item.reason !== "string" || !item.reason) throw new Error(`rejected[${index}] is invalid`);
      validatePostNumber(item, `rejected[${index}]`);
    });
  }

  function validatePostNumber(item, path) {
    if ("post_number" in item && (typeof item.post_number !== "string" || !/^\d+$/.test(item.post_number))) throw new Error(`${path}.post_number is invalid`);
  }

  function assertObject(value, path) {
    if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error(`${path} must be an object`);
  }

  function rejectAdditional(value, allowed, path) {
    const unknown = Object.keys(value).filter((key) => !allowed.has(key));
    if (unknown.length) throw new Error(`${path} contains unknown properties: ${unknown.join(", ")}`);
  }

  return { buildManifest, canonicalJson, fingerprintManifest, validateFrozenManifest, validateManifest };
}));
