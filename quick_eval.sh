#!/usr/bin/env bash
set -e

CORE="llama3.2:3b"
CAND="mistral:latest"
OUT="$HOME/Orion/data/journal/model_eval.txt"
mkdir -p "$(dirname "$OUT")"

PROMPTS=(
"Réponds en 1 phrase sans salutation: décris Orion unificateur d'IA."
"Donne 3 critères d'intégration d'un modèle open-source (court)."
"Résume en 2 lignes l'état actuel d'Orion et la prochaine action."
"Propose 2 options quand l'utilisateur hésite, sans blabla."
"Différence Orion (personnel) vs Cortex (public) en 1 phrase."
"Checklist courte pour vérifier Ollama + modèles + API."
"Plan 3 étapes: rendre Orion plus fiable."
"Réponds court: éviter de tourner en rond sur des patchs?"
"Exemple de table décision modèles en 4 lignes."
"Écris une décision: intégrer/rejeter un modèle, format court."
)

echo "===== EVAL ORION =====" | tee "$OUT"
echo "CORE=$CORE" | tee -a "$OUT"
echo "CAND=$CAND" | tee -a "$OUT"
echo "DATE=$(date)" | tee -a "$OUT"
echo | tee -a "$OUT"

for p in "${PROMPTS[@]}"; do
  echo "---- PROMPT: $p" | tee -a "$OUT"
  echo "[CORE]" | tee -a "$OUT"
  curl -s http://127.0.0.1:11434/api/generate \
    -H "Content-Type: application/json" \
    -d "{\"model\":\"$CORE\",\"prompt\":\"$p\",\"stream\":false}" \
    | python -c "import sys,json; print(json.load(sys.stdin).get('response','').strip())" \
    | tee -a "$OUT"
  echo "[CAND]" | tee -a "$OUT"
  curl -s http://127.0.0.1:11434/api/generate \
    -H "Content-Type: application/json" \
    -d "{\"model\":\"$CAND\",\"prompt\":\"$p\",\"stream\":false}" \
    | python -c "import sys,json; print(json.load(sys.stdin).get('response','').strip())" \
    | tee -a "$OUT"
  echo | tee -a "$OUT"
done

echo "OK: log -> $OUT"
tail -n 30 "$OUT"
