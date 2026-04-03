# Orion Feature Matrix

Last update: 2026-04-02

This matrix tracks feature completion across backend, UI, ops, and tests.

## Core Runtime

| Feature | Backend | UI | Ops | Tests | Status |
|---|---|---|---|---|---|
| Chat (`/chat`, `/chat/stream`) | Yes | Yes | Yes | Yes | Integrated |
| Model routing + dynamic weights | Yes | Partial (visualization only) | Yes | Yes | Integrated |
| Semantic memory search | Yes | Yes | Yes | Yes | Integrated |
| Session/profile/prefs memory | Yes | Yes | Yes | Partial | Integrated |
| Vision (`/vision`) | Yes | Yes (workflow in Outils) | N/A | Partial | Integrated |
| Desktop automation (`/desktop/*`) | Yes | Yes (workflow in Outils) | N/A | Partial | Integrated |

## Agent & Planning

| Feature | Backend | UI | Ops | Tests | Status |
|---|---|---|---|---|---|
| Agent tasks (`/agent/run`, list, stop) | Yes | Yes | Yes | Yes | Integrated |
| Agent SSE stream (`/agent/{id}/stream`) | Yes | Yes | N/A | Yes | Integrated |
| Tool registry (`/agent/tools`) | Yes | Yes (visible in Outils) | N/A | Partial | Integrated |
| Goals CRUD/link/notes (`/goals/*`) | Yes | Yes | N/A | Yes | Integrated |
| NLP scheduler (`/schedule/nlp`) | Yes | Yes | Yes | Yes | Integrated |

## Supervision & Security

| Feature | Backend | UI | Ops | Tests | Status |
|---|---|---|---|---|---|
| Approval policy (`/supervision/policy`) | Yes | Yes | Yes | Yes | Integrated |
| Approval queue + decisions (`/supervision/approvals*`) | Yes | Yes | Yes | Yes | Integrated |
| Sensitive auth (`X-Orion-Key`) | Yes | Yes | Yes | Yes | Integrated |
| Supervisor key split (`X-Supervisor-Key`) | Yes | Yes | Yes | Yes | Integrated |
| Kill switch | Yes | Yes | Yes | Yes | Integrated |

## Observability & Operations

| Feature | Backend | UI | Ops | Tests | Status |
|---|---|---|---|---|---|
| Runtime metrics (`/ops/metrics`) | Yes | Yes | Yes | Yes | Integrated |
| Prometheus metrics | Yes | Yes (health ops card) | Yes | Yes | Integrated |
| Error log (`/ops/errors`) | Yes | Yes | Yes | Yes | Integrated |
| Alerts log (`/ops/alerts`) | Yes | Yes | Yes | Partial | Integrated |
| Backup creation | Yes | No | Yes (timer) | Yes | Integrated |
| Backup retention (`ORION_BACKUP_KEEP_COUNT`) | Yes | No | Yes | Yes | Integrated |
| Backup verify restore drill | Yes | No | Yes (timer) | Yes | Integrated |

## Known Gaps (still not fully integrated)

1. Increase tests coverage for Vision/Desktop/tools UI and alerts edge-cases.
2. Keep feature docs synchronized with runtime behavior and env flags.
3. Validate restore drill for at least 7 consecutive days in production.

## Done Criteria for “Orion Complete”

1. Zero failing tests in default suite and periodic integration pass.
2. Backup + restore drill green for at least 7 consecutive days.
3. All “Partial” rows above moved to “Integrated” or intentionally de-scoped.
4. CI running on remote Git provider for every push/PR.

Operational gate command:

- `./scripts/release_gate.sh`
