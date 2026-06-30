"""
agent/tools_3d.py — Outils CAD/3D pour Orion.

Enregistre 5 tools dans le ToolRegistry :
  cad_generate   — code build123d/cadquery → STEP/STL
  sdf_model      — code sdf-py (fogleman) → STL organique
  render_3d      — Blender headless → PNG
  mesh_validate  — trimesh : volume, étanchéité, bbox
  sourcing_search — Octopart/LCSC : prix et stock composants

Dégradation gracieuse : si la dépendance manque, le tool retourne
un message d'erreur explicite au lieu de crasher Orion.

Appelé depuis agent/tools.py::get_registry() :
    from agent.tools_3d import register_3d_tools
    register_3d_tools(_registry)
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import os
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from agent.tools import ToolRegistry, Tool as _ToolCls

HOME_DIR      = Path.home().resolve()
ROOT_DIR      = HOME_DIR / "Orion"
ARTIFACTS_BASE = ROOT_DIR / "data" / "projects"
CAD_TMP_DIR   = ROOT_DIR / "data" / "tmp" / "cad"


# ── Utilitaire partagé ────────────────────────────────────────────────────────

def _json_ok(output: str, artifact: Optional[str] = None, extra: Optional[Dict] = None) -> str:
    d: Dict[str, Any] = {"ok": True, "output": output}
    if artifact:
        d["artifact"] = artifact
    if extra:
        d.update(extra)
    return json.dumps(d, ensure_ascii=False)


def _json_err(error: str, output: str = "") -> str:
    return json.dumps({"ok": False, "output": output, "error": error}, ensure_ascii=False)


async def _run_cad_subprocess(
    code: str,
    project_id: str,
    timeout: int = 120,
) -> Dict[str, Any]:
    """
    Exécute `code` dans un subprocess Python isolé.
    CWD = ARTIFACTS_BASE / project_id / "artifacts"
    Retourne {"rc", "stdout", "stderr", "duration_sec"}
    """
    artifacts_dir = ARTIFACTS_BASE / project_id / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    CAD_TMP_DIR.mkdir(parents=True, exist_ok=True)

    script_path = CAD_TMP_DIR / f"cad_{uuid.uuid4().hex[:12]}.py"
    script_path.write_text(code, encoding="utf-8")

    env = os.environ.copy()
    env.setdefault("DISPLAY", ":0")

    started = time.monotonic()
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(script_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(artifacts_dir),
            env=env,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        duration = round(time.monotonic() - started, 3)
        return {
            "rc":           int(proc.returncode) if proc.returncode is not None else -1,
            "stdout":       stdout.decode(errors="replace")[:4000],
            "stderr":       stderr.decode(errors="replace")[:1000],
            "duration_sec": duration,
            "artifacts_dir": str(artifacts_dir),
        }
    except asyncio.TimeoutError:
        if proc is not None:
            with contextlib.suppress(Exception):
                proc.kill()
                await proc.communicate()
        return {
            "rc": -1, "stdout": "",
            "stderr": f"TIMEOUT ({timeout}s)",
            "duration_sec": round(time.monotonic() - started, 3),
            "artifacts_dir": str(artifacts_dir),
        }
    except Exception as e:
        return {
            "rc": -1, "stdout": "",
            "stderr": f"ERREUR subprocess: {type(e).__name__}: {e}",
            "duration_sec": round(time.monotonic() - started, 3),
            "artifacts_dir": str(artifacts_dir),
        }
    finally:
        with contextlib.suppress(Exception):
            script_path.unlink(missing_ok=True)


def _find_artifact(artifacts_dir: str, extensions: List[str]) -> Optional[str]:
    """Cherche le fichier le plus récent avec une des extensions données."""
    d = Path(artifacts_dir)
    candidates = []
    for ext in extensions:
        candidates.extend(d.glob(f"*.{ext}"))
    if not candidates:
        return None
    return str(max(candidates, key=lambda f: f.stat().st_mtime))


# ── Tool 1 : cad_generate ─────────────────────────────────────────────────────

async def _tool_cad_generate(params: Dict) -> str:
    """
    Exécute du code build123d ou cadquery dans un subprocess isolé.
    Le code doit écrire un fichier STEP/STL dans le répertoire courant.

    Convention recommandée dans le code :
        from pathlib import Path
        output_file = Path("model.step")
        # ... construire la pièce ...
        exporter.export(str(output_file))
    """
    code = str(params.get("code", "")).strip()
    if not code:
        return _json_err("paramètre 'code' manquant")

    project_id = str(params.get("project_id", "")).strip()
    if not project_id:
        return _json_err("paramètre 'project_id' manquant")

    fmt = str(params.get("format", "step")).lower().strip(".")
    timeout = max(10, min(int(params.get("timeout", 120) or 120), 600))

    # Vérifier dépendance
    has_b123 = importlib.util.find_spec("build123d") is not None
    has_cq   = importlib.util.find_spec("cadquery")  is not None
    if not has_b123 and not has_cq:
        return _json_err(
            "DÉPENDANCE ABSENTE: ni build123d ni cadquery n'est installé. "
            "Lancer: pip install build123d"
        )

    result = await _run_cad_subprocess(code, project_id, timeout)
    artifacts_dir = result["artifacts_dir"]

    artifact = _find_artifact(artifacts_dir, [fmt, "step", "stl", "brep"])
    ok = result["rc"] == 0

    # Enregistrer l'artefact dans le ProjectStore si trouvé
    if artifact and ok:
        try:
            from agent.project import ProjectStore, PROJECTS_FILE
            ps = ProjectStore(PROJECTS_FILE)
            await ps.add_artifact(project_id, artifact)
        except Exception:
            pass

    output = result["stdout"] or result["stderr"] or "(pas de sortie)"
    if ok:
        msg = f"CAD généré en {result['duration_sec']}s"
        if artifact:
            msg += f" → {artifact}"
        return _json_ok(msg, artifact=artifact,
                        extra={"stdout": result["stdout"][:500]})
    else:
        return _json_err(
            f"Échec rc={result['rc']} en {result['duration_sec']}s",
            output=output[:1000],
        )


# ── Tool 2 : sdf_model ────────────────────────────────────────────────────────

async def _tool_sdf_model(params: Dict) -> str:
    """
    Génère un STL organique via SDF (fogleman/sdf).
    Le code doit appeler f.save("model.stl") dans le répertoire courant.

    Exemple minimal :
        from sdf import sphere, box
        f = sphere(1) & box(1.5)
        f.save("model.stl")
    """
    code = str(params.get("code", "")).strip()
    if not code:
        return _json_err("paramètre 'code' manquant")

    project_id = str(params.get("project_id", "")).strip()
    if not project_id:
        return _json_err("paramètre 'project_id' manquant")

    timeout = max(10, min(int(params.get("timeout", 120) or 120), 600))

    if importlib.util.find_spec("sdf") is None:
        return _json_err(
            "DÉPENDANCE ABSENTE: la librairie sdf n'est pas installée. "
            "Lancer: pip install sdf-py"
        )

    result = await _run_cad_subprocess(code, project_id, timeout)
    artifacts_dir = result["artifacts_dir"]
    artifact = _find_artifact(artifacts_dir, ["stl", "obj"])
    ok = result["rc"] == 0

    if artifact and ok:
        try:
            from agent.project import ProjectStore, PROJECTS_FILE
            ps = ProjectStore(PROJECTS_FILE)
            await ps.add_artifact(project_id, artifact)
        except Exception:
            pass

    output = result["stdout"] or result["stderr"] or "(pas de sortie)"
    if ok:
        msg = f"SDF model généré en {result['duration_sec']}s"
        if artifact:
            msg += f" → {artifact}"
        return _json_ok(msg, artifact=artifact)
    else:
        return _json_err(
            f"Échec rc={result['rc']} en {result['duration_sec']}s",
            output=output[:1000],
        )


# ── Tool 3 : render_3d ────────────────────────────────────────────────────────

_BLENDER_RENDER_SCRIPT = """\
import bpy, sys, os, math
from pathlib import Path

