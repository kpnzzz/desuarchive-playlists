# Set up the local app

This guide covers a fresh Linux desktop with Firefox and a systemd user session. The app accepts explicit Firefox transfers and processes them when you enable an approved policy. Run these commands as your desktop user. Replace the quoted placeholders with your own values and keep the checkout in a stable location if you install the service.

## Prerequisites and installation

- Python 3.11 or newer, `venv`, pip, Firefox, and an unlocked OS keyring available to your desktop session. On Linux, configure a Secret Service or KWallet backend and its D-Bus session; a headless or locked keyring may not work. The app refuses plaintext token storage.
- A Google account with the target YouTube channel and a Google Cloud project in which you can enable the YouTube Data API v3 and create a Desktop OAuth client.
- For the optional signing wizard: Node.js 22 or newer, npm, `unzip`, and a Mozilla Add-ons developer account with signing API credentials.
- Free loopback ports 8765 and 8766, or choose different ports consistently below.

Clone the repository and enter it, then create the local environment:

```sh
git clone https://github.com/kpnzzz/desuarchive-playlists.git
cd desuarchive-playlists
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install .
mkdir -p -m 700 "$HOME/.local/state/desuarchive-playlists" "$HOME/.config/desuarchive-playlists"
.venv/bin/desuarchive-companion init --database "$HOME/.local/state/desuarchive-playlists/state.sqlite3"
```

## Install Firefox extension

