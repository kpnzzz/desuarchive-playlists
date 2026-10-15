/* Pure browser-side URL classification.  This file is injected with the
 * loaded page and deliberately performs no URL resolution or network I/O. */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.DesuArchiveMedia = api;
}(typeof globalThis === "object" ? globalThis : this, function () {
  "use strict";

  const VIDEO_ID_RE = /^[A-Za-z0-9_-]{11}$/;
  const YOUTUBE_HOSTS = new Set([
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
  ]);

  function parseableUrl(value) {
    return value.startsWith("//") ? `https:${value}` : value;
  }

  function parse(value) {
    try {
      return new URL(parseableUrl(value));
    } catch (_error) {
      return null;
    }
  }

  function normalizeYouTubeId(value) {
    const original = typeof value === "string" ? value.trim() : "";
    const parsed = parse(original);
    if (!parsed || !["http:", "https:"].includes(parsed.protocol)) return null;
    const host = parsed.hostname.toLowerCase().replace(/\.$/, "");
    if (!YOUTUBE_HOSTS.has(host)) return null;
    const result = youtubeResult(parsed, host);
    return result.videoId ? {
      videoId: result.videoId,
      canonicalUrl: `https://www.youtube.com/watch?v=${result.videoId}`,
    } : null;
  }

  function youtubeResult(parsed, host) {
    if (!["http:", "https:"].includes(parsed.protocol)) {
      return { reason: "unsupported_scheme" };
    }
    const pathParts = parsed.pathname.split("/").filter(Boolean);
    let videoId = null;
    if (host === "youtu.be") {
      if (pathParts.length !== 1) return { reason: "unsupported_path" };
      videoId = pathParts[0];
    } else if (parsed.pathname === "/watch") {
      const values = parsed.searchParams.getAll("v");
      if (values.length !== 1) {
        return { reason: values.length > 1 ? "ambiguous_video_id" : "missing_video_id" };
      }
      if (!values[0]) return { reason: "missing_video_id" };
      videoId = values[0];
    } else if (pathParts.length === 2 && ["shorts", "live", "embed", "v"].includes(pathParts[0].toLowerCase())) {
      videoId = pathParts[1];
    } else {
      return { reason: "unsupported_path" };
    }
    if (!VIDEO_ID_RE.test(videoId || "")) return { reason: "invalid_video_id" };
    return { videoId, reason: null };
  }

  function classifyUrl(value) {
    const original = typeof value === "string" ? value.trim() : "";
    if (!original) return { classification: "rejected", url: original, reason: "empty_url" };
    const parsed = parse(original);
    if (!parsed) return { classification: "rejected", url: original, reason: "malformed_url" };
    if (!["http:", "https:"].includes(parsed.protocol)) {
      return { classification: "rejected", url: original, reason: "unsupported_scheme" };
    }
    const host = parsed.hostname.toLowerCase().replace(/\.$/, "");
    if (!host) return { classification: "rejected", url: original, reason: "malformed_url" };

    if (YOUTUBE_HOSTS.has(host)) {
      const result = youtubeResult(parsed, host);
      if (!result.videoId) {
        return {
          classification: "rejected",
          url: original,
          kind: "youtube",
          reason: result.reason || "invalid_youtube_url",
        };
      }
      return {
        classification: "youtube",
        url: original,
        kind: "youtube",
        videoId: result.videoId,
        canonicalUrl: `https://www.youtube.com/watch?v=${result.videoId}`,
      };
    }

    const kind = exportOnlyKind(host);
    if (kind) return { classification: "export_only", url: original, kind };
    if (host === "desuarchive.org" || host.endsWith(".desuarchive.org") || host === "desu-usergeneratedcontent.xyz" || host.endsWith(".desu-usergeneratedcontent.xyz")) {
      return { classification: "ignored", url: original, reason: "archive_link" };
    }
    return { classification: "rejected", url: original, reason: "unsupported_host" };
  }

  function exportOnlyKind(host) {
    if (host === "bandcamp.com" || host.endsWith(".bandcamp.com")) return "bandcamp";
    if (host === "soundcloud.com" || host.endsWith(".soundcloud.com")) return "soundcloud";
    return null;
  }

  return {
    classifyUrl,
    normalizeYouTubeId,
    videoIdPattern: VIDEO_ID_RE,
  };
}));
