"""
lucidfetch: replicate LLM web-search tool calls cheaply by owning the full
search -> fetch -> rank pipeline.

Quick start (tool mode - the calling model is the extractor):

    from lucidfetch import Pipeline, SqliteCache, LUCID_SEARCH_TOOL, handle_lucid_search

    pipeline = Pipeline(cache=SqliteCache())
    text = handle_lucid_search({"query": "Fluke 87V DC voltage accuracy"},
                             pipeline=pipeline)

Structured extraction mode (lucidfetch calls a cheap LLM for JSON output):

    from lucidfetch.extract import ClaudeExtractor
    specs = pipeline.run(query, keys={"accuracy": "..."}, extractor=ClaudeExtractor())

The extract package is intentionally NOT imported here - the root import
must work with core dependencies only.
"""

from lucidfetch.cache import AbstractCache, CacheMatch, SqliteCache
from lucidfetch.pipeline import Pipeline, SearchChunksResult
from lucidfetch.rank import Chunk
from lucidfetch.receipts import get_counters, lucid_savings_report
from lucidfetch.search import SearchResult, get_search_adapter
from lucidfetch.semcache import SemanticSqliteCache
from lucidfetch.status import status_report
from lucidfetch.tool import (
    LUCID_FETCH_URL_TOOL,
    LUCID_SAVE_FINDING_TOOL,
    LUCID_SEARCH_TOOL,
    get_default_pipeline,
    handle_lucid_fetch_url,
    handle_lucid_save_finding,
    handle_lucid_search,
)

__version__ = "0.1.3"

__all__ = [
    "get_counters",
    "lucid_savings_report",
    "status_report",
    "Pipeline",
    "SearchChunksResult",
    "AbstractCache",
    "CacheMatch",
    "SqliteCache",
    "SemanticSqliteCache",
    "Chunk",
    "SearchResult",
    "get_search_adapter",
    "LUCID_SEARCH_TOOL",
    "LUCID_SAVE_FINDING_TOOL",
    "LUCID_FETCH_URL_TOOL",
    "handle_lucid_save_finding",
    "handle_lucid_fetch_url",
    "handle_lucid_search",
    "get_default_pipeline",
    "__version__",
]
