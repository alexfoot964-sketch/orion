#!/usr/bin/env bash
set -euo pipefail

UNIT="${ORION_UNIT:-orion.service}"

echo "[orion] stop ${UNIT}"
systemctl --user stop "${UNIT}" || true
systemctl --user reset-failed "${UNIT}" || true

echo
systemctl --user --no-pager status "${UNIT}" | sed -n '1,20p' || true
