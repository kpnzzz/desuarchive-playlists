# Desuarchive thread to YouTube playlist

## Status

**Stage 7 accepted; Slice 6 quota-window backlog implemented.** Slices 1–5 are implemented and a
user-owned read-only OAuth acceptance was verified. The current writer increment is
local-first and covered by fake-adapter tests; it does not make a live YouTube
call during development or tests. The legacy per-thread writer state is
migrated into a sealed historical batch with inserted, unavailable, and waiting
backlog references. The old plan must never resume.

The next operational prerequisite is a durable personal-use OAuth grant: move
the existing External app to In production, then reauthorize the exact write
profile. The new recovery wizard preserves backlog references and provenance
while clearing authorization-derived local state. This is distinct from
formal OAuth verification and performs no playlist write or backlog-policy
approval.

## Outcome

The user manually opens one complete Desuarchive `/mu/` thread in Firefox and explicitly invokes an extension. The extension extracts media links from the loaded document without crawling the archive. A local Python companion previews a frozen manifest and, after explicit approval, enqueues usable references into a global FIFO backlog. An explicitly approved standing policy fills private `/bleep/ <MMDDYYHHMM>` quota-window playlists in Europe/Budapest; quota exhaustion seals a playlist and requeues uninserted references for a later batch.

The authoritative extraction and YouTube-write rules are in `product-requirements.md`.

## Agent workflow

1. Ask the user to choose Sol Medium or Astra Medium for analysis and planning when both are available.
2. Use `planner_sol` for `gpt-5.6-sol` at `medium`, or `planner_astra` for `gpt-6-astra` at `medium`, according to that choice.
3. Assign all application code, tests, build files, and executable configuration changes to `implementation_luna`, which uses `gpt-5.6-luna` at `max`.
4. Planning agents inspect and review in read-only mode. If a requested model is unavailable, report that before substitution or implementation.

User-selectable CLI profiles are installed as `desu-plan-sol`, `desu-plan-astra`, and `desu-implement` under `~/.codex/`.

## Post-upgrade checks (historical gate)

These checks were the pre-implementation gate.  The current Slice 6 backlog
increment is authorized and implemented; rerun the environment checks after a
future system change, but do not treat this historical section as a new
planning or implementation block:

- Confirm the system upgrade finished successfully and no package operation remains in progress.
- Confirm the project opens as trusted and its `.codex/config.toml`, custom agents, and `AGENTS.md` load without warnings.
- Confirm `gpt-5.6-sol` Medium and `gpt-6-astra` Medium availability; present the available planning choices to the user.
- Confirm `gpt-5.6-luna` Max availability. Implementation remains paused until it is available.
- Record current Firefox, Python, Git, and Codex versions.
- Inspect `git status` and preserve all existing project files and user changes.

The gate is complete when the user has selected an available planning model and Luna Max is available for implementation.

## Architecture

### Firefox extension

- Request access only to the Desuarchive thread route needed for manual extraction and the local companion endpoint.
- Run extraction only after the user clicks the extension action.
- Read the already-loaded document; do not navigate, paginate, fetch threads, call Desuarchive APIs, import browser cookies, or solve challenges.
- Extract thread identity, subject, source URL, post order, and media links.
- Detect evidence of omitted or unloaded posts and stop with a clear incomplete-export message.
- Show extraction totals and send a versioned manifest to the local companion.

### Manifest

Create an immutable, versioned manifest containing:

- Thread number, subject, source URL, extraction timestamp, and extractor version.
- Ordered, deduplicated YouTube video IDs with original and canonical URLs.
- Ordered Bandcamp and SoundCloud links marked `export-only`.
- Unsupported or malformed links with rejection reasons.
- Requested playlist title and privacy.
- Approval state and a deterministic manifest fingerprint.

YouTube Music links that expose a YouTube video ID become canonical `https://www.youtube.com/watch?v=<id>` links. Bandcamp and SoundCloud links remain in the raw export and never enter the YouTube insertion queue.

### Local companion

- Bind only to `127.0.0.1` and authenticate extension requests with a locally generated pairing secret.
- Validate manifest shape, origin, size, and fingerprint before storage.
- Store manifests, approvals, quota accounting, YouTube resource IDs, retry state, durable write plans/items/attempts, leases, and audit events in SQLite.
- Provide a preview showing target channel, title, privacy, YouTube items, export-only links, skipped links, and quota estimate.
- Require explicit approval of the frozen manifest before any YouTube write.

### YouTube integration

- Keep the established `youtube.readonly` profile separate from an explicit
  `youtube.force-ssl` write profile; only the latter can construct the writer
  adapter.  Keep refresh tokens in the OS keyring and fail closed when it is
  unavailable.
- Validate candidate video IDs with batched `videos.list` calls; log and skip unavailable, private, deleted, or invalid videos.
- Use one private quota-window playlist per batch, freeze `/bleep/ <MMDDYYHHMM>`
  with a Europe/Budapest timestamp, insert FIFO references sequentially, and
  retain provenance for every source thread represented in a batch.
