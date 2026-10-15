/* Loaded-DOM FoolFuuka/Desuarchive parser.  It only inspects the document
 * supplied by the caller; it never navigates or requests archive resources. */
(function (root, factory) {
  const dependency = typeof module !== "undefined" && module.exports
    ? require("./media.js")
    : root.DesuArchiveMedia;
  const api = factory(dependency);
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.DesuArchiveParser = api;
}(typeof globalThis === "object" ? globalThis : this, function (media) {
  "use strict";

  const EXTRACTION_VERSION = "1.0.0";
  const PLAIN_URL_RE = /(?:^|[^\w@])((?:https?:\/\/|\/\/)[^\s<>"']+)/gi;
  const TRAILING_URL_PUNCTUATION = /[.,;:!?\)\]}]+$/;

  function extractThread(document, options = {}) {
    if (!document || typeof document.querySelectorAll !== "function") {
      throw new TypeError("extractThread requires a loaded DOM document");
    }
    const articles = postArticles(document);
    const opCandidates = articles.filter((article) => hasClass(article, "post_is_op"));
    const op = opCandidates.length === 1 ? opCandidates[0] : null;
    const title = collapseWhitespace(document.title || firstText(document, (node) => node.localName === "title"));
    const suppliedSource = typeof options.sourceUrl === "string" ? options.sourceUrl : "";
    const threadNumber = threadNumberFor(articles, title, suppliedSource || locationHref(document));
    const subject = subjectFor(op, title);
    const sourceUrl = sourceUrlFor(document, op, threadNumber, suppliedSource || locationHref(document));
    const expectedPostCount = expectedCount(op);

    const reasons = identityReasons(articles, opCandidates, title, threadNumber, sourceUrl);
    if (document.readyState && document.readyState !== "complete") {
      reasons.push(`document readyState is ${document.readyState}; document is not fully loaded`);
    }
    if (!articles.length) reasons.push("no thread posts found");
    if (expectedPostCount !== null && expectedPostCount !== articles.length) {
      reasons.push(`expected ${expectedPostCount} posts but found ${articles.length}`);
    }
    const ghostCount = articles.filter((article) => hasClass(article, "post_ghost") || hasClass(article, "ghost")).length;
    if (ghostCount) reasons.push(`found ${ghostCount} ghost post(s), indicating omitted or unloaded content`);
    reasons.push(...errorEvidence(document, title));

    const posts = [];
    const youtube = [];
    const exportOnly = [];
    const rejected = [];
    const seenPostNumbers = new Set();
    const seenVideoIds = new Set();
    for (const article of articles) {
      const number = attr(article, "id").trim();
      if (!number) continue;
      if (seenPostNumbers.has(number)) reasons.push(`duplicate post number ${number}`);
      seenPostNumbers.add(number);
      const links = [];
      for (const candidate of postUrlCandidates(article)) {
        const classified = media.classifyUrl(candidate);
        if (classified.classification === "ignored") continue;
        const observed = itemFor(classified, number);
        links.push(observed);
        if (classified.classification === "youtube") {
          if (!seenVideoIds.has(classified.videoId)) {
            seenVideoIds.add(classified.videoId);
            youtube.push(observed);
          }
        } else if (classified.classification === "export_only") {
          exportOnly.push(observed);
        } else if (classified.classification === "rejected") {
          rejected.push(observed);
        }
      }
      posts.push({
        number,
        document_id: attrOrNull(article, "data-doc-id"),
        board: attrOrNull(article, "data-board"),
        links,
      });
    }
    const uniqueReasons = [...new Set(reasons)];
    return {
      thread_number: threadNumber,
      subject,
      source_url: sourceUrl,
      extracted_at: options.extractedAt || new Date().toISOString(),
      extractor_version: options.extractorVersion || EXTRACTION_VERSION,
      posts,
      post_order: posts.map((post) => post.number),
      youtube,
      export_only: exportOnly,
      rejected,
      complete: uniqueReasons.length === 0,
      incompleteness_reasons: uniqueReasons,
      expected_post_count: expectedPostCount,
    };
  }

  function postArticles(document) {
    const candidates = [...document.querySelectorAll("[id]")];
    return candidates.filter((node) => {
      const number = attr(node, "id");
      return /^\d+$/.test(number) && !hasClass(node, "stub") &&
        (hasClass(node, "post") || hasClass(node, "post_is_op") || !!attr(node, "data-thread-num"));
    });
  }

  function itemFor(classified, number) {
    if (classified.classification === "youtube") {
      return {
        video_id: classified.videoId,
        original_url: classified.url,
        canonical_url: classified.canonicalUrl,
        post_number: number,
      };
    }
    if (classified.classification === "export_only") {
      return { kind: classified.kind, url: classified.url, disposition: "export_only", post_number: number };
    }
    return { url: classified.url, reason: classified.reason || "rejected", post_number: number };
  }

  function postUrlCandidates(article) {
    const result = [];
    for (const textNode of textContainers(article)) walkLinkCandidates(textNode, result);
    return result;
  }

  function textContainers(article) {
    return descendants(article).filter((node) => hasClass(node, "text") && nearestArticle(node) === article);
  }

  function walkLinkCandidates(node, result) {
    for (const child of node.childNodes || node.children || []) {
      if (child.nodeType === 3) {
        for (const match of child.data.matchAll(PLAIN_URL_RE)) {
          const candidate = match[1].replace(TRAILING_URL_PUNCTUATION, "");
          if (candidate) result.push(candidate);
        }
        continue;
      }
      if (child.nodeType !== 1) continue;
      if (child.localName === "a") {
        const href = attr(child, "href").trim();
        if (looksLikeUrl(href)) result.push(href);
        continue;
      }
      if (["script", "style", "template"].includes(child.localName)) continue;
      walkLinkCandidates(child, result);
    }
  }

  function looksLikeUrl(value) {
    return /^(?:[a-z][a-z0-9+.-]*:\/\/|\/\/)/i.test(value);
  }

  function identityReasons(articles, opCandidates, title, threadNumber, sourceUrl) {
    const reasons = [];
    if (!opCandidates.length) reasons.push("missing post_is_op marker; thread identity cannot be verified");
    else if (opCandidates.length > 1) reasons.push(`multiple post_is_op markers (${opCandidates.length}); thread identity is ambiguous`);

    for (const article of articles) {
      const board = attr(article, "data-board").trim();
      const number = attr(article, "id").trim() || "unknown";
      if (board !== "mu") reasons.push(`post ${number} has invalid data-board ${board || "missing"}; expected 'mu'`);
    }

    const markedNumbers = new Set(articles.map((article) => attr(article, "data-thread-num").trim()).filter(Boolean));
    if (markedNumbers.size > 1) reasons.push(`thread identity markers disagree: ${[...markedNumbers].sort().join(", ")}`);
    if (threadNumber && [...markedNumbers].some((value) => value !== threadNumber)) {
      reasons.push(`thread identity marker does not match thread ${threadNumber}`);
    }
    const titleNumber = threadNumberFromTitle(title);
    if (titleNumber && threadNumber && titleNumber !== threadNumber) {
      reasons.push(`thread identity in title (${titleNumber}) does not match thread ${threadNumber}`);
    }
    const sourceNumber = threadNumberFromUrl(sourceUrl);
    if (sourceNumber && threadNumber && sourceNumber !== threadNumber) {
      reasons.push(`thread identity in source URL (${sourceNumber}) does not match thread ${threadNumber}`);
    }
    if (sourceNumber && threadBoardFromUrl(sourceUrl) !== "mu") reasons.push("source URL is not the /mu/ thread route");
    if (opCandidates.length === 1 && threadNumber) {
      const opNumber = attr(opCandidates[0], "id").trim();
      if (opNumber && opNumber !== threadNumber) reasons.push(`OP post number ${opNumber} does not match thread ${threadNumber}`);
    }
    if (!threadNumber && articles.length) reasons.push("missing thread identity number");
    return reasons;
  }

  function subjectFor(op, title) {
    if (op) {
      for (const node of descendants(op)) {
        if (["h1", "h2"].includes(node.localName) && hasClass(node, "post_title")) {
          const subject = collapseWhitespace(node.textContent || "");
          if (subject) return subject;
        }
      }
    }
    const match = title.match(/\bThread\s*#\s*\d+\s*[-:|]\s*(.+)$/i);
    return match ? collapseWhitespace(match[1]) : "";
  }

  function threadNumberFor(articles, title, sourceUrl) {
    for (const article of articles) {
      const value = attr(article, "data-thread-num");
      if (/^\d+$/.test(value)) return value;
    }
    return threadNumberFromTitle(title) || threadNumberFromUrl(sourceUrl);
  }

  function threadNumberFromTitle(title) {
    return title.match(/\bThread\s*#\s*(\d+)\b/i)?.[1] || "";
  }

  function threadNumberFromUrl(value) {
    try {
      return new URL(value).pathname.match(/\/thread\/(\d+)(?:\/|$)/)?.[1] || "";
    } catch (_error) {
      return "";
    }
  }

  function threadBoardFromUrl(value) {
    try {
      return new URL(value).pathname.match(/\/([^/]+)\/thread\/\d+(?:\/|$)/)?.[1] || "";
    } catch (_error) {
      return "";
    }
  }

  function sourceUrlFor(document, op, threadNumber, supplied) {
    if (supplied) return canonicalizeSource(supplied);
    if (op && threadNumber) {
      for (const anchor of descendants(op).filter((node) => node.localName === "a")) {
        const href = attr(anchor, "href");
        if (isThreadUrl(href, threadNumber)) return canonicalizeSource(href);
      }
    }
    const canonical = [...document.querySelectorAll("link[rel='canonical']")][0];
    if (canonical && attr(canonical, "href")) return canonicalizeSource(attr(canonical, "href"));
    return canonicalizeSource(locationHref(document));
  }

  function isThreadUrl(value, threadNumber) {
    try {
      const parsed = new URL(value.startsWith("//") ? `https:${value}` : value);
      const host = parsed.hostname.toLowerCase().replace(/\.$/, "");
      return (host === "desuarchive.org" || host.endsWith(".desuarchive.org")) &&
        new RegExp(`^/mu/thread/${threadNumber}/?$`).test(parsed.pathname);
    } catch (_error) {
      return false;
    }
  }

  function canonicalizeSource(value) {
    if (!value) return "";
    try {
      const parsed = new URL(value.startsWith("//") ? `https:${value}` : value);
      parsed.search = "";
      parsed.hash = "";
      if (!parsed.pathname.endsWith("/")) parsed.pathname += "/";
      return parsed.toString();
    } catch (_error) {
      return value.trim();
    }
  }

  function expectedCount(op) {
    if (!op) return null;
    for (const node of descendants(op)) {
      const title = attr(node, "title").toLowerCase();
      if (!title.startsWith("post count")) continue;
      const match = (node.textContent || "").match(/\[\s*(\d+)\s*\//);
      if (match) return Number(match[1]);
    }
    for (const key of ["data-post-count", "data-total-posts"]) {
      const value = attr(op, key);
      if (/^\d+$/.test(value)) return Number(value);
    }
    return null;
  }

  function errorEvidence(document, title) {
    const reasons = [];
    const titleLower = title.toLowerCase();
    if (["error", "404", "404 not found", "thread not found"].includes(titleLower) || titleLower.startsWith("error:")) {
      reasons.push(`archive error title: ${title}`);
    }
    const visible = collapseWhitespace(outsidePostText(document)).toLowerCase();
    for (const pattern of [
      /thread\s+(?:not\s+found|does\s+not\s+exist)/,
      /(?:404\s+)?page\s+not\s+found/,
      /unable\s+to\s+(?:find|load)\s+(?:the\s+)?thread/,
      /error\s+(?:loading|finding)\s+(?:the\s+)?thread/,
    ]) {
      const match = visible.match(pattern);
      if (match) {
        reasons.push(`archive error evidence: ${match[0]}`);
        break;
      }
    }
    for (const node of descendants(document)) {
      if (!["error", "error-page", "alert-error", "alert-danger"].some((name) => hasClass(node, name))) continue;
      const article = nearestArticle(node);
      if (article && /^\d+$/.test(attr(article, "id"))) continue;
      const text = collapseWhitespace(node.textContent || "");
      if (text) {
        reasons.push(`error element: ${text.slice(0, 160)}`);
        break;
      }
    }
    return reasons;
  }

  function outsidePostText(root) {
    function visit(node) {
      if (node.nodeType === 1 && node.localName === "article" && /^\d+$/.test(attr(node, "id"))) return "";
      if (node.nodeType === 1 && ["script", "style", "template"].includes(node.localName)) return "";
      if (node.nodeType === 3) return node.data;
      return [...(node.childNodes || node.children || [])].map(visit).join("");
    }
    return visit(root);
  }

  function descendants(root) {
    if (typeof root.querySelectorAll === "function") return [...root.querySelectorAll("*")];
    const result = [];
    for (const child of root.children || []) {
      result.push(child, ...descendants(child));
    }
    return result;
  }

  function nearestArticle(node) {
    if (node && typeof node.closest === "function") return node.closest("article");
    let current = node;
    while (current) {
      if (current.localName === "article") return current;
      current = current.parentElement;
    }
    return null;
  }

  function firstText(root, predicate) {
    return descendants(root).find(predicate)?.textContent || "";
  }

  function attr(node, name) {
    return node && typeof node.getAttribute === "function" ? (node.getAttribute(name) || "") : "";
  }

  function attrOrNull(node, name) {
    const value = attr(node, name);
    return value || null;
  }

  function hasClass(node, name) {
    return !!node && !!node.classList && node.classList.contains(name);
  }

  function locationHref(document) {
    return document.location?.href || "";
  }

  function collapseWhitespace(value) {
    return String(value || "").replace(/\s+/g, " ").trim();
  }

  return { extractThread };
}));
