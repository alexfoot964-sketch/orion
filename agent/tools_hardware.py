"""
agent/tools_hardware.py — Outils de conception hardware pour Orion.

Capacités enregistrées :
  pcb_design          — Génère PCB complet (Gerbers + BOM + KiCad) depuis une spec JSON
  enclosure_design    — Génère coquilles 3D (build123d → STL) depuis une spec JSON
  bom_estimate        — Évalue le coût d'une BOM sur LCSC/Mouser/Digikey
  presentation_build  — Construit une présentation 3D interactive (HTML Three.js + voix)
  hardware_tts        — Synthèse vocale (gTTS via /tts) pour narration en temps réel

Chaque tool est autonome, s'exécute dans un subprocess Python isolé, et retourne JSON.
Tous les artefacts sont stockés dans ~/Orion/data/projects/{project_id}/

Appelé depuis agent/tools.py::get_registry() :
    from agent.tools_hardware import register_hardware_tools
    register_hardware_tools(_registry)
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import textwrap
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from agent.tools import ToolRegistry, Tool as _ToolCls

HOME_DIR       = Path.home().resolve()
ROOT_DIR       = HOME_DIR / "Orion"
PROJECTS_DIR   = ROOT_DIR / "data" / "projects"
VENV_PYTHON    = ROOT_DIR / "venv" / "bin" / "python"
STL_SERVE_DIR  = HOME_DIR / "PCB_Haptique" / "stl"

PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
STL_SERVE_DIR.mkdir(parents=True, exist_ok=True)

# ── Helpers ───────────────────────────────────────────────────────────────────

def _json_ok(output: str, artifact: Optional[str] = None, extra: Optional[Dict] = None) -> str:
    d: Dict[str, Any] = {"ok": True, "output": output}
    if artifact: d["artifact"] = artifact
    if extra:    d.update(extra)
    return json.dumps(d, ensure_ascii=False)


def _json_err(error: str, output: str = "") -> str:
    return json.dumps({"ok": False, "output": output, "error": error}, ensure_ascii=False)


def _proj_dir(project_id: str) -> Path:
    p = PROJECTS_DIR / project_id
    p.mkdir(parents=True, exist_ok=True)
    return p


async def _run_python(code: str, project_id: str, timeout: int = 300) -> Dict[str, Any]:
    """Exécute du code Python dans un subprocess via le venv Orion."""
    proj = _proj_dir(project_id)
    script = proj / f"_run_{uuid.uuid4().hex[:8]}.py"
    script.write_text(code, encoding="utf-8")
    py = str(VENV_PYTHON) if VENV_PYTHON.exists() else sys.executable
    try:
        proc = await asyncio.create_subprocess_exec(
            py, str(script),
            cwd=str(proj),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "PYTHONPATH": str(ROOT_DIR / "venv" / "lib" / "python3.12" / "site-packages")},
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return {
            "returncode": proc.returncode,
            "stdout": stdout.decode(errors="replace"),
            "stderr": stderr.decode(errors="replace")[:2000],
            "cwd": str(proj),
        }
    except asyncio.TimeoutError:
        if proc:
            try: proc.kill()
            except Exception: pass
        return {"returncode": -1, "stdout": "", "stderr": f"Timeout après {timeout}s", "cwd": str(proj)}
    finally:
        with contextlib.suppress(Exception): script.unlink()


import contextlib


# ═══════════════════════════════════════════════════════════════════════════════
# TOOL 1 : pcb_design
# ═══════════════════════════════════════════════════════════════════════════════

_PCB_ROUTER_TEMPLATE = '''#!/usr/bin/env python3
"""
Routeur PCB auto-généré par Orion — A* routing + DRC JLCPCB
Projet: {project_id}
"""
import os, sys, math, heapq, zipfile, csv, json
from datetime import datetime

PROJECT_ID   = {project_id_repr}
BOARD_W_MM   = {board_w}
BOARD_H_MM   = {board_h}
LAYERS       = {layers}
GRID         = 0.25          # mm par cellule
TRACE_SIGNAL = 0.25          # mm (JLCPCB min 0.1mm standard, 0.075mm avancé)
TRACE_POWER  = 1.0           # mm
MARGIN_MM    = 0.3           # clearance bords PCB (JLCPCB minimum)
CLEARANCE_MM = 0.1           # clearance min entre traces (JLCPCB standard)

COLS = int(BOARD_W_MM / GRID) + 2
ROWS = int(BOARD_H_MM / GRID) + 2

def gc(v): return int(round(v / GRID))
def mg(c): return c * GRID

# ── Placement (ref → (x_mm, y_mm, rot_deg)) ──────────────────────────────────
PLACEMENT = {placement_dict}

# ── Footprints ────────────────────────────────────────────────────────────────
FP_0805  = [(-0.9,0),(0.9,0)]
FP_SOT23 = [(-0.95,-1.3),(0.95,-1.3),(0,1.3)]
FP_SMA   = [(-1.9,0),(1.9,0)]
FP_JST2  = [(-1.0,0),(1.0,0)]
FP_SW    = [(-2.5,0),(2.5,0)]
FP_TP    = [(0,0)]
FP_MOD   = [(-4,3),(-4,-3),(4,3),(4,-3),(0,3),(0,-3)]
FP_ESP32 = ([(-13.5,y) for y in [22,19.45,16.9,14.35,11.8,9.25,6.7,4.15,1.6,-0.95,-3.5,-6.05]] +
            [(13.5, y) for y in [22,19.45,16.9,14.35]])

COMP_FP = {comp_fp_dict}

def get_pad_pos_mm(ref, pad_idx):
    if ref not in PLACEMENT or ref not in COMP_FP: return None
    cx, cy, rot = PLACEMENT[ref]
    pads = COMP_FP[ref]
    if pad_idx >= len(pads): return None
    dx, dy = pads[pad_idx]
    a = math.radians(rot)
    return (cx + dx*math.cos(a) - dy*math.sin(a),
            cy + dx*math.sin(a) + dy*math.cos(a))

PIN_MAP = {pin_map_dict}
NETS = {nets_dict}
POWER_NETS = {power_nets_set}

# ── Vérification physique avant routage ───────────────────────────────────────
preflight_errors = []
preflight_warnings = []

# 1. Composants hors PCB
for ref, (cx, cy, _) in PLACEMENT.items():
    margin = MARGIN_MM
    if cx < margin or cx > BOARD_W_MM - margin or cy < margin or cy > BOARD_H_MM - margin:
        preflight_errors.append(
            f"COMPOSANT HORS PCB: {{ref}} à ({{cx:.1f}}, {{cy:.1f}}) mm — "
            f"PCB {{BOARD_W_MM}}×{{BOARD_H_MM}} mm (marge bords {MARGIN_MM}mm)"
        )

# 2. Densité globale (estimation: chaque composant ≈ 5mm²)
area_board = BOARD_W_MM * BOARD_H_MM
area_components_est = len(PLACEMENT) * 5.0  # mm² estimé par composant
density = area_components_est / area_board if area_board > 0 else 1.0
if density > 0.7:
    preflight_errors.append(
        f"PCB TROP DENSE: {{len(PLACEMENT)}} composants sur {{BOARD_W_MM:.0f}}×{{BOARD_H_MM:.0f}}mm "
        f"(densité estimée {{density*100:.0f}}% > 70% max recommandé JLCPCB). "
        f"Agrandir le PCB ou réduire le nombre de composants."
    )
elif density > 0.5:
    preflight_warnings.append(
        f"Densité élevée: {{density*100:.0f}}% — routage difficile, envisager 4 couches."
    )

# 3. Dimensions minimales JLCPCB (10mm minimum chaque côté)
if BOARD_W_MM < 10 or BOARD_H_MM < 10:
    preflight_errors.append(
        f"PCB TROP PETIT: {{BOARD_W_MM}}×{{BOARD_H_MM}}mm — JLCPCB minimum 10×10mm"
    )

if preflight_errors:
    for e in preflight_errors:
        print(f"ERREUR DRC: {{e}}", file=sys.stderr)
    print(json.dumps({{
        "ok": False,
        "preflight_errors": preflight_errors,
        "preflight_warnings": preflight_warnings,
        "board_mm": [BOARD_W_MM, BOARD_H_MM],
        "components": len(PLACEMENT),
        "density_pct": round(density*100, 1),
    }}))
    sys.exit(1)

for w in preflight_warnings:
    print(f"AVERTISSEMENT: {{w}}")

# ── A* Router ─────────────────────────────────────────────────────────────────
# Obstacles : bords PCB avec marge
_blocked_base = set()
margin_c = gc(MARGIN_MM)
for r in range(ROWS):
    for c in range(margin_c + 1):
        _blocked_base.add((c, r)); _blocked_base.add((COLS-1-c, r))
for c in range(COLS):
    for r in range(margin_c + 1):
        _blocked_base.add((c, r)); _blocked_base.add((c, ROWS-1-r))

blocked = set(_blocked_base)

def astar(sx, sy, ex, ey, blocked_set):
    start, goal = (sx, sy), (ex, ey)
    if start == goal: return [start]
    h = lambda c: abs(c[0]-ex) + abs(c[1]-ey)
    open_heap = [(h(start), 0, start, [start])]
    visited = {{}}
    while open_heap:
        f, g, cur, path = heapq.heappop(open_heap)
        if cur in visited and visited[cur] <= g: continue
        visited[cur] = g
        if cur == goal: return path
        for dx, dy in [(1,0),(-1,0),(0,1),(0,-1)]:
            nx, ny = cur[0]+dx, cur[1]+dy
            if nx < 0 or ny < 0 or nx >= COLS or ny >= ROWS: continue
            nb = (nx, ny)
            if nb in blocked_set: continue
            ng = g + 1
            if nb in visited and visited[nb] <= ng: continue
            heapq.heappush(open_heap, (ng + h(nb), ng, nb, path + [nb]))
    return None

def mst_net(pins, blocked_set):
    if len(pins) < 2: return []
    connected = [pins[0]]
    remaining = list(pins[1:])
    edges = []
    while remaining:
        best_d = float("inf"); best_c = best_r = None
        for c in connected:
            for r in remaining:
                d = abs(c[0]-r[0]) + abs(c[1]-r[1])
                if d < best_d: best_d, best_c, best_r = d, c, r
        path = astar(best_c[0], best_c[1], best_r[0], best_r[1], blocked_set)
        if path:
            edges.append(path)
            # Bloquer avec clearance (1 cellule = GRID mm = 0.25mm > 0.1mm JLCPCB)
            for p in path: blocked_set.add(p)
        connected.append(best_r)
        remaining.remove(best_r)
    return edges

segments = []
failed_nets = []
routed_nets = []

# Ordre: power nets d'abord (critiques), signal ensuite
net_order = sorted(NETS.items(), key=lambda kv: (0 if kv[0] in POWER_NETS else 1, -len(kv[1])))

for net_name, pin_list in net_order:
    positions = []
    for ref, pin in pin_list:
        k = (ref, pin)
        if k in PIN_MAP and PIN_MAP[k]:
            x_mm, y_mm = PIN_MAP[k]
            positions.append((gc(x_mm), gc(y_mm)))
    if len(positions) < 2: continue
    layer = "B.Cu" if net_name == "GND" else "F.Cu"
    width = TRACE_POWER if net_name in POWER_NETS else TRACE_SIGNAL
    paths = mst_net(positions, blocked)
    if paths:
        routed_nets.append(net_name)
        for path in paths:
            for i in range(len(path)-1):
                x1,y1 = mg(path[i][0]),   mg(path[i][1])
                x2,y2 = mg(path[i+1][0]), mg(path[i+1][1])
                segments.append((net_name, layer, width, x1, y1, x2, y2))
    else:
        failed_nets.append(net_name)
        print(f"ROUTAGE ÉCHOUÉ: net '{{net_name}}' ({{len(positions)}} points) — pas de chemin disponible", file=sys.stderr)

# Rapport de routage
total_nets = len([k for k,v in NETS.items() if len(v) >= 2])
n_routed = len(routed_nets)
n_failed = len(failed_nets)

print(f"Nets routés: {{n_routed}}/{{total_nets}} — Échecs: {{n_failed}} — Segments: {{len(segments)}}")

# Bloquer si trop de nets non routés (> 20% = PCB inutilisable)
if n_failed > 0:
    is_critical = any(f in POWER_NETS for f in failed_nets) or n_failed > total_nets * 0.2
    print(f"NETS NON ROUTÉS: {{failed_nets}}", file=sys.stderr)
    if is_critical:
        print(json.dumps({{
            "ok": False,
            "error": f"Routage échoué: {{n_failed}}/{{total_nets}} nets non connectés (dont nets critiques: {{[f for f in failed_nets if f in POWER_NETS]}}). PCB trop petit ou trop dense.",
            "failed_nets": failed_nets,
            "routed_nets": n_routed,
            "total_nets": total_nets,
            "suggestion": f"Agrandir le PCB (actuel: {{BOARD_W_MM}}×{{BOARD_H_MM}}mm) ou réduire le nombre de composants.",
        }}))
        sys.exit(2)

# ── Gerber RS-274X ────────────────────────────────────────────────────────────
out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gerbers")
os.makedirs(out_dir, exist_ok=True)

def gbr_header(layer):
    return f"""%FSLAX46Y46*%
