#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ROOT}/.env"
UNIT="${ORION_UNIT:-orion.service}"
SILENT=0

if [ "${1:-}" = "--silent" ]; then
  SILENT=1
fi

if [ ! -f "${ENV_FILE}" ]; then
  cp "${ROOT}/.env.example" "${ENV_FILE}"
fi

NEW_KEY="$(python3 - <<'PY'
import secrets
print(secrets.token_hex(32))
PY
)"

python3 - <<'PY' "${ENV_FILE}" "${NEW_KEY}"
from pathlib import Path
import sys

env_path = Path(sys.argv[1])
new_key = sys.argv[2]
lines = env_path.read_text(encoding="utf-8").splitlines()
updated = []
found_key = False
found_mode = False

for line in lines:
    if line.startswith("ORION_KEY="):
        updated.append(f"ORION_KEY={new_key}")
        found_key = True
    elif line.startswith("ORION_MODE="):
        updated.append("ORION_MODE=production")
        found_mode = True
    else:
        updated.append(line)

if not found_mode:
    updated.append("ORION_MODE=production")
if not found_key:
    updated.append(f"ORION_KEY={new_key}")

env_path.write_text("\n".join(updated).rstrip() + "\n", encoding="utf-8")
PY

chmod 600 "${ENV_FILE}"

systemctl --user daemon-reload
systemctl --user restart "${UNIT}"
sleep 1
systemctl --user --no-pager status "${UNIT}" | sed -n '1,20p'

if [ "${SILENT}" -eq 0 ]; then
  echo
  echo "ORION_KEY rotation terminée."
  echo "Nouvelle clé:"
  echo "${NEW_KEY}"
else
  echo
  echo "ORION_KEY rotation terminée (mode silencieux)."
fi
