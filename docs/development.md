# Development checks

The project keeps browser/tool dependencies outside the application package.
The Python development environment is `.venv/` and the Node/WebExtension tool
cache is `.tools/`; both are ignored by Git.

Pinned development inputs are `requirements-dev.txt` plus
`requirements-dev.lock`, and `package.json` plus `package-lock.json`:

- Python Selenium `4.49.0`.
- Python runtime OAuth/keyring inputs are pinned in the same regenerated
  development lock: `google-auth==2.58.0`,
  `google-auth-oauthlib==1.4.1`, `keyring==25.7.0`, and
  `requests==2.34.2`.
- Node `24.21.0` Linux x64, downloaded from nodejs.org and verified against
  `SHASUMS256.txt` before extraction.
- `web-ext` `10.5.0`.

Pinned Slice 5 runtime inputs are `requirements-runtime.txt` and
`requirements-runtime.lock`: `google-auth==2.58.0`,
`google-auth-oauthlib==1.4.1`, `keyring==25.7.0`, and `requests==2.34.2` plus
their resolved transitives.  The token implementation fails closed when a recognized OS
keyring is unavailable; it does not create a plaintext token file.

Run the offline/unit checks from the repository root.  Use the Makefile target
for Python because this is a ``src/`` layout and the target supplies the
repository's test import path:

```sh
make test
make test-js
make extension-lint
make extension-build
make python-wheel
```

The headless Firefox check uses the project virtualenv and local Selenium
Manager cache. It loads only the sanitized `file://` fixture, installs the
temporary XPI, evaluates the loaded-DOM parser, and checks the popup's
explicit-click gate:

```sh
make browser-test
```

No test navigates to Desuarchive or an archive asset URL, and the extension has
no background/content script that can extract before the popup's Extract click.

## Inspect a local capture

See [worker and Firefox setup](setup.md) for installation and operation.

Create one exact loopback pairing record, then paste its JSON values into the
extension's options page:

```sh
PYTHONPATH=src python3 -m desuarchive_playlists pair \
  --pairing-file ~/.config/desuarchive-playlists/pairing.json \
  --endpoint http://127.0.0.1:8765 \
  --extension-origin moz-extension://<installed-extension-id>
```

To test intake during development, start the worker without write flags. Use
a separate terminal to inspect or export captured manifests.

```sh
PYTHONPATH=src python3 -m desuarchive_playlists init \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3
PYTHONPATH=src python3 -m desuarchive_playlists local-app \
  --pairing-file ~/.config/desuarchive-playlists/pairing.json \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3
PYTHONPATH=src python3 -m desuarchive_playlists list \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3
PYTHONPATH=src python3 -m desuarchive_playlists show \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3 \
  --fingerprint sha256:<fingerprint>
PYTHONPATH=src python3 -m desuarchive_playlists audit \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3
PYTHONPATH=src python3 -m desuarchive_playlists export \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3 \
  --fingerprint sha256:<fingerprint>
```

Create the deterministic dry-run review before any approval.  The review shows
the exact private playlist operation, every normalized YouTube item, the
export-only and rejected links, the `not_configured` target channel, and the
local quota estimate.  Slice 4 has no OAuth or YouTube client: the estimate is
`50 + 50*N` units (so 169 videos estimate 8,500 units), the daily budget is
reported as unconfigured, and `write_eligible` is always false.
The repository keeps sanitized fixtures for repeatable local tests. Results
from a user's own thread are specific to that local input and are not included
in this publication copy.

```sh
PYTHONPATH=src python3 -m desuarchive_playlists review \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3 \
  --fingerprint sha256:<fingerprint>
# Add --json for machine-readable output; the default is the readable full review.
PYTHONPATH=src python3 -m desuarchive_playlists review \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3 \
  --fingerprint sha256:<fingerprint> --json
```

`review` is read-only: it computes the review from the stored immutable
manifest and does not create an approval row or audit event.

Approve or cancel only after copying and repeating the complete immutable
fingerprint.  Each command displays the same full review before asking for an
interactive confirmation (or before applying `--confirm-fingerprint`).  These
commands update the separate local approval table and
audit log only; they never change the canonical manifest, perform OAuth, open
a network connection, or create a remote playlist.  Approval is scoped to
`manifest_only`; selecting a YouTube channel in a later slice must generate a
fresh review and require a fresh approval.  Review, approve, and cancel use
readable output by default; append `--json` for tagged JSONL review/decision
records.

