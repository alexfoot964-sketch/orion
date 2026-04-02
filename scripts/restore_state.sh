#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ARCHIVE="${1:-}"

if [ -z "${ARCHIVE}" ]; then
  echo "usage: $0 /path/to/orion_state_YYYYmmdd_HHMMSS.tar.gz" >&2
  exit 1
fi
if [ ! -f "${ARCHIVE}" ]; then
  echo "archive not found: ${ARCHIVE}" >&2
  exit 1
fi

tar -xzf "${ARCHIVE}" -C "${ROOT}"
echo "restore_done=${ARCHIVE}"
