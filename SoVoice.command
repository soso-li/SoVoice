#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

if [[ -f "$PWD/config.local.sh" ]]; then
  # shellcheck disable=SC1091
  source "$PWD/config.local.sh"
fi

url="http://127.0.0.1:${SOVOICE_PORT:-8765}/"

./scripts/start-web-background.sh

open "$url"

echo "SoVoice is open at $url"
echo "You can close this Terminal window."
