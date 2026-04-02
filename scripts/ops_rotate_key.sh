#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ROOT}/.env"
OPS_DIR="${ROOT}/data/ops"
LOG_FILE="${OPS_DIR}/key_rotation.log"
NOTIFY="${ROOT}/scripts/ops_notify.sh"

mkdir -p "${OPS_DIR}"
chmod 700 "${OPS_DIR}" || true

on_err() {
  "${NOTIFY}" "high" "key_rotate_failed" "orion key rotation failed" "{}" >/dev/null 2>&1 || true
}
trap on_err ERR

if [ ! -f "${ENV_FILE}" ]; then
  echo "[key-rotate] skip: .env absent" >> "${LOG_FILE}"
  exit 0
fi

set -a
# shellcheck disable=SC1091
source "${ENV_FILE}"
set +a

if [ "${ORION_AUTO_ROTATE_KEY:-false}" != "true" ]; then
  echo "[$(date -Is)] key-rotate:disabled (ORION_AUTO_ROTATE_KEY!=true)" >> "${LOG_FILE}"
  exit 0
fi

{
  echo "[$(date -Is)] key-rotate:start"
  "${ROOT}/scripts/rotate_key.sh" --silent
  echo "[$(date -Is)] key-rotate:ok"
  echo
} >> "${LOG_FILE}" 2>&1

"${NOTIFY}" "info" "key_rotate_ok" "orion key rotated successfully" "{}" >/dev/null 2>&1 || true
