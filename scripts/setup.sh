#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [ -x "venv/bin/python" ]; then
  PY="venv/bin/python"
else
  PY="python3"
fi

echo "[setup] installation des dépendances Python"
"$PY" -m pip install -r requirements.txt

echo "[setup] installation du navigateur Chromium pour Playwright"
"$PY" -m playwright install chromium

echo "[setup] terminé"
