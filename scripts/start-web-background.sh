#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

if [[ -f "$PWD/config.local.sh" ]]; then
  # shellcheck disable=SC1091
  source "$PWD/config.local.sh"
fi

port="${SOVOICE_PORT:-8765}"
url="http://127.0.0.1:$port/"
log="${SOVOICE_LOG:-/tmp/sovoice-web.log}"
label="com.sovoice.web"

if curl -fsS "$url" >/dev/null 2>&1; then
  echo "SoVoice is already running at $url"
  exit 0
fi

launchctl remove "$label" >/dev/null 2>&1 || true
: > "$log"
launchctl submit -l "$label" -o "$log" -e "$log" -- \
  /bin/bash "$PWD/scripts/start-web.sh"

for _ in {1..20}; do
  if curl -fsS "$url" >/dev/null 2>&1; then
    echo "SoVoice started at $url (launchd: $label, log: $log)"
    exit 0
  fi
  sleep 0.5
done

echo "SoVoice did not become ready; see $log" >&2
exit 1
