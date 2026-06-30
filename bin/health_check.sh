#!/usr/bin/env bash
# Orion health check + auto-repair
# Surveille le service orion, l'API, les modèles Ollama et Cerebras.
# Écrit dans /home/alex/Orion/data/journal/health.jsonl

set -euo pipefail

# ── D-Bus session pour systemctl --user depuis cron ──────────────────────────
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
export DBUS_SESSION_BUS_ADDRESS="unix:path=${XDG_RUNTIME_DIR}/bus"

ORION_ROOT="/home/alex/Orion"
LOG="$ORION_ROOT/data/journal/health.jsonl"
mkdir -p "$(dirname "$LOG")"

ts() { date -u +%Y-%m-%dT%H:%M:%SZ; }
log_event() {
    local level="$1" msg="$2" detail="${3:-}"
    printf '{"ts":"%s","level":"%s","msg":"%s","detail":"%s"}\n' \
        "$(ts)" "$level" "$msg" "$detail" >> "$LOG"
}

# ── 1. Service systemd ────────────────────────────────────────────────────────
if ! systemctl --user is-active orion.service >/dev/null 2>&1; then
    log_event "warn" "orion.service DOWN — tentative restart"
    systemctl --user restart orion.service || true
    sleep 5
    if systemctl --user is-active orion.service >/dev/null 2>&1; then
        log_event "info" "orion.service RESTARTED OK"
    else
        log_event "error" "orion.service restart FAILED" "$(systemctl --user status orion.service 2>&1 | tail -5)"
    fi
else
    log_event "info" "orion.service OK"
fi

# ── 2. API HTTP ───────────────────────────────────────────────────────────────
HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" --max-time 5 http://127.0.0.1:8000/health 2>/dev/null || echo "000")
if [ "$HTTP_CODE" != "200" ]; then
    log_event "warn" "API /health retourné $HTTP_CODE — restart service"
    systemctl --user restart orion.service || true
    sleep 5
    HTTP_CODE2=$(curl -s -o /dev/null -w "%{http_code}" --max-time 5 http://127.0.0.1:8000/health 2>/dev/null || echo "000")
    if [ "$HTTP_CODE2" = "200" ]; then
        log_event "info" "API RECOVERED après restart"
    else
        log_event "error" "API toujours KO ($HTTP_CODE2) après restart"
    fi
else
    log_event "info" "API /health OK"
fi

# ── 3. Ollama ─────────────────────────────────────────────────────────────────
if ! pgrep -x ollama >/dev/null 2>&1; then
    log_event "warn" "ollama non trouvé — tentative start"
    nohup ollama serve >/dev/null 2>&1 &
    sleep 3
    log_event "info" "ollama started (pid=$!)"
fi

# ── 4. Espace disque ─────────────────────────────────────────────────────────
DISK_USED=$(df "$ORION_ROOT" --output=pcent 2>/dev/null | tail -1 | tr -d '% ' || echo 0)
if [ "$DISK_USED" -gt 90 ] 2>/dev/null; then
    log_event "warn" "disque $DISK_USED% utilisé — nettoyage caches Ollama"
    # Supprimer les fichiers de log > 50 MB
    find "$ORION_ROOT/data/journal" -name "*.log" -size +50M -delete 2>/dev/null || true
    find "$ORION_ROOT/data/journal" -name "*.jsonl" -size +50M -exec truncate -s 10M {} \; 2>/dev/null || true
    log_event "info" "nettoyage terminé (disque était $DISK_USED%)"
else
    log_event "info" "disque OK ($DISK_USED%)"
fi

# ── 5. Mémoire vive ──────────────────────────────────────────────────────────
MEM_FREE=$(awk '/MemAvailable/{print $2}' /proc/meminfo 2>/dev/null || echo 999999)
if [ "$MEM_FREE" -lt 512000 ]; then
    log_event "warn" "RAM faible (${MEM_FREE}kB libre)"
    # Vider les caches Linux (sync d'abord)
    sync
    log_event "info" "sync effectué pour libérer page cache"
else
    log_event "info" "RAM OK (${MEM_FREE}kB libre)"
fi

# ── 6. Auto-correcteur : agent/tools.py (bug .getattr → .get) ────────────────
TOOLS_PY="$ORION_ROOT/agent/tools.py"
TOOLS_BAK="$ORION_ROOT/agent/tools.py.bak"
NEEDS_RESTART=0

# Vérifier corruption .getattr ou getattrattr
if [ -f "$TOOLS_PY" ] && grep -qE "\.getattr\(|getattrattr" "$TOOLS_PY" 2>/dev/null; then
    BAD_COUNT=$(grep -cE "\.getattr\(|getattrattr" "$TOOLS_PY" 2>/dev/null || echo 0)
    chmod u+w "$TOOLS_PY"
    if [ -f "$TOOLS_BAK" ]; then
        chmod u+w "$TOOLS_BAK"
        cp "$TOOLS_BAK" "$TOOLS_PY"
        sed -i 's/getattrattr/getattr/g' "$TOOLS_PY"
        sed -i 's/\.getattr(/.get(/g' "$TOOLS_PY"
        if ! grep -q "^get_registry" "$TOOLS_PY"; then
            echo "" >> "$TOOLS_PY"
            echo "# Alias used by orion.py" >> "$TOOLS_PY"
            echo "get_registry = getattr_registry" >> "$TOOLS_PY"
        fi
        chmod 444 "$TOOLS_BAK"
        log_event "warn" "tools.py restauré depuis .bak + corrigé ($BAD_COUNT corruptions) — restart"
    else
        sed -i 's/getattrattr/getattr/g' "$TOOLS_PY"
        sed -i 's/\.getattr(/.get(/g' "$TOOLS_PY"
        log_event "warn" "tools.py auto-réparé ($BAD_COUNT corruptions) — restart"
    fi
    chmod 444 "$TOOLS_PY"
    NEEDS_RESTART=1
else
    log_event "info" "tools.py OK"
fi

# S'assurer que tools.py et son backup sont en lecture seule
if [ -w "$TOOLS_PY" ]; then
    chmod 444 "$TOOLS_PY"
    log_event "info" "tools.py remis en lecture seule"
fi
if [ -f "$TOOLS_BAK" ] && [ -w "$TOOLS_BAK" ]; then
    chmod 444 "$TOOLS_BAK"
fi

if [ "$NEEDS_RESTART" -eq 1 ]; then
    systemctl --user restart orion.service
fi

log_event "info" "health_check terminé"

# Garder les 5000 dernières lignes du log
if [ -f "$LOG" ] && [ "$(wc -l < "$LOG")" -gt 5000 ]; then
    tail -5000 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
fi
