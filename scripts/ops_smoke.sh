#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OPS_DIR="${ROOT}/data/ops"
LOG_FILE="${OPS_DIR}/smoke.log"
NOTIFY="${ROOT}/scripts/ops_notify.sh"

mkdir -p "${OPS_DIR}"
chmod 700 "${OPS_DIR}" || true

ts="$(date -Is)"

on_err() {
  details="$(printf '{"ts":"%s"}' "${ts}")"
  "${NOTIFY}" "high" "smoke_failed" "orion smoke test failed" "${details}" >/dev/null 2>&1 || true
}
trap on_err ERR

{
  echo "[${ts}] smoke:start"
  "${ROOT}/scripts/smoke_test.sh"
  echo "[${ts}] smoke:ok"
  echo
} >> "${LOG_FILE}" 2>&1