```sh
PYTHONPATH=src python3 -m desuarchive_playlists approve \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3 \
  --fingerprint sha256:<fingerprint> \
  --confirm-fingerprint sha256:<fingerprint>
PYTHONPATH=src python3 -m desuarchive_playlists cancel \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3 \
  --fingerprint sha256:<fingerprint> \
  --confirm-fingerprint sha256:<fingerprint>
```

`list` reports the effective local `approval_state` while `show` and `export`
continue to expose the stored canonical manifest byte-for-byte.  Repeating a
review, approval, or cancellation is safe and does not duplicate its state
transition audit event.  Once a channel is selected, `list` also reports the
separate `channel_id`, `channel_approval_state`, and `channel_reviewed` fields;
the manifest-only and channel-bound states never authorize one another.

`youtube auth status` is a read-only, non-secret local snapshot of OAuth
metadata, selected and discovered channels, read/quota journal totals,
retention deadlines, and manifest effective states.  It never reads the
keyring, refreshes credentials, or contacts YouTube.  Add `--json` for
machine-readable output.

## Read-only YouTube validation (Slice 5)

Slice 5 adds only the installed-desktop `youtube.readonly` flow and
allowlisted `channels.list`/`videos.list` reads.  It does not create or modify
playlists and does not add OAuth routes to the extension intake service.  Keep
the downloaded desktop client JSON outside the repository.

```sh
PYTHONPATH=src python3 -m desuarchive_playlists youtube privacy
PYTHONPATH=src python3 -m desuarchive_playlists youtube auth authorize \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3 \
  --client-config /secure/path/client-secrets.json
PYTHONPATH=src python3 -m desuarchive_playlists youtube auth status \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3
PYTHONPATH=src python3 -m desuarchive_playlists youtube channel list \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3
PYTHONPATH=src python3 -m desuarchive_playlists youtube channel confirm \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3 \
  --channel-id UC... --confirm-channel-id UC...
PYTHONPATH=src python3 -m desuarchive_playlists youtube validate \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3 \
  --fingerprint sha256:<fingerprint>
PYTHONPATH=src python3 -m desuarchive_playlists youtube review \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3 \
  --fingerprint sha256:<fingerprint>
PYTHONPATH=src python3 -m desuarchive_playlists youtube approve-review \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3 \
  --fingerprint sha256:<manifest-fingerprint> \
  --confirm-fingerprint sha256:<review-fingerprint>
```

Video reads use deterministic batches of at most 50 IDs and record one-unit
read/quota journal entries.  Missing IDs are reported only as unavailable;
private or unusable status is retained as the observed outcome.  A selected
channel changes the separate channel-bound review fingerprint and requires a
fresh exact approval.  Channel approvals remain `write_eligible: false`.

Use `youtube auth revoke` to POST the refresh token to Google's revocation
endpoint and remove local credentials and API-derived data.  Use `youtube auth
delete-local` when local deletion is intended without claiming Google
revocation; it performs no network request.  `youtube auth reauthorize`
explicitly starts a fresh read-only grant by default; pass
`--profile write` only when the separately approved writer workflow is being
prepared.  The write profile requests exactly `youtube.force-ssl`; arbitrary
scope combinations are rejected.
The local store tracks a 30-day refresh-or-delete deadline for API-derived
channel and validation data.  No live Google authorization is part of the
automated test suite; the user-owned desktop-project read-only acceptance was
verified on 2026-09-19.

The explicit write transition is: reauthorize with
`youtube auth reauthorize --profile write` (which clears API-derived channel
and validation state), then run `youtube channel list`, exact channel confirm,
`youtube validate`, `youtube write prepare`, and exact `youtube write approve`.
Reauthorization requests `prompt=consent` and `access_type=offline` so the
fresh flow returns an offline refresh token; the exact predefined scope and
explicit PKCE/state parameters are unchanged.
The channel/video read commands derive the active predefined profile from the
local OAuth metadata, so they continue to work under the force-ssl grant while
still rejecting a keyring/metadata mismatch.  Reauthorize with the default
read profile to return to the read-only acceptance path.

## Standby worker and dashboard

The [worker setup guide](setup.md) covers the private inbox, loopback
dashboard, policy approval, systemd controls, and start and stop commands.
The manual commands below are available for inspection and troubleshooting.

## Quota-window backlog (Slice 6)

The backlog keeps the established read-only approval state non-writing.  It
requires a separate write-profile credential, the exact selected channel, and
an exact approval of a standing policy.  Migration 5 seals any legacy remote
playlist and moves its uninserted references to one global FIFO backlog.  A
new batch freezes a private `/bleep/ <MMDDYYHHMM>` title in Europe/Budapest,
may mix source threads, and records provenance for every inserted reference.

