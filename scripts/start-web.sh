#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

if [[ -f "$PWD/config.local.sh" ]]; then
  # shellcheck disable=SC1091
  source "$PWD/config.local.sh"
fi

python_bin="$PWD/.venv/bin/python3"
if [[ ! -x "$python_bin" ]]; then
  echo "SoVoice requires $python_bin; sync requirements/qwen3-asr-macos.lock first" >&2
  exit 1
fi

host="${SOVOICE_HOST:-127.0.0.1}"
port="${SOVOICE_PORT:-8765}"
profile="${SOVOICE_PROFILE:-mlx_audio_4bit_bf16}"

args=(
  -m sovoice web
  --base-dir "$PWD"
  --host "$host"
  --port "$port"
  --profile "$profile"
)
if [[ "${SOVOICE_ALLOW_INSECURE_LAN:-0}" == "1" ]]; then
  args+=(--allow-insecure-lan)
fi

exec "$python_bin" "${args[@]}"
