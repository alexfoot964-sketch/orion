"""Source Scout — découverte de nouvelles sources d'information."""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin, urlparse

from .source_registry import SourceRegistry

_log = logging.getLogger("orion.source_scout")

_URL_RE = re.compile(r'https?://[^\s<>"\')\]]+', re.IGNORECASE)
_ONION_RE = re.compile(r'https?://[a-z2-7]{16,56}\.onion[^\s<>"\')\]]*', re.IGNORECASE)


class SourceScout:
    """Découvre de nouvelles sources à partir de texte, fichiers, et liens."""

    def __init__(self, registry: SourceRegistry):
        self._registry = registry

    def extract_urls(self, text: str) -> List[str]:
        """Extrait toutes les URLs d'un texte."""
        urls = _URL_RE.findall(text)
        return [self.normalize_url(u) for u in urls]

    def extract_onion_urls(self, text: str) -> List[str]:
        """Extrait les URLs .onion d'un texte."""
        return _ONION_RE.findall(text)

    def normalize_url(self, url: str) -> str:
        """Normalise une URL (trailing slash, fragments)."""
        url = url.rstrip("/.,;:!?)>]}")
        parsed = urlparse(url)
        normalized = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        if parsed.query:
            normalized += f"?{parsed.query}"
        return normalized

    def deduplicate_sources(self, urls: List[str]) -> List[str]:
        """Déduplique les URLs en normalisant."""
        seen = set()
        unique = []
        for url in urls:
            norm = self.normalize_url(url)
            domain = urlparse(norm).netloc
            if domain and norm not in seen:
                seen.add(norm)
                unique.append(norm)
        return unique

    def import_from_text(self, text: str, topic: str = "",
                         category: str = "") -> List[str]:
        """Importe les URLs trouvées dans un texte vers le registry."""
        urls = self.extract_urls(text)
        urls += self.extract_onion_urls(text)
        urls = self.deduplicate_sources(urls)
        added = []
        for url in urls:
            network = "onion" if ".onion" in url else "clearnet"
            sid = self._registry.add_source(
                url, topic=topic, category=category, network=network,
                discovered_from="text_import",
            )
            if sid:
                added.append(url)
        return added

    def import_from_file(self, path: str, topic: str = "",
                         category: str = "") -> List[str]:
        """Importe les URLs d'un fichier."""
        try:
            text = open(path, encoding="utf-8", errors="ignore").read()
            return self.import_from_text(text, topic=topic, category=category)
        except Exception as e:
            _log.error("import_from_file error: %s", e)
            return []

    async def discover_from_page(self, url: str, html: str,
                                 topic: str = "", max_links: int = 50) -> List[str]:
        """Extrait les liens sortants d'une page et les importe."""
        links = re.findall(r'href=["\']([^"\']+)', html[:50000])
        urls = []
        for link in links[:max_links]:
            if link.startswith("http"):
                urls.append(link)
            elif link.startswith("/"):
                urls.append(urljoin(url, link))

        urls = self.deduplicate_sources(urls)
        urls = [u for u in urls if urlparse(u).netloc != urlparse(url).netloc]

        added = []
        for u in urls[:max_links]:
            network = "onion" if ".onion" in u else "clearnet"
            sid = self._registry.add_source(
                u, topic=topic, network=network,
                discovered_from=url, trust_score=0.3,
            )
            if sid:
                added.append(u)
        return added

    async def discover_sources(self, query: str, checker=None,
                               max_results: int = 20) -> List[Dict[str, Any]]:
        """Découvre des sources pertinentes pour un sujet.

        Utilise les sources déjà connues + les liens sortants.
        """
        existing = self._registry.search_sources(query=query, limit=max_results)
        results = [s.to_dict() for s in existing]

        if checker and len(results) < max_results:
            for src in existing[:5]:
                check = await checker.check_http(src.url)
                if check.alive and check.metadata:
                    html_links = await self.discover_from_page(
                        src.url, "", topic=query,
                    )
                    for link in html_links[:5]:
                        results.append({"url": link, "source": "discovered"})

        return results[:max_results]
