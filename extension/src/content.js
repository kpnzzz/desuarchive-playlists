/* One-shot message seam installed in the top frame only by popup.js. */
(function (root) {
  "use strict";
  if (root.__desuarchiveExtractorInstalled) return;
  root.__desuarchiveExtractorInstalled = true;
  if (!root.browser?.runtime?.onMessage || !root.DesuArchiveParser) return;
  root.browser.runtime.onMessage.addListener((message) => {
    if (!message || message.type !== "extract-loaded-document") return undefined;
    return Promise.resolve(root.DesuArchiveParser.extractThread(root.document, message.options || {}));
  });
}(typeof globalThis === "object" ? globalThis : this));
