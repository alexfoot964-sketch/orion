#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKUP_DIR="${ROOT}/data/backups"
OPS_DIR="${ROOT}/data/ops"
LOG_FILE="${OPS_DIR}/backup_verify.log"
NOTIFY="${ROOT}/scripts/ops_notify.sh"

mkdir -p "${OPS_DIR}"
chmod 700 "${OPS_DIR}" || true

ts="${ORION_VERIFY_TS:-$(date -Is)}"
tmp_dir="$(mktemp -d /tmp/orion_restore_verify_XXXXXX)"
trap 'rm -rf "${tmp_dir}"' EXIT

on_err() {
  details="$(printf '{"ts":"%s"}' "${ts}")"
  "${NOTIFY}" "high" "backup_verify_failed" "orion backup verify failed" "${details}" >/dev/null 2>&1 || true
}
trap on_err ERR

latest="$(ls -1t "${BACKUP_DIR}"/orion_state_*.tar.gz 2>/dev/null | head -n 1 || true)"
if [[ -z "${latest}" ]]; then
  echo "no backup archive found in ${BACKUP_DIR}" >> "${LOG_FILE}"
  exit 1
fi

{
  echo "[${ts}] backup_verify:start archive=${latest}"

  listing="${tmp_dir}/listing.txt"
  tar -tzf "${latest}" > "${listing}"
  if ! grep -q '^data/' "${listing}"; then
    echo "missing data/ in archive"
    exit 1
  fi
  if ! grep -q '^orion_config.json$' "${listing}"; then
    echo "missing orion_config.json in archive"
    exit 1
  fi
  if grep -q '^data/backups/' "${listing}"; then
    echo "archive unexpectedly contains data/backups/"
    exit 1
  fi

  tar -xzf "${latest}" -C "${tmp_dir}"
  [[ -d "${tmp_dir}/data" ]]
  [[ -f "${tmp_dir}/orion_config.json" ]]

  python3 - <<'PY' "${tmp_dir}/orion_config.json"
import json, sys
p = sys.argv[1]
with open(p, "r", encoding="utf-8") as f:
    data = json.load(f)
assert isinstance(data, dict), "orion_config.json must be an object"
assert "models" in data and isinstance(data["models"], dict), "models missing in config"
PY

  echo "[${ts}] backup_verify:ok"
  echo
} >> "${LOG_FILE}" 2>&1

details="$(printf '{"ts":"%s","archive":"%s"}' "${ts}" "${latest}")"
"${NOTIFY}" "info" "backup_verify_ok" "orion backup verify completed" "${details}" >/dev/null 2>&1 || true
