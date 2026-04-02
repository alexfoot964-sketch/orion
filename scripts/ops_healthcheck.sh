#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BASE="${ORION_BASE_URL:-http://127.0.0.1:8000}"
OPS_DIR="${ROOT}/data/ops"
LOG_FILE="${OPS_DIR}/healthcheck.log"
NOTIFY="${ROOT}/scripts/ops_notify.sh"

mkdir -p "${OPS_DIR}"
chmod 700 "${OPS_DIR}" || true

ts="$(date -Is)"

on_err() {
  details="$(printf '{"ts":"%s"}' "${ts}")"
  "${NOTIFY}" "high" "healthcheck_failed" "orion healthcheck failed" "${details}" >/dev/null 2>&1 || true
}
trap on_err ERR

{
  echo "[${ts}] healthcheck:start"
  echo "service_active=$(systemctl --user is-active orion.service || true)"

  live="$(curl -fsS --max-time 10 "${BASE}/live")"
  ready="$(curl -fsS --max-time 20 "${BASE}/ready?deep=true")"
  metrics="$(curl -fsS --max-time 10 "${BASE}/ops/metrics")"

  echo "live=${live}"
  echo "ready=${ready}"
  echo "metrics=${metrics}"

  python3 - <<'PY' "${ready}" "${live}"
import json, sys
ready = json.loads(sys.argv[1])
live = json.loads(sys.argv[2])
assert ready.get("ready") is True, ready
assert live.get("alive") is True, live
PY

  python3 - <<'PY' "${metrics}" "${NOTIFY}" "${ts}"
import json, subprocess, sys
metrics = json.loads(sys.argv[1])
notify = sys.argv[2]
ts = sys.argv[3]
if int(metrics.get("errors_total", 0)) > 0:
    details = json.dumps({"errors_total": metrics.get("errors_total", 0), "ts": ts})
    subprocess.run([notify, "medium", "runtime_errors_detected", "errors_total > 0 in metrics", details], check=False)
PY

  if [ -f "${ROOT}/data/errors/security.jsonl" ]; then
    echo "security_tail:"
    tail -n 5 "${ROOT}/data/errors/security.jsonl" || true
  fi

  echo "[${ts}] healthcheck:ok"
  echo
} >> "${LOG_FILE}" 2>&1