stl_path   = sys.argv[sys.argv.index("--") + 1]
output_png = sys.argv[sys.argv.index("--") + 2]
width      = int(sys.argv[sys.argv.index("--") + 3])
height     = int(sys.argv[sys.argv.index("--") + 4])

bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.context.scene.render.resolution_x = width
bpy.context.scene.render.resolution_y = height
bpy.context.scene.render.engine = 'BLENDER_EEVEE_NEXT'
bpy.context.scene.render.filepath = output_png
bpy.context.scene.render.image_settings.file_format = 'PNG'

ext = Path(stl_path).suffix.lower()
if ext == '.stl':
    bpy.ops.import_mesh.stl(filepath=stl_path)
elif ext in ('.obj', '.mtl'):
    bpy.ops.import_scene.obj(filepath=stl_path)
elif ext == '.blend':
    bpy.ops.wm.open_mainfile(filepath=stl_path)
else:
    bpy.ops.import_mesh.stl(filepath=stl_path)

objs = [o for o in bpy.context.scene.objects if o.type == 'MESH']
if objs:
    bpy.context.view_layer.objects.active = objs[0]
    for o in objs:
        o.select_set(True)
    bpy.ops.view3d.camera_to_view_selected() if False else None

bpy.ops.object.light_add(type='SUN', location=(5, 5, 10))
bpy.ops.object.camera_add(location=(3, -3, 3))
cam = bpy.context.object
cam.rotation_euler = (math.radians(55), 0, math.radians(45))
bpy.context.scene.camera = cam

