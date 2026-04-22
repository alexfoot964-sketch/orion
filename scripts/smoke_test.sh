#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BASE="${ORION_BASE_URL:-http://127.0.0.1:8000}"
SID="smoke_$(date +%s)"

if [ -f "${ROOT}/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  source "${ROOT}/.env"
  set +a
fi

tmp_body="$(mktemp)"
trap 'rm -f "${tmp_body}"' EXIT

http_get() {
  local path="$1" expected="${2:-200}"
  local code
  code="$(curl -sS --max-time 15 -o "${tmp_body}" -w "%{http_code}" "${BASE}${path}")"
  local body
  body="$(cat "${tmp_body}")"
  echo "GET ${path} -> ${code}"
  echo "${body}"
  if [ "${code}" != "${expected}" ]; then
    echo "ERROR: expected HTTP ${expected}, got ${code} on ${path}" >&2
    exit 1
  fi
}

http_post() {
  local path="$1" payload="$2" expected="${3:-200}" key="${4:-}" timeout="${5:-30}" approval="${6:-}"
  local code
  if [ -n "${key}" ]; then
    if [ -n "${approval}" ]; then
      code="$(curl -sS --max-time "${timeout}" -o "${tmp_body}" -w "%{http_code}" \
        -X POST "${BASE}${path}" \
        -H "Content-Type: application/json" \
        -H "X-Orion-Key: ${key}" \
        -H "X-Orion-Approval: ${approval}" \
        -d "${payload}")"
    else
      code="$(curl -sS --max-time "${timeout}" -o "${tmp_body}" -w "%{http_code}" \
        -X POST "${BASE}${path}" \
        -H "Content-Type: application/json" \
        -H "X-Orion-Key: ${key}" \
        -d "${payload}")"
    fi
  else
    code="$(curl -sS --max-time "${timeout}" -o "${tmp_body}" -w "%{http_code}" \
      -X POST "${BASE}${path}" \
      -H "Content-Type: application/json" \
      -d "${payload}")"
  fi
  local body
  body="$(cat "${tmp_body}")"
  echo "POST ${path} -> ${code}"
  echo "${body}"
  if [ "${code}" != "${expected}" ]; then
    echo "ERROR: expected HTTP ${expected}, got ${code} on ${path}" >&2
    exit 1
  fi
}

detect_chat_endpoint() {
  local openapi
  openapi="$(curl -fsS --max-time 10 "${BASE}/openapi.json" || echo '{}')"
  python3 - <<'PY' "${openapi}"
import json, sys
try:
    data = json.loads(sys.argv[1])
except Exception:
    data = {}
paths = set((data.get("paths") or {}).keys())
if "/execute" in paths:
    print("/execute")
elif "/chat" in paths:
    print("/chat")
else:
    print("")
PY
}

echo "== 1) LIVE =="
http_get "/live" "200"
python3 - <<'PY' "${tmp_body}"
import json, sys
data = json.loads(open(sys.argv[1], encoding="utf-8").read())
assert data.get("alive") is True
PY
echo

echo "== 2) ROOT -> UI redirect =="
root_code="$(curl -sS --max-time 15 -o /dev/null -w "%{http_code}" "${BASE}/")"
root_redirect="$(curl -sS --max-time 15 -o /dev/null -w "%{redirect_url}" "${BASE}/")"
echo "GET / -> ${root_code} (${root_redirect})"
if [ "${root_code}" != "307" ]; then
  echo "ERROR: expected HTTP 307 on /, got ${root_code}" >&2
  exit 1
fi
if [ "${root_redirect}" != "${BASE}/ui" ]; then
  echo "ERROR: expected redirect to ${BASE}/ui, got ${root_redirect}" >&2
  exit 1
fi
echo

echo "== 3) READY deep =="
http_get "/ready?deep=true" "200"
python3 - <<'PY' "${tmp_body}"
import json, sys
data = json.loads(open(sys.argv[1], encoding="utf-8").read())
assert data.get("ready") is True, data
PY
echo

echo "== 4) CHAT =="
CHAT_ENDPOINT="$(detect_chat_endpoint)"
if [ -z "${CHAT_ENDPOINT}" ]; then
  echo "ERROR: aucun endpoint chat détecté (/execute ou /chat)" >&2
  exit 1
fi
if [ "${CHAT_ENDPOINT}" = "/execute" ]; then
  CHAT_PAYLOAD="{\"session_id\":\"${SID}\",\"prompt\":\"réponds en trois mots\",\"mode\":\"chat\"}"
else
  CHAT_PAYLOAD="{\"session_id\":\"${SID}\",\"prompt\":\"réponds en trois mots\"}"
fi

if [ -n "${ORION_KEY:-}" ]; then
  http_post "${CHAT_ENDPOINT}" "${CHAT_PAYLOAD}" "200" "${ORION_KEY}" "120"
  python3 - <<'PY' "${tmp_body}"
import json, sys
data = json.loads(open(sys.argv[1], encoding="utf-8").read())
assert isinstance(data.get("reply", ""), str) and data["reply"].strip()
PY
else
  chat_code="$(curl -sS --max-time 120 -o "${tmp_body}" -w "%{http_code}" \
    -X POST "${BASE}${CHAT_ENDPOINT}" \
    -H "Content-Type: application/json" \
    -d "${CHAT_PAYLOAD}")"
  chat_body="$(cat "${tmp_body}")"
  echo "POST ${CHAT_ENDPOINT} -> ${chat_code}"
  echo "${chat_body}"
  if [ "${chat_code}" = "200" ]; then
    python3 - <<'PY' "${tmp_body}"
import json, sys
data = json.loads(open(sys.argv[1], encoding="utf-8").read())
assert isinstance(data.get("reply", ""), str) and data["reply"].strip()
PY
  elif [ "${chat_code}" = "401" ]; then
    echo "INFO: endpoint chat protégé (401) et ORION_KEY absente -> comportement attendu"
  else
    echo "ERROR: expected HTTP 200 ou 401, got ${chat_code} on ${CHAT_ENDPOINT}" >&2
    exit 1
  fi
fi
echo

echo "== 5) /run sans clé (doit refuser) =="
http_post "/run" "{\"cmd\":\"pwd\"}" "401"
echo

if [ -n "${ORION_KEY:-}" ]; then
  echo "== 6) /run avec clé (doit passer) =="
  approval_id=""
  policy_json="$(curl -fsS --max-time 10 "${BASE}/supervision/policy" || echo '{}')"
  require_approval="$(python3 - <<'PY' "${policy_json}"
import json, sys
try:
    d = json.loads(sys.argv[1])
except Exception:
    d = {}
print("1" if d.get("require_approval") else "0")
PY
)"
  if [ "${require_approval}" = "1" ]; then
    supervisor_mode="$(python3 - <<'PY' "${policy_json}"
