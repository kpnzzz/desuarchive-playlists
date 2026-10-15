# Slice 6 YouTube playlist-writer research

Checked: 2026-09-19. Scope: creating private playlists and adding existing
YouTube video references with quota-aware, crash-safe resume. Sources are
first-party Google/YouTube documentation. In this note, “writer” means playlist
creation and `playlistItems.insert`; it does **not** mean uploading video bytes
with `videos.insert`.

## API and authorization contract

| Operation | Required request | Quota cost | Accepted OAuth scopes |
| --- | --- | ---: | --- |
| Create playlist | `playlists.insert(part=snippet,status)` with `snippet.title` and `status.privacyStatus = "private"` | 50 | `youtube.force-ssl`, `youtube`, or `youtubepartner` |
| Add existing video | `playlistItems.insert(part=snippet)` with `snippet.playlistId` and `snippet.resourceId` (`kind = "youtube#video"`, plus the video ID) | 50 | `youtube.force-ssl`, `youtube`, or `youtubepartner` |
| Reconcile playlist contents | `playlistItems.list(part=id,snippet, playlistId=..., videoId=..., maxResults=50)` | 1 per page | The existing authorized write credential can read the private playlist. |

Sources: [`playlists.insert`](https://developers.google.com/youtube/v3/docs/playlists/insert),
[`playlistItems.insert`](https://developers.google.com/youtube/v3/docs/playlistItems/insert),
[`playlistItems.list`](https://developers.google.com/youtube/v3/docs/playlistItems/list), and
the [playlist implementation guide](https://developers.google.com/youtube/v3/guides/implementation/playlists).

For this non-partner desktop tool, `youtube.force-ssl` is the narrowest of the
three accepted write scopes. `youtube.readonly` and `youtube.upload` are not
accepted by either insert method. An always-on worker also needs the existing
installed-app flow to retain a refresh token securely; service accounts are not
a substitute for ordinary YouTube channels. See the
[scope registry](https://developers.google.com/identity/protocols/oauth2/scopes)
and [YouTube OAuth guidance](https://developers.google.com/youtube/v3/guides/auth/server-side-web-apps).

Private visibility must be explicit in the create request. Although `private`
is a valid `status.privacyStatus`, the playlist resource documentation says
playlists are public by default, so omitting `status` is not safe.
([playlist resource](https://developers.google.com/youtube/v3/docs/playlists))

## Quota accounting and observability

- `playlists.insert` costs 50 units, `playlistItems.insert` costs 50 units, and
  both playlist list methods cost 1 unit per requested page. Every request,
  including an invalid one, costs at least one unit. Additional pages incur the
  method cost again. The current default shared bucket for methods other than
  the separately bucketed `search.list` and `videos.insert` is 10,000 units per
  day, and daily quota resets at midnight Pacific Time. Project allocations can
  differ and the defaults can change.
  ([quota calculator](https://developers.google.com/youtube/v3/determine_quota_cost),
  [quota overview](https://developers.google.com/youtube/v3/getting-started#quota))
- A new playlist containing `N` videos therefore has a baseline cost of
  `50 + 50N`, before validation, reconciliation, failed calls, and other clients'
  activity. With an otherwise unused default 10,000-unit bucket, 199 item
  inserts after one playlist create is only a theoretical ceiling with no
  safety margin; it is not a safe batch size.
- The YouTube Data API has no documented method or response header that returns
  an authoritative live “units remaining” value. YouTube directs developers to
  the Google Cloud Console to see usage and to estimate usage from documented
  method costs. This absence is an inference from the published interface, not
  an explicit guarantee that Google will never add such an API.
  ([quota overview](https://developers.google.com/youtube/v3/getting-started#quota),
  [quota and compliance guide](https://developers.google.com/youtube/v3/guides/quota_and_compliance_audits))
- Google Cloud's separate Service Usage API can return quota configuration and
  effective limits, while Cloud Monitoring can expose quota-usage time series.
  Neither is documented by YouTube as a synchronous remaining-unit counter for
  a playlist request, and both require separate Cloud IAM/scopes. They should
  not be made a dependency of this local writer.
  ([Service Usage quota metrics](https://cloud.google.com/service-usage/docs/reference/rest/v1beta1/services.consumerQuotaMetrics/list),
  [Cloud quota monitoring](https://cloud.google.com/monitoring/alerts/using-quota-metrics))

Implementation consequence: keep a conservative per-Pacific-day local ledger,
subtract known request costs before dispatch, reserve explicit headroom for
reconciliation, and treat the API's quota response as authoritative. The ledger
is only an estimate because another client, failed calls, or a changed project
limit can make it diverge. Persist unattempted work rather than trying to spend
the final estimated unit.

## Errors and retry policy

The general YouTube error reference documents these relevant reasons:

| HTTP status | Reason | Meaning for the worker |
| --- | --- | --- |
| 403 | `quotaExceeded` | Persist remaining work and stop the quota run. |
| 403 | `dailyLimitExceeded` | Persist and wait for a later quota window; do not retry-loop. |
| 403 or 429 | `rateLimitExceeded` | Transient rate pressure; retry only with bounded delay/backoff. |
| 500 | `internalError` | Outcome may be ambiguous for a POST; reconcile before another insert. |
| 503 | `backendError`, `backendNotConnected`, `notReady` | Treat as transient but reconcile an ambiguous POST first. |

Sources: [global Google API errors as used by YouTube](https://developers.google.com/youtube/v3/docs/core_errors)
and the shorter [YouTube Data API error reference](https://developers.google.com/youtube/v3/docs/errors).
The shorter reference only calls out the generic 403 `quotaExceeded`; code
should inspect both HTTP status and the structured `reason`, not match message
text.

The playlist method documentation does not promise a `Retry-After` header and
does not specify a backoff formula. YouTube explicitly says to obey
`Retry-After` and use exponential backoff for certain failures only in its
resumable *video upload* protocol; that is not a contract for playlist POSTs.
([resumable-upload protocol](https://developers.google.com/youtube/v3/guides/using_resumable_upload_protocol))
The safe local policy is therefore: honor a valid `Retry-After` if one is
actually returned, otherwise use bounded exponential backoff with jitter for
rate/transient failures, and cap attempts. This is an engineering policy, not a
documented playlist-API guarantee.

## Duplicate items, ambiguous timeouts, and safe resume

Both insert operations are HTTP `POST` resource creations. Their documented
parameters provide no idempotency key or client request ID; Google also defines
POST as non-idempotent. A timeout or disconnected response can therefore leave
the commit outcome unknown, so a blind retry is unsafe.
([Google HTTP semantics](https://cloud.google.com/apis/docs/http),
[`playlists.insert`](https://developers.google.com/youtube/v3/docs/playlists/insert),
[`playlistItems.insert`](https://developers.google.com/youtube/v3/docs/playlistItems/insert))

For playlist items, reconcile the exact `(playlistId, videoId)` using
`playlistItems.list`. That method allows `videoId` alongside the `playlistId`
filter, returns at most 50 results per page, exposes `nextPageToken`, and costs
one unit per page. Only retry the insert after a complete successful
reconciliation finds no matching item.
([`playlistItems.list`](https://developers.google.com/youtube/v3/docs/playlistItems/list))

The aggregate error reference documents `videoAlreadyInPlaylist` for
`playlistItems.insert`, describing the attempted video as already present.
That supports treating the observed duplicate reason as “already satisfied”
after confirming the matching item. However, the dedicated insert method page
currently omits this error, and the aggregate table does not state its HTTP
status. Preserve this discrepancy as a tested adapter behavior rather than
depending on a particular status code.
([aggregate playlist-item errors](https://developers.google.com/youtube/v3/docs/errors#playlistItems.insert),
[`playlistItems.insert`](https://developers.google.com/youtube/v3/docs/playlistItems/insert))

Playlist creation is harder to reconcile: `playlists.list(mine=true)` costs one
unit per page and can enumerate owned playlists, but it has no title or custom
idempotency filter and titles are not documented as unique. Before creation,
persist a durable `creating` intent and put a locally generated unique job
marker in writable playlist metadata (for example, the description while
keeping the human-readable `/bleep/ <timestamp>` title). After an ambiguous
result, scan all owned-playlist pages for that marker before retrying. This
reduces duplicate creation but is not an atomic guarantee; the API documents no
way to eliminate the race completely.
([`playlists.list`](https://developers.google.com/youtube/v3/docs/playlists/list),
[`playlists.insert`](https://developers.google.com/youtube/v3/docs/playlists/insert))

## Slice 6 design constraints

1. Reauthorize with `youtube.force-ssl` before enabling writes; do not attempt
   writes with the Slice 5 read-only grant.
2. Journal playlist creation intent and each pending video locally before its
   network request. Record returned playlist and playlist-item IDs immediately.
3. Use explicit private status and a human-readable title, plus a machine-unique
   reconciliation marker that is not merely a second-resolution timestamp.
4. Calculate a conservative quota window from configured quota minus the local
   ledger and reserved read/recovery units. Stop on the first authoritative
   daily/quota exhaustion response, seal the current playlist permanently, and
   return uninserted references to a global FIFO backlog; never append them to
   that sealed playlist.
5. On a network timeout or retryable server error after a POST was sent,
   reconcile remote state before retrying. Reconciliation itself consumes quota
   and must be journaled/accounted.
6. Keep error classes separate: quota exhaustion seals an existing batch
   playlist; rate/transient failures back off without sealing; authorization,
   invalid input, inaccessible playlist, missing video, and playlist-capacity
   errors require explicit terminal handling rather than retries.

## Explicit uncertainties to verify in integration tests

- No official playlist endpoint exposes exact quota remaining; the local ledger
  cannot prove that a planned final call will fit.
- Ordinary playlist calls have no documented guarantee that `Retry-After` will
  be present.
- The two official error pages disagree on whether to list
  `videoAlreadyInPlaylist`, and its HTTP status is not documented in the
  aggregate table.
- Playlist creation has no documented idempotency key or unique-title rule, so
  an ambiguous create cannot be made perfectly exactly-once using the public
  API alone.