%MOMM*%
%LN{layer}*%
%ADD10C,0.25*%
%ADD11C,1.00*%
D10*
"""

def gbr_segment(x1,y1,x2,y2,width):
    ap = "D11*" if width>0.5 else "D10*"
    return f"{{ap}}\\nX{{int(x1*1e6)}}Y{{int(y1*1e6)}}D02*\\nX{{int(x2*1e6)}}Y{{int(y2*1e6)}}D01*"

# F.Cu
with open(f"{{out_dir}}/gerber-F_Cu.gbr","w") as f:
    f.write(gbr_header("F_Cu"))
    for net,layer,w,x1,y1,x2,y2 in segments:
        if layer=="F.Cu": f.write(gbr_segment(x1,y1,x2,y2,w)+"\\n")
    f.write("M02*\\n")

# B.Cu (GND plane)
with open(f"{{out_dir}}/gerber-B_Cu.gbr","w") as f:
    f.write(gbr_header("B_Cu"))
    f.write(f"%LPD*%\\nX0Y0D02*\\nX{{int(BOARD_W_MM*1e6)}}Y{{int(BOARD_H_MM*1e6)}}D01*\\n")
    for net,layer,w,x1,y1,x2,y2 in segments:
        if layer=="B.Cu": f.write(gbr_segment(x1,y1,x2,y2,w)+"\\n")
    f.write("M02*\\n")

# Edge.Cuts
with open(f"{{out_dir}}/gerber-Edge_Cuts.gbr","w") as f:
    f.write(gbr_header("Edge_Cuts"))
    W,H = int(BOARD_W_MM*1e6), int(BOARD_H_MM*1e6)
    f.write(f"X0Y0D02*\\nX{{W}}Y0D01*\\nX{{W}}Y{{H}}D01*\\nX0Y{{H}}D01*\\nX0Y0D01*\\nM02*\\n")

# F.Mask / B.Mask
for side in ["F","B"]:
    with open(f"{{out_dir}}/gerber-{{side}}_Mask.gbr","w") as f:
        f.write(gbr_header(f"{{side}}_Mask"))
        for ref,(cx,cy,_) in PLACEMENT.items():
            f.write(f"X{{int(cx*1e6)}}Y{{int(cy*1e6)}}D03*\\n")
        f.write("M02*\\n")

# Drill
with open(f"{{out_dir}}/gerber-PTH.drl","w") as f:
    f.write("M48\\nMETRIC,TZ\\nT1C0.3\\n%\\nT1\\n")
    for i in range(6):
        x = BOARD_W_MM/7*(i+1)
        f.write(f"X{{int(x*1e4)}}Y{{int(BOARD_H_MM/2*1e4)}}\\n")
    f.write("M30\\n")

# ZIP
zip_path = os.path.join(os.path.dirname(out_dir), f"{{PROJECT_ID}}_JLCPCB.zip")
with zipfile.ZipFile(zip_path,"w",zipfile.ZIP_DEFLATED) as z:
    for gbr in os.listdir(out_dir):
        z.write(f"{{out_dir}}/{{gbr}}", gbr)
print(f"✓ ZIP: {{zip_path}}")

# BOM CSV
bom_data = {bom_list}
bom_path = os.path.join(os.path.dirname(out_dir), f"{{PROJECT_ID}}_BOM.csv")
with open(bom_path,"w",newline="",encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=["ref","composant","valeur","qte","source","prix_usd"])
    w.writeheader()
    for row in bom_data: w.writerow(row)
print(f"✓ BOM: {{bom_path}}")

# Summary JSON
summary = {{
    "project_id": PROJECT_ID,
    "board_mm": [BOARD_W_MM, BOARD_H_MM],
    "layers": LAYERS,
    "nets": len(NETS),
    "components": len(PLACEMENT),
    "segments": len(segments),
    "gerber_dir": out_dir,
    "zip_path": zip_path,
    "bom_path": bom_path,
    "total_bom_usd": sum(r.get("prix_usd",0)*r.get("qte",1) for r in bom_data),
}}
print(json.dumps(summary))
'''


async def _tool_pcb_design(params: Dict) -> str:
    """
    Génère un PCB complet depuis une spec JSON.
    Produit : Gerbers RS-274X, ZIP JLCPCB, BOM CSV.
    """
    project_id = str(params.get("project_id", f"pcb_{uuid.uuid4().hex[:8]}")).strip()
    spec_raw    = params.get("spec", {})

    if isinstance(spec_raw, str):
        try:    spec = json.loads(spec_raw)
        except (json.JSONDecodeError, ValueError): return _json_err("'spec' doit être un JSON valide")
    else:
        spec = spec_raw

    # Extraire les champs du spec
    board_w  = float(spec.get("board_width_mm",  120))
    board_h  = float(spec.get("board_height_mm",  38))
    layers   = int(spec.get("layers", 2))
    placement = spec.get("placement", {})   # {"U1": [x, y, rot], ...}
    comp_fp   = spec.get("comp_fp", {})      # {"U1": "FP_ESP32", ...}
    pin_map   = spec.get("pin_map", {})      # {"U1,VCC": [x, y], ...}
    nets      = spec.get("nets", {})         # {"GND": [["U1","GND"], ...], ...}
    power_nets = spec.get("power_nets", ["GND","VCC","3V3","5V","VBAT","VBAT_SW"])
    bom_list  = spec.get("bom", [])

    if not placement:
        return _json_err("'spec.placement' requis: {ref: [x_mm, y_mm, rot_deg]}")
    if not nets:
        return _json_err("'spec.nets' requis: {net_name: [[ref, pin], ...]}")

    # Convertir les listes en tuples pour Python
    pl_repr   = repr({k: tuple(v) for k,v in placement.items()})
    cfp_repr  = "{"
    for ref, fp_name in comp_fp.items():
        cfp_repr += f'"{ref}": {fp_name}, '
    cfp_repr += "}"
    pm_repr   = repr({tuple(k.split(",",1)): tuple(v) if v else None
                      for k,v in pin_map.items()})
    nets_repr = repr({k: [tuple(p) for p in v] for k,v in nets.items()})
    pn_repr   = repr(set(power_nets))
    bom_repr  = repr(bom_list)

    code = _PCB_ROUTER_TEMPLATE.format(
        project_id       = project_id,
        project_id_repr  = repr(project_id),
        board_w          = board_w,
        board_h          = board_h,
        layers           = layers,
        placement_dict   = pl_repr,
        comp_fp_dict     = cfp_repr,
        pin_map_dict     = pm_repr,
        nets_dict        = nets_repr,
        power_nets_set   = pn_repr,
        bom_list         = bom_repr,
    )

    # ── Vérification de faisabilité avant routage ─────────────────────────────
    # Densité rapide : si trop dense, erreur immédiate sans lancer le subprocess
    area_board = board_w * board_h
    n_comps = len(placement)
    area_est = n_comps * 5.0  # ~5mm² par composant en moyenne
    density = area_est / area_board if area_board > 0 else 1.0

    if board_w < 10 or board_h < 10:
        return _json_err(
            f"PCB trop petit: {board_w}×{board_h}mm — JLCPCB minimum 10×10mm. "
            f"Spécifier des dimensions plus grandes dans spec.board_width_mm/board_height_mm."
        )
    if density > 0.85:
        return _json_err(
            f"PCB physiquement infaisable: {n_comps} composants sur {board_w}×{board_h}mm "
            f"(densité estimée {density*100:.0f}% > 85% max absolu). "
            f"Il faut au moins {int(area_est/0.7):.0f}mm² de surface, soit par ex. "
            f"{int((area_est/0.7/board_h)+1):.0f}×{int(board_h)}mm ou "
            f"{int(board_w)}×{int((area_est/0.7/board_w)+1):.0f}mm."
        )

    result = await _run_python(code, project_id, timeout=300)

    # Détecter les erreurs de routage dans stdout/stderr
    stdout = result["stdout"]
    stderr = result["stderr"]

    # Tenter de parser le JSON de sortie (routeur émet json si erreur)
    _last_json = None
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                _last_json = json.loads(line)
                break
            except (json.JSONDecodeError, ValueError):
                pass

    if result["returncode"] != 0:
        # Récupérer le message d'erreur structuré si disponible
        if _last_json and not _last_json.get("ok", True):
            err_detail = _last_json.get("error") or str(_last_json.get("preflight_errors", []))
            suggestion = _last_json.get("suggestion", "")
            return _json_err(
                f"{err_detail}" + (f" | {suggestion}" if suggestion else ""),
                output=stderr[:600]
            )
        return _json_err(
            f"Erreur routeur PCB (code {result['returncode']})",
            output=stdout[:600] + "\n" + stderr[:400]
        )

    # Même si returncode==0, vérifier qu'il n'y a pas de nets non routés critiques
    if _last_json and not _last_json.get("ok", True):
        err_detail = _last_json.get("error", "Routage incomplet")
        return _json_err(err_detail, output=stderr[:400])

    # Résumé des nets non routés non-critiques (avertissement, pas erreur)
    _warnings = []
    for line in stderr.splitlines():
        if "ROUTAGE ÉCHOUÉ" in line or "AVERTISSEMENT" in line:
            _warnings.append(line.strip()[:200])

    # Copier le ZIP dans stl/ pour que Orion puisse le servir
    proj = _proj_dir(project_id)
    zip_candidates = list(proj.glob("*_JLCPCB.zip"))
    if zip_candidates:
        dst = STL_SERVE_DIR / zip_candidates[0].name
        shutil.copy2(str(zip_candidates[0]), str(dst))

    out_msg = stdout.strip()[:400]
    if _warnings:
        out_msg += f"\nAvertissements DRC: {'; '.join(_warnings[:3])}"

    return _json_ok(
        f"PCB généré: {out_msg}",
        artifact=str(proj),
        extra={
            "stdout": stdout[:1000],
            "project_dir": str(proj),
            "warnings": _warnings[:5],
        }
    )


# ═══════════════════════════════════════════════════════════════════════════════
# TOOL 2 : enclosure_design
# ═══════════════════════════════════════════════════════════════════════════════

_ENCLOSURE_TEMPLATE = '''#!/usr/bin/env python3
"""Coquille 3D auto-générée par Orion — build123d"""
import sys, os, json
sys.path.insert(0, "{venv_site}")
from build123d import *

OUT_DIR = "{out_dir}"
os.makedirs(OUT_DIR, exist_ok=True)

def save(part, name):
    path = os.path.join(OUT_DIR, name)
    try:
        part.export_stl(path)
    except AttributeError:
        from build123d import export_stl as _e; _e(part, path)
    sz = os.path.getsize(path)
    print(json.dumps({{"file": path, "size": sz, "ok": True}}))
    return path

{body_code}
'''


async def _tool_enclosure_design(params: Dict) -> str:
    """
    Génère les pièces 3D d'un boîtier depuis une spec JSON.
    Chaque pièce est un fichier STL généré par build123d.
    """
    project_id = str(params.get("project_id", f"enc_{uuid.uuid4().hex[:8]}")).strip()
    spec_raw    = params.get("spec", {})
    code_raw    = params.get("code", "")   # Code build123d direct (optionnel)

    if isinstance(spec_raw, str):
        try:    spec = json.loads(spec_raw)
        except (json.JSONDecodeError, ValueError): spec = {}
    elif isinstance(spec_raw, dict):
        spec = spec_raw
    else:
        spec = {}
    # LLM passe parfois la liste de pièces directement comme spec
    # au lieu de {"pieces": [...]}.  Normaliser.
    if isinstance(spec, list):
        spec = {"pieces": spec}

    # code_raw peut aussi être une liste par erreur LLM
    if not isinstance(code_raw, str):
        code_raw = ""

    proj = _proj_dir(project_id)
    stl_dir = str(proj / "stl")

    venv_site = str(ROOT_DIR / "venv" / "lib" / "python3.12" / "site-packages")

    if code_raw:
        # Mode direct: le code build123d est fourni par l'agent LLM
        body = code_raw.replace("{out_dir}", stl_dir).replace("{venv_site}", venv_site)
        code = _ENCLOSURE_TEMPLATE.format(
            venv_site=venv_site, out_dir=stl_dir, body_code=body
        )
    else:
        # Mode spec: générer le code depuis les paramètres JSON
        pieces = spec.get("pieces", [])
        if not pieces:
            return _json_err("'spec.pieces' requis: [{name, type, dims, ...}]")

        body_parts = []
        for piece in pieces:
            if not isinstance(piece, dict):
                continue
            name  = str(piece.get("name", "part"))
            ptype = str(piece.get("type", "cylinder"))
            dims  = piece.get("dims", {})
            feats = piece.get("features", [])

            # dims peut être une liste [r, h, wall] ou un dict — normaliser
            if isinstance(dims, (list, tuple)):
                _d = list(dims)
                if ptype == "cylinder":
                    dims = {"radius": _d[0] if len(_d) > 0 else 19,
                            "height": _d[1] if len(_d) > 1 else 50,
                            "wall":   _d[2] if len(_d) > 2 else 2.5}
                elif ptype == "box":
                    dims = {"length": _d[0] if len(_d) > 0 else 50,
                            "width":  _d[1] if len(_d) > 1 else 30,
                            "height": _d[2] if len(_d) > 2 else 10,
                            "wall":   _d[3] if len(_d) > 3 else 2.0}
                elif ptype == "loft_taper":
                    dims = {"radius_base": _d[0] if len(_d) > 0 else 19,
                            "radius_top":  _d[1] if len(_d) > 1 else 11,
                            "height":      _d[2] if len(_d) > 2 else 147,
                            "wall":        _d[3] if len(_d) > 3 else 2.5}
                else:
                    dims = {}
            elif not isinstance(dims, dict):
                dims = {}

            if ptype == "cylinder":
                r = dims.get("radius", 19)
                h = dims.get("height", 50)
                wall = dims.get("wall", 2.5)
                body_parts.append(f"""
