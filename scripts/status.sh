#!/usr/bin/env bash
set -euo pipefail

UNIT="${ORION_UNIT:-orion.service}"
BASE="${ORION_BASE_URL:-http://127.0.0.1:8000}"

echo "== systemd (${UNIT}) =="
systemctl --user --no-pager status "${UNIT}" | sed -n '1,28p' || true
echo

echo "== /live =="
curl -fsS "${BASE}/live" || echo "(down)"
echo
echo

echo "== /ready?deep=true =="
curl -fsS "${BASE}/ready?deep=true" || echo "(down)"
echo
echo

echo "== /health =="
curl -fsS "${BASE}/health" || echo "(down)"
echo
echo

echo "== /ops/metrics =="
curl -fsS "${BASE}/ops/metrics" || echo "(down)"
echo
echo

echo "== /ops/metrics/prometheus =="
curl -fsS "${BASE}/ops/metrics/prometheus" | sed -n '1,20p' || echo "(down)"
echo
echo

echo "== /supervision/policy =="
curl -fsS "${BASE}/supervision/policy" || echo "(down)"
echo