Firefox 142 or newer can install the signed `desuarchive-playlist-extractor-0.2.0.xpi` from the [GitHub release](https://github.com/kpnzzz/desuarchive-playlists/releases/tag/v0.1.0). In Firefox, open `about:addons`, click the gear, choose **Install Add-on From File**, and select the downloaded XPI. Restart Firefox, then confirm the extension remains enabled. If the matching signed extension is already installed and paired, continue with the same installation.

Use the signing wizard when building your own signed package. It requires a Mozilla Add-ons developer account authorized to sign the add-on ID. Install its Node dependencies and start it with these commands.

```sh
npm ci
./scripts/setup-firefox-unlisted.sh
```

The wizard captures AMO credentials in an ignored private `.firefox-unlisted.env` in the checkout, checks a build, asks before submitting it for unlisted signing, and verifies the returned package against the build. Follow its installation and restart prompts. It also rotates pairing and asks for a transfer smoke test; start the intake-only `local-app` in the pairing section below for that test. Never publish or share the credentials or local artifacts. In Firefox, use `about:addons` → gear → **Install Add-on From File**, choose the signed XPI, then fully restart Firefox and check that it remains enabled. See [Mozilla's signing instructions](https://extensionworkshop.com/documentation/publish/signing-and-distribution-overview/).

For local development without signing, open `about:debugging` → **This Firefox** → **Load Temporary Add-on**, and select `extension/manifest.json`. Firefox removes temporary installations on restart; reload and check the origin and pairing again. This is not a persistent installation. See [Mozilla's temporary installation and restart notes](https://extensionworkshop.com/documentation/develop/testing-persistent-and-restart-features/).

## Pair Firefox and test intake

Open the installed extension's options page and copy **Extension origin**, the exact `moz-extension://...` value for this Firefox profile. Use the existing pairing file if the wizard already paired that origin. To create a pairing file, run the following command.

```sh
.venv/bin/desuarchive-companion pair \
  --pairing-file "$HOME/.config/desuarchive-playlists/pairing.json" \
  --endpoint http://127.0.0.1:8765 \
  --extension-origin 'moz-extension://YOUR_EXTENSION_ORIGIN' > /dev/null
```

The pairing record contains a secret. Open the private JSON file locally, copy its `secret` into the extension options along with the exact `endpoint`, and select **Save pairing**. Do not share the record, secret, or dashboard password. To replace a pairing after reinstalling or changing profiles, use the same arguments with `pairing rotate` in place of `pair`, update the options, and restart the app. Rotation invalidates the old secret.

If migrating from `serve`, stop it first and use its existing database and pairing paths with `local-app`. A valid installed extension and matching pairing do not need signing or rotation again.

Start the app without unattended writes for an intake test:

```sh
.venv/bin/desuarchive-companion local-app \
  --database "$HOME/.local/state/desuarchive-playlists/state.sqlite3" \
  --pairing-file "$HOME/.config/desuarchive-playlists/pairing.json"
```

Open a complete thread manually in Firefox, click the extension's **Extract**, inspect the preview, and transfer it. Confirm the dashboard shows the new receipt in its inbox. You can transfer several threads in one sitting. Repeat **Extract** and **Transfer** for each distinct thread while the worker is running. Captures accumulate even when writes are paused or waiting for quota, and the worker processes them in intake order as the approved policy permits. Transfers and receipts are private local data stored in the database and its sibling `inbox/` folder. Stop the foreground app with Ctrl+C before running a service on the same ports.

The database keeps one frozen export per thread. Replaying a transfer does not queue the thread again. You can list captured threads with this command.

```sh
.venv/bin/desuarchive-companion list \
  --database "$HOME/.local/state/desuarchive-playlists/state.sqlite3"
```

## Authorize YouTube and select a channel

In [Google Cloud](https://console.cloud.google.com/), create or select a project and [enable YouTube Data API v3](https://developers.google.com/youtube/data/getting-started). Configure the OAuth consent screen and audience; for an external app in Testing, add the Google account as a test user. Add the `https://www.googleapis.com/auth/youtube.force-ssl` scope to the consent configuration as needed. Create an OAuth client of type **Desktop app** and download its JSON to a private location outside the checkout; see [Google's credential instructions](https://developers.google.com/workspace/guides/create-credentials). Do not use an API key or a web application client for this step.

Authorize once interactively as the account that owns or manages the target channel. Review the [privacy notice](privacy-notice.md) and Google's consent screen before granting write access:

```sh
.venv/bin/desuarchive-companion youtube privacy
.venv/bin/desuarchive-companion youtube auth authorize \
  --database "$HOME/.local/state/desuarchive-playlists/state.sqlite3" \
  --client-config '/absolute/private/path/desktop-client.json' --profile write
.venv/bin/desuarchive-companion youtube channel list \
  --database "$HOME/.local/state/desuarchive-playlists/state.sqlite3"
```

Choose the exact channel ID returned by the list, then repeat it for confirmation:

```sh
.venv/bin/desuarchive-companion youtube channel confirm \
  --database "$HOME/.local/state/desuarchive-playlists/state.sqlite3" \
  --channel-id 'YOUR_CHANNEL_ID' --confirm-channel-id 'YOUR_CHANNEL_ID'
```

The write profile requests `youtube.force-ssl`; the default read profile cannot write. The refresh credential is held in the OS keyring. Authorization is normally a one-time interactive step, not a promise of permanent access: [Google's audience rules](https://support.google.com/cloud/answer/15549945) describe Testing expiration, and grants can be revoked. If the dashboard reports an authorization problem, investigate and reauthorize as needed; reauthorization can clear channel and policy state, so reconfirm the channel and prepare and approve a fresh policy. The older `setup-youtube-oauth.sh` wizard is a separate manifest-review workflow, not the setup path for this worker.

## Approve a standing policy

Preparation is local and does not create playlists. Inspect the displayed channel, private visibility, quota settings, validation mode, and policy fingerprint before approving. Defaults are a 10,000-unit daily limit, 1,000-unit reserve, and same-window validation; adjust the prepare options if your actual project quota differs.

```sh
.venv/bin/desuarchive-companion youtube backlog policy prepare \
  --database "$HOME/.local/state/desuarchive-playlists/state.sqlite3" \
  --channel-id 'YOUR_CHANNEL_ID' --confirm-channel-id 'YOUR_CHANNEL_ID'
.venv/bin/desuarchive-companion youtube backlog policy approve \
  --database "$HOME/.local/state/desuarchive-playlists/state.sqlite3" \
  --policy-fingerprint 'sha256:YOUR_POLICY_FINGERPRINT' \
  --confirm-fingerprint 'sha256:YOUR_POLICY_FINGERPRINT'
```

Use the full exact fingerprint from preparation, including `sha256:`. Approval alone does not enable the worker. Starting `local-app` with both `--enable-writes` and that fingerprint opts in to unattended private playlist creation and inserts for eligible transfers, without another per-transfer approval. It may start immediately, including for previously captured work. The queue may wait below the policy's threshold or for quota reset; existing batches can resume independently of the threshold. Pause in the dashboard to persistently pause processing across restarts.

The worker skips a video if the local SQLite history already records a successful addition for that YouTube video ID. Removing a video or deleting its playlist on YouTube leaves the local history intact. Back up the private database when moving to another machine so the worker retains its thread inventory, addition history, and queue. Setup on a fresh machine with an empty database starts a new history.

The dashboard's expected video count includes videos from saved transfers that are still awaiting YouTube validation. It counts each video ID once and excludes videos already added or assigned to an in-progress playlist. Use the estimate to decide when to transfer more threads. YouTube validation also uses quota, so the final count of eligible videos can be lower.

## Run and control the worker

For a foreground enabled run, replace the fingerprint and execute:

```sh
.venv/bin/desuarchive-companion local-app \
  --database "$HOME/.local/state/desuarchive-playlists/state.sqlite3" \
  --pairing-file "$HOME/.config/desuarchive-playlists/pairing.json" \
  --enable-writes --policy-fingerprint 'sha256:YOUR_POLICY_FINGERPRINT'
```

Open <http://127.0.0.1:8766/> and sign in as `local` with the password in `$HOME/.local/state/desuarchive-playlists/dashboard-password`. The dashboard shows worker state, queue and batches, and offers pause/resume. The password file is created on first app startup; keep it private. Without the two write flags the app accepts captures but does not perform unattended writes.

To view the password on your private terminal, without sharing or copying its output into logs:

```sh
cat "$HOME/.local/state/desuarchive-playlists/dashboard-password"
```

For a systemd user service, stop any foreground instance and create the unit directory:

```sh
mkdir -p "$HOME/.config/systemd/user"
```

Create `~/.config/systemd/user/desuarchive-playlists.service`. Replace both absolute paths and the policy fingerprint below; use the installed virtualenv executable and no shell variables or `~` in these fields. The example enables writes:

```ini
[Unit]
Description=Desuarchive playlist local app
PartOf=graphical-session.target

[Service]
Type=simple
WorkingDirectory=/absolute/path/to/desuarchive-playlists
ExecStart=/absolute/path/to/desuarchive-playlists/.venv/bin/desuarchive-companion local-app --database /absolute/path/to/private/state.sqlite3 --pairing-file /absolute/path/to/private/pairing.json --enable-writes --policy-fingerprint sha256:YOUR_POLICY_FINGERPRINT
Restart=on-failure
RestartSec=10

[Install]
WantedBy=graphical-session.target
```

Point the database and pairing paths to the same files used above. Then, as the same desktop user who authorized the keyring:

```sh
systemctl --user daemon-reload
systemctl --user enable --now desuarchive-playlists.service
systemctl --user status desuarchive-playlists.service
```

Use the following commands independently as needed; exit the log view with Ctrl-C:

```sh
systemctl --user stop desuarchive-playlists.service
systemctl --user start desuarchive-playlists.service
systemctl --user restart desuarchive-playlists.service
journalctl --user -u desuarchive-playlists.service -f
```

Your desktop must activate `graphical-session.target` for this unit to start automatically and stop with the graphical session. Check with `systemctl --user status graphical-session.target`; if your desktop does not provide it, use the foreground command above. After editing the unit, run `daemon-reload` and restart. `stop` does not disable starting at the next graphical session; use `systemctl --user disable --now desuarchive-playlists.service` to do both. An unlocked, accessible keyring remains necessary. Keep the dashboard and intake bound to loopback and monitor status for keyring, authorization, quota, or channel errors.
