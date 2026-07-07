"""
core/media_player.py — Lecteur média intégré à Orion.

Wraps mpv avec:
  - Détection auto HDMI / analog / SPDIF
  - Hardware decode nvdec (GT 730) avec fallback software
  - Contrôle via IPC socket (play/pause/stop/seek/volume)
  - YouTube search + download + play en une commande
  - Gestion du cycle de vie du process mpv
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

_log = logging.getLogger("orion.media")

MEDIA_DIR = Path("/tmp/orion_media")
MPV_SOCKET = "/tmp/orion_mpv_socket"
YT_DLP = shutil.which("yt-dlp") or "yt-dlp"
MPV_BIN = shutil.which("mpv") or "mpv"


@dataclass
class MediaState:
    """État courant du lecteur."""
    playing: bool = False
    paused: bool = False
    path: str = ""
    title: str = ""
    duration: float = 0.0
    position: float = 0.0
    volume: int = 100
    pid: int = 0
    audio_device: str = ""
    hwdec: str = ""


class OrionMediaPlayer:
    """Lecteur média optimisé pour Orion — i7-4770 + GT 730 + HDMI TV."""

    def __init__(self):
        self.state = MediaState()
        self._proc: Optional[asyncio.subprocess.Process] = None
        MEDIA_DIR.mkdir(parents=True, exist_ok=True)

    # ── Détection audio ──────────────────────────────────────────────────────

    @staticmethod
    def detect_audio_device() -> str:
        """Détecte la meilleure sortie audio: HDMI > analog > SPDIF."""
        try:
            result = subprocess.run(
                ["pactl", "list", "sinks", "short"],
                capture_output=True, text=True, timeout=5,
            )
            sinks = result.stdout.strip().splitlines()
            hdmi = None
            analog = None
            spdif = None
            for line in sinks:
                parts = line.split("\t")
                if len(parts) < 2:
                    continue
                name = parts[1]
                if "hdmi" in name.lower():
                    hdmi = name
                elif "analog" in name.lower():
                    analog = name
                elif "iec958" in name.lower() or "spdif" in name.lower():
                    spdif = name
            # Priorité: HDMI (TV) > analog (jack) > SPDIF
            chosen = hdmi or analog or spdif
            if chosen:
                # S'assurer que c'est le default
                subprocess.run(["pactl", "set-default-sink", chosen],
                               capture_output=True, timeout=3)
                _log.info("Audio device: %s", chosen)
                return chosen
        except Exception as e:
            _log.warning("detect_audio failed: %s", e)
        return ""

    @staticmethod
    def _pulse_device_arg(sink_name: str) -> str:
        """Convertit un nom de sink PulseAudio en argument mpv."""
        if sink_name:
            return f"pulse/{sink_name}"
        return ""

    # ── Hardware decode ──────────────────────────────────────────────────────

    @staticmethod
    def detect_hwdec() -> str:
        """Détecte le meilleur décodeur hardware disponible."""
        # GT 730 Kepler + driver nouveau = PAS de hwdec fiable
        # nouveau cause CTXSW_TIMEOUT avec nvdec/vdpau → freeze total
        # On utilise le décodage software (i7-4770 gère h264 720p)
        try:
            result = subprocess.run(
                [MPV_BIN, "--hwdec=help"],
                capture_output=True, text=True, timeout=5,
            )
            # Vérifier si on est sur nouveau (pas de nvdec fiable)
            lsmod = subprocess.run(["lsmod"], capture_output=True, text=True, timeout=3)
            if "nouveau" in lsmod.stdout:
                _log.info("Driver nouveau détecté — hwdec désactivé (stabilité)")
                return "no"
            if "nvdec" in result.stdout:
                return "nvdec"
            if "vaapi" in result.stdout:
                return "vaapi"
        except Exception:
            pass
        return "no"

    # ── Build mpv command ────────────────────────────────────────────────────

    def _build_cmd(self, path: str, **kwargs) -> List[str]:
        """Construit la commande mpv optimisée."""
        audio_dev = self.detect_audio_device()
        hwdec = self.detect_hwdec()

        self.state.audio_device = audio_dev
        self.state.hwdec = hwdec

        cmd = [
            MPV_BIN,
            f"--input-ipc-server={MPV_SOCKET}",
            f"--hwdec={hwdec}",
            f"--volume={kwargs.get('volume', 100)}",
            "--ao=pulse,pipewire,alsa",
            # Software rendering — nouveau crashe avec vo=gpu (CTXSW_TIMEOUT)
            "--vo=x11",
            "--video-sync=audio",
            "--interpolation=no",
            # Sous-titres
            "--sub-auto=fuzzy",
            "--sub-font-size=42",
            # OSD
            "--osd-level=1",
            "--osd-duration=2000",
            # Pas de terminal interactif
            "--no-terminal",
            "--really-quiet",
        ]

        if audio_dev:
            cmd.append(f"--audio-device=pulse/{audio_dev}")

        # Géométrie
        geom = kwargs.get("geometry", "80%x80%")
        cmd.append(f"--geometry={geom}")

        # Fullscreen
        if kwargs.get("fullscreen", False):
            cmd.append("--fullscreen")

        # Loop
        if kwargs.get("loop", False):
            cmd.append("--loop=yes")

        # Format YouTube préféré: h264 720p max (smooth sur GT 730)
        if kwargs.get("ytdl", False):
            cmd.append("--ytdl-format=best[height<=720][vcodec*=avc]/best[height<=720]/best")

        cmd.append(path)
        return cmd

    # ── Play ─────────────────────────────────────────────────────────────────

    async def play(self, path: str, **kwargs) -> Dict[str, Any]:
        """
        Joue un fichier local ou une URL.

        Supporte:
          - Fichiers locaux: /tmp/video.mp4
          - URLs YouTube: https://youtube.com/watch?v=...
          - Recherche YouTube: "yt:synthwave mix"
        """
        # Arrêter le lecteur actuel
        await self.stop()

        # YouTube search
        if path.startswith("yt:") or path.startswith("youtube:"):
            query = path.split(":", 1)[1].strip()
            path = f"ytdl://ytsearch1:{query}"
            kwargs["ytdl"] = True

        # URL YouTube directe
        if "youtube.com" in path or "youtu.be" in path:
            kwargs["ytdl"] = True

        cmd = self._build_cmd(path, **kwargs)
        _log.info("mpv cmd: %s", " ".join(cmd[:5]))

        try:
            env = {**os.environ, "DISPLAY": ":0"}
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            self.state.playing = True
            self.state.paused = False
            self.state.path = path
            self.state.pid = self._proc.pid
            self.state.volume = kwargs.get("volume", 100)

            # Attendre un peu pour vérifier que mpv démarre
            await asyncio.sleep(0.5)
            if self._proc.returncode is not None:
                stderr = (await self._proc.stderr.read()).decode(errors="replace")
                return {"success": False, "error": f"mpv crashed: {stderr[:200]}"}

            # Extraire le titre
            title = Path(path).stem if not path.startswith("yt") else path
            self.state.title = kwargs.get("title", title)

            return {
                "success": True,
                "title": self.state.title,
                "audio": self.state.audio_device,
                "hwdec": self.state.hwdec,
                "pid": self.state.pid,
            }
        except Exception as e:
            _log.error("play failed: %s", e)
            return {"success": False, "error": str(e)}

    # ── Download + Play ──────────────────────────────────────────────────────

    async def download_and_play(self, query: str, **kwargs) -> Dict[str, Any]:
        """Cherche sur YouTube, télécharge en h264 720p, et joue."""
        MEDIA_DIR.mkdir(parents=True, exist_ok=True)
        safe_name = re.sub(r'[^\w\s-]', '', query)[:50].strip().replace(' ', '_')
        out_path = MEDIA_DIR / f"{safe_name}.mp4"

        # Download: h264 ≤720p pour smooth playback sur GT 730
        _log.info("Downloading: %s", query)
        try:
            proc = await asyncio.create_subprocess_exec(
                YT_DLP,
                "-f", "best[height<=720][vcodec*=avc]/best[height<=720]/18",
                "--no-playlist",
                "-o", str(out_path),
                f"ytsearch1:{query}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=120)
            output = stdout.decode(errors="replace")

            if proc.returncode != 0:
                return {"success": False, "error": f"download failed: {output[:200]}"}

            # Trouver le vrai fichier (yt-dlp peut changer l'extension)
            actual = None
            for ext in (".mp4", ".webm", ".mkv"):
                candidate = out_path.with_suffix(ext)
                if candidate.exists():
                    actual = candidate
                    break
            if not actual:
                # Chercher par pattern
                matches = list(MEDIA_DIR.glob(f"{safe_name}*"))
                actual = matches[0] if matches else None

            if not actual or not actual.exists():
                return {"success": False, "error": "fichier téléchargé introuvable"}

            _log.info("Downloaded: %s (%s)", actual, _fmt_size(actual.stat().st_size))

            # Extraire le titre depuis yt-dlp output
            title_match = re.search(r'\[download\] Destination: (.+)', output)
            title = title_match.group(1) if title_match else query

            return await self.play(str(actual), title=query, **kwargs)

        except asyncio.TimeoutError:
            return {"success": False, "error": "download timeout (120s)"}
        except Exception as e:
            return {"success": False, "error": str(e)}

    # ── IPC Commands (mpv socket) ────────────────────────────────────────────

    async def _ipc_command(self, *args) -> Optional[Any]:
        """Envoie une commande à mpv via le socket IPC."""
        if not os.path.exists(MPV_SOCKET):
            return None
        try:
            reader, writer = await asyncio.open_unix_connection(MPV_SOCKET)
            cmd = json.dumps({"command": list(args)}) + "\n"
            writer.write(cmd.encode())
            await writer.drain()
            data = await asyncio.wait_for(reader.readline(), timeout=2)
            writer.close()
            await writer.wait_closed()
            return json.loads(data.decode()) if data else None
        except Exception as e:
            _log.debug("ipc failed: %s", e)
            return None

    async def pause(self) -> Dict[str, Any]:
        """Toggle pause."""
        result = await self._ipc_command("cycle", "pause")
        self.state.paused = not self.state.paused
        return {"success": True, "paused": self.state.paused}

    async def stop(self) -> Dict[str, Any]:
        """Arrête la lecture."""
        if self._proc and self._proc.returncode is None:
            try:
                self._proc.terminate()
                await asyncio.wait_for(self._proc.wait(), timeout=3)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
        self._proc = None
        self.state = MediaState()
        # Cleanup socket
        try:
            os.unlink(MPV_SOCKET)
        except OSError:
            pass
        return {"success": True}

    async def set_volume(self, vol: int) -> Dict[str, Any]:
        """Change le volume (0-150)."""
        vol = max(0, min(150, vol))
        await self._ipc_command("set_property", "volume", vol)
        self.state.volume = vol
        return {"success": True, "volume": vol}

    async def seek(self, seconds: float) -> Dict[str, Any]:
        """Seek relatif en secondes."""
        await self._ipc_command("seek", seconds, "relative")
        return {"success": True, "seeked": seconds}

    async def fullscreen(self) -> Dict[str, Any]:
        """Toggle fullscreen."""
        await self._ipc_command("cycle", "fullscreen")
        return {"success": True}

    async def get_status(self) -> Dict[str, Any]:
        """Retourne l'état complet du lecteur."""
        if self._proc and self._proc.returncode is None:
            # Lire position/duration via IPC
            pos = await self._ipc_command("get_property", "time-pos")
            dur = await self._ipc_command("get_property", "duration")
            paused = await self._ipc_command("get_property", "pause")
            if pos and "data" in pos:
                self.state.position = pos["data"]
            if dur and "data" in dur:
                self.state.duration = dur["data"]
            if paused and "data" in paused:
                self.state.paused = paused["data"]
            self.state.playing = True
        else:
            self.state.playing = False

        return {
            "playing": self.state.playing,
            "paused": self.state.paused,
            "title": self.state.title,
            "path": self.state.path,
            "position": round(self.state.position, 1),
            "duration": round(self.state.duration, 1),
            "volume": self.state.volume,
            "audio_device": self.state.audio_device,
            "hwdec": self.state.hwdec,
            "pid": self.state.pid,
        }

    # ── Cleanup ──────────────────────────────────────────────────────────────

    async def cleanup_old_media(self, max_age_hours: int = 24):
        """Supprime les fichiers média de plus de N heures."""
        cutoff = time.time() - (max_age_hours * 3600)
        removed = 0
        for f in MEDIA_DIR.iterdir():
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink()
                removed += 1
        return removed


def _fmt_size(size_bytes: int) -> str:
    """Format bytes en human-readable."""
    for unit in ("B", "KB", "MB", "GB"):
        if size_bytes < 1024:
            return f"{size_bytes:.1f}{unit}"
        size_bytes /= 1024
    return f"{size_bytes:.1f}TB"