The durable methods are exposed through the grouped CLI:

```sh
PYTHONPATH=src python3 -m desuarchive_playlists youtube backlog policy prepare \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3 \
  --channel-id UC... --confirm-channel-id UC...
PYTHONPATH=src python3 -m desuarchive_playlists youtube backlog policy approve \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3 \
  --policy-fingerprint sha256:<policy-fingerprint> \
  --confirm-fingerprint sha256:<policy-fingerprint>
PYTHONPATH=src python3 -m desuarchive_playlists youtube backlog enqueue \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3 \
  --fingerprint sha256:<manifest-fingerprint>
PYTHONPATH=src python3 -m desuarchive_playlists youtube backlog status \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3 --json
PYTHONPATH=src python3 -m desuarchive_playlists youtube backlog run-window \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3 \
  --policy-fingerprint sha256:<policy-fingerprint> --max-operations 5 \
  --keyring-service desuarchive-playlists.youtube
PYTHONPATH=src python3 -m desuarchive_playlists youtube backlog playlists \
  --database ~/.local/state/desuarchive-playlists/state.sqlite3 --thread-number 900000099
```

`run-window` reserves known request costs atomically, keeps ambiguous
reservations, pauses transient failures, seals on authoritative quota
exhaustion, leases a batch against concurrent workers, and reconciles
playlist/item POSTs before any safe retry.  Its readiness calculation includes
legacy attempts, Pacific-day read journal usage, reconciliation pages, and
same-window validation pages when that policy mode is selected; those pages
are reserved and dispatched before playlist creation, and unavailable IDs are
removed before the threshold is recomputed.  The clean-window threshold is
based on the full configured writable budget, not the remaining units in a
partially used Pacific day.  Tests use a narrow fake adapter and never contact
YouTube; do not run the backlog CLI against a real account until
the explicit write-profile reauthorization and a fresh standing-policy pilot
approval are complete.

The `QuotaWindowBacklog` module is the deep interface at the write seam:
`enqueue_manifest`, `prepare_policy`, `approve_policy`, `run_window`,
`status`, and `playlist_ids_for_thread` hide SQLite allocation, quota
accounting, leases, reconciliation, and provenance.  Production and fake
playlist adapters satisfy the same narrow page-oriented interface.

The historical `youtube write status` command remains available.  A migrated
legacy plan is sealed and `youtube write run-chunk` fails closed; use the
backlog status/run-window commands for future batches.

If a plan is blocked specifically by `playlist_item_reconciliation_failed`
after it already has a playlist ID, rerunning `run-chunk` performs a
quota-accounted marker/ID reconciliation and resumes only when that exact
playlist is private and its ordered prefix is safe.  Other blocked reasons
remain blocked; a public recovered playlist fails closed until it is restored
to private.  A temporary sanitized `playlistNotFound` read is paused and
retried with its own durable quota reservation.

The eventual always-on worker that fills the global backlog and a richer
duplicate extraction UI are deferred.  Exact playlist IDs are available from
`youtube backlog playlists --thread-number`.  Formal OAuth verification and
public or 100+ user launches remain outside the personal-use recovery path.

## Firefox unlisted packaging (Stage 8)

The stable Firefox gecko ID is `{a6f0c0dd-9e5d-4b17-8f42-6cf2c7d91a53}` and
the extension version is `0.2.0`.  Run local tests/lint/build first.  When
ready for the manual Mozilla flow, run
`./scripts/setup-firefox-unlisted.sh`; it stores AMO credentials only in the
ignored `.firefox-unlisted.env`, requires an explicit confirmation before
`web-ext sign --channel=unlisted`, keeps artifacts under `.artifacts/`, and
never prints secrets.  Install from Firefox's Add-on Manager, restart to check
persistence, rotate the loopback pairing for the permanent origin, and run an
explicit-click transfer smoke test.  The wizard is not an automated signing
or browser-install test.

## Historical read-only OAuth acceptance wizard

The 2026-09-19 External/Testing read-only acceptance and lifecycle proof used
the initial setup wizard:

```sh
./scripts/setup-youtube-oauth.sh
```

If the project, API, Testing audience, scope, and desktop OAuth client are
already configured, resume at secure client installation with:

```sh
./scripts/resume-youtube-oauth.sh
```

The resume script defaults to a state database under the current user's home,
requires an approved manifest fingerprint, and uses
`~/Downloads/client_secret.json` as its client-file default. Override
`STATE_DATABASE`, `MANIFEST_FINGERPRINT`, or `GOOGLE_OAUTH_CLIENT_JSON` in the
environment when needed.  Client paths may be absolute, start with `~/`, or be
relative to the user's home directory (for example,
`Downloads/client_secret.json`).

