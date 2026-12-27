"""
Top-level pipeline orchestrator: search -> fetch -> chunk -> rank [-> extract].

Two entry points:

- Pipeline.search_chunks(query): tool mode. Returns ranked, source-labeled
  chunks for a calling LLM to reason over (the model IS the extractor).
- Pipeline.run(query, keys, extractor): structured extraction mode. Runs
  search_chunks() then a cheap LLM extraction call returning JSON.

Every stage is injected as an abstract interface (composition), so swapping
a search provider, ranker cascade, or cache requires zero changes here.
Error boundary: search adapter exceptions PROPAGATE from this layer -
callers embedding this in an agent loop should catch at the tool handler
(see lucidfetch/tool.py). Per-URL fetch failures are skipped and reported in
SearchChunksResult.failed_urls instead of raising.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from lucidfetch.cache import AbstractCache
from lucidfetch.config import (
    DEFAULT_FETCH_WORKERS,
    DEFAULT_N_RESULTS,
    DEFAULT_TOKEN_BUDGET,
)
from lucidfetch.extract.base import AbstractExtractor
from lucidfetch.fetch import fetch, fetch_all
from lucidfetch.rank import AbstractRanker, Chunk, chunk_text, default_rankers
from lucidfetch.search import AbstractSearchAdapter, SearchResult, get_search_adapter

logger = logging.getLogger(__name__)


@dataclass
class SearchChunksResult:
    """Everything produced by one search_chunks() run.

    Attributes:
        query: The query that was searched.
        chunks: Final ranked chunks, best first.
        results: Raw search hits (empty on a query-level cache hit - the
            cached chunks already carry their source url/title).
        failed_urls: URLs whose fetch returned no text and were skipped.
        from_cache: True if the whole result came from the query-level cache.
        elapsed_secs: Wall time for the run.
    """

    query: str
    chunks: list[Chunk]
    results: list[SearchResult] = field(default_factory=list)
    failed_urls: list[str] = field(default_factory=list)
    from_cache: bool = False
    elapsed_secs: float = 0.0
    # Cache provenance: kind is "exact" | "semantic" | None (fresh run);
    # matched_query is the cached query a semantic hit matched against.
    cache_kind: str | None = None
    matched_query: str | None = None
    cache_age_secs: float | None = None
    # Volatility class used for this run (hint, classifier, or stored).
    freshness: str | None = None


class Pipeline:
    """Orchestrates search -> fetch -> chunk -> rank with optional caching.

    All collaborators are injected; defaults come from config. The cache is
    transparent - passing cache=None gives identical results, just slower.

    Args:
        search: Search adapter. Defaults to get_search_adapter() (config
            provider, currently DDG).
        rankers: Ranking cascade applied in order. Defaults to the shared
            default cascade controlled by use_biencoder/use_crossencoder.
        cache: Optional cache layer (page text + final chunks).
        n_results: Search results to retrieve per query.
        max_workers: Thread pool size for concurrent URL fetching.
        use_biencoder: Include the bi-encoder stage in the default cascade.
            Ignored if `rankers` is given.
        use_crossencoder: Include the cross-encoder stage in the default
            cascade. Ignored if `rankers` is given.
    """

    def __init__(
        self,
        search: AbstractSearchAdapter | None = None,
        rankers: Sequence[AbstractRanker] | None = None,
        cache: AbstractCache | None = None,
        n_results: int = DEFAULT_N_RESULTS,
        max_workers: int = DEFAULT_FETCH_WORKERS,
        use_biencoder: bool = True,
        use_crossencoder: bool = True,
    ) -> None:
        self._search = search if search is not None else get_search_adapter()
        self._rankers = (
            list(rankers)
            if rankers is not None
            else default_rankers(use_biencoder, use_crossencoder)
        )
        self._cache = cache
        self._n_results = n_results
        self._max_workers = max_workers

    def fetch_page(
        self,
        url: str,
        use_cache: bool = True,
        account: dict[str, str] | None = None,
    ) -> str | None:
        """Return one page's FULL extracted text, cache-first.

        The pages cache stores complete extracted text (chunks are the
        bounded view of it), so pages the pipeline has already touched
        serve instantly. Fresh fetches go through the normal extraction
        chain and are cached for future queries too.

        Args:
            url: The page URL.
            use_cache: When False, always refetch (still stores).
            account: Optional credentials. Authenticated content never uses
                shared page or query caches.

        Returns:
            Extracted text, or None when the fetch/extraction failed.
        """
        cache_allowed = use_cache and account is None
        if cache_allowed and self._cache is not None:
            text = self._cache.get_page(url)
            if text is not None:
                self.bump_stats(lucid_fetch_url_cache_hits=1)
                return text
        text = fetch(url, account=account) if account is not None else fetch(url)
        if text and self._cache is not None and account is None:
            self._cache.set_page(url, text)
        self.bump_stats(lucid_fetch_url_fetches=1)
        return text

    def fetch_document(
        self,
        url: str,
        use_cache: bool = True,
        account: dict[str, str] | None = None,
    ):
        """Fetch an HTML page with sanitized HTML, dates, and blocker warnings.

        PDF URLs fall back cleanly to fetch_page() and return a minimal
        FetchedDocument so callers can consume one uniform shape.
        """
        from lucidfetch.fetch.html import FetchedDocument, HTMLFetcher

        if url.lower().split("#", 1)[0].split("?", 1)[0].endswith(".pdf"):
            text = self.fetch_page(url, use_cache=use_cache, account=account)
            if not text:
                return None
            return FetchedDocument(url=url, final_url=url, text=text)

        doc = HTMLFetcher().fetch_document(url, account=account)
        if doc is None:
            return None
        if doc.text and self._cache is not None and account is None:
            self._cache.set_page(url, doc.text)
        self.bump_stats(lucid_fetch_url_fetches=1)
        return doc

    def store_chunks(self, query: str, chunks: list[Chunk],
                     freshness: str | None = None) -> None:
        """Write chunks into the query cache under this pipeline's key.

        Exists so callers (e.g. the lucid_save_finding tool) can contribute cache
        entries without reaching into cache internals. No-op without a
        cache.
        """
        if self._cache is not None:
            self._cache.store(query, self._search.provider_name,
                              self._n_results, chunks, freshness=freshness)

    def bump_stats(self, **deltas: float) -> None:
        """Accumulate usage counters for cost receipts (lucidfetch.receipts).

        No-op without a stats-capable cache - receipts are an optional
        byproduct of the cache file, never a pipeline requirement.
        """
        bump = getattr(self._cache, "bump_stats", None)
        if bump is not None:
            bump(**deltas)

    def search_chunks(
        self,
        query: str,
        n_results: int | None = None,
        use_cache: bool = True,
        freshness: str | None = None,
        search_adapter: AbstractSearchAdapter | None = None,
        search_query: str | None = None,
        rankers: Sequence[AbstractRanker] | None = None,
        on_search_results: Callable[[list[SearchResult]], None] | None = None,
        account: dict[str, str] | None = None,
    ) -> SearchChunksResult:
        """Run search -> fetch (concurrent, cached) -> chunk -> rank.

        Args:
            query: The search query.
            n_results: Override the instance default for this call.
            use_cache: When False, skip both query- and page-cache reads,
                but still store fetched pages and the fresh result.
            freshness: Volatility class ("realtime" | "recent" | "stable")
                controlling cache TTL. When None, the library classifier
                decides. A caller hint is authoritative - in tool mode the
                calling model has context the classifier lacks.
            search_adapter: Optional per-call provider, used when a request
                supplies a dedicated search endpoint.
            search_query: Optional query variant for candidate discovery;
                ranking and result provenance continue to use `query`.
            rankers: Optional per-call ranking stages. Custom stages bypass
                query-result caching so their output cannot pollute the
                pipeline's default ranking cache.
            on_search_results: Called as soon as candidate search completes,
                before page fetching and ranking.
            account: Optional credentials for approved benchmark test sites.
                Authenticated requests bypass shared query and page caches.

        Returns:
            A SearchChunksResult with ranked chunks and run metadata.

        Raises:
            Whatever the search adapter raises on network/API failure -
            this is the library layer; agent-loop callers should catch at
            the tool handler.
        """
        start = time.perf_counter()
        n = n_results if n_results is not None else self._n_results
        if search_adapter is None:
            search_adapter = self._search
        active_rankers = self._rankers if rankers is None else rankers
        use_query_cache = (
            rankers is None and search_query is None and account is None
        )

        if freshness is None and self._cache is not None:
            from lucidfetch.volatility import classify_freshness
            freshness = classify_freshness(query)

        if self._cache is not None and use_cache and use_query_cache:
            match = self._cache.lookup(query, search_adapter.provider_name, n,
                                       freshness=freshness)
            if match is not None:
                self.bump_stats(searches_total=1,
                                **{f"cache_hits_{match.kind}": 1})
                return SearchChunksResult(
                    query=query,
                    chunks=match.chunks,
                    from_cache=True,
                    elapsed_secs=time.perf_counter() - start,
                    cache_kind=match.kind,
                    matched_query=match.matched_query,
                    cache_age_secs=match.age_secs,
                    freshness=match.freshness or freshness,
                )

        results = search_adapter.search(search_query or query, n_results=n)
        if on_search_results is not None:
            on_search_results(results)
        by_url = {r.url: r for r in results}

        # A forced refresh must bypass page text too, or a new search can
        # still return stale evidence from a previously cached URL.
        pages: dict[str, str] = {}
        to_fetch: list[str] = []
        for url in by_url:
            text = (
                self._cache.get_page(url)
                if self._cache is not None and use_cache and account is None
                else None
            )
            if text is not None:
                pages[url] = text
            else:
                to_fetch.append(url)
        cached_pages = len(pages)

        if account is None:
            fetched = fetch_all(to_fetch, max_workers=self._max_workers)
        else:
            fetched = fetch_all(
                to_fetch,
                max_workers=self._max_workers,
                account=account,
            )
        failed_urls: list[str] = []
        for url, text in fetched.items():
            if text is None:
                failed_urls.append(url)
                continue
            pages[url] = text
            if self._cache is not None and account is None:
                self._cache.set_page(url, text)

        all_chunks: list[Chunk] = []
        for url, text in pages.items():
            r = by_url[url]
            all_chunks.extend(chunk_text(text, url=url, title=r.title))

        chunks = all_chunks
        for ranker in active_rankers:
            chunks = ranker.rank(query, chunks)

        if self._cache is not None and use_query_cache:
            self._cache.store(query, search_adapter.provider_name, n, chunks,
                              freshness=freshness)
        self.bump_stats(searches_total=1, fresh_searches=1,
                        pages_fetched=len(to_fetch),
                        pages_from_cache=cached_pages)

        logger.info(
            "search_chunks(%r): %d results, %d fetched (%d cached, %d failed), "
            "%d chunks -> %d ranked",
            query, len(results), len(to_fetch), cached_pages,
            len(failed_urls), len(all_chunks), len(chunks),
        )
        return SearchChunksResult(
            query=query,
            chunks=chunks,
            results=results,
            failed_urls=failed_urls,
            elapsed_secs=time.perf_counter() - start,
            freshness=freshness,
        )

    def run(
        self,
        query: str,
        keys: dict[str, str],
        extractor: AbstractExtractor,
        budget_chars: int = DEFAULT_TOKEN_BUDGET,
    ) -> dict[str, str | None]:
        """Full pipeline: search_chunks() then structured LLM extraction.

        Args:
            query: The search query.
            keys: Mapping of field_name -> short description of what to
                extract, e.g. {"accuracy": "measurement accuracy with units"}.
            extractor: LLM extraction adapter (Claude, GPT, Gemini, Groq).
            budget_chars: Max characters of ranked context sent to the LLM.

        Returns:
            Dict mapping each requested key to its extracted value (or None).
        """
        result = self.search_chunks(query)
        return extractor.extract(result.chunks, keys, budget_chars=budget_chars)


__all__ = ["Pipeline", "SearchChunksResult"]
