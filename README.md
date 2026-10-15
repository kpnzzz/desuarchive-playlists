# Desuarchive Playlist Extractor (Desuarchive Companion)

Desuarchive Playlist Extractor turns one manually opened Desuarchive `/mu/` thread into a local reviewable manifest, then can add approved YouTube videos to private playlists through the official YouTube Data API.

The Firefox extension reads only the already-loaded thread after you click **Extract**. It does not crawl Desuarchive, fetch additional archive pages, or run extraction in the background. The extension sends the frozen manifest to a Python companion bound to `127.0.0.1`; manifests, reviews, and write state stay in a local SQLite database.

[Project site](site/index.html) · [Privacy notice](site/privacy.html) · [Terms](site/terms.html) · [Support](https://github.com/kpnzzz/desuarchive-playlists/issues)

## Current state

The repository contains the Firefox extractor, loopback companion, immutable manifest and review flow, local OAuth lifecycle, YouTube validation, and the quota-aware FIFO playlist backlog. YouTube writes require a separate `youtube.force-ssl` grant and explicit local approvals. The default read profile uses only `youtube.readonly` and cannot write playlists.

Automated tests use local fixtures and fake YouTube adapters. They do not perform live OAuth or create playlists. Firefox signing and installation, Google Cloud configuration, consent, and any real-account use require manual setup. The personal-use OAuth recovery script assumes fewer than 100 OAuth users; it is not a public launch or formal Google verification workflow. An In production status removes Testing's seven-day grant expiry, but an unverified-app warning and user cap may remain, and Google may change or revoke grants. This project does not promise permanent tokens or Google acceptance.

The eventual always-on backlog worker and a richer duplicate-extraction interface are not implemented. See [`docs/development.md`](docs/development.md) for the implementation and local workflow details.

## Requirements

- Python 3.11 or newer
- Node.js 22 or newer for JavaScript tests and extension tooling
- Firefox for using the browser extension

## Install development dependencies

From the repository root:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e '.[test]'
npm ci
```

Run the Python and JavaScript unit suites:

```sh
PYTHONPATH=src .venv/bin/python -m unittest discover --start-directory tests --top-level-directory . -v
npm test
```

Build and lint the Firefox extension with:

```sh
npm run lint
npm run build
```

The optional headless Firefox check and Mozilla unlisted signing workflow have additional local requirements; see [`docs/development.md`](docs/development.md). No test command contacts Desuarchive or writes to YouTube.

## Local workflow

1. Open one complete thread yourself in Firefox.
2. Click the extension and choose **Extract**. Inspect the counts and manifest preview; incomplete pages are rejected.
3. Pair the extension with the local companion, then transfer the manifest. The companion stores it locally and it remains unapproved until reviewed.
4. Review and approve the exact manifest. YouTube validation and playlist writing are separate, optional steps.

To initialize local state and pair the extension, use a private directory outside the checkout:

```sh
mkdir -p -m 700 "$HOME/.local/state/desuarchive-playlists"
PYTHONPATH=src .venv/bin/python -m desuarchive_playlists init \
  --database "$HOME/.local/state/desuarchive-playlists/state.sqlite3"
PYTHONPATH=src .venv/bin/python -m desuarchive_playlists pair \
  --pairing-file "$HOME/.config/desuarchive-playlists/pairing.json" \
  --endpoint http://127.0.0.1:8765 \
  --extension-origin 'moz-extension://YOUR_EXTENSION_ID'
PYTHONPATH=src .venv/bin/python -m desuarchive_playlists serve \
  --pairing-file "$HOME/.config/desuarchive-playlists/pairing.json" \
  --database "$HOME/.local/state/desuarchive-playlists/state.sqlite3"
```

Replace `YOUR_EXTENSION_ID` with the exact origin shown by your installed extension. Paste the pairing values into the extension's options page. Keep the pairing file and state database private. The extension's extract and transfer actions are user initiated.

To authorize YouTube, configure your own Google Cloud project and desktop OAuth client, keep its client JSON outside the checkout, and follow the relevant steps in [`docs/development.md`](docs/development.md). The client requests an exact predefined scope: `youtube.readonly` for reads or `youtube.force-ssl` for the separately approved writer. OAuth refresh credentials are stored in the operating system keyring; the app fails closed if a recognized secure keyring is unavailable.

Private playlist visibility is the default, but it does not guarantee isolation from YouTube recommendations or other platform behavior. Check the [privacy notice](site/privacy.html) before connecting an account.

## License

No license has been selected for this repository. Do not assume that reuse or redistribution is permitted until a license is added.
