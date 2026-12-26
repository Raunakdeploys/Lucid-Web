"""Offline compatibility checks for coding-agent MCP integration."""


def test_mcp_fastmcp_version_1_api_is_available():
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("lucidfetch-compat")
    assert server.name == "lucidfetch-compat"


def test_coding_agent_tool_names_are_stable():
    from lucidfetch.tool import (
        LUCID_FETCH_URL_TOOL,
        LUCID_SAVE_FINDING_TOOL,
        LUCID_SEARCH_TOOL,
    )

    assert LUCID_SEARCH_TOOL["name"] == "lucid_search"
    assert LUCID_FETCH_URL_TOOL["name"] == "lucid_fetch_url"
    assert LUCID_SAVE_FINDING_TOOL["name"] == "lucid_save_finding"
