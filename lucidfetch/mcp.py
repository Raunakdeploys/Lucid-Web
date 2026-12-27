"""
MCP server: lucidfetch as a plugin for Claude Code, Claude Desktop, and any
other MCP client.

Local stdio server exposing two tools:
  - lucid_search: the full pipeline (search -> fetch -> rank -> compress)
    with cache provenance, force_fresh, and freshness hints - the same
    contract as the library's LUCID_SEARCH_TOOL.
  - lucid_savings_report: the cost receipt for this machine's cache.

Run directly via the console script:  lucidfetch-mcp
Claude Code registration:             claude mcp add lucidfetch lucidfetch-mcp

One server per machine is the supported shape: the semantic cache assumes
a single process owns the cache file, and stdio gives exactly that.

Requires the MCP SDK, included in the core package dependencies.
"""

from __future__ import annotations

import os
import sys
import threading


def main() -> None:
    """Start the stdio MCP server (console script entry point)."""
    from lucidfetch._env import load_env_for_entry_point
    load_env_for_entry_point()
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError:
        sys.exit(
            "lucidfetch-mcp requires the MCP SDK. Reinstall the project with "
            "`python -m pip install -e .`."
        )

    from lucidfetch.receipts import lucid_savings_report as _lucid_savings_report
    from lucidfetch.status import status_report as _status_report
    from lucidfetch.tool import (
        LUCID_FETCH_URL_TOOL,
        LUCID_SAVE_FINDING_TOOL,
        LUCID_SEARCH_TOOL,
        get_default_pipeline,
        handle_lucid_fetch_url,
        handle_lucid_save_finding,
        handle_lucid_search,
    )
    from lucidfetch.update_check import available_update

    server = FastMCP("lucidfetch")
    # One pipeline for the server's lifetime: encoder models stay warm and
    # the sqlite cache stays open across every tool call.
    pipeline = get_default_pipeline()
    # Counter snapshot at startup: lucid_savings_report shows "this session"
    # (since the server started) alongside the lifetime total.
    from lucidfetch.config import DEFAULT_CACHE_DB
    from lucidfetch.receipts import get_counters
    cache_db = os.environ.get("LUCIDFETCH_CACHE_DB") or DEFAULT_CACHE_DB
    session_baseline = get_counters(db_path=cache_db)

    @server.tool(description=LUCID_SEARCH_TOOL["description"])
    def lucid_search(query: str, force_fresh: bool = False,
                   freshness: str | None = None,
                   full_results: bool = False) -> str:
        """Search the web and return ranked, source-labeled excerpts.

        Args:
            query: A focused web search query.
            force_fresh: Bypass query and page caches for live data.
            freshness: "realtime" | "recent" | "stable" - how fast this
                query's answer changes; controls cache lifetime.
            full_results: Set true for lists/rankings/enumerations -
                returns uncompressed excerpts so items are not trimmed
                (still excerpts, not full pages).
        """
        return handle_lucid_search(
            {"query": query, "force_fresh": force_fresh,
             "freshness": freshness, "full_results": full_results},
            pipeline=pipeline,
        )

    @server.tool(description=LUCID_FETCH_URL_TOOL["description"])
    def lucid_fetch_url(url: str) -> str:
        """Fetch one page's full extracted text under a budget.

        Args:
            url: The page URL, usually from a lucid_search [Source: ...] label.
        """
        return handle_lucid_fetch_url({"url": url}, pipeline=pipeline)

    @server.tool(description=LUCID_SAVE_FINDING_TOOL["description"])
    def lucid_save_finding(query: str, content: str,
                     source_url: str | None = None) -> str:
        """Cache a fact learned outside lucid_search, marked unverified.

        Args:
            query: The search query this finding answers.
            content: The factual content, a few sentences.
            source_url: URL of the original source, if known.
        """
        return handle_lucid_save_finding(
            {"query": query, "content": content, "source_url": source_url},
            pipeline=pipeline,
        )

    @server.tool()
    def status() -> str:
        """Setup status: which search engines have keys and will serve,
        which optional features are on or degraded, cache location, and
        the env-var configuration surface."""
        return _status_report()

    @server.tool()
    def lucid_savings_report() -> str:
        """What lucidfetch has saved vs hosted web-search pricing: this
        session (since the server started) plus the lifetime total."""
        report = _lucid_savings_report(db_path=cache_db, baseline=session_baseline)
        notice = available_update()
        return report + ("\n\n" + notice if notice else "")

    # Warm the update check off the handshake path so the first
    # lucid_savings_report call is instant either way.
    threading.Thread(target=available_update, daemon=True).start()
    server.run()  # stdio transport


if __name__ == "__main__":
    main()