Run it from this checkout with an existing state database containing a locally
approved Slice 4 manifest.  It opens the official Google Cloud pages, asks for
the state database, manifest fingerprint, project ID, downloaded desktop-client
JSON path, exact channel ID, and channel-bound review fingerprints, and uses
only the stable grouped `youtube ...` commands.  Manual pages are opened
directly with Firefox (`WIZARD_BROWSER=firefox` by default), never through the
desktop `xdg-open` default; set `WIZARD_BROWSER` to another executable/name
only when it is also accepted by Python's `webbrowser` module.  The wizard
does not change the global browser default.  It prefers the repository's
`.venv/bin/python` and falls back only to a Python interpreter that can import
the required OAuth and keyring packages.  It never asks for JSON contents or
tokens, writes `.env` or GitHub secrets, and keeps OAuth tokens in the OS
keyring.  A read-only keyring preflight runs before setup and authorization;
if GNOME keyring access is locked, unlock it or create a new keyring with a
known password.  The wizard does not reset, delete, rename, guess passwords
for, install packages into, or bypass encryption in an existing keyring.  The
downloaded client JSON must remain outside the repository; the wizard validates
its top-level `installed` object and atomically installs a 0600 copy at
`~/.config/desuarchive-playlists/google-oauth-client.json` inside a 0700
directory.  Ctrl-C stops the wizard safely and removes only any temporary
client-copy file it created.

That historical acceptance selected an External audience, added the exact
authorizing Google account as a test user, and kept the status Testing. A
`youtube.readonly` test grant's offline refresh token can expire after seven
days. The final lifecycle stage required live revocation, so do not use that
wizard for the current publishing recovery. The accepted 2026-09-19 state and
Stage 7 write remain historical facts.

## Personal-use OAuth publishing recovery

The repeatable recovery wizard for the next durable write-profile grant is:

```sh
./scripts/publish-youtube-oauth.sh
```

It asks for and validates the existing database, approved manifest
fingerprint, installed client JSON path, Google Cloud project ID, and target
channel. The state database defaults under `~/.local/state/desuarchive-playlists/`
and the installed client defaults to
`~/.config/desuarchive-playlists/google-oauth-client.json`; the user enters the
exact channel ID and manifest fingerprint. The existing client file must stay
outside the repository. The wizard reads no
client JSON contents to the terminal, asks for no token or secret, and writes
no `.env` or GitHub values.

The wizard performs a read-only keyring preflight, checks the manifest's local
approval, and displays auth and backlog status before the Google Auth Platform
steps. The user inspects Branding, Data access, and the existing Desktop app
client in the same project, with exactly
`https://www.googleapis.com/auth/youtube.force-ssl` requested. The wizard only
proceeds with the publishing action when the user confirms personal use with
fewer than 100 OAuth users. Public use or 100+ users must stop for a separate
verification and launch workflow.

Publishing to In production removes the Testing-specific seven-day grant
expiry. The unverified-app warning and 100-new-user cap remain while the
requested scope is unverified. Clicking Publish app in the console is not the
same as Google formally verifying the app or scope. See [Manage App
Audience](https://support.google.com/cloud/answer/15549945) and [When is
verification not needed](https://support.google.com/cloud/answer/13464323).

Before reauthorizing, the wizard explains that the old keyring credential and
OAuth-derived channel/validation state, API/quota journals, write plans, and
standing policies are cleared. Durable backlog references and their source
provenance remain. Reauthorization requests explicit consent and offline
access for the exact write profile, preserving PKCE/state and fail-closed
keyring storage. The wizard then shows local auth status, lists channels,
confirms the exact selected channel, and validates the approved manifest.
Optional review and backlog displays are read-only. It does not approve a
standing policy or write a playlist.

Rotate a pairing record explicitly when needed:

```sh
PYTHONPATH=src python3 -m desuarchive_playlists pairing rotate \
  --pairing-file ~/.config/desuarchive-playlists/pairing.json \
  --endpoint http://127.0.0.1:8765 \
  --extension-origin moz-extension://<installed-extension-id>
```

The companion accepts only authenticated `POST /v1/manifests` requests from
the paired extension origin on the exact `127.0.0.1:<port>` endpoint.  The
`export` command writes the stored canonical JSON byte-for-byte (and uses a
private atomic file when `--output` is supplied).  It does not contact
Desuarchive, YouTube, or any archive asset host.
