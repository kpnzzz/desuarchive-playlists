#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "$0")" && pwd -P)
export RESUME_CLIENT_CONFIG=1
if [[ ! -v STATE_DATABASE || -z "$STATE_DATABASE" ]]; then
  export STATE_DATABASE=${HOME}/.local/state/desuarchive-playlists/state.sqlite3
fi
if [[ ! -v MANIFEST_FINGERPRINT || -z "$MANIFEST_FINGERPRINT" ]]; then
  export MANIFEST_FINGERPRINT=
fi
if [[ ! -v GOOGLE_OAUTH_CLIENT_JSON || -z "$GOOGLE_OAUTH_CLIENT_JSON" ]]; then
  export GOOGLE_OAUTH_CLIENT_JSON=${HOME}/Downloads/client_secret.json
fi

exec "$SCRIPT_DIR/setup-youtube-oauth.sh" "$@"
