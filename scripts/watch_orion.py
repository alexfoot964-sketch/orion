#!/usr/bin/env python3
"""
watch_orion.py — Companion de monitoring pour l'agent autonome Orion.

Affiche toutes les 20s :
  - Tâche courante + étape en cours + dernier résultat
  - Sensors clés (Ollama, Groq, autonomie)
  - Backlog actif par priorité
  - Dernières erreurs

Usage :
    python3 /home/alex/Orion/scripts/watch_orion.py [--interval 20]
    ORION_KEY=... python3 watch_orion.py
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

BASE_URL = "http://127.0.0.1:8000"
DEFAULT_INTERVAL = 20


# ── helpers ───────────────────────────────────────────────────────────────────

def _get_key() -> str:
    key = os.environ.get("ORION_KEY", "")
    if not key:
        env_path = os.path.expanduser("~/Orion/.env")
        try:
            for line in open(env_path):
                line = line.strip()
                if line.startswith("ORION_KEY="):
                    key = line.split("=", 1)[1].strip().strip('"').strip("'")
                    break
        except Exception:
            pass
    return key


def _fetch(path: str, key: str, timeout: int = 8) -> dict | list | None:
    url = BASE_URL + path
    req = urllib.request.Request(url, headers={"X-Orion-Key": key})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return {"_error": f"HTTP {e.code}"}
    except Exception as e:
        return {"_error": str(e)[:60]}


def _age(ts: str) -> str:
    if not ts:
        return "—"
    try:
        dt = datetime.fromisoformat(ts)
        delta = int((datetime.now(timezone.utc) - dt).total_seconds())
        if delta < 0:
            return f"in {-delta}s"
        if delta < 60:
            return f"{delta}s"
        if delta < 3600:
            return f"{delta // 60}m{delta % 60:02d}s"
        return f"{delta // 3600}h{(delta % 3600) // 60}m"
    except Exception:
        return ts[11:16]


def _due(ts: str) -> str:
    if not ts:
        return ""
    try:
        dt = datetime.fromisoformat(ts)
        delta = int((dt - datetime.now(timezone.utc)).total_seconds())
        if delta <= 0:
            return " DUE"
        if delta < 60:
            return f" in {delta}s"
        return f" in {delta // 60}m"
    except Exception:
        return ""


def _status_icon(st: str) -> str:
    return {"ok": "OK", "warning": "WRN", "critical": "CRT", "unknown": "???"}.get(st, st[:3].upper())


# ── render ────────────────────────────────────────────────────────────────────

def render(key: str) -> None:
    now_str = datetime.now().strftime("%H:%M:%S")
    W = 68
    print(f"\n{'─' * W}")
    print(f"  Orion Watch  {now_str}")
    print(f"{'─' * W}")

    # ── Autonomie ─────────────────────────────────────────────────────────────
    aut = _fetch("/autonomy/state", key)
    if aut and "_error" not in aut:
        enabled = "ON" if aut.get("enabled") else "OFF"
        iters   = aut.get("iterations", 0)
        last    = str(aut.get("last_result") or "—")[:55]
        last_tick = _age(aut.get("last_tick", ""))
        cur_tid = aut.get("current_task_id") or ""

        print(f"\n[AUTONOMY]  {enabled}  |  iterations={iters}  |  tick {last_tick} ago")
        print(f"  dernière: {last}")

        if cur_tid:
            task = _fetch(f"/agent/{cur_tid}", key)
            if task and "_error" not in task:
                goal  = str(task.get("goal") or "")[:65]
                step  = task.get("current_step", 0)
                total = len(task.get("steps") or [])
                tst   = task.get("status", "?")
                print(f"  tâche:  [{tst}] {goal}")
                print(f"  étape:  {step}/{total}")
                results = task.get("results") or []
                if results:
                    print(f"  résultat: {str(results[-1])[:70]}")
    else:
        err = (aut or {}).get("_error", "injoignable")
        print(f"\n[AUTONOMY]  ERREUR: {err}")

    # ── Sensors ───────────────────────────────────────────────────────────────
    sd = _fetch("/ops/sensors", key)
    if sd and "_error" not in sd:
        sensors = sd.get("sensors") or []
        summary = sd.get("summary") or {}
        ok_n, w_n, c_n = summary.get("ok", 0), summary.get("warning", 0), summary.get("critical", 0)
        print(f"\n[SENSORS]  OK={ok_n}  WRN={w_n}  CRT={c_n}")

        KEY_IDS = {
            "ollama_reachable", "ollama_circuit_state",
            "groq_cloud_enabled", "groq_cloud_circuit_state",
            "autonomy_enabled", "agent_failed_recent_ratio",
            "semantic_available",
        }
        for s in sensors:
            sid = s.get("id", "")
            val = s.get("value", "")
            st  = s.get("status", "unknown")
            if st != "ok" or sid in KEY_IDS:
                icon = _status_icon(st)
                print(f"  [{icon}] {sid:<38} = {str(val)[:15]}")

    # ── Backlog ───────────────────────────────────────────────────────────────
    bl = _fetch("/autonomy/backlog", key)
    if bl and "_error" not in bl:
        items  = bl.get("items") or []
        active = [i for i in items if i.get("status") == "active"]
        paused = [i for i in items if i.get("status") == "paused"]
        print(f"\n[BACKLOG]  {len(active)} actif(s) / {len(paused)} pausé(s) / {len(items)} total")
        for item in active[:7]:
            tid    = item.get("active_task_id") or ""
            runs   = item.get("runs", 0)
            fails  = item.get("failures", 0)
            prio   = item.get("priority", 0)
            nxt    = item.get("next_run_at", "")
            lst_st = item.get("last_task_status", "")
            title  = item.get("title", "")[:42]
            running_mark = " [RUN]" if tid else ""
            due_mark     = _due(nxt)
            fail_mark    = f" {fails}f" if fails else ""
            print(f"  p{prio:2d}  {title:<42}{running_mark}{due_mark}{fail_mark}")
            if lst_st and lst_st not in ("", "running"):
                err = str(item.get("last_task_error") or "")[:55]
                print(f"       ↳ {lst_st}  {err}")

    # ── Erreurs récentes ──────────────────────────────────────────────────────
    errs = _fetch("/ops/errors?limit=5", key)
    if errs and "_error" not in errs:
        err_list = errs.get("errors") or []
        if err_list:
            print(f"\n[ERRORS]  {len(err_list)} récente(s)")
            for e in err_list[-3:]:
                ts  = _age(e.get("ts", ""))
                msg = str(e.get("message") or e.get("detail") or e)[:70]
                print(f"  {ts:>6}  {msg}")

    print()


# ── main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="Orion companion monitoring")
    parser.add_argument("--interval", type=int, default=DEFAULT_INTERVAL,
                        help=f"Intervalle de polling en secondes (défaut: {DEFAULT_INTERVAL})")
    args = parser.parse_args()

    key = _get_key()
    if not key:
        print("Clé introuvable. Définis ORION_KEY ou vérifie ~/Orion/.env", file=sys.stderr)
        sys.exit(1)

    interval = max(5, args.interval)
    print(f"Orion Watch — {BASE_URL}  (toutes les {interval}s, Ctrl-C pour arrêter)")

    try:
        while True:
            render(key)
            time.sleep(interval)
    except KeyboardInterrupt:
        print("Arrêté.")


if __name__ == "__main__":
    main()
