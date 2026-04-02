#!/usr/bin/env bash
# install_service.sh — Installe Orion comme service systemd utilisateur
set -euo pipefail

UNIT="orion.service"
SERVICE_DIR="$HOME/.config/systemd/user"
ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
UNITS=(
  "orion.service"
  "orion-healthcheck.service"
  "orion-healthcheck.timer"
  "orion-smoke.service"
  "orion-smoke.timer"
  "orion-key-rotate.service"
  "orion-key-rotate.timer"
  "orion-backup.service"
  "orion-backup.timer"
  "orion-backup-verify.service"
  "orion-backup-verify.timer"
)

echo "==> Installation du service Orion"

# Crée le répertoire systemd user si absent
mkdir -p "$SERVICE_DIR"

# Copie les unit files
for unit in "${UNITS[@]}"; do
  install -Dm644 "$ROOT_DIR/$unit" "$SERVICE_DIR/$unit"
  echo "    Copié -> $SERVICE_DIR/$unit"
done

# Recharge systemd
if ! systemctl --user daemon-reload; then
  echo "WARN: daemon-reload a échoué, nouvelle tentative..."
  sleep 1
  systemctl --user daemon-reload
fi

# Active + démarre
systemctl --user enable --now "$UNIT"
systemctl --user enable --now orion-healthcheck.timer orion-smoke.timer orion-key-rotate.timer orion-backup.timer orion-backup-verify.timer

# Garde le service user actif hors session graphique (best-effort)
loginctl enable-linger "$USER" >/dev/null 2>&1 || true

echo ""
echo "==> Orion installé et démarré."
echo ""
echo "  Commandes utiles :"
echo "    systemctl --user status  orion"
echo "    systemctl --user restart orion"
echo "    systemctl --user stop    orion"
echo "    journalctl --user -u orion -f"
echo "    systemctl --user list-timers --all | rg 'orion-(healthcheck|smoke|key-rotate|backup|backup-verify)'"
echo ""
echo "  Vérification API :"
echo "    curl -sS http://127.0.0.1:8000/live"
echo "    curl -sS 'http://127.0.0.1:8000/ready?deep=true'"
echo ""
echo "  Rotation auto clé (désactivée par défaut) :"
echo "    définir ORION_AUTO_ROTATE_KEY=true dans .env"
