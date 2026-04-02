#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OPS_DIR="${ROOT}/data/ops"
LOG_FILE="${OPS_DIR}/backup.log"
NOTIFY="${ROOT}/scripts/ops_notify.sh"

mkdir -p "${OPS_DIR}"
chmod 700 "${OPS_DIR}" || true

ts="$(date -Is)"

on_err() {
  details="$(printf '{"ts":"%s"}' "${ts}")"
  "${NOTIFY}" "high" "backup_failed" "orion backup failed" "${details}" >/dev/null 2>&1 || true
}
trap on_err ERR

{
  echo "[${ts}] backup:start"
  out="$("${ROOT}/scripts/backup_state.sh")"
  echo "${out}"
  echo "[${ts}] backup:ok"
  echo
} >> "${LOG_FILE}" 2>&1

details="$(printf '{"ts":"%s"}' "${ts}")"
"${NOTIFY}" "info" "backup_ok" "orion backup completed" "${details}" >/dev/null 2>&1 || true
