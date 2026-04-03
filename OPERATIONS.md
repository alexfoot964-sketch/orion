# Orion Operations

See also:

- `FEATURE_MATRIX.md` for feature-by-feature integration status.

## Service lifecycle

```bash
./scripts/run.sh
./scripts/status.sh
./scripts/stop.sh
```

## Smoke test

```bash
./scripts/smoke_test.sh
```

## Release gate

Use this to verify local quality + ops readiness in one command:

```bash
./scripts/release_gate.sh
```

Optional non-blocking mode:

```bash
./scripts/release_gate.sh --non-strict
```

## Rotate ORION_KEY

```bash
./scripts/rotate_key.sh
```

The script updates `.env`, enforces `ORION_MODE=production`, restarts `orion.service`, and prints the new key.

## Rotate ORION_SUPERVISOR_KEY

```bash
./scripts/rotate_supervisor_key.sh
```

Use this to rotate the dedicated supervisor approval key without changing `ORION_KEY`.

## Direct checks

```bash
curl -sS http://127.0.0.1:8000/live
curl -sS "http://127.0.0.1:8000/ready?deep=true"
curl -sS http://127.0.0.1:8000/health
curl -sS http://127.0.0.1:8000/ops/metrics
curl -sS http://127.0.0.1:8000/ops/metrics/prometheus
curl -sS http://127.0.0.1:8000/supervision/policy
curl -sS http://127.0.0.1:8000/ops/routing_scores
curl -sS http://127.0.0.1:8000/memory/sessions/jsonl
```

`/ops/routing_scores` exposes both feedback scores and dynamic routing weights
persisted in `data/ops/routing_weights.json`.

## Automated timers

Install/update units and timers:

```bash
./install_service.sh
```

Check timers:

```bash
systemctl --user list-timers --all | rg "orion-(healthcheck|smoke|key-rotate|backup|backup-verify)"
```

Generated logs:

- `data/ops/healthcheck.log`
- `data/ops/smoke.log`
- `data/ops/key_rotation.log`
- `data/ops/backup.log`
- `data/ops/backup_verify.log`
- `data/ops/alerts.jsonl`

Auto key rotation is disabled by default.
Set `ORION_AUTO_ROTATE_KEY=true` in `.env` to enable weekly rotation.

## Semantic memory startup

Default production behavior in `.env`:

- `ORION_SEMANTIC_PREWARM=true` (loads encoder in background at startup)
- `ORION_SEMANTIC_LOCAL_ONLY=true` (no remote model fetch at runtime)
- `ORION_SEMANTIC_SEARCH_TIMEOUT_MS=1500` (caps semantic context lookup time in `/chat`)
- `HF_HUB_OFFLINE=1` and `TRANSFORMERS_OFFLINE=1` (enforce offline behavior)

If the local model cache is missing, semantic memory degrades gracefully.

## Agent autonomy guardrails

The agent loop is now budgeted and verified by default:

- `ORION_AGENT_MAX_DURATION_SEC` (task wall-clock budget)
- `ORION_AGENT_MAX_STEPS_TOTAL` (max executed steps)
- `ORION_AGENT_MAX_REPLANS` (max replanning loops)
- `ORION_AGENT_ALLOW_UNSAFE_TOOLS` (default `false`; blocks non-safe tools)

`/agent/run` accepts per-task overrides:

- `done_criteria[]`
- `max_duration_sec`
- `max_steps_total`
- `max_replans`

## Supervision approvals

When `ORION_REQUIRE_APPROVAL=true`, sensitive actions require an approval token (`X-Orion-Approval`).

Example flow:

```bash
# 1) create approval request
curl -sS -X POST http://127.0.0.1:8000/supervision/approvals/request \
  -H "Content-Type: application/json" \
  -H "X-Orion-Key: $ORION_KEY" \
  -d '{"action":"run_shell","payload":{"cmd":"pwd","timeout":30,"workdir":"/home/alex/Orion"}}'

# 2) approve
# - if /supervision/policy.supervisor_key_mode == "dedicated": use ORION_SUPERVISOR_KEY
# - if mode == "orion_fallback": ORION_KEY is accepted as supervisor key
curl -sS -X POST http://127.0.0.1:8000/supervision/approvals/<ID>/approve \
  -H "Content-Type: application/json" \
  -H "X-Supervisor-Key: $ORION_SUPERVISOR_KEY" \
  -d '{"note":"approved"}'
```

## Backup / restore

Manual backup:

```bash
./scripts/backup_state.sh
```

Manual backup verification (restore drill):

```bash
./scripts/ops_backup_verify.sh
```

Backup retention:

- `ORION_BACKUP_KEEP_COUNT` (default `30`) controls how many `orion_state_*.tar.gz`
  archives are kept in `data/backups/`.

Manual restore:

```bash
./scripts/restore_state.sh /home/alex/Orion/data/backups/orion_state_YYYYmmdd_HHMMSS.tar.gz
```
