"""Source Crawler — exploration limitée de pages web."""
from __future__ import annotations

import logging
import re
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set
from urllib.parse import urljoin, urlparse

import httpx

_log = logging.getLogger("orion.source_crawler")

_DEFAULT_CONFIG = {
    "max_depth": 2,
    "max_pages": 50,
    "timeout_sec": 20,
    "store_raw_html": False,
}


class CrawlResult:
    """Résultat d'une page crawlée."""

    def __init__(self, url: str):
        self.url = url
        self.title: str = ""
        self.summary: str = ""
        self.outgoing_links: List[str] = []
        self.keywords: List[str] = []
        self.language: str = ""
        self.checked_at: str = datetime.now(timezone.utc).isoformat()
        self.parent_url: str = ""
        self.depth: int = 0
        self.latency_ms: int = 0
        self.error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "url": self.url, "title": self.title,
            "summary": self.summary[:500],
            "outgoing_links_count": len(self.outgoing_links),
            "keywords": self.keywords[:20],
            "language": self.language,
            "checked_at": self.checked_at,
            "parent_url": self.parent_url,
            "depth": self.depth,
            "latency_ms": self.latency_ms,
            "error": self.error,
        }


class SourceCrawler:
    """Crawler limité pour explorer des sources web."""

    def __init__(self, config: Optional[Dict] = None):
        cfg = {**_DEFAULT_CONFIG, **(config or {})}
        self._max_depth: int = cfg["max_depth"]
        self._max_pages: int = cfg["max_pages"]
        self._timeout: float = cfg["timeout_sec"]
        self._store_html: bool = cfg["store_raw_html"]

    async def crawl(self, start_url: str, max_depth: Optional[int] = None,
                    max_pages: Optional[int] = None) -> List[CrawlResult]:
        """Crawl à partir d'une URL de départ."""
        max_d = max_depth if max_depth is not None else self._max_depth
        max_p = max_pages if max_pages is not None else self._max_pages

        visited: Set[str] = set()
        results: List[CrawlResult] = []
        queue: deque = deque([(start_url, 0, "")])

        async with httpx.AsyncClient(
            timeout=self._timeout,
            follow_redirects=True,
            headers={"User-Agent": "Orion/3.0 Crawler"},
        ) as http:
            while queue and len(results) < max_p:
                url, depth, parent = queue.popleft()
                if url in visited or depth > max_d:
                    continue
                visited.add(url)

                cr = await self._fetch_page(http, url, depth, parent)
                results.append(cr)

                if cr.error or depth >= max_d:
                    continue

                base_domain = urlparse(url).netloc
                for link in cr.outgoing_links:
                    link_domain = urlparse(link).netloc
                    if link not in visited and link_domain == base_domain:
                        queue.append((link, depth + 1, url))

        _log.info("crawl %s: %d pages, max_depth=%d", start_url, len(results), max_d)
        return results

    async def _fetch_page(self, http: httpx.AsyncClient, url: str,
                          depth: int, parent: str) -> CrawlResult:
        cr = CrawlResult(url)
        cr.depth = depth
        cr.parent_url = parent

        t0 = time.monotonic()
        try:
            r = await http.get(url)
            cr.latency_ms = int((time.monotonic() - t0) * 1000)

            if r.status_code != 200:
                cr.error = f"HTTP {r.status_code}"
                return cr

            ct = r.headers.get("content-type", "")
            if "text/html" not in ct:
                cr.error = f"not HTML: {ct}"
                return cr

            html = r.text[:100000]
            cr.title = self._extract_title(html)
            cr.summary = self._extract_text_summary(html)
            cr.outgoing_links = self._extract_links(url, html)
            cr.keywords = self._extract_keywords(html)
            cr.language = self._detect_lang(html)

        except Exception as e:
            cr.latency_ms = int((time.monotonic() - t0) * 1000)
            cr.error = f"{type(e).__name__}: {e}"

        return cr

    def _extract_title(self, html: str) -> str:
        m = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
        return re.sub(r"\s+", " ", m.group(1).strip())[:200] if m else ""

    def _extract_text_summary(self, html: str) -> str:
        text = re.sub(r"<script[^>]*>.*?</script>", "", html, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r"<style[^>]*>.*?</style>", "", text, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        return text[:500]

    def _extract_links(self, base_url: str, html: str) -> List[str]:
        links = []
        seen = set()
        for m in re.finditer(r'href=["\']([^"\'#]+)', html):
            href = m.group(1)
            if href.startswith("javascript:") or href.startswith("mailto:"):
                continue
            full = urljoin(base_url, href) if not href.startswith("http") else href
            full = full.split("#")[0].split("?")[0]
            if full not in seen:
                seen.add(full)
                links.append(full)
        return links[:100]

    def _extract_keywords(self, html: str) -> List[str]:
        m = re.search(r'<meta\s+name=["\']keywords["\']\s+content=["\']([^"\']+)',
                      html, re.IGNORECASE)
        if m:
            return [k.strip() for k in m.group(1).split(",")][:20]
        return []

    def _detect_lang(self, html: str) -> str:
        m = re.search(r'<html[^>]*\slang=["\']([^"\']+)', html, re.IGNORECASE)
        return m.group(1)[:5] if m else ""
