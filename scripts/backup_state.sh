#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKUP_DIR="${ROOT}/data/backups"
STAMP="$(date +%Y%m%d_%H%M%S)"
OUT="${1:-${BACKUP_DIR}/orion_state_${STAMP}.tar.gz}"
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
echo "backup_created=${OUT}"
