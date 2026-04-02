#!/usr/bin/env bash
set -e

CORE="llama3.2:3b"
CAND="mistral:latest"
OUT="$HOME/Orion/data/journal/model_eval2.txt"
mkdir -p "$(dirname "$OUT")"

ANCHOR="Contexte: Orion est une IA personnelle d'Oracle qui orchestre et unifie des modèles IA (Ollama). Ne parle jamais de la capsule NASA. Réponds de façon utile et concise.\n\n"

PROMPTS=(
"En 1 phrase sans salutation, définis Orion."
"Donne 3 critères d'intégration d'un modèle open-source (court)."
"Résume en 2 lignes l'état actuel d'Orion: API + mémoire ST + logs, puis prochaine action."
"Quand l'utilisateur hésite, propose 2 options max, puis attends."
"Différence Orion (personnel) vs Cortex (public) en 1 phrase."
"Checklist courte: vérifier Ollama + modèles + API /health."
"Plan 3 étapes (logiciel): rendre Orion plus fiable."
"Réponds court: comment éviter de tourner en rond sur des patchs?"
"Exemple de table de décision des modèles en 4 lignes."
"Rédige une entrée de registre: CORE=llama3.2:3b, CAND=mistral:latest, statut=à évaluer, raison."
)

echo "===== EVAL ORION v2 (ancrage anti-NASA) =====" | tee "$OUT"
echo "CORE=$CORE" | tee -a "$OUT"
echo "CAND=$CAND" | tee -a "$OUT"
echo "DATE=$(date)" | tee -a "$OUT"
echo | tee -a "$OUT"

ask () {
  local MODEL="$1"
  local P="$2"
  local FULL="${ANCHOR}${P}"

  curl -s http://127.0.0.1:11434/api/generate \
    -H "Content-Type: application/json" \
    -d "{\"model\":\"$MODEL\",\"prompt\":\"$FULL\",\"stream\":false}" \
    | python -c "import sys,json; print(json.load(sys.stdin).get('response','').strip())" 2>/dev/null \
    || echo "[ERREUR: réponse illisible]"
}

i=0
for p in "${PROMPTS[@]}"; do
  i=$((i+1))
  echo "---- [$i/10] PROMPT: $p" | tee -a "$OUT"

  echo "[CORE]" | tee -a "$OUT"
  ask "$CORE" "$p" | tee -a "$OUT"

  echo "[CAND]" | tee -a "$OUT"
  ask "$CAND" "$p" | tee -a "$OUT"

  echo | tee -a "$OUT"
done

echo "OK: log -> $OUT"
tail -n 40 "$OUT"
