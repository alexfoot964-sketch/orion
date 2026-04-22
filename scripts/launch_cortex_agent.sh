#!/usr/bin/env bash
# ── Lance l'agent Orion pour créer Cortex ─────────────────────────────────────
# Cortex = version publique d'Orion (multi-utilisateurs, auth OAuth, UI propre)
#
# Usage:
#   ./scripts/launch_cortex_agent.sh
#   Puis suivre la progression : GET /agent/<id>/stream

set -euo pipefail

API="http://127.0.0.1:8000"
KEY="${ORION_KEY:-$(grep '^ORION_KEY=' "$(dirname "$0")/../.env" | cut -d= -f2)}"

GOAL="Crée le projet Cortex dans ~/Cortex. Cortex est la version publique d'Orion : \
un orchestrateur IA multi-utilisateurs basé sur FastAPI + Ollama. \
Étapes attendues : \
1. Créer ~/Cortex avec structure (app/, static/, data/, tests/) \
2. Créer app/main.py (FastAPI minimal, /health, /chat POST, CORS) \
3. Créer app/router.py (routage multi-modèles simplifié depuis orion_config.json) \
4. Créer app/auth.py (API key par utilisateur, UUID, stockage JSON simple) \
5. Créer requirements.txt (fastapi, uvicorn, httpx, pydantic) \
6. Créer static/index.html (UI minimaliste chat) \
7. Créer README.md (install, config, usage) \
8. Initialiser git (git init, premier commit) \
9. Vérifier que app/main.py est valide Python (python3 -c 'import ast; ast.parse(open(\"app/main.py\").read())')"

DONE_CRITERIA='["~/Cortex/app/main.py existe et est valide Python","~/Cortex/requirements.txt existe","~/Cortex/static/index.html existe","git log dans ~/Cortex retourne au moins 1 commit"]'

echo "=== Lance agent Cortex ==="
RESP=$(curl -s -X POST "$API/agent/run" \
  -H "Content-Type: application/json" \
  -H "X-Orion-Key: $KEY" \
  -d "{
    \"goal\": $(echo "$GOAL" | python3 -c 'import json,sys; print(json.dumps(sys.stdin.read()))'),
    \"max_retries\": 5,
    \"max_duration_sec\": 3600,
    \"max_steps_total\": 200,
    \"max_replans\": 10,
    \"done_criteria\": $DONE_CRITERIA
  }")

TASK_ID=$(echo "$RESP" | python3 -c "import json,sys; print(json.load(sys.stdin)['id'])" 2>/dev/null || echo "")

if [ -z "$TASK_ID" ]; then
  echo "ERREUR: impossible de lancer l'agent"
  echo "$RESP" | python3 -m json.tool
  exit 1
fi

echo "Task ID : $TASK_ID"
echo ""
echo "Suivre en temps réel :"
echo "  curl -sN $API/agent/$TASK_ID/stream"
echo ""
echo "Status :"
echo "  curl -s $API/agent/$TASK_ID | python3 -m json.tool"
echo ""
echo "Liste des tâches :"
echo "  curl -s $API/agent/list/all | python3 -m json.tool"
