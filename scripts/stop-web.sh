#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

port=8765
pids=()

looks_like_service() {
  local command="$1"
  case "$command" in
    *" -m sovoice web"*|*"python3 -m sovoice web"*|*"python -m sovoice web"*)
      return 0
      ;;
  esac
  return 1
}

add_pid() {
  local pid="$1"
  [[ -n "$pid" ]] || return 0
  if [[ "${#pids[@]}" -gt 0 ]]; then
    for existing in "${pids[@]}"; do
      [[ "$existing" != "$pid" ]] || return 0
    done
  fi
  pids+=("$pid")
}

pids_listening_on_port() {
  if command -v lsof >/dev/null 2>&1; then
    lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null || true
  fi
}

port_is_free() {
  [[ -z "$(pids_listening_on_port)" ]]
}

if command -v lsof >/dev/null 2>&1; then
  while IFS= read -r pid; do
    add_pid "$pid"
  done < <(pids_listening_on_port)
fi

while read -r pid cmdline; do
  [[ -n "${pid:-}" ]] || continue
  if looks_like_service "${cmdline:-}"; then
    add_pid "$pid"
  fi
done < <(ps -ax -o pid=,command= 2>/dev/null || true)

if [[ "${#pids[@]}" -eq 0 ]]; then
  echo "SoVoice service is not running."
  exit 0
fi

echo "Stopping SoVoice service: ${pids[*]}"
if ! kill "${pids[@]}" 2>/dev/null; then
  echo "Could not send TERM to one or more service processes." >&2
fi

for _ in 1 2 3 4 5; do
  if port_is_free; then
    echo "SoVoice service stopped."
    exit 0
  fi
  sleep 1
done

still_running=()
while IFS= read -r pid; do
  add_pid "$pid"
  still_running+=("$pid")
done < <(pids_listening_on_port)

if [[ "${#still_running[@]}" -gt 0 ]]; then
  echo "Service still listening after 5 seconds; forcing stop: ${still_running[*]}"
  if ! kill -KILL "${still_running[@]}" 2>/dev/null; then
    echo "Could not send KILL to one or more service processes." >&2
  fi
fi

for _ in 1 2 3; do
  if port_is_free; then
    echo "SoVoice service stopped."
    exit 0
  fi
  sleep 1
done

echo "SoVoice service is still listening on port $port." >&2
exit 1
