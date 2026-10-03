#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

.venv/bin/python3 -m pytest -q
npm run test:extension
git diff --check
.venv/bin/python3 -m sovoice.beta_gate \
  docs/evidence/v1-beta-evidence-2026-07-14.json
