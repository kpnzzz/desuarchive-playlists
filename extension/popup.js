/* Popup controller.  Extraction is intentionally reachable only from the
 * explicit button click and only targets the active tab's top frame. */
(function (root, factory) {
  const pairingDependency = typeof module !== "undefined" && module.exports ? require("./src/pairing.js") : root.DesuArchivePairing;
  const companionDependency = typeof module !== "undefined" && module.exports ? require("./src/companion.js") : root.DesuArchiveCompanion;
  const api = factory(root, pairingDependency, companionDependency);
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else {
    root.DesuArchivePopup = api;
    if (typeof document !== "undefined") {
      if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", api.init, { once: true });
      else api.init();
    }
  }
}(typeof globalThis === "object" ? globalThis : this, function (root, pairing, companion) {
  "use strict";

  function isAllowedThreadUrl(value) {
    try {
      const parsed = new URL(value);
      return parsed.origin === "https://desuarchive.org" && /^\/mu\/thread\/\d+\/?$/.test(parsed.pathname);
    } catch (_error) {
      return false;
    }
  }

  function isLoadedThreadTab(tab) {
    return !!tab && tab.status === "complete" && isAllowedThreadUrl(tab.url || "") &&
      (!tab.documentReadyState || tab.documentReadyState === "complete");
  }

  function currentExtensionOrigin(browser) {
    return browser.runtime.getURL("/").replace(/\/$/, "");
  }

  function init() {
    const browser = root.browser;
    if (!browser?.tabs || !browser?.scripting || !browser?.storage || !browser?.runtime || !root.DesuArchiveManifest || !pairing || !companion) return;
    const extractButton = document.getElementById("extract");
    const transferButton = document.getElementById("transfer");
    const status = document.getElementById("status");
    const preview = document.getElementById("preview");
    const state = { pairing: null, manifest: null, transferSubmitted: false, transferInFlight: false };
    const extensionOrigin = currentExtensionOrigin(browser);

    transferButton.disabled = true;
    async function reloadPairing() {
      try {
        const stored = await browser.storage.local.get("companionPairing");
        state.pairing = stored && stored.companionPairing
          ? pairing.validatePairing(stored.companionPairing, extensionOrigin)
          : null;
      } catch (_error) {
        state.pairing = null;
      }
      transferButton.disabled = !state.pairing || !state.manifest || state.transferInFlight || state.transferSubmitted;
      return state.pairing;
    }
    reloadPairing().catch(() => {
      state.pairing = null;
      transferButton.disabled = true;
    });

    extractButton.addEventListener("click", async () => {
      extractButton.disabled = true;
      transferButton.disabled = true;
      state.manifest = null;
      state.transferSubmitted = false;
      preview.textContent = "";
      try {
        status.textContent = "Checking the active tab…";
        const tabs = await browser.tabs.query({ active: true, currentWindow: true });
        const tab = tabs[0];
        if (!isLoadedThreadTab(tab)) {
          status.textContent = tab && tab.status !== "complete"
            ? "Wait for the complete thread document to finish loading."
            : "Open one complete https://desuarchive.org/mu/thread/<number>/ page first.";
          return;
        }

        await browser.scripting.executeScript({
          target: { tabId: tab.id, frameIds: [0] },
          files: ["src/media.js", "src/parser.js", "src/content.js"],
        });
        const result = await browser.tabs.sendMessage(tab.id, {
          type: "extract-loaded-document",
          options: { sourceUrl: tab.url },
        }, { frameId: 0 });
        if (!result) {
          status.textContent = "Extraction communication failed: the loaded thread did not respond. Reload the thread and try again.";
          preview.textContent = "No manifest was created because extraction communication failed.";
          return;
        }
        if (!result.complete) {
          const reasons = Array.isArray(result.incompleteness_reasons) && result.incompleteness_reasons.length
            ? result.incompleteness_reasons
            : ["the loaded thread could not be verified as complete"];
          status.textContent = `Extraction blocked: ${reasons.join("; ")}`;
          preview.textContent = "No manifest was created because the page is incomplete or ambiguous.";
          return;
        }
        state.manifest = await root.DesuArchiveManifest.buildManifest({
          threadNumber: result.thread_number,
          subject: result.subject,
          sourceUrl: result.source_url,
          extractedAt: result.extracted_at,
          extractorVersion: result.extractor_version,
          postOrder: result.post_order,
          youtube: result.youtube,
          exportOnly: result.export_only,
          rejected: result.rejected,
          playlistTitle: result.subject || `Thread #${result.thread_number}`,
          complete: result.complete,
          expectedPostCount: result.expected_post_count,
          incompletenessReasons: result.incompleteness_reasons,
        });
        await root.DesuArchiveManifest.validateFrozenManifest(state.manifest);
        renderPreview(preview, state.manifest, result);
        status.textContent = `Ready: ${result.youtube.length} YouTube video(s), ${result.export_only.length} export-only link(s), ${result.rejected.length} rejected link(s).`;
        transferButton.disabled = !state.pairing || state.transferInFlight || state.transferSubmitted;
      } catch (error) {
        status.textContent = `Extraction failed: ${error?.message || error}`;
        preview.textContent = "No manifest was created.";
      } finally {
        extractButton.disabled = false;
      }
    });

    transferButton.addEventListener("click", async () => {
      if (!state.manifest || state.transferSubmitted || state.transferInFlight) return;
      state.transferInFlight = true;
      transferButton.disabled = true;
      status.textContent = "Sending the frozen manifest to the local companion…";
      try {
        const reloaded = await reloadPairing();
        if (!reloaded) {
          status.textContent = "Pair the extension with the local companion before transferring.";
          return;
        }
        const reply = await companion.sendManifest(reloaded, state.manifest, { extensionOrigin });
        status.textContent = reply.status === "duplicate"
          ? "The companion already has this frozen manifest."
          : "Frozen manifest accepted by the local companion.";
        state.transferSubmitted = true;
      } catch (error) {
        status.textContent = `Transfer failed: ${error?.message || "the local companion rejected the manifest"}`;
      } finally {
        state.transferInFlight = false;
        transferButton.disabled = !state.pairing || state.transferSubmitted;
      }
    });
  }

  function renderPreview(node, manifest, result) {
    const lines = [
      `Thread: #${manifest.thread_number} ${manifest.subject}`,
      `Source: ${manifest.source_url}`,
      `Posts: ${result.post_order.length}${result.expected_post_count === null ? "" : ` / ${result.expected_post_count}`}`,
      `Playlist: ${manifest.playlist.title} (${manifest.playlist.privacy})`,
      `YouTube: ${manifest.youtube.length}`,
      `Export-only: ${manifest.export_only.length}`,
      `Rejected: ${manifest.rejected.length}`,
      `Fingerprint: ${manifest.fingerprint}`,
      "",
      "Frozen manifest:",
      JSON.stringify(manifest, null, 2),
    ];
    node.textContent = lines.join("\n");
  }

  return { init, isAllowedThreadUrl, isLoadedThreadTab };
}));
