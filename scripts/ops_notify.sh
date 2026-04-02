#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OPS_DIR="${ROOT}/data/ops"
ALERT_LOG="${OPS_DIR}/alerts.jsonl"
ENV_FILE="${ROOT}/.env"

severity="${1:-info}"
event="${2:-event}"
message="${3:-}"
details="${4:-{}}"

mkdir -p "${OPS_DIR}"
chmod 700 "${OPS_DIR}" || true
touch "${ALERT_LOG}"

if [ -f "${ENV_FILE}" ]; then
  set -a
  # shellcheck disable=SC1091
  source "${ENV_FILE}"
  set +a
fi

python3 - <<'PY' "${ALERT_LOG}" "${severity}" "${event}" "${message}" "${details}"
import json, sys
from datetime import datetime, timezone
from pathlib import Path

log = Path(sys.argv[1])
severity = sys.argv[2]
event = sys.argv[3]
message = sys.argv[4]
details_raw = sys.argv[5]

try:
    details = json.loads(details_raw)
except Exception:
    try:
        details = json.loads(details_raw.replace('\\"', '"'))
    except Exception:
        details = {"raw": details_raw}

rec = {
    "timestamp": datetime.now(timezone.utc).isoformat(),
    "severity": severity,
    "event": event,
    "message": message,
    "details": details,
}
with log.open("a", encoding="utf-8") as f:
    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
print(json.dumps(rec, ensure_ascii=False))
PY

if [ -n "${ORION_ALERT_WEBHOOK:-}" ]; then
  curl -fsS --max-time 8 \
    -X POST "${ORION_ALERT_WEBHOOK}" \
    -H "Content-Type: application/json" \
    -d "{\"severity\":\"${severity}\",\"event\":\"${event}\",\"message\":\"${message}\"}" >/dev/null || true
fi
