#!/usr/bin/env python3
"""orion_audit.py — Analyse complète des logs Orion"""
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

ROOT    = Path.home() / "Orion"
JOURNAL = ROOT / "data" / "journal" / "decisions.jsonl"
MEMORY  = ROOT / "data" / "memory" / "conversations.jsonl"
PROFILE = ROOT / "data" / "memory" / "user_profile.json"
PREFS   = ROOT / "data" / "memory" / "preferences.json"

SEP = "=" * 62

def load_jsonl(path: Path):
    if not path.exists():
        return []
    records = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except Exception:
                continue
    return records

def fmt_ms(ms: int) -> str:
    return f"{ms/1000:.1f}s" if ms >= 1000 else f"{ms}ms"

def bar(count: int, total: int, width: int = 20) -> str:
    filled = int(width * count / total) if total else 0
    return "[" + "#" * filled + "." * (width - filled) + "]"

def audit():
    decisions = load_jsonl(JOURNAL)
    chats = [d for d in decisions if d.get("type") in ("chat", "chat_stream")]

    print(SEP)
    print("  ORION AUDIT REPORT")
    print(f"  Generé le {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    print(SEP)

    # ── Stats générales ──────────────────────────────────────────
    sessions = {d.get("session_id") for d in chats}
    print(f"\n[ GENERAL ]")
    print(f"  Echanges totaux   : {len(chats)}")
    print(f"  Sessions uniques  : {len(sessions)}")
    if chats:
        first = chats[0].get("timestamp", "?")[:10]
        last  = chats[-1].get("timestamp", "?")[:10]
        print(f"  Periode           : {first}  ->  {last}")

    # ── Utilisation des modèles ──────────────────────────────────
    print(f"\n[ MODELES UTILISES ]")
    model_counts = Counter(d.get("model_used", "inconnu") for d in chats)
    total = len(chats) or 1
    for model, count in model_counts.most_common():
        pct = count / total * 100
        print(f"  {model:<32} {bar(count, total)} {count:>4}x  ({pct:.0f}%)")

    # ── Routes activées ──────────────────────────────────────────
    print(f"\n[ ROUTES ACTIVEES ]")
    key_counts = Counter(d.get("model_key", "?") for d in chats if d.get("model_key"))
    for key, count in key_counts.most_common():
        pct = count / total * 100
        print(f"  {key:<20} {bar(count, total)} {count:>4}x  ({pct:.0f}%)")

    # ── Taux de fallback ─────────────────────────────────────────
    fallbacks = [d for d in chats if d.get("route_reason") == "fallback"]
    fb_pct = len(fallbacks) / total * 100
    status = "OK" if fb_pct < 25 else "ELEVE — améliorer les keywords de routing"
    print(f"\n[ TAUX DE FALLBACK ]")
    print(f"  {len(fallbacks)}/{len(chats)} ({fb_pct:.0f}%)  {status}")

    # ── Confiance du routage ─────────────────────────────────────
    conf_chats = [d for d in chats if d.get("confidence")]
    if conf_chats:
        print(f"\n[ CONFIANCE DU ROUTAGE ]")
        conf_counts = Counter(d["confidence"] for d in conf_chats)
        ct = len(conf_chats) or 1
        for label in ("high", "medium", "low"):
            c = conf_counts.get(label, 0)
            print(f"  {label:<10} {bar(c, ct)} {c:>4}x  ({c/ct*100:.0f}%)")

    # ── Vitesse par modèle ───────────────────────────────────────
    timed = [d for d in chats if d.get("duration_ms") and d.get("model_used")]
    by_model: dict = defaultdict(list)
    if timed:
        print(f"\n[ TEMPS MOYEN PAR MODELE ]")
        for d in timed:
            by_model[d["model_used"]].append(d["duration_ms"])
        for model, times in sorted(by_model.items(), key=lambda x: sum(x[1]) / len(x[1])):
            avg = int(sum(times) / len(times))
            print(f"  {model:<32} avg={fmt_ms(avg):<8} min={fmt_ms(min(times))}  max={fmt_ms(max(times))}")

    # ── Top sessions ─────────────────────────────────────────────
    print(f"\n[ TOP SESSIONS (par volume) ]")
    sess_counts = Counter(d.get("session_id") for d in chats)
    for sess, count in sess_counts.most_common(8):
        if not sess:
            continue
        last_ts = next(
            (d["timestamp"][:16].replace("T", " ") for d in reversed(chats)
             if d.get("session_id") == sess and d.get("timestamp")), "?"
        )
        print(f"  {sess:<42} {count:>3} echanges  (dernier: {last_ts})")

    # ── Profil utilisateur ───────────────────────────────────────
    print(f"\n[ PROFIL UTILISATEUR ]")
    if PROFILE.exists():
        try:
            data  = json.loads(PROFILE.read_text(encoding="utf-8"))
            facts = data.get("facts", {})
            if facts:
                for k, v in facts.items():
                    val = v["value"] if isinstance(v, dict) else v
                    print(f"  {k:<20} = {val}")
            else:
                print("  (aucun fait enregistré)")
        except Exception as e:
            print(f"  (erreur lecture profil: {e})")
    else:
        print("  (pas de fichier profil)")

    # ── Préférences actives ──────────────────────────────────────
    print(f"\n[ PREFERENCES DE SESSION ]")
    if PREFS.exists():
        try:
            prefs_data = json.loads(PREFS.read_text(encoding="utf-8"))
            if prefs_data:
                for sess_id, prefs in prefs_data.items():
                    print(f"  {sess_id}")
                    for k, v in prefs.items():
                        print(f"    {k} = {v}")
            else:
                print("  (aucune préférence sauvegardée)")
        except Exception as e:
            print(f"  (erreur: {e})")
    else:
        print("  (pas de fichier préférences)")

    # ── Recommandations ──────────────────────────────────────────
    print(f"\n[ RECOMMANDATIONS ]")
    reco = []
    if fb_pct >= 25:
        reco.append(f"  ! Fallback trop élevé ({fb_pct:.0f}%) — ajouter des keywords dans orion_config.json")
    slow_models = [m for m, times in by_model.items()
                   if sum(times)/len(times) > 60000] if timed else []
    for m in slow_models:
        reco.append(f"  ! {m} est lent (avg > 60s) — vérifier les ressources ou augmenter timeout")
    if not reco:
        print("  Tout semble OK.")
    else:
        for r in reco:
            print(r)

    print(f"\n{SEP}\n")

if __name__ == "__main__":
    audit()