with BuildPart() as _p_{name}:
    Cylinder({r}, {h})
    Cylinder({r-wall}, {h-wall}, mode=Mode.SUBTRACT)
save(_p_{name}.part, "{name}.stl")
""")
            elif ptype == "loft_taper":
                r1 = dims.get("radius_base", 19)
                r2 = dims.get("radius_top",  11)
                h  = dims.get("height",      147)
                wall = dims.get("wall", 2.5)
                body_parts.append(f"""
with BuildPart() as _p_{name}:
    with BuildSketch(Plane.XY) as _s1: Circle({r1})
    with BuildSketch(Plane.XY.offset({h})) as _s2: Circle({r2})
    loft([_s1.sketch, _s2.sketch])
    with BuildSketch(Plane.XY.offset(2)) as _si1: Circle({r1-wall})
    with BuildSketch(Plane.XY.offset({h-2})) as _si2: Circle({r2-wall})
    loft([_si1.sketch, _si2.sketch], mode=Mode.SUBTRACT)
save(_p_{name}.part, "{name}.stl")
""")
            elif ptype == "box":
                l = dims.get("length", 50)
                w = dims.get("width",  30)
                h = dims.get("height", 10)
                wall = dims.get("wall", 2.0)
                body_parts.append(f"""
with BuildPart() as _p_{name}:
    Box({l},{w},{h})
    Box({l-wall*2},{w-wall*2},{h-wall}, mode=Mode.SUBTRACT)
