(function (root) {
  "use strict";
  if (!root.browser || !root.DesuArchivePairing || typeof document === "undefined") return;
  const browser = root.browser;
  const pairing = root.DesuArchivePairing;
  const origin = browser.runtime.getURL("/").replace(/\/$/, "");
  const form = document.getElementById("pairing-form");
  const originInput = document.getElementById("extension-origin");
  const endpointInput = document.getElementById("endpoint");
  const secretInput = document.getElementById("secret");
  const status = document.getElementById("status");
  originInput.value = origin;

  browser.storage.local.get("companionPairing").then((stored) => {
    try {
      const value = pairing.validatePairing(stored?.companionPairing, origin);
      endpointInput.value = value.endpoint;
      secretInput.value = value.secret;
      status.textContent = "Validated version-1 pairing loaded.";
    } catch (_error) {
      status.textContent = "No valid version-1 pairing is saved.";
    }
  }).catch(() => {
    status.textContent = "Pairing storage could not be read.";
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      const value = pairing.makePairing(endpointInput.value.trim(), secretInput.value.trim(), origin);
      await browser.storage.local.set({ companionPairing: value });
      status.textContent = "Validated version-1 pairing saved.";
    } catch (_error) {
      status.textContent = "Pairing was not saved; check the exact loopback endpoint and secret.";
    }
  });
}(typeof globalThis === "object" ? globalThis : this));
