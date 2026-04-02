#!/usr/bin/env bash
set -euo pipefail

echo "===== ORION | VERIFICATION MODELES IA ====="
echo "DATE: $(date)"
echo

if ! command -v ollama >/dev/null 2>&1; then
  echo "❌ Ollama non installé (commande 'ollama' introuvable)."
  exit 1
fi
echo "✅ Ollama détecté"
echo

echo "== Modèles Ollama installés =="
ollama list || true
echo

CORE="llama3.2:3b"
if ollama list | grep -q "$CORE"; then
  echo "✅ CORE présent : $CORE"
else
  echo "⚠️  CORE manquant : $CORE"
  echo "➡️  Téléchargement..."
  ollama pull "$CORE"
fi
echo

# Candidat : n’importe quel modèle contenant 'mistral'
if ollama list | grep -qi "mistral"; then
  echo "✅ Candidat Mistral déjà présent"
else
  echo "ℹ️  Aucun Mistral détecté"
  echo "➡️  Téléchargement candidat : mistral"
  ollama pull mistral
fi
echo

echo "===== REGISTRE DE DECISION ORION ====="
echo "CORE     : $CORE (ACTIF)"
echo "CANDIDAT : mistral (À ÉVALUER)"
echo "===== FIN ====="