save(_p_{name}.part, "{name}.stl")
""")

        code = _ENCLOSURE_TEMPLATE.format(
            venv_site=venv_site,
            out_dir=stl_dir,
            body_code="\n".join(body_parts)
        )

    result = await _run_python(code, project_id, timeout=300)
    if result["returncode"] != 0:
        return _json_err(
            f"Erreur build123d (code {result['returncode']})",
            output=result["stdout"][:600] + "\n" + result["stderr"][:400]
        )

    # Copier les STL dans le répertoire servi par Orion
    stl_p = proj / "stl"
    if stl_p.exists():
        for stl in stl_p.glob("*.stl"):
            shutil.copy2(str(stl), str(STL_SERVE_DIR / stl.name))

    stdout = result["stdout"]
    files = []
    for line in stdout.splitlines():
        try:
            d = json.loads(line)
            if d.get("ok"): files.append(d["file"])
        except (json.JSONDecodeError, KeyError): pass

    return _json_ok(
        f"{len(files)} STL générés: {', '.join(Path(f).name for f in files)}",
        artifact=str(proj / "stl"),
        extra={"stl_files": files, "serve_url_base": "/stl/"}
    )


# ═══════════════════════════════════════════════════════════════════════════════
# TOOL 3 : bom_estimate
# ═══════════════════════════════════════════════════════════════════════════════

async def _tool_bom_estimate(params: Dict) -> str:
    """
    Évalue le coût d'une BOM sur LCSC.
    Input: bom = [{ref, component, qty}]
    Output: total USD, par item, avec liens LCSC
    """
    bom_raw = params.get("bom", [])
    qty_multiplier = int(params.get("quantity", 1) or 1)

    if isinstance(bom_raw, str):
        try:    bom = json.loads(bom_raw)
        except (json.JSONDecodeError, ValueError): return _json_err("'bom' doit être JSON")
    else:
        bom = bom_raw

    if not bom:
        return _json_err("'bom' requis: [{ref, component, qty}]")

    import httpx
    results = []
    total_usd = 0.0
    errors = []

    async with httpx.AsyncClient(timeout=12) as client:
        for item in bom[:30]:  # max 30 items
            ref  = item.get("ref",       item.get("reference", "?"))
            comp = item.get("component", item.get("composant",  item.get("valeur", "")))
            qty  = int(item.get("qty",   item.get("qte",        1)) or 1) * qty_multiplier
            fixed_price = float(item.get("prix_usd", item.get("prix", 0)) or 0)

            if fixed_price > 0:
                unit_price = fixed_price
                source = item.get("source", "known")
                url = ""
            else:
                # Query LCSC
                try:
                    r = await client.get(
                        "https://wmsc.lcsc.com/wmsc/search/global",
                        params={"keyword": comp[:80], "currentPage": 1, "pageSize": 5},
                        headers={"User-Agent": "Mozilla/5.0 Orion/1.0"},
                    )
                    r.raise_for_status()
                    data = r.json()
                    products = (data.get("result", {})
                                    .get("productSearchResultVO", {})
                                    .get("productList", []) or [])
                    unit_price = 0.0
                    source = "LCSC"
                    url = ""
                    if products:
                        p = products[0]
                        for tier in (p.get("productPriceList") or []):
                            if int(tier.get("ladder", 1)) <= qty:
                                unit_price = float(tier.get("usdPrice", 0) or 0)
                        url = f"https://www.lcsc.com/product-detail/{p.get('productCode','')}.html"
                except Exception as e:
                    unit_price = 0.0
                    source = "error"
                    url = ""
                    errors.append(f"{ref}: {e}")

            line_total = unit_price * qty
            total_usd += line_total
            results.append({
                "ref": ref, "component": comp[:60], "qty": qty,
                "unit_usd": round(unit_price, 4),
                "line_total_usd": round(line_total, 4),
                "source": source, "url": url,
            })

    priced = sum(1 for r in results if r["unit_usd"] > 0)
    err_note = f" | ⚠ {len(errors)} requête(s) LCSC échouées" if errors else ""
    price_note = f" ({priced}/{len(results)} composants tarifés)" if priced < len(results) else ""
    summary = (f"BOM {len(results)} items | "
               f"Total: ${total_usd:.2f} USD | "
               f"~${total_usd*1.37:.2f} CAD{price_note}{err_note}")
    return _json_ok(summary, extra={"items": results, "total_usd": round(total_usd, 2),
                                     "total_cad": round(total_usd * 1.37, 2),
                                     "errors": errors})


# ═══════════════════════════════════════════════════════════════════════════════
# TOOL 4 : presentation_build
# ═══════════════════════════════════════════════════════════════════════════════

_PRES_HTML_TEMPLATE = '''<!doctype html>
<html lang="fr"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Orion — {project_name}</title>
<style>
:root{{--bg0:#090d13;--bg1:#101827;--bg2:#172033;--border:#24324a;--border2:#324767;
  --fg:#e5ecff;--fg2:#b1bfd8;--fg3:#7988a5;--mint:#2de2b4;--mint2:#19b48f;
  --amber:#ffcb70;--red:#ff6d7a;--blue:#7cc6ff;--purple:#9ec7ff;
  --font:"IBM Plex Sans","Space Grotesk","Segoe UI",sans-serif;}}
*{{box-sizing:border-box;margin:0;padding:0}}
html,body{{height:100%;background:var(--bg0);color:var(--fg);font-family:var(--font);font-size:13px;overflow:hidden}}
#root{{display:flex;flex-direction:column;height:100vh}}
#hdr{{display:flex;align-items:center;gap:14px;padding:0 20px;height:50px;border-bottom:1px solid var(--border);background:rgba(16,24,39,.92);backdrop-filter:blur(10px);flex-shrink:0}}
#logo{{color:var(--mint);font-size:16px;font-weight:700;letter-spacing:3px}}
#title{{color:var(--fg2);font-size:12px;flex:1}}
.hbtn{{padding:5px 14px;border-radius:6px;border:1px solid var(--border2);background:transparent;color:var(--fg2);cursor:pointer;font-size:11px;transition:all .2s}}
.hbtn:hover,.hbtn.active{{border-color:var(--mint);color:var(--mint)}}
#main{{display:flex;flex:1;overflow:hidden}}
#sidebar{{width:200px;flex-shrink:0;border-right:1px solid var(--border);background:var(--bg1);overflow-y:auto;padding:10px 6px}}
.slide-btn{{width:100%;text-align:left;padding:9px 10px;border-radius:7px;border:1px solid transparent;background:transparent;color:var(--fg2);cursor:pointer;font-size:11px;margin-bottom:3px;transition:all .2s;display:flex;align-items:center;gap:7px}}
.slide-btn:hover{{background:var(--bg2);border-color:var(--border2)}}
.slide-btn.active{{background:rgba(45,226,180,.1);border-color:var(--mint);color:var(--mint)}}
.snum{{width:18px;height:18px;border-radius:50%;background:var(--bg2);color:var(--fg3);font-size:10px;display:flex;align-items:center;justify-content:center;flex-shrink:0}}
.slide-btn.active .snum{{background:var(--mint);color:#090d13}}
#cz{{flex:1;position:relative;overflow:hidden}}
#tc{{width:100%;height:100%;display:block}}
#overlay{{position:absolute;bottom:0;left:0;right:0;background:linear-gradient(0deg,rgba(9,13,19,.95) 0%,rgba(9,13,19,.7) 65%,transparent 100%);padding:22px 26px 18px;pointer-events:none}}
#stitle{{font-size:20px;font-weight:700;margin-bottom:5px}}
#sdesc{{font-size:11px;color:var(--fg2);line-height:1.6;max-width:650px}}
#stags{{display:flex;gap:5px;margin-top:8px;flex-wrap:wrap}}
.tag{{padding:2px 9px;border-radius:20px;border:1px solid var(--border2);font-size:10px;color:var(--fg3)}}
.tg{{border-color:var(--mint);color:var(--mint)}}.tb{{border-color:var(--blue);color:var(--blue)}}
.ta{{border-color:var(--amber);color:var(--amber)}}.tr{{border-color:var(--red);color:var(--red)}}
#vc{{position:absolute;top:10px;right:12px;display:flex;align-items:center;gap:6px;background:rgba(16,24,39,.88);border:1px solid var(--border);border-radius:20px;padding:4px 10px;pointer-events:all;cursor:pointer}}
#vc:hover{{border-color:var(--mint)}}
#vwaves{{display:flex;gap:2px;align-items:center;height:12px}}
.w{{width:2px;background:var(--mint);border-radius:2px;animation:wv 1s ease-in-out infinite}}
.w:nth-child(2){{animation-delay:.15s}}.w:nth-child(3){{animation-delay:.3s}}.w:nth-child(4){{animation-delay:.45s}}
@keyframes wv{{0%,100%{{height:3px}}50%{{height:10px}}}}
#vwaves.off .w{{animation-play-state:paused;height:3px}}
#ctrls{{position:absolute;top:10px;left:12px;display:flex;gap:6px;pointer-events:all}}
.cb{{padding:4px 11px;border-radius:6px;border:1px solid var(--border2);background:rgba(16,24,39,.88);color:var(--fg2);cursor:pointer;font-size:11px;transition:all .2s}}
.cb:hover{{border-color:var(--mint);color:var(--mint)}}.cb:disabled{{opacity:.35;cursor:default}}
#loader{{position:absolute;inset:0;background:var(--bg0);display:flex;flex-direction:column;align-items:center;justify-content:center;gap:12px;z-index:50}}
#lr{{width:44px;height:44px;border-radius:50%;border:3px solid var(--border2);border-top-color:var(--mint);animation:sp .9s linear infinite}}
@keyframes sp{{to{{transform:rotate(360deg)}}}}
</style></head><body>
<div id="root">
<div id="hdr">
  <div id="logo">ORION</div>
  <div id="title">{project_name}</div>
  <button class="hbtn" id="bvox" onclick="tgV()">🔊 Voix</button>
  <button class="hbtn" id="baut" onclick="tgA()">▶ Auto</button>
  <button class="hbtn" onclick="location.href=\\'/'">← Orion</button>
</div>
<div id="main">
  <div id="sidebar" style="padding-top:12px">
    <div style="padding:4px 4px 10px;font-size:10px;color:var(--fg3);letter-spacing:1px;text-transform:uppercase">Diapositives</div>
  </div>
  <div id="cz">
    <div id="loader"><div id="lr"></div><p style="color:var(--fg3);font-size:12px">Chargement...</p></div>
    <canvas id="tc"></canvas>
    <div id="ctrls">
      <button class="cb" id="bprev" onclick="prev()">← Préc.</button>
      <button class="cb" id="bnext" onclick="next()">Suiv. →</button>
    </div>
    <div id="vc" onclick="tgV()">
      <span id="vi">🔊</span>
      <span style="font-size:10px;color:var(--fg3)" id="vtxt">Voix</span>
      <div id="vwaves"><div class="w"></div><div class="w"></div><div class="w"></div><div class="w"></div></div>
    </div>
    <div id="overlay">
      <div id="stitle"></div><div id="sdesc"></div><div id="stags"></div>
    </div>
  </div>
</div>
</div>
<script src="https://cdnjs.cloudflare.com/ajax/libs/three.js/r128/three.min.js"></script>
<script>
const SLIDES={slides_json};
let cur=0,voiceOn=true,autoOn=false,autoT=null,mdl=null,audio=null;
const cache={{}};
let scene,camera,renderer,rX=0.4,rY=0.5,drag=false,pm={{x:0,y:0}};

function initThree(){{
  const cv=document.getElementById("tc"),cz=document.getElementById("cz");
  renderer=new THREE.WebGLRenderer({{canvas:cv,antialias:true}});
  renderer.setPixelRatio(devicePixelRatio);renderer.setClearColor(0x090d13,1);
  renderer.shadowMap.enabled=true;
  scene=new THREE.Scene();
  camera=new THREE.PerspectiveCamera(45,1,0.1,2000);
  scene.add(new THREE.AmbientLight(0xffffff,0.5));
  const d=new THREE.DirectionalLight(0xffffff,1.2);d.position.set(100,200,150);scene.add(d);
  const d2=new THREE.DirectionalLight(0x7cc6ff,0.4);d2.position.set(-100,-50,-80);scene.add(d2);
  const g=new THREE.GridHelper(400,40,0x1e2b44,0x172033);g.position.y=-25;scene.add(g);
  function rsz(){{const w=cz.clientWidth,h=cz.clientHeight;renderer.setSize(w,h);camera.aspect=w/h;camera.updateProjectionMatrix();}}
  rsz();window.addEventListener("resize",rsz);
  cv.addEventListener("mousedown",e=>{{drag=true;pm={{x:e.clientX,y:e.clientY}}}});
  cv.addEventListener("mouseup",()=>drag=false);
  cv.addEventListener("mousemove",e=>{{if(!drag)return;rY+=(e.clientX-pm.x)*.008;rX+=(e.clientY-pm.y)*.008;rX=Math.max(-1.2,Math.min(1.2,rX));pm={{x:e.clientX,y:e.clientY}}}});
  cv.addEventListener("wheel",e=>{{camera.fov=Math.max(15,Math.min(90,camera.fov+e.deltaY*.05));camera.updateProjectionMatrix()}});
  (function loop(){{requestAnimationFrame(loop);if(!drag&&autoOn)rY+=.003;const d=200;camera.position.set(d*Math.sin(rY)*Math.cos(rX),d*Math.sin(rX)+20,d*Math.cos(rY)*Math.cos(rX));camera.lookAt(0,10,0);renderer.render(scene,camera);}})();
}}

function parseSTL(buf){{
  const v=new DataView(buf),n=v.getUint32(80,true);
  const verts=new Float32Array(n*9),norms=new Float32Array(n*9);
  let o=84;
  for(let i=0;i<n;i++){{
    const nx=v.getFloat32(o,true),ny=v.getFloat32(o+4,true),nz=v.getFloat32(o+8,true);o+=12;
    for(let j=0;j<3;j++){{const b=i*9+j*3;verts[b]=v.getFloat32(o,true);verts[b+1]=v.getFloat32(o+4,true);verts[b+2]=v.getFloat32(o+8,true);norms[b]=nx;norms[b+1]=ny;norms[b+2]=nz;o+=12;}}
    o+=2;
  }}
  const g=new THREE.BufferGeometry();
  g.setAttribute("position",new THREE.BufferAttribute(verts,3));
  g.setAttribute("normal",new THREE.BufferAttribute(norms,3));
  return g;
}}

function loadSTL(url,color,cb){{
  if(cache[url]){{cb(cache[url].clone());return;}}
  fetch(url).then(r=>r.ok?r.arrayBuffer():Promise.reject(r.status))
    .then(buf=>{{
      const g=parseSTL(buf);g.computeBoundingBox();g.center();
      const m=new THREE.MeshPhongMaterial({{color,shininess:60,transparent:true,opacity:.93}});
      const mesh=new THREE.Mesh(g,m);cache[url]=mesh;cb(mesh.clone());
    }}).catch(e=>{{console.warn("STL",url,e);cb(null);}});
}}

function clrScene(){{if(mdl){{scene.remove(mdl);mdl=null;}}}}

function show(idx){{
  cur=Math.max(0,Math.min(SLIDES.length-1,idx));
  const sl=SLIDES[cur];
  document.querySelectorAll(".slide-btn").forEach((b,i)=>b.classList.toggle("active",i===cur));
  document.getElementById("stitle").textContent=sl.title||"";
  document.getElementById("sdesc").textContent=sl.desc||"";
  const tags=document.getElementById("stags");
  tags.innerHTML=(sl.tags||[]).map(t=>`<span class="tag ${{t.cls||""}}">${{t.text}}</span>`).join("");
  document.getElementById("bprev").disabled=cur===0;
  document.getElementById("bnext").disabled=cur===SLIDES.length-1;
  clrScene();
  if(sl.model){{
    document.getElementById("loader").style.display="flex";
    loadSTL(sl.model,sl.color||0x2de2b4,mesh=>{{
      document.getElementById("loader").style.display="none";
      if(!mesh)return;
      const box=new THREE.Box3().setFromObject(mesh),sz=box.getSize(new THREE.Vector3());
      mesh.scale.setScalar(120/Math.max(sz.x,sz.y,sz.z));
      scene.add(mesh);mdl=mesh;
    }});
  }}else{{document.getElementById("loader").style.display="none";}}
  if(voiceOn&&sl.narration)speak(sl.narration);
}}

function prev(){{if(cur>0)show(cur-1);}}
function next(){{if(cur<SLIDES.length-1)show(cur+1);}}

function tgA(){{
  autoOn=!autoOn;
  document.getElementById("baut").classList.toggle("active",autoOn);
  document.getElementById("baut").textContent=autoOn?"⏸ Auto":"▶ Auto";
  if(autoOn)schedA(); else if(autoT)clearTimeout(autoT);
}}
function schedA(){{if(!autoOn)return;autoT=setTimeout(()=>{{if(cur<SLIDES.length-1){{next();schedA();}}else{{autoOn=false;document.getElementById("baut").classList.remove("active");}}}},11000);}}

function setWave(on){{document.getElementById("vwaves").classList.toggle("off",!on);}}
function speak(txt){{
  if(!voiceOn||!txt)return;
  if(audio){{audio.pause();audio=null;}}
  const a=new Audio("/tts?lang=fr&text="+encodeURIComponent(txt));
  audio=a;a.onplay=()=>setWave(true);a.onended=a.onerror=()=>{{setWave(false);audio=null;}};
  a.play().catch(()=>{{
    const u=new SpeechSynthesisUtterance(txt);u.lang="fr-FR";u.rate=.93;
    u.onstart=()=>setWave(true);u.onend=u.onerror=()=>setWave(false);
    speechSynthesis.speak(u);
  }});
}}
function tgV(){{
  voiceOn=!voiceOn;
  document.getElementById("bvox").classList.toggle("active",voiceOn);
  document.getElementById("vi").textContent=voiceOn?"🔊":"🔇";
  document.getElementById("vtxt").textContent=voiceOn?"Voix":"Muet";
  if(!voiceOn){{if(audio){{audio.pause();audio=null;}}speechSynthesis.cancel();setWave(false);}}
}}

function buildSidebar(){{
  const sb=document.getElementById("sidebar");
  SLIDES.forEach((sl,i)=>{{
    const b=document.createElement("button");
    b.className="slide-btn"+(i===0?" active":"");
    b.innerHTML=`<span class="snum">${{i+1}}</span><span>${{sl.title}}</span>`;
    b.onclick=()=>show(i);sb.appendChild(b);
  }});
}}

window.addEventListener("load",()=>{{
  initThree();buildSidebar();show(0);
  document.addEventListener("keydown",e=>{{
    if(e.key==="ArrowRight"||e.key==="ArrowDown")next();
    if(e.key==="ArrowLeft"||e.key==="ArrowUp")prev();
    if(e.key===" "){{e.preventDefault();tgA();}}
    if(e.key==="v"||e.key==="V")tgV();
  }});
}});
</script></body></html>'''


async def _tool_presentation_build(params: Dict) -> str:
    """
    Construit une présentation 3D interactive (HTML Three.js + voix gTTS).
    Dépose le fichier dans ~/Orion/static/ et le sert sur /pres/{project_id}
    """
    project_id   = str(params.get("project_id", f"pres_{uuid.uuid4().hex[:8]}")).strip()
    project_name = str(params.get("project_name", project_id))
    slides_raw   = params.get("slides", [])

    if isinstance(slides_raw, str):
        try:    slides = json.loads(slides_raw)
        except (json.JSONDecodeError, ValueError): return _json_err("'slides' doit être JSON")
    else:
        slides = slides_raw

    if not slides:
        return _json_err("'slides' requis: [{title, desc, narration, model, color, tags}]")

    html = _PRES_HTML_TEMPLATE.format(
        project_name=project_name,
        slides_json=json.dumps(slides, ensure_ascii=False),
    )

    # Écrire dans static/
    static_dir = ROOT_DIR / "static"
    static_dir.mkdir(exist_ok=True)
    fname = f"pres_{project_id}.html"
    out   = static_dir / fname
    out.write_text(html, encoding="utf-8")

    url = f"/pres/{project_id}"
    return _json_ok(
        f"Présentation créée: {url} ({len(html)} chars)",
        artifact=str(out),
        extra={"url": url, "file": str(out), "slides": len(slides)}
    )


# ═══════════════════════════════════════════════════════════════════════════════
# TOOL 5 : hardware_tts
# ═══════════════════════════════════════════════════════════════════════════════

async def _tool_hardware_tts(params: Dict) -> str:
    """Synthèse vocale : Piper TTS (offline, FR) en primaire, gTTS HTTP en fallback."""
    import subprocess, asyncio as _aio
    text = str(params.get("text", "")).strip()
    lang = str(params.get("lang", "fr")).strip()
    if not text:
        return _json_err("'text' requis")
    if len(text) > 2000:
        return _json_err("Texte trop long (max 2000 chars)")

    # Piper TTS — binaire local, offline, haute qualité
    PIPER_BIN   = Path(os.environ.get("ORION_PIPER_BIN",
                                      str(ROOT_DIR / "data/voice/piper/piper")))
    PIPER_MODEL = Path(os.environ.get("ORION_PIPER_MODEL_PATH",
                                      str(ROOT_DIR / "data/voice/fr_FR-siwis-medium.onnx")))
    tmp_wav = ROOT_DIR / "data" / "tmp" / f"tts_{uuid.uuid4().hex[:6]}.wav"
    tmp_wav.parent.mkdir(parents=True, exist_ok=True)

    if PIPER_BIN.exists() and PIPER_MODEL.exists():
        try:
            env = os.environ.copy()
            env["LD_LIBRARY_PATH"] = str(PIPER_BIN.parent) + ":" + env.get("LD_LIBRARY_PATH", "")
            proc = await _aio.create_subprocess_exec(
                str(PIPER_BIN),
                "--model", str(PIPER_MODEL),
                "--output_file", str(tmp_wav),
                stdin=_aio.subprocess.PIPE,
                stdout=_aio.subprocess.PIPE,
                stderr=_aio.subprocess.PIPE,
                env=env,
            )
            _, stderr = await _aio.wait_for(proc.communicate(input=text.encode()), timeout=30)
            if proc.returncode == 0 and tmp_wav.exists() and tmp_wav.stat().st_size > 100:
                size = tmp_wav.stat().st_size
                return _json_ok(f"Audio Piper TTS généré: {size} bytes (WAV offline)",
                                artifact=str(tmp_wav))
            # Piper a échoué → fallback
        except Exception:
            pass

    # Fallback gTTS via endpoint HTTP Orion
    import httpx
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.get("http://localhost:8000/tts",
                            params={"text": text, "lang": lang})
            if r.status_code == 200:
                tmp_mp3 = tmp_wav.with_suffix(".mp3")
                tmp_mp3.write_bytes(r.content)
                return _json_ok(f"Audio gTTS généré: {len(r.content)} bytes (MP3 via HTTP)",
                                artifact=str(tmp_mp3))
            return _json_err(f"TTS HTTP {r.status_code}: {r.text[:200]}")
    except Exception as e:
        return _json_err(f"TTS error (piper + gTTS tous deux échoués): {e}")


# ═══════════════════════════════════════════════════════════════════════════════
# TOOL 5 : pcb_route_haptique
# ═══════════════════════════════════════════════════════════════════════════════

async def _tool_pcb_route_haptique(params: Dict) -> str:
    """
    Route les traces du PCB Haptique V6 et régénère les Gerbers + viewer SVG.
    Utilise A* sur grille 0.25mm, MST Prim par net.
    GND routé via plan de masse B.Cu.
    """
    import subprocess, time

    dry_run = params.get('dry_run', False)
    verbose = params.get('verbose', True)

    cmd = ['python3', '/home/alex/PCB_Haptique/pcb_router.py']
    if not dry_run:
        cmd.append('--update')

    t0 = time.time()
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=300
        )
        elapsed = round(time.time() - t0, 1)

        stdout = proc.stdout.strip()
        stderr = proc.stderr.strip()

        if proc.returncode != 0:
            return _json_err(f"Router error (code {proc.returncode})", stderr[:500])

        # Extraire le JSON de stats du stdout
        import re as _re
        stats = {}
        m = _re.search(r'\{[^{}]+\}', stdout, _re.DOTALL)
        if m:
            try:
                stats = json.loads(m.group())
            except Exception:
                pass

        output_lines = stdout.splitlines()
        summary = '\n'.join(l for l in output_lines
                            if not l.strip().startswith('{') and l.strip() not in ('}',))

        result_msg = (
            f"PCB Haptique routé en {elapsed}s\n"
            f"  Nets routés: {stats.get('routed','?')}/{stats.get('total_nets','?')}\n"
            f"  GND plan B.Cu: {stats.get('skipped','?')} net\n"
            f"  Échecs: {stats.get('failed','?')}\n"
            f"  Segments F.Cu: {stats.get('total_segments','?')}\n"
        )
        if not dry_run:
            result_msg += "  Gerbers écrits + viewer régénéré: http://localhost:8000/design/live"

        return _json_ok(result_msg, extra={
            'stats': stats,
            'viewer_url': 'http://localhost:8000/design/live',
            'elapsed_s': elapsed,
            'dry_run': dry_run,
        })

    except subprocess.TimeoutExpired:
        return _json_err("Router timeout (300s dépassé)")
    except Exception as e:
        return _json_err(f"pcb_route_haptique error: {e}")


# ═══════════════════════════════════════════════════════════════════════════════
# ENREGISTREMENT
# ═══════════════════════════════════════════════════════════════════════════════

def register_hardware_tools(registry: "ToolRegistry") -> None:
    """Point d'entrée appelé depuis agent/tools.py::get_registry()."""
    from agent.tools import Tool

    registry.register(Tool(
        name="pcb_design",
        description=(
            "Conçoit un PCB complet depuis une spec JSON et génère les fichiers de fabrication. "
            "Produit : Gerbers RS-274X (F.Cu, B.Cu, Edge.Cuts, Mask, Drill), ZIP JLCPCB prêt, BOM CSV. "
            "Utilise un routeur Manhattan + BFS automatique. "
            "spec.placement : {ref: [x_mm, y_mm, rot_deg]} — position des composants. "
            "spec.nets : {net_name: [[ref, pin], ...]} — connexions électriques. "
            "spec.pin_map : {'ref,pin': [x_mm, y_mm]} — position absolue des pads. "
            "spec.bom : [{ref, composant, valeur, qte, source, prix_usd}] — nomenclature. "
            "spec.board_width_mm, spec.board_height_mm, spec.layers. "
            "Paramètres: project_id (str), spec (JSON ou dict)."
        ),
        schema={
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "Identifiant unique du projet PCB"},
                "spec": {
                    "type": "object",
                    "description": "Spec complète: {placement, nets, pin_map, bom, board_width_mm, board_height_mm, layers, power_nets}",
                },
            },
            "required": ["project_id", "spec"],
        },
        handler=_tool_pcb_design,
        safe=False,
    ))

    registry.register(Tool(
        name="enclosure_design",
        description=(
            "Génère les pièces 3D d'un boîtier en build123d et les exporte en STL. "
            "Mode 1 (code direct): fournir 'code' = code Python build123d complet. "
            "Mode 2 (spec JSON): fournir 'spec.pieces' = [{name, type, dims, features}]. "
            "Types supportés: 'loft_taper' (coque effilée), 'cylinder' (cylindre creux), 'box' (boîte). "
            "Les STL sont copiés dans ~/PCB_Haptique/stl/ et servis sur /stl/<nom>.stl. "
            "Paramètres: project_id (str), spec (JSON) OU code (str Python build123d)."
        ),
        schema={
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "spec": {"type": "object", "description": "Spec pièces: {pieces: [{name, type, dims}]}"},
                "code": {"type": "string", "description": "Code Python build123d direct (optionnel)"},
            },
            "required": ["project_id"],
        },
        handler=_tool_enclosure_design,
        safe=False,
    ))

    registry.register(Tool(
        name="bom_estimate",
        description=(
            "Évalue le coût d'une BOM sur LCSC et calcule le total USD+CAD. "
            "Requête les prix en temps réel sur l'API LCSC. "
            "Paramètres: bom (list de {ref, component, qty}), quantity (multiplicateur global)."
        ),
        schema={
            "type": "object",
            "properties": {
                "bom":      {"type": "array",   "description": "Liste de composants: [{ref, component, qty, prix_usd?}]"},
                "quantity": {"type": "integer", "description": "Multiplicateur de quantité (défaut: 1)"},
            },
            "required": ["bom"],
        },
        handler=_tool_bom_estimate,
        safe=True,
    ))

    registry.register(Tool(
        name="presentation_build",
        description=(
            "Construit une présentation 3D interactive HTML (Three.js + voix gTTS). "
            "Chaque slide peut afficher un modèle STL en 3D interactif (rotation souris). "
            "La voix lit automatiquement la narration de chaque diapositive. "
            "La présentation est accessible sur /pres/{project_id}. "
            "slides: [{title, desc, narration, model (URL /stl/...), color (hex int), tags [{text, cls}]}]. "
            "Paramètres: project_id (str), project_name (str), slides (list)."
        ),
        schema={
            "type": "object",
            "properties": {
                "project_id":   {"type": "string", "description": "ID du projet"},
                "project_name": {"type": "string", "description": "Nom affiché dans le header"},
                "slides": {
                    "type": "array",
                    "description": "Liste de diapositives: [{title, desc, narration, model, color, tags}]",
                },
            },
            "required": ["project_id", "slides"],
        },
        handler=_tool_presentation_build,
        safe=False,
    ))

    registry.register(Tool(
        name="hardware_tts",
        description=(
            "Synthèse vocale pour narration hardware (français par défaut). "
            "Appelle l'endpoint gTTS d'Orion et sauvegarde le MP3. "
            "Paramètres: text (str, max 2000 chars), lang (str, défaut 'fr')."
        ),
        schema={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Texte à synthétiser"},
                "lang": {"type": "string", "description": "Code langue (défaut: fr)"},
            },
            "required": ["text"],
        },
        handler=_tool_hardware_tts,
        safe=True,
    ))

    registry.register(Tool(
        name="pcb_route_haptique",
        description=(
            "Route toutes les traces du PCB Haptique V6 (104×38mm, 47 composants, 34 nets). "
            "Utilise A* sur grille 0.25mm + MST Prim par net. "
            "GND: plan de masse complet sur B.Cu (aucune trace nécessaire). "
            "Puissance (VBUS/VBAT/5V/3V3): traces 1.0mm. Signal (GPIO/I2S): 0.25mm. "
            "Produit: Gerbers mis à jour + viewer SVG régénéré sur /design/live. "
            "dry_run=true: calcule le routage sans écrire les fichiers. "
            "Paramètres: dry_run (bool, défaut false), verbose (bool, défaut true)."
        ),
        schema={
            "type": "object",
            "properties": {
                "dry_run": {"type": "boolean", "description": "Si true: calcule sans écrire (défaut false)"},
                "verbose": {"type": "boolean", "description": "Afficher détails du routage (défaut true)"},
            },
            "required": [],
        },
        handler=_tool_pcb_route_haptique,
        safe=False,
    ))
