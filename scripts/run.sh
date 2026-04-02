#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT="${ORION_UNIT:-orion.service}"

echo "[orion] reload + enable + start (${UNIT})"
systemctl --user daemon-reload
systemctl --user enable --now "${UNIT}"
systemctl --user restart "${UNIT}"

echo
systemctl --user --no-pager status "${UNIT}" | sed -n '1,25p'

echo
echo "[orion] /live (wait max 20s)"
ok=0
for _ in $(seq 1 20); do
  if curl -fsS "http://127.0.0.1:8000/live"; then
    ok=1
    break
  fi
  sleep 1
done
if [ "${ok}" != "1" ]; then
  echo "(down)"
fi
echo