import json, sys
try:
    d = json.loads(sys.argv[1])
except Exception:
    d = {}
print(d.get("supervisor_key_mode", "orion_fallback"))
PY
)"
    if [ "${supervisor_mode}" = "dedicated" ]; then
      sup_key="${ORION_SUPERVISOR_KEY:-}"
      if [ -z "${sup_key}" ]; then
        echo "ERROR: supervision policy=dedicated mais ORION_SUPERVISOR_KEY absent dans l'environnement du smoke test" >&2
        exit 1
      fi
    else
      sup_key="${ORION_KEY:-}"
    fi
    req_payload='{"action":"run_shell","payload":{"cmd":"pwd","timeout":30,"workdir":"'"${ROOT}"'"},"summary":"smoke /run pwd"}'
    req_code="$(curl -sS --max-time 15 -o "${tmp_body}" -w "%{http_code}" \
      -X POST "${BASE}/supervision/approvals/request" \
      -H "Content-Type: application/json" \
      -H "X-Orion-Key: ${ORION_KEY}" \
      -d "${req_payload}")"
    if [ "${req_code}" != "200" ]; then
      echo "ERROR: approval request failed (HTTP ${req_code})" >&2
      cat "${tmp_body}" >&2
      exit 1
    fi
    approval_id="$(python3 - <<'PY' "${tmp_body}"
import json, sys
d = json.loads(open(sys.argv[1], encoding="utf-8").read())
print(d.get("approval_id",""))
PY
)"
    if [ -z "${approval_id}" ]; then
      echo "ERROR: approval_id absent" >&2
      cat "${tmp_body}" >&2
      exit 1
    fi
    appr_code="$(curl -sS --max-time 15 -o "${tmp_body}" -w "%{http_code}" \
      -X POST "${BASE}/supervision/approvals/${approval_id}/approve" \
      -H "Content-Type: application/json" \
      -H "X-Supervisor-Key: ${sup_key}" \
      -d '{"note":"smoke automation"}')"
    if [ "${appr_code}" != "200" ]; then
      echo "ERROR: approval decision failed (HTTP ${appr_code})" >&2
      cat "${tmp_body}" >&2
      exit 1
    fi
  fi
  http_post "/run" "{\"cmd\":\"pwd\"}" "200" "${ORION_KEY}" "30" "${approval_id}"
  python3 - <<'PY' "${tmp_body}"
import json, sys
data = json.loads(open(sys.argv[1], encoding="utf-8").read())
assert data.get("ok") is True
PY
  echo
else
  echo "== 6) clé absente: test /run authentifié ignoré =="
  echo
fi

echo "== 7) METRICS =="
http_get "/ops/metrics" "200"
echo

echo "OK: smoke tests terminés (SID=${SID})"