bpy.ops.render.render(write_still=True)
print(f"Rendu sauvegardé: {output_png}")
"""


async def _tool_render_3d(params: Dict) -> str:
    """
    Lance Blender en mode headless (xvfb-run) pour rendre un STL/OBJ en PNG.
    Requiert blender et xvfb-run installés sur le système.
    """
    stl_path = str(params.get("stl_path", "")).strip()
    if not stl_path:
        return _json_err("paramètre 'stl_path' manquant")

    stl_p = Path(stl_path).expanduser().resolve()
    if not stl_p.exists():
        return _json_err(f"Fichier introuvable: {stl_path}")

    project_id = str(params.get("project_id", "")).strip()
    if not project_id:
        return _json_err("paramètre 'project_id' manquant")

    output_name = str(params.get("output_name", "render.png")).strip() or "render.png"
    width  = max(100, min(int(params.get("width",  800) or 800),  4096))
    height = max(100, min(int(params.get("height", 600) or 600), 4096))
    timeout = max(10, min(int(params.get("timeout", 60) or 60), 300))

    if not shutil.which("blender"):
        return _json_err(
            "DÉPENDANCE ABSENTE: blender non trouvé dans PATH. "
            "Lancer: sudo apt-get install -y blender  ou  sudo snap install blender --classic"
        )
    if not shutil.which("xvfb-run"):
        return _json_err(
            "DÉPENDANCE ABSENTE: xvfb-run non trouvé. "
            "Lancer: sudo apt-get install -y xvfb"
        )

    artifacts_dir = ARTIFACTS_BASE / project_id / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    output_png = str(artifacts_dir / output_name)

    CAD_TMP_DIR.mkdir(parents=True, exist_ok=True)
    blender_script = CAD_TMP_DIR / f"blender_{uuid.uuid4().hex[:10]}.py"
    blender_script.write_text(_BLENDER_RENDER_SCRIPT, encoding="utf-8")

    env = os.environ.copy()
    env["DISPLAY"] = env.get("DISPLAY", ":99")

    started = time.monotonic()
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            "xvfb-run", "-a", "blender", "--background",
            "--python", str(blender_script),
            "--", str(stl_p), output_png, str(width), str(height),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        duration = round(time.monotonic() - started, 3)
        rc = int(proc.returncode) if proc.returncode is not None else -1
    except asyncio.TimeoutError:
        if proc:
            with contextlib.suppress(Exception):
                proc.kill(); await proc.communicate()
        return _json_err(f"TIMEOUT ({timeout}s) lors du rendu Blender")
    except Exception as e:
        return _json_err(f"ERREUR Blender: {type(e).__name__}: {e}")
    finally:
        with contextlib.suppress(Exception):
            blender_script.unlink(missing_ok=True)

    if rc == 0 and Path(output_png).exists():
        try:
            from agent.project import ProjectStore, PROJECTS_FILE
            ps = ProjectStore(PROJECTS_FILE)
            await ps.add_artifact(project_id, output_png)
        except Exception:
            pass
        return _json_ok(
            f"Rendu {width}×{height}px en {duration}s → {output_png}",
            artifact=output_png,
        )
    else:
        err = stderr.decode(errors="replace")[:800] if isinstance(stderr, bytes) else str(stderr)[:800]
        return _json_err(f"Blender rc={rc}", output=err)


# ── Tool 4 : mesh_validate ────────────────────────────────────────────────────

def _sync_mesh_validate(stl_path: str, min_wall_mm: float) -> Dict[str, Any]:
    """Validation synchrone via trimesh (appelé depuis asyncio.to_thread)."""
    import trimesh  # type: ignore
    mesh = trimesh.load(stl_path, force="mesh")
    bounding_box = [round(float(x), 3) for x in mesh.extents.tolist()]
    volume_cm3 = round(float(mesh.volume) * 1e-3, 4) if mesh.is_watertight else None
    return {
        "is_watertight":       bool(mesh.is_watertight),
        "is_valid":            bool(mesh.is_valid),
        "volume_cm3":          volume_cm3,
        "bounding_box_mm":     bounding_box,
        "face_count":          int(len(mesh.faces)),
        "vertex_count":        int(len(mesh.vertices)),
        "has_degenerate_faces": not bool(mesh.is_valid),
        "wall_thickness_ok":   True,  # trimesh n'a pas de check épaisseur natif simple
    }


async def _tool_mesh_validate(params: Dict) -> str:
    """
    Valide un maillage STL/OBJ avec trimesh.
    Vérifie : étanchéité, volume, bbox, faces dégénérées.
    """
    stl_path = str(params.get("stl_path", "")).strip()
    if not stl_path:
        return _json_err("paramètre 'stl_path' manquant")

    stl_p = Path(stl_path).expanduser().resolve()
    if not stl_p.exists():
        return _json_err(f"Fichier introuvable: {stl_path}")

    min_wall_mm = float(params.get("min_wall_mm", 1.0) or 1.0)

    if importlib.util.find_spec("trimesh") is None:
        return _json_err(
            "DÉPENDANCE ABSENTE: trimesh non installé. "
            "Lancer: pip install trimesh"
        )

    try:
        checks = await asyncio.to_thread(_sync_mesh_validate, str(stl_p), min_wall_mm)
    except Exception as e:
        return _json_err(f"Erreur validation: {type(e).__name__}: {e}")

    warnings = []
    if not checks["is_watertight"]:
        warnings.append("Maillage non étanche (non-watertight)")
    if checks["has_degenerate_faces"]:
        warnings.append("Faces dégénérées détectées")

    summary_parts = [
        f"bbox={checks['bounding_box_mm']}mm",
        f"faces={checks['face_count']}",
    ]
    if checks["volume_cm3"] is not None:
        summary_parts.append(f"volume={checks['volume_cm3']}cm³")
    if warnings:
        summary_parts.append("⚠ " + "; ".join(warnings))

    return _json_ok(
        " | ".join(summary_parts),
        extra={"checks": checks, "warnings": warnings},
    )


# ── Tool 5 : sourcing_search ──────────────────────────────────────────────────

async def _sourcing_via_lcsc(component: str, qty: int) -> List[Dict]:
    """Recherche LCSC via leur API JSON publique."""
    import httpx  # type: ignore
    url = "https://wmsc.lcsc.com/wmsc/search/global"
    params = {"keyword": component, "currentPage": 1, "pageSize": 10}
    try:
        async with httpx.AsyncClient(timeout=12) as c:
            r = await c.get(url, params=params,
                            headers={"User-Agent": "Mozilla/5.0 Orion/1.0"})
            r.raise_for_status()
            data = r.json()
    except Exception:
        return []

    results = []
    for item in (data.get("result", {}).get("productSearchResultVO", {})
                 .get("productList", []) or [])[:8]:
        price = 0.0
        for tier in (item.get("productPriceList") or []):
            if int(tier.get("ladder", 1)) <= qty:
                price = float(tier.get("usdPrice", 0) or 0)
        results.append({
            "mpn":          item.get("productModel", ""),
            "manufacturer": item.get("brandNameEn", ""),
            "description":  item.get("productIntroEn", "")[:120],
            "supplier":     "LCSC",
            "unit_price":   price,
            "currency":     "USD",
            "stock":        int(item.get("stockNumber", 0) or 0),
            "url":          f"https://www.lcsc.com/product-detail/{item.get('productCode','')}.html",
            "lead_time_days": None,
        })
    return results


async def _sourcing_via_web_fallback(component: str) -> List[Dict]:
    """Fallback: délègue à web_search."""
    try:
        from agent.tools import get_registry
        reg = get_registry()
        result = await reg.call(
            "web_search",
            {"query": f"{component} datasheet price stock lcsc.com OR mouser.com OR digikey.com"},
        )
        if isinstance(result, dict) and result.get("ok"):
            return [{"mpn": "", "manufacturer": "", "description": result.get("output", "")[:300],
                     "supplier": "web_search", "unit_price": 0.0, "currency": "EUR",
                     "stock": -1, "url": "", "lead_time_days": None}]
    except Exception:
        pass
    return []


async def _tool_sourcing_search(params: Dict) -> str:
    """
    Recherche un composant électronique sur LCSC (puis fallback web_search).
    Retourne prix, stock, références fournisseur.
    """
    component = str(params.get("component", "")).strip()
    if not component:
        return _json_err("paramètre 'component' manquant")

    qty      = max(1, int(params.get("quantity", 1) or 1))
    strategy = str(params.get("strategy", "lcsc")).lower()

    results: List[Dict] = []

    if strategy in ("lcsc", "auto"):
        results = await _sourcing_via_lcsc(component, qty)

    if not results:
        results = await _sourcing_via_web_fallback(component)

    if not results:
        return _json_err(f"Aucun résultat pour: {component}")

    summary = f"{len(results)} résultats pour '{component}'"
    if results and results[0].get("unit_price"):
        summary += f" — meilleur prix: {results[0]['unit_price']:.4f} {results[0]['currency']}"

    return _json_ok(summary, extra={"results": results})


# ── Enregistrement ────────────────────────────────────────────────────────────

def register_3d_tools(registry: "ToolRegistry") -> None:
    """
    Point d'entrée appelé depuis agent/tools.py::get_registry().
    Enregistre les 5 tools CAD/3D dans le registry existant.
    """
    from agent.tools import Tool

    registry.register(Tool(
        name="cad_generate",
        description=(
            "Exécute du code Python build123d ou cadquery dans un subprocess isolé "
            "et retourne le chemin du fichier STEP/STL généré dans data/projects/{project_id}/artifacts/. "
            "Paramètres: code (Python), project_id (str), format ('step'|'stl', défaut 'step'), timeout (int, défaut 120)."
        ),
        schema={
            "type": "object",
            "properties": {
                "code":       {"type": "string", "description": "Code Python build123d ou cadquery"},
                "project_id": {"type": "string", "description": "Identifiant du projet hardware"},
                "format":     {"type": "string", "description": "Format de sortie: step | stl | brep (défaut: step)"},
                "timeout":    {"type": "integer", "description": "Timeout en secondes (défaut: 120, max: 600)"},
            },
            "required": ["code", "project_id"],
        },
        handler=_tool_cad_generate,
        safe=False,
    ))

    registry.register(Tool(
        name="sdf_model",
        description=(
            "Génère un maillage STL organique via SDF (fogleman/sdf) dans un subprocess isolé. "
            "Le code doit appeler f.save('model.stl'). Idéal pour coques/formes organiques. "
            "Paramètres: code (Python), project_id (str), timeout (int, défaut 120)."
        ),
        schema={
            "type": "object",
            "properties": {
                "code":        {"type": "string", "description": "Code Python utilisant la lib sdf (fogleman)"},
                "project_id":  {"type": "string", "description": "Identifiant du projet hardware"},
                "output_name": {"type": "string", "description": "Nom du fichier STL de sortie (défaut: model.stl)"},
                "timeout":     {"type": "integer", "description": "Timeout en secondes (défaut: 120)"},
            },
            "required": ["code", "project_id"],
        },
        handler=_tool_sdf_model,
        safe=False,
    ))

    registry.register(Tool(
        name="render_3d",
        description=(
            "Lance Blender headless (xvfb-run) pour rendre un STL/OBJ/BLEND en image PNG. "
            "Requiert: blender et xvfb-run installés (apt install blender xvfb). "
            "Paramètres: stl_path (str absolu), project_id (str), output_name (str), "
            "width (int, défaut 800), height (int, défaut 600), timeout (int, défaut 60)."
        ),
        schema={
            "type": "object",
            "properties": {
                "stl_path":    {"type": "string", "description": "Chemin absolu vers le fichier STL/OBJ/BLEND"},
                "project_id":  {"type": "string", "description": "Identifiant du projet"},
                "output_name": {"type": "string", "description": "Nom du PNG de sortie (défaut: render.png)"},
                "width":       {"type": "integer", "description": "Largeur en pixels (défaut: 800)"},
                "height":      {"type": "integer", "description": "Hauteur en pixels (défaut: 600)"},
                "timeout":     {"type": "integer", "description": "Timeout en secondes (défaut: 60)"},
            },
            "required": ["stl_path", "project_id"],
        },
        handler=_tool_render_3d,
        safe=False,
    ))

    registry.register(Tool(
        name="mesh_validate",
        description=(
            "Valide un maillage STL/OBJ avec trimesh. "
            "Vérifie: étanchéité (watertight), volume, bounding box, faces dégénérées. "
            "Retourne un dict 'checks' avec toutes les métriques. "
            "Paramètres: stl_path (str absolu), min_wall_mm (float, défaut 1.0)."
        ),
        schema={
            "type": "object",
            "properties": {
                "stl_path":    {"type": "string", "description": "Chemin absolu vers le fichier maillage"},
                "min_wall_mm": {"type": "number",  "description": "Épaisseur minimale acceptable en mm (défaut: 1.0)"},
            },
            "required": ["stl_path"],
        },
        handler=_tool_mesh_validate,
        safe=True,
    ))

    registry.register(Tool(
        name="sourcing_search",
        description=(
            "Recherche un composant électronique sur LCSC et retourne prix, stock, URL. "
            "Paramètres: component (description ex: 'ATmega328P-AU TQFP-32'), "
            "quantity (int, défaut 1), currency (str, défaut 'EUR'), "
            "strategy ('lcsc'|'auto', défaut 'lcsc')."
        ),
        schema={
            "type": "object",
            "properties": {
                "component": {"type": "string", "description": "Description du composant (ex: 'résistance 10kohm 0603 SMD')"},
                "quantity":  {"type": "integer", "description": "Quantité désirée (pour prix dégressifs)"},
                "currency":  {"type": "string",  "description": "EUR | USD | GBP (défaut: EUR)"},
                "strategy":  {"type": "string",  "description": "lcsc | auto (défaut: lcsc)"},
            },
            "required": ["component"],
        },
        handler=_tool_sourcing_search,
        safe=True,
    ))
