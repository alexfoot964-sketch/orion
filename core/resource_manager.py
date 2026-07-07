"""Resource Manager — détection RAM, CPU, GPU, VRAM, disque."""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any, Dict, Optional

_log = logging.getLogger("orion.resource_manager")


@dataclass
class SystemResources:
    """Snapshot des ressources système."""
    ram_total_gb: float = 0.0
    ram_available_gb: float = 0.0
    ram_used_pct: float = 0.0
    cpu_count: int = 0
    cpu_load_1m: float = 0.0
    gpu_name: str = ""
    vram_total_gb: float = 0.0
    vram_available_gb: float = 0.0
    vram_used_pct: float = 0.0
    disk_free_gb: float = 0.0
    disk_total_gb: float = 0.0
    swap_total_gb: float = 0.0
    swap_used_gb: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ram_total_gb": round(self.ram_total_gb, 2),
            "ram_available_gb": round(self.ram_available_gb, 2),
            "ram_used_pct": round(self.ram_used_pct, 1),
            "cpu_count": self.cpu_count,
            "cpu_load_1m": round(self.cpu_load_1m, 2),
            "gpu_name": self.gpu_name,
            "vram_total_gb": round(self.vram_total_gb, 2),
            "vram_available_gb": round(self.vram_available_gb, 2),
            "vram_used_pct": round(self.vram_used_pct, 1),
            "disk_free_gb": round(self.disk_free_gb, 1),
            "disk_total_gb": round(self.disk_total_gb, 1),
            "swap_total_gb": round(self.swap_total_gb, 2),
            "swap_used_gb": round(self.swap_used_gb, 2),
        }


class ResourceManager:
    """Détection et suivi des ressources système."""

    def get_current_resources(self) -> SystemResources:
        res = SystemResources()
        self._detect_ram(res)
        self._detect_cpu(res)
        self._detect_gpu(res)
        self._detect_disk(res)
        self._detect_swap(res)
        return res

    def can_run_model(self, model_spec) -> Dict[str, Any]:
        """Vérifie si le système peut exécuter un modèle donné."""
        res = self.get_current_resources()
        ram_ok = model_spec.ram_required_gb <= res.ram_available_gb
        vram_ok = True
        device = "cpu"
        if model_spec.vram_required_gb > 0:
            if res.vram_total_gb > 0 and model_spec.vram_required_gb <= res.vram_available_gb:
                vram_ok = True
                device = "gpu"
            elif res.vram_total_gb == 0:
                vram_ok = True
                device = "cpu"
            else:
                vram_ok = model_spec.vram_required_gb <= res.vram_available_gb
                device = "gpu" if vram_ok else "cpu"
        if not model_spec.local:
            return {"can_run": True, "device": "cloud", "reason": "cloud model"}
        can = ram_ok and (vram_ok or device == "cpu")
        reason = "ok"
        if not ram_ok:
            reason = f"RAM insuffisante: {res.ram_available_gb:.1f}GB libre < {model_spec.ram_required_gb}GB requis"
        elif not vram_ok and device == "gpu":
            reason = f"VRAM insuffisante: {res.vram_available_gb:.1f}GB libre < {model_spec.vram_required_gb}GB requis"
        return {"can_run": can, "device": device, "reason": reason}

    def recommend_device(self, model_spec) -> str:
        """Recommande cpu ou gpu pour un modèle."""
        if not model_spec.local:
            return "cloud"
        res = self.get_current_resources()
        if res.vram_total_gb > 0 and model_spec.vram_required_gb <= res.vram_available_gb:
            return "gpu"
        return "cpu"

    def _detect_ram(self, res: SystemResources):
        try:
            with open("/proc/meminfo") as f:
                info = {}
                for line in f:
                    parts = line.split()
                    if len(parts) >= 2:
                        info[parts[0].rstrip(":")] = int(parts[1]) / (1024 * 1024)
                res.ram_total_gb = info.get("MemTotal", 0)
                res.ram_available_gb = info.get("MemAvailable", 0)
                if res.ram_total_gb > 0:
                    res.ram_used_pct = (1 - res.ram_available_gb / res.ram_total_gb) * 100
        except Exception:
            pass

    def _detect_cpu(self, res: SystemResources):
        res.cpu_count = os.cpu_count() or 1
        try:
            res.cpu_load_1m = os.getloadavg()[0]
        except Exception:
            pass

    def _detect_gpu(self, res: SystemResources):
        try:
            out = subprocess.run(
                ["nvidia-smi", "--query-gpu=name,memory.total,memory.free",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=5,
            )
            if out.returncode == 0 and out.stdout.strip():
                parts = out.stdout.strip().split(",")
                if len(parts) >= 3:
                    res.gpu_name = parts[0].strip()
                    res.vram_total_gb = float(parts[1].strip()) / 1024
                    res.vram_available_gb = float(parts[2].strip()) / 1024
                    if res.vram_total_gb > 0:
                        res.vram_used_pct = (1 - res.vram_available_gb / res.vram_total_gb) * 100
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass

    def _detect_disk(self, res: SystemResources):
        try:
            usage = shutil.disk_usage("/")
            res.disk_total_gb = usage.total / (1024 ** 3)
            res.disk_free_gb = usage.free / (1024 ** 3)
        except Exception:
            pass

    def _detect_swap(self, res: SystemResources):
        try:
            with open("/proc/meminfo") as f:
                for line in f:
                    parts = line.split()
                    if parts[0] == "SwapTotal:":
                        res.swap_total_gb = int(parts[1]) / (1024 * 1024)
                    elif parts[0] == "SwapFree:":
                        free = int(parts[1]) / (1024 * 1024)
                        res.swap_used_gb = res.swap_total_gb - free
        except Exception:
            pass
