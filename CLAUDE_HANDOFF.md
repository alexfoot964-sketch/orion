# Orion Handoff (Codex -> Claude)

## Coordination runtime (2026-04-08 17:20 EDT)

- `orion_config.json` est aligné sur les modèles présents localement:
  - `general/reasoning/creative/code/agent` -> `qwen2.5:14b`
  - `fast/conversational/lightweight` -> `llama3.2:3b`
  - `vision` reste `llava-phi3:latest` (optionnel, absent actuellement)
- `ollama list` actuel:
  - `qwen2.5:14b`
  - `llama3.2:3b`
- Deux pulls parallèles `ollama pull qwen2.5:7b` étaient lancés et bloqués (aucune progression I/O locale). Ils ont été arrêtés pour libérer CPU/RAM.
- Merci de ne pas relancer de pull `qwen2.5:7b` tant que la config reste sur `qwen2.5:14b`.
- Validation rapide demandée après toute modif runtime:
  - `curl -sS 'http://127.0.0.1:8000/ready?deep=true' | jq`
  - `curl -sS 'http://127.0.0.1:8000/health' | jq`
  - `venv/bin/python -m pytest tests/ -q`

## Runtime status (2026-04-02)

- Service: `orion.service` (user systemd), mode `production`.
- Security posture:
  - `ORION_KEY` enabled.
  - `ORION_SUPERVISOR_KEY` enabled (dedicated approval key).
  - `ORION_REQUIRE_APPROVAL=true` for sensitive actions.
  - Sensitive action budget enabled (`ORION_SENSITIVE_ACTIONS_PER_HOUR`).
- Timers enabled:
  - `orion-healthcheck.timer`
  - `orion-smoke.timer`
  - `orion-key-rotate.timer`
  - `orion-backup.timer`
  - `orion-backup-verify.timer`

## What is implemented

1. Supervision policy and approval gate
- `/supervision/policy`
- `/supervision/approvals`
- `/supervision/approvals/request`
- `/supervision/approvals/{id}/approve`
- `/supervision/approvals/{id}/deny`
- Sensitive endpoints require `X-Orion-Approval` when policy is enabled.

2. Observability
- JSON metrics: `/ops/metrics`
- Prometheus format: `/ops/metrics/prometheus`
- Alerts log endpoint: `/ops/alerts` (key-protected)

3. Alerting and ops automation
- Watchdog task in app scheduler (`supervision_watchdog`).
- Shell ops notifier: `scripts/ops_notify.sh`.
- Health/smoke/key-rotate scripts emit alerts on failures.

4. Backup/restore
- Manual backup: `scripts/backup_state.sh`
- Manual restore: `scripts/restore_state.sh <archive>`
- Automated backup: `orion-backup.timer` + `scripts/ops_backup.sh`
- Automated restore drill: `orion-backup-verify.timer` + `scripts/ops_backup_verify.sh`

5. Agent recovery policy
- Boot recovery hook for agent tasks.
- Controlled by `ORION_AGENT_RESUME_ON_BOOT` (default `false`).

6. Agent autonomy hardening
- Task budgets: duration, total executed steps, replans.
- Strict step verification (deterministic checks for RUN/WRITE/READ/TOOL).
- Done criteria support (`done_criteria`) with final verification.
- Unsafe agent tools blocked by default (`ORION_AGENT_ALLOW_UNSAFE_TOOLS=false`).

7. UI integration (Outils)
- Vision workflow (`/vision`) with image upload.
- Desktop workflow (`/desktop/*`) for screenshot/analyze/click/move/scroll/type.
- Agent tools list (`/agent/tools`) exposed in UI.

## Sensitive actions guarded by approval

- `run_shell` (`/run`)
- `file_write` (`/files/write`)
- `desktop_click` (`/desktop/click`)
- `desktop_type` (`/desktop/type`)
- `scheduler_run` (`/scheduler/run/{task}`)
- `agent_run` (`/agent/run`)
- `agent_stop` (`/agent/{task_id}` delete)

## Quick verification commands

```bash
./scripts/status.sh
./scripts/smoke_test.sh
./scripts/release_gate.sh
./venv/bin/pytest -q
./venv/bin/pyright
```

## Important files

- Main app: `orion.py`
- Ops docs: `OPERATIONS.md`
- Environment: `.env`, `.env.example`
- Systemd installer: `install_service.sh`
- Tests: `tests/test_runtime_security.py`

## Known follow-up opportunities

- Alert payload normalization in legacy alert rows (`data/ops/alerts.jsonl`) can be cleaned.
- Consider adding explicit supervisor role separation at endpoint-level (beyond key split).
- Consider long-term persistence migration from JSONL to SQLite/Postgres for audit queries.
