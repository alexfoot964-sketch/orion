#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKUP_DIR="${ROOT}/data/backups"
STAMP="$(date +%Y%m%d_%H%M%S)"
OUT="${1:-${BACKUP_DIR}/orion_state_${STAMP}.tar.gz}"
KEEP_COUNT="${ORION_BACKUP_KEEP_COUNT:-30}"
if [[ "${OUT}" != /* ]]; then
  OUT="${ROOT}/${OUT}"
fi

mkdir -p "${BACKUP_DIR}"
mkdir -p "$(dirname "${OUT}")"

tmp_list="$(mktemp)"
tmp_out="$(mktemp /tmp/orion_state_${STAMP}_XXXXXX.tar.gz)"
trap 'rm -f "${tmp_list}" "${tmp_out}"' EXIT

{
  echo "data"
  echo "orion_config.json"
  [ -f ".env" ] && echo ".env"
  [ -f ".env.example" ] && echo ".env.example"
} > "${tmp_list}"

(cd "${ROOT}" && tar -czf "${tmp_out}" \
  --exclude='data/backups' \
  --exclude='data/backups/*' \
  -T "${tmp_list}")
mv -f "${tmp_out}" "${OUT}"
chmod 600 "${OUT}" || true

# Rétention: conserver seulement les N backups les plus récents dans BACKUP_DIR.
if [[ "${KEEP_COUNT}" =~ ^[0-9]+$ ]] && [[ "${KEEP_COUNT}" -gt 0 ]]; then
  mapfile -t _all_backups < <(ls -1t "${BACKUP_DIR}"/orion_state_*.tar.gz 2>/dev/null || true)
  if (( ${#_all_backups[@]} > KEEP_COUNT )); then
    for old in "${_all_backups[@]:KEEP_COUNT}"; do
      rm -f "${old}" || true
    done
  fi
fi

echo "backup_created=${OUT}"
