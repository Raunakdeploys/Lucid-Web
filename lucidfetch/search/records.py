"""Zero-key direct-record and Wikipedia candidate helpers for /find."""

from __future__ import annotations

import logging
import os
import re
from urllib.parse import quote, urlsplit

import requests

from lucidfetch.fetch.base import BROWSER_HEADERS
from lucidfetch.search.base import SearchResult
from lucidfetch.security import safe_http_get

logger = logging.getLogger(__name__)

_RFC_RE = re.compile(r"\brfc[\s\-]?(\d{3,5})\b", re.IGNORECASE)
_PEP_RE = re.compile(r"\bpep[\s\-]?(\d{1,4})\b", re.IGNORECASE)
_WIKI_API = "https://en.wikipedia.org/w/api.php"
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def headers_for_url(
    url: str, base_headers: dict[str, str] | None = None
) -> dict[str, str]:
    """Attach SEC_CONTACT User-Agent only for sec.gov requests."""
    headers = dict(base_headers or BROWSER_HEADERS)
    host = (urlsplit(url).hostname or "").lower()
    if host == "sec.gov" or host.endswith(".sec.gov"):
        contact = os.environ.get("SEC_CONTACT", "").strip()
        if contact:
            headers["User-Agent"] = f"lucidfetch/0.1 ({contact})"
    return headers


def direct_record_candidates(query: str) -> list[SearchResult]:
    """Resolve explicitly named standards (RFC, PEP) directly."""
    results: list[SearchResult] = []
    seen: set[str] = set()
    for match in _RFC_RE.finditer(query):
        num = match.group(1)
        url = f"https://www.rfc-editor.org/rfc/rfc{num}.html"
        if url not in seen:
            seen.add(url)
            results.append(
                SearchResult(
                    url=url,
                    title=f"RFC {num}",
                    snippet=f"Official RFC {num} specification at rfc-editor.org.",
                    rank=len(results) + 1,
                )
            )
    for match in _PEP_RE.finditer(query):
        num = int(match.group(1))
        url = f"https://peps.python.org/pep-{num:04d}/"
        if url not in seen:
            seen.add(url)
            results.append(
                SearchResult(
                    url=url,
                    title=f"PEP {num}",
                    snippet=f"Official Python Enhancement Proposal PEP {num}.",
                    rank=len(results) + 1,
                )
            )
    return results


def wikipedia_candidates(
    query: str,
    *,
    limit: int = 3,
    timeout: int = 4,
) -> list[SearchResult]:
    """Search English Wikipedia via MediaWiki API (no key required)."""
    if not query.strip():
        return []
    url = (
        f"{_WIKI_API}?action=query&list=search&format=json"
        f"&srlimit={max(1, min(limit, 5))}&srsearch={quote(query.strip())}"
    )
    try:
        resp, _ = safe_http_get(
            url,
            timeout=timeout,
            headers={"User-Agent": "lucidfetch/0.1 (local agent search)"},
        )
        try:
            payload = resp.json()
        finally:
            resp.close()
    except (requests.RequestException, ValueError) as exc:
        logger.debug("wikipedia lookup failed for %r: %s", query, exc)
        return []

    hits = payload.get("query", {}).get("search", [])
    results: list[SearchResult] = []
    for index, hit in enumerate(hits, start=1):
        title = str(hit.get("title", "")).strip()
        if not title:
            continue
        slug = quote(title.replace(" ", "_"), safe="_(),.-'")
        snippet = _HTML_TAG_RE.sub("", str(hit.get("snippet", ""))).strip()
        results.append(
            SearchResult(
                url=f"https://en.wikipedia.org/wiki/{slug}",
                title=f"{title} - Wikipedia",
                snippet=snippet,
                rank=index,
            )
        )
    return results


__all__ = [
    "direct_record_candidates",
    "headers_for_url",
    "wikipedia_candidates",
]
