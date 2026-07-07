"""Source Checker — vérifie l'état et les métadonnées des sources."""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

_log = logging.getLogger("orion.source_checker")

_CHECKS_PATH = Path(__file__).resolve().parent.parent / "data" / "sources" / "source_checks.jsonl"
_TOR_PROXY = "socks5h://127.0.0.1:9050"


class CheckResult:
    """Résultat d'une vérification de source."""

    def __init__(self):
        self.url: str = ""
        self.alive: bool = False
        self.status_code: int = 0
        self.latency_ms: int = 0
        self.title: str = ""
        self.language: str = ""
        self.content_type: str = ""
        self.content_length: int = 0
        self.error: Optional[str] = None
        self.metadata: Dict[str, Any] = {}
        self.checked_at: str = datetime.now(timezone.utc).isoformat()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "url": self.url, "alive": self.alive,
            "status_code": self.status_code, "latency_ms": self.latency_ms,
            "title": self.title, "language": self.language,
            "content_type": self.content_type,
            "content_length": self.content_length,
            "error": self.error, "metadata": self.metadata,
            "checked_at": self.checked_at,
        }


class SourceChecker:
    """Vérifie la disponibilité et les métadonnées des sources."""

    def __init__(self, timeout: float = 20.0, tor_proxy: str = _TOR_PROXY):
        self._timeout = timeout
        self._tor_proxy = tor_proxy
        _CHECKS_PATH.parent.mkdir(parents=True, exist_ok=True)

    async def check_http(self, url: str) -> CheckResult:
        """Vérifie une URL HTTP/HTTPS."""
        result = CheckResult()
        result.url = url
        is_onion = ".onion" in url

        transport = None
        if is_onion:
            try:
                transport = httpx.AsyncHTTPTransport(proxy=self._tor_proxy)
            except Exception as e:
                result.error = f"Tor proxy non disponible: {e}"
                self._save_check(result)
                return result

        t0 = time.monotonic()
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout,
                transport=transport,
                follow_redirects=True,
                headers={"User-Agent": "Orion/3.0 SourceChecker"},
            ) as http:
                r = await http.get(url)
                result.latency_ms = int((time.monotonic() - t0) * 1000)
                result.status_code = r.status_code
                result.alive = 200 <= r.status_code < 400
                result.content_type = r.headers.get("content-type", "")
                result.content_length = len(r.content)

                if "text/html" in result.content_type:
                    html = r.text[:10000]
                    result.title = self._extract_title(html)
                    result.language = self._detect_language(html)
                    result.metadata = self._extract_metadata(html)
        except Exception as e:
            result.latency_ms = int((time.monotonic() - t0) * 1000)
            result.error = f"{type(e).__name__}: {e}"

        self._save_check(result)
        return result

    async def check_onion(self, url: str) -> CheckResult:
        """Vérifie une URL .onion via Tor."""
        return await self.check_http(url)

    def _extract_title(self, html: str) -> str:
        match = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
        if match:
            title = match.group(1).strip()
            title = re.sub(r"\s+", " ", title)
            return title[:200]
        return ""

    def _detect_language(self, html: str) -> str:
        match = re.search(r'<html[^>]*\slang=["\']([^"\']+)', html, re.IGNORECASE)
        if match:
            return match.group(1)[:5]
        lower = html[:5000].lower()
        fr_markers = ["bonjour", "bienvenue", "accueil", "connexion", "recherche"]
        en_markers = ["welcome", "home", "search", "login", "sign in"]
        fr_count = sum(1 for m in fr_markers if m in lower)
        en_count = sum(1 for m in en_markers if m in lower)
        if fr_count > en_count:
            return "fr"
        return "en"

    def _extract_metadata(self, html: str) -> Dict[str, Any]:
        meta = {}
        for match in re.finditer(
            r'<meta\s+(?:name|property)=["\']([^"\']+)["\']\s+content=["\']([^"\']*)["\']',
            html[:5000], re.IGNORECASE,
        ):
            key = match.group(1).lower()
            val = match.group(2)
            if key in ("description", "og:description", "keywords", "author",
                       "og:title", "og:type", "og:site_name"):
                meta[key] = val[:300]
        return meta

    def _save_check(self, result: CheckResult):
        try:
            with open(_CHECKS_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(result.to_dict(), ensure_ascii=False) + "\n")
        except Exception:
            pass
