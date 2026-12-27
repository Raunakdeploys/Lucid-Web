"""Distribution metadata and local coding-agent configuration stay in sync.

These checks cover package metadata and both checked-in MCP configurations.
"""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _pyproject_text() -> str:
    return (ROOT / "pyproject.toml").read_text()


def _pyproject_version() -> str:
    # Regex instead of tomllib: tomllib is 3.11+ and CI runs 3.10.
    return re.search(r'^version = "([^"]+)"$', _pyproject_text(), re.M).group(1)


def _server_json() -> dict:
    return json.loads((ROOT / "server.json").read_text())


def test_server_json_version_matches_pyproject():
    data = _server_json()
    version = _pyproject_version()
    assert data["version"] == version
    assert [p["version"] for p in data["packages"]] == [version]


def test_registry_description_within_limit():
    # The registry schema limits server descriptions to 100 characters.
    assert len(_server_json()["description"]) <= 100


def test_server_json_declares_package_for_future_registry_release():
    data = _server_json()
    pkg = _server_json()["packages"][0]
    assert data["name"] == "io.github.Raunakdeploys/lucidfetch"
    assert pkg["registryType"] == "pypi"
    assert pkg["identifier"] == "lucidfetch"
    assert pkg["transport"] == {"type": "stdio"}


def test_package_alias_script_starts_mcp_server():
    assert re.search(
        r'^lucidfetch = "lucidfetch\.mcp:main"$', _pyproject_text(), re.M
    )


def test_mcp_sdk_is_pinned_below_v2():
    text = _pyproject_text()
    assert '"mcp>=1.0,<2"' in text


def test_plugin_manifests_parse_and_agree():
    plugin = json.loads(
        (ROOT / "plugin" / ".claude-plugin" / "plugin.json").read_text()
    )
    market = json.loads(
        (ROOT / ".claude-plugin" / "marketplace.json").read_text()
    )
    mcp = json.loads((ROOT / "plugin" / ".mcp.json").read_text())

    assert plugin["name"] == "lucidfetch"
    entry = market["plugins"][0]
    assert entry["name"] == "lucidfetch"
    assert (ROOT / entry["source"]).is_dir()

    server = mcp["mcpServers"]["lucidfetch"]
    assert server["command"] == "python"
    assert server["args"] == ["-m", "lucidfetch.mcp"]


def test_vscode_mcp_config_uses_local_module():
    def no_duplicate_keys(pairs):
        result = {}
        for key, value in pairs:
            assert key not in result, f"Duplicate JSON key: {key!r}"
            result[key] = value
        return result

    config = json.loads(
        (ROOT / ".mcp.json").read_text(),
        object_pairs_hook=no_duplicate_keys,
    )
    server = config["mcpServers"]["lucidfetch"]

    assert server["type"] == "stdio"
    assert server["command"] == "python"
    assert server["args"] == ["-m", "lucidfetch.mcp"]
