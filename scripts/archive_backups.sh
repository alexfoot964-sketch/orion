#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEST="${ROOT}/_graveyard/backups_$(date +%Y%m%d_%H%M%S)"

shopt -s nullglob
files=("${ROOT}"/orion.py.bak*)

if [ "${#files[@]}" -eq 0 ]; then
  echo "[archive] aucun backup orion.py.bak* à déplacer"
  exit 0
fi

mkdir -p "${DEST}"
mv "${files[@]}" "${DEST}/"

echo "[archive] déplacé ${#files[@]} fichier(s) vers ${DEST}"