- Journal each non-idempotent request and reconcile ambiguous outcomes before retrying.
- Enforce a configurable daily quota reserve, honor `Retry-After`, and persist exponential-backoff state.
- Provide local commands to inspect status, resume an approved manifest, revoke authorization, and delete local credentials.

## Implementation sequence

1. **Capture fixtures and define the manifest.** Obtain user-saved examples of a complete thread and incomplete/edge cases. Add parser fixtures and a versioned manifest schema. Complete when tests cover supported YouTube forms, YouTube Music conversion, deduplication, Bandcamp/SoundCloud export, malformed links, and incomplete-page detection.
2. **Build the Firefox extractor.** Implement the minimal extension, explicit-click extraction, preview counts, and manifest transfer. Complete when it makes zero Desuarchive requests and fixture-based browser tests produce the expected manifest.
3. **Build the local intake and journal.** Implement loopback authentication, validation, SQLite persistence, duplicate-thread detection, and raw JSON export. Complete when repeated submission is safe and unapproved manifests cannot trigger YouTube writes.
4. **Add dry-run review.** Show the exact intended playlist operation, skipped/export-only links, target channel, privacy, and quota estimate. Complete when the user can approve a specific immutable fingerprint or cancel without remote changes.
5. **Add OAuth and validation.** Implement desktop OAuth, secure token storage, channel selection, revocation, and batched video validation. Complete when authorization and revocation work against a user-controlled test project without creating playlists.
6. **Add the quota-window backlog.** Migration 5 projects legacy plans into
   sealed historical batches and exposes `youtube backlog policy|enqueue|status|run-window|playlists`. Exact write-profile metadata and standing-policy approval gate all future writes; no live call is made by tests.
7. **Pilot.** Reauthorize explicitly with `youtube.force-ssl`, reconfirm the
   selected channel, approve a standing policy, and run one bounded private
   quota window. Inspect it manually before expanding usage.
8. **Package Firefox installation.** The repeatable Mozilla unlisted wizard,
   stable gecko ID, ignored credentials, safe build/sign command, and restart
   smoke-test path are now documented; the browser/AMO steps remain manual.

## Deferred after the first writer increment

- The eventual local always-on worker that fills the global backlog and
  maximizes configured quota is deferred; `run-window` is the current
  explicit execution surface.
- A later extraction/status UI is deferred, but the durable
  `youtube backlog playlists --thread-number` command already reports every
  exact playlist ID containing inserted videos.
- Formal OAuth verification and public use or use by 100 or more OAuth users
  remain outside the personal-use recovery workflow. The existing External app
  and desktop client are retained; the verified 2026-09-19 Testing acceptance
  remains a historical fact, not the current publishing prerequisite.

## Personal-use OAuth publishing recovery

Run `./scripts/publish-youtube-oauth.sh` before continuing the backlog workflow
when a durable write-profile grant is needed. It targets the existing project,
desktop client, state database, approved manifest, and channel, while still
prompting for and validating each value. The user inspects Branding, Data
access, and Clients in the same Google Cloud project, confirms exactly
`https://www.googleapis.com/auth/youtube.force-ssl`, then publishes the app to
In production under the personal-use assumption of fewer than 100 users.

In production removes the Testing-specific seven-day authorization/refresh
token expiry. The unverified-app warning and 100-new-user cap remain while the
requested scope is unverified; clicking Publish app in the console is not
formal OAuth verification. Public use or an audience of 100 or more users
requires a separate verification and launch workflow.

The fresh write-profile authorization requests explicit consent and offline
access while retaining the exact scope and PKCE/state protections. Reauthorize
clears OAuth-derived channel and validation state, API/quota journals, write
plans, and standing policies. The global backlog references and their source
provenance remain. The wizard confirms the channel and validates the approved
manifest, but does not approve a policy or invoke any playlist write.

## Safety and operational constraints

- Desuarchive access remains manual and user-initiated; no automated archive scheduler is needed.
- YouTube operations use documented APIs only and never simulate playback, viewing, engagement, or browser actions.
- Private playlist visibility is the default, but it does not guarantee isolation from YouTube recommendations.
- A YouTube playlist creation costs 50 quota units and each item insertion costs 50 units; reads and retries add cost. Calculate the current operation before approval and retain a reserve below the project's actual daily quota.
- Never log OAuth tokens, pairing secrets, browser cookies, or Google credentials.
- Read-only approvals remain `write_eligible: false`.  A write run requires a
  separately authorized exact `youtube.force-ssl` profile, a reconfirmed
  channel, fresh validation, and exact local write-plan approval.

## Decisions deferred until after the upgrade

- User choice of Sol Medium or Astra Medium for the resumed planning pass.
- The representative saved Desuarchive thread fixtures.
- The exact daily YouTube quota safety budget after reading the project's actual quota.
- The always-on worker and richer duplicate-extraction UI.
- Formal OAuth verification and public/100+ user launch requirements.

## Research record

The source-backed investigations are stored in `docs/slice-5-youtube-oauth-research.md` and `docs/slice-6-youtube-writer-research.md`. Revalidate time-sensitive OAuth, quota, Firefox-signing, and API-policy details before relying on those details.
