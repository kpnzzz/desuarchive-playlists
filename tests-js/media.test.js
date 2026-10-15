const test = require("node:test");
const assert = require("node:assert/strict");

const media = require("../extension/src/media.js");

test("browser classifier matches supported YouTube forms and canonicalizes them", () => {
  for (const [url, id] of [
    ["https://www.youtube.com/watch?v=abcdefghijk", "abcdefghijk"],
    ["https://music.youtube.com/watch?v=abcdefghijk&si=tracking", "abcdefghijk"],
    ["https://youtu.be/abcdefghijk?si=tracking", "abcdefghijk"],
    ["https://www.youtube.com/shorts/abcdefghijk?feature=share", "abcdefghijk"],
    ["https://www.youtube.com/live/abcdefghijk", "abcdefghijk"],
    ["https://www.youtube.com/embed/abcdefghijk", "abcdefghijk"],
    ["//youtu.be/abcdefghijk", "abcdefghijk"],
  ]) {
    const result = media.normalizeYouTubeId(url);
    assert.deepEqual(result, {
      videoId: id,
      canonicalUrl: `https://www.youtube.com/watch?v=${id}`,
    });
  }
});

test("browser classifier requires exact /watch and one nonblank v parameter", () => {
  for (const [url, reason] of [
    ["https://www.youtube.com/watch/abcdefghijk?v=abcdefghijk", "unsupported_path"],
    ["https://www.youtube.com/watch/?v=abcdefghijk", "unsupported_path"],
    ["https://www.youtube.com/watch", "missing_video_id"],
    ["https://www.youtube.com/watch?v=", "missing_video_id"],
    ["https://www.youtube.com/watch?v=abcdefghijk&v=abcdefghijk", "ambiguous_video_id"],
    ["https://www.youtube.com/watch?v=&v=abcdefghijk", "ambiguous_video_id"],
    ["https://www.youtube.com/watch?v=abcdefghijk&v=lmnopqrstuv", "ambiguous_video_id"],
  ]) {
    assert.equal(media.classifyUrl(url).reason, reason, url);
  }
});

test("browser classifier preserves export-only and rejected dispositions", () => {
  assert.deepEqual(media.classifyUrl("https://artist.bandcamp.com/track/song"), {
    classification: "export_only",
    kind: "bandcamp",
    url: "https://artist.bandcamp.com/track/song",
  });
  assert.equal(media.classifyUrl("https://example.com/unknown").reason, "unsupported_host");
});

test("browser archive-asset ignore is exact or dot-boundary", () => {
  assert.equal(media.classifyUrl("https://desu-usergeneratedcontent.xyz/file.jpg").classification, "ignored");
  assert.equal(media.classifyUrl("https://cdn.desu-usergeneratedcontent.xyz/file.jpg").classification, "ignored");
  assert.equal(media.classifyUrl("https://evildesu-usergeneratedcontent.xyz/file.jpg").classification, "rejected");
});

test("classification does not use network APIs", () => {
  const previousFetch = globalThis.fetch;
  globalThis.fetch = () => { throw new Error("network access is forbidden"); };
  try {
    assert.equal(media.classifyUrl("https://youtu.be/abcdefghijk").videoId, "abcdefghijk");
  } finally {
    globalThis.fetch = previousFetch;
  }
});
