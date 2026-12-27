"""
DuckDuckGo search adapter.

Uses the `ddgs` library (no API key needed) - the renamed successor to the
deprecated `duckduckgo-search` package. Default adapter for dev use and
low-volume production. Hits DDG's internal API, not an official endpoint, so
it can rate-limit under heavy load - use Brave/Serper for high-volume prod.
"""

from ddgs import DDGS
from ddgs.exceptions import DDGSException

from lucidfetch.config import (
    DDG_FALLBACK_BACKEND,
    DDG_PRIMARY_BACKEND,
    DDG_SEARCH_TIMEOUT_SECS,
)
from lucidfetch.search.base import AbstractSearchAdapter, SearchResult


def _absolute_http_results(raw: list[dict]) -> list[dict]:
    """Keep only directly fetchable HTTP(S) page URLs from a backend."""
    results = []
    for hit in raw:
        href = hit.get("href")
        if not isinstance(href, str):
            continue
        if not href.startswith(("https://", "http://")):
            continue
        results.append(hit)
    return results


class DDGSearchAdapter(AbstractSearchAdapter):
    """Search adapter backed by DuckDuckGo (free, no API key).

    Args:
        region: DDG region code, e.g. "us-en", "wt-wt" (worldwide).
        safesearch: "on", "moderate", or "off".
        timeout: Seconds before the DDG request times out.
    """

    def __init__(
        self,
        region: str = "wt-wt",
        safesearch: str = "moderate",
        timeout: int = DDG_SEARCH_TIMEOUT_SECS,
        backend: str = DDG_PRIMARY_BACKEND,
        fallback_backend: str = DDG_FALLBACK_BACKEND,
    ) -> None:
        self._region = region
        self._safesearch = safesearch
        self._timeout = timeout
        self._backend = backend
        self._fallback_backend = fallback_backend

    def _search_backend(
        self,
        query: str,
        n_results: int,
        backend: str,
    ) -> list[dict]:
        with DDGS(timeout=self._timeout) as ddgs:
            return ddgs.text(
                query,
                region=self._region,
                safesearch=self._safesearch,
                max_results=n_results,
                backend=backend,
            )

    def search(self, query: str, n_results: int = 10) -> list[SearchResult]:
        """Run a DuckDuckGo text search and return the top results.

        Args:
            query: The search query string.
            n_results: Maximum number of results to return.

        Returns:
            A list of SearchResult objects ordered by relevance (rank=1 is best).
            May return fewer than n_results if DDG returns fewer hits.
        """
        primary_error: DDGSException | None = None
        try:
            raw = self._search_backend(query, n_results, self._backend)
        except DDGSException as exc:
            primary_error = exc
            raw = []

        usable = _absolute_http_results(raw)
        if not usable and self._fallback_backend != self._backend:
            try:
                fallback = self._search_backend(
                    query, n_results, self._fallback_backend
                )
                usable = _absolute_http_results(fallback)
            except DDGSException:
                if primary_error is not None:
                    raise primary_error
                raise

        if not usable and primary_error is not None:
            raise primary_error

        return [
            SearchResult(
                url=hit["href"],
                title=hit.get("title") or "",
                snippet=hit.get("body") or "",
                rank=i + 1,  # 1-based rank, position in DDG result list
            )
            for i, hit in enumerate(usable)
        ]

    @property
    def provider_name(self) -> str:
        return "ddg"
