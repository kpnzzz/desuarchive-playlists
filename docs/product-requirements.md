# Product requirements

## Archive interaction

- The user manually opens one complete Desuarchive `/mu/` thread in Firefox.
- Extraction reads only the loaded document after an explicit user action.
- Detect and report an incomplete thread instead of silently exporting partial data.
- Store the source thread number, subject, URL, post order, and extraction timestamp.
- In local-app mode, acknowledge an authenticated capture after SQLite
  accepts the manifest and the companion saves a durable copy in the private
  inbox folder. Pick up inbox captures automatically on the same machine.

## Media handling

- Recognize YouTube video links from `youtube.com`, `youtu.be`, and `music.youtube.com`, including watch, Shorts, and live URL forms.
- Normalize every recognized YouTube or YouTube Music video to its YouTube video ID and canonical `https://www.youtube.com/watch?v=<id>` URL.
- Preserve first-posted order and deduplicate repeated YouTube video IDs within a thread.
- Preserve Bandcamp and SoundCloud URLs, in first-posted order, in the raw thread export.
- Mark Bandcamp and SoundCloud entries as export-only. Never submit them to YouTube or attempt to find corresponding YouTube uploads.
- Preserve unsupported media links in a rejected/unsupported section for review.

## YouTube writes

- Enqueue each approved source manifest into a global FIFO backlog.  A future
  quota batch creates one private playlist titled `/bleep/ <MMDDYYHHMM>` in
  `Europe/Budapest`, and may mix source threads.
- Freeze a stable batch marker in the description for duplicate-safe
  reconciliation.  A sealed playlist never receives later backlog references;
  uninserted references return to the global backlog.
- Show the exact batch title, target channel, normalized YouTube items,
  export-only links, skipped links, provenance, and configured quota policy
  before writing.
- Keep the existing `youtube.readonly` authorization and channel-bound review
  `write_eligible: false`.  A write plan requires a separate predefined
  `youtube.force-ssl` profile, exact selected-channel reconfirmation, complete
  fresh video validation, and exact approval of the frozen plan fingerprint.
- Use only the official YouTube Data API and persist source references, FIFO
  batches, provenance, attempts, quota reservations, remote IDs, and worker
  leases in SQLite.  Quota exhaustion seals the current playlist and returns
  allocated-but-uninserted references to the global backlog.
- Reserve each request atomically before dispatch.  Count create/insert as 50
  units and reconciliation reads as 1 unit, keep the configured daily reserve,
  use the YouTube quota day in `America/Los_Angeles`. Authoritative quota
  exhaustion, or an inability to reserve the next 50-unit insertion after a playlist exists,
  seals that playlist and requeues its uninserted references.  Ambiguous
  reservations count even when the HTTP outcome is unknown.  The readiness
  calculation includes legacy writer attempts, applicable read journal units,
  reconciliation pages, and optional `ceil(distinct/50)` same-window
  validation reads; with a 10,000 limit and 1,000 reserve this is 178 videos
  under same-window validation (8,954 units), or 179 when prior accepted
  validation makes those reads unnecessary.
- Insert sequentially without deletes or reorders.  On an ambiguous playlist
  create, scan the marker and adopt exactly one match, retry once only after a
  recorded absence, and block on multiple matches.  Reconcile playlist items
  against the complete ordered prefix before adopting or retrying an insert;
  block divergence.  Unavailable videos remain as durable skipped entries.
- Wait five seconds before continuing after every five successful video
  additions. For an insertion failure that can be retried safely, allow three
  retries after waits of 30, 60, and 120 seconds, honoring a longer
  `Retry-After` when provided. A successful addition resets the retry
  allowance. After the third failed retry, stop and retain the current
  playlist, pending item, and attempt history as a SQLite checkpoint. The
  checkpoint pauses until the next Pacific quota day or a later
  `Retry-After` deadline.
  Quota, authorization, permanent rejections, and inconsistent remote
  state follow their existing stop or skip rules.
- Migration 5 and the backlog seam expose local `youtube backlog policy
  prepare|approve`, `enqueue`, `status`, bounded `run-window`, and
  `playlists --thread-number` commands.  The historical `youtube write status`
  command remains available, while migrated legacy `run-chunk` plans fail
  closed.

## Unattended local worker

- Keep Firefox capture user-triggered. The local worker waits for authenticated
  captures and uses SQLite for queue, approval, validation, and write state.
- Keep one immutable SQLite inventory entry per exported thread. Replayed
  captures must not create another queue entry. Use normalized YouTube video
  IDs to skip additions already recorded as successful by this project.
  Keep that history in the local database across worker runs and remote
  removals. Do not query YouTube playlists to rebuild the history.
- The app starts in intake-and-status mode by default. An explicit unattended
  opt-in with an approved standing-policy fingerprint authorizes downstream
  processing of inbox captures and the established FIFO backlog for that
  policy's confirmed channel. This approval replaces repeated per-capture
  and per-batch confirmations in unattended mode. The manual workflow
  retains its existing approval and preview steps.
- Reuse the stored write grant. Verify the channel behind it matches the
  selected policy, and pause with actionable status if authorization fails.
  Keep the approved quota limit, reserve, pacing, retry, and reconciliation
  rules. At a quota reset, finish an eligible unsealed batch or create a
  private batch when the queue meets the policy's readiness threshold.
- Provide a separate loopback dashboard with queue, playlist, quota, and
  next-run status and a persistent pause control. Pausing keeps intake open.
- Show the expected number of distinct videos for future playlists from the
  local inbox and the validated waiting queue, even during a quota wait.
  Exclude recorded successful additions and videos already allocated to an
  open playlist. Mark which part of the estimate still needs YouTube
  validation. Validation and writes use the approved quota budget.

## OAuth publishing and recovery

- Keep the existing Google Cloud project and installed desktop OAuth client.
  In Google Auth Platform, inspect Branding, Data access, and Clients in that
  same project before publishing or authorizing.
- The write profile requests exactly
  `https://www.googleapis.com/auth/youtube.force-ssl`. A fresh reauthorization
  requests `prompt=consent` and `access_type=offline`, retains explicit PKCE and
  state, and requires a returned refresh token before storing credentials in
  the OS keyring.
- The durable publishing path assumes personal use with fewer than 100 OAuth
  users. In production removes the Testing-specific seven-day grant expiry;
  while the scope is unverified, the unverified-app warning and 100-new-user
  cap remain. Publishing the app in Google Cloud Console is separate from
  completing Google's formal OAuth verification.
- Public use or an audience of 100 or more users is outside this recovery
  workflow and requires a separate verification and launch decision.
- Reauthorization deletes the old keyring credential and clears OAuth-derived
  channel/validation state, API and quota journals, write plans, and standing
  policies. It preserves durable backlog references and their source
  provenance. The recovery flow does not approve a policy or write a playlist.
- The 2026-09-19 External/Testing read-only acceptance and Stage 7 write remain
  historical facts. The new In-production recovery is the next operational
  prerequisite; it must not be confused with formal scope verification or a
  new writer pilot.
