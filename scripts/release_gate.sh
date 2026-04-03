#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT}"

STRICT="${1:-}"
BACKUP_LOG="${ROOT}/data/ops/backup_verify.log"

ok() { printf "\033[32m[OK]\033[0m %s\n" "$*"; }
warn() { printf "\033[33m[WARN]\033[0m %s\n" "$*"; }
err() { printf "\033[31m[ERR]\033[0m %s\n" "$*"; }

fail_count=0

run_check() {
  local label="$1"; shift
  if "$@"; then
    ok "${label}"
  else
    err "${label}"
    fail_count=$((fail_count + 1))
  fi
}

echo "== Orion release gate =="

run_check "pyright clean" venv/bin/pyright
run_check "pytest suite green" venv/bin/python -m pytest -q

if [[ -x "${ROOT}/scripts/smoke_test.sh" ]]; then
  run_check "smoke test green" "${ROOT}/scripts/smoke_test.sh"
else
  warn "smoke_test.sh absent"
fi

if [[ -f "${ROOT}/.github/workflows/ci.yml" ]]; then
  ok "GitHub CI workflow present"
else
  err "GitHub CI workflow missing"
  fail_count=$((fail_count + 1))
fi

if git remote -v | grep -q .; then
  ok "git remote configured"
else
  err "no git remote configured (cannot validate remote CI runs)"
  fail_count=$((fail_count + 1))
fi

if systemctl --user list-timers --all | rg -q "orion-backup-verify.timer"; then
  ok "backup verify timer installed"
else
  err "backup verify timer not installed"
  fail_count=$((fail_count + 1))
fi

if [[ -f "${BACKUP_LOG}" ]]; then
  status="$(python3 - <<'PY' "${BACKUP_LOG}"
import re, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

p = Path(sys.argv[1])
txt = p.read_text(encoding="utf-8", errors="replace").splitlines()
days = set()
for line in txt:
    if "backup_verify:ok" not in line:
        continue
    m = re.search(r"\[(.*?)\]", line)
    if not m:
        continue
    raw = m.group(1)
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        continue
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    days.add(dt.astimezone(timezone.utc).date())

today = datetime.now(timezone.utc).date()
window = {today - timedelta(days=i) for i in range(7)}
print("ok" if window.issubset(days) else "missing")
PY
)"
  if [[ "${status}" == "ok" ]]; then
    ok "backup verify green for 7 consecutive days"
  else
    err "backup verify 7-day window not yet complete"
    fail_count=$((fail_count + 1))
  fi
else
  err "backup verify log missing (${BACKUP_LOG})"
  fail_count=$((fail_count + 1))
fi

if [[ "${fail_count}" -eq 0 ]]; then
  ok "release gate passed"
  exit 0
fi

if [[ "${STRICT}" == "--non-strict" ]]; then
  warn "release gate failed with ${fail_count} issue(s) (non-strict mode)"
  exit 0
fi

err "release gate failed with ${fail_count} issue(s)"
exit 1
