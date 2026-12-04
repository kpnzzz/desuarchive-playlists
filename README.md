# Desuarchive Playlist Extractor

The Firefox extension and `local-app` worker turn manually opened Desuarchive `/mu/` threads into a local queue of YouTube videos. With a separately authorized Google write grant, a confirmed channel, an approved standing policy, and unattended writes explicitly enabled, the worker creates and fills private playlists as quota permits.

Open a complete thread in Firefox, click **Extract**, inspect the preview, and transfer it. The extension reads only the loaded page. The worker keeps a local inventory of exported threads and a history of successful video additions. Repeat exports do not create new queue entries, and a video stays in the history after you remove it from YouTube.

**[Set up the Firefox extension and local worker](docs/setup.md)** for prerequisites, pairing, Google authorization, policy approval, dashboard, and a Linux user service. After one-time authorization and policy approval, the worker can process transfers without further confirmation.

[Project site](site/index.html) · [Privacy notice](docs/privacy-notice.md) · [Terms](site/terms.html) · [Support](https://github.com/kpnzzz/desuarchive-playlists/issues)

## Development

Python 3.11+ is required; Node.js 22+ is needed for JavaScript tests and extension tooling. From the repository root:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e '.[test]'
npm ci
PYTHONPATH=src .venv/bin/python -m unittest discover --start-directory tests --top-level-directory . -v
npm test
npm run lint
npm run build
```

See [development checks](docs/development.md) for additional tests and implementation details. Automated tests use fixtures and fake YouTube adapters; they do not authorize an account or create playlists.

## License

No license has been selected for this repository. Do not assume that reuse or redistribution is permitted until a license is added.
