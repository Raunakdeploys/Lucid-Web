"""Contract tests for the agent-search/1 HTTP API."""

import json
import threading
import time
import urllib.error
import urllib.request
from unittest.mock import patch

from lucidfetch.api import LucidHTTPServer, create_server
from lucidfetch.contracts import CONTRACT
from lucidfetch.pipeline import SearchChunksResult
from lucidfetch.rank.base import Chunk
from lucidfetch.slices import build_slices, extract_temporal_hint


class StubPipeline:
    def __init__(self, text=""):
        self.text = text
        self.calls = []

    def search_chunks(self, query, n_results=10, use_cache=True,
                      freshness=None):
        self.calls.append((query, n_results, use_cache, freshness))
        return SearchChunksResult(
            query=query,
            chunks=[
                Chunk(
                    text="The deciding sentence states that the claim is supported.",
                    url="https://example.com/case",
                    title="Example Legal Notice",
                )
            ],
        )

    def fetch_page(self, url, use_cache=True):
        return self.text


def _post(server, path, payload):
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:{server.server_port}{path}",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=3) as response:
        return response.status, json.loads(response.read())


def test_find_contract_and_result_shape():
    pipeline = StubPipeline()
    server = create_server("127.0.0.1", 0, pipeline=pipeline)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, data = _post(
            server,
            "/find",
            {
                "contract": CONTRACT,
                "query": "legal case deciding sentence",
                "role": None,
                "freshness": None,
                "source": None,
                "account": None,
            },
        )
        assert status == 200
        assert data["contract"] == CONTRACT
        assert 1 <= len(data["results"]) <= 10
        result = data["results"][0]
        assert set(result) == {"url", "title", "date", "trust", "why"}
        assert len(result["why"]) <= 300
        assert 0 <= result["trust"] <= 1
        assert pipeline.calls[0][1] == 10
    finally:
        server.shutdown()
        server.server_close()


def test_inspect_and_open_roundtrip():
    text = (
        "# Deciding Decision\n"
        "The supported claim remains in force.\n\n"
        "## Evidence Table\n"
        "| Source | Result |\n"
        "| Example | Supported |\n"
    )
    server = create_server("127.0.0.1", 0, pipeline=StubPipeline(text))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, inspected = _post(
            server,
            "/inspect",
            {
                "contract": CONTRACT,
                "url": "https://example.com/case",
                "query": "deciding sentence",
                "account": None,
            },
        )
        assert status == 200
        assert inspected["outline"]
        assert len(inspected["outline"]) <= 200
        assert set(inspected["outline"][0]) == {
            "slice_id", "kind", "title", "tokens",
        }

        section = next(
            item for item in inspected["outline"] if item["kind"] == "section"
        )
        status, opened = _post(
            server,
            "/open",
            {
                "contract": CONTRACT,
                "url": "https://example.com/case",
                "slice_id": section["slice_id"],
                "account": None,
            },
        )
        assert status == 200
        assert opened["slice_id"] == section["slice_id"]
        assert opened["kind"] in {"section", "table", "chart"}
        assert "warnings" in opened
    finally:
        server.shutdown()
        server.server_close()


def test_inspect_ranks_query_relevant_slice_first():
    text = (
        "# Overview\n"
        "A general description of the service and its background.\n\n"
        "# Security deadline\n"
        "The security patch deadline is 30 June 2026.\n"
    )
    server = create_server("127.0.0.1", 0, pipeline=StubPipeline(text))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        _, inspected = _post(
            server,
            "/inspect",
            {
                "contract": CONTRACT,
                "url": "https://example.com/security",
                "query": "security patch deadline",
            },
        )
        assert inspected["outline"][0]["title"] == "Security deadline"
    finally:
        server.shutdown()
        server.server_close()


def test_find_keeps_search_relevance_ahead_of_authority_tiebreaks():
    class RankedPipeline(StubPipeline):
        def search_chunks(self, query, n_results=10, use_cache=True,
                          freshness=None):
            return SearchChunksResult(
                query=query,
                chunks=[
                    Chunk("Exact measured answer to the query.", "https://small.example/",
                          "Relevant source"),
                    Chunk("Related general information.", "https://docs.python.org/",
                          "Official docs"),
                ],
            )

    server = create_server("127.0.0.1", 0, pipeline=RankedPipeline())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with patch(
            "lucidfetch.api.validate_public_http_url",
            side_effect=lambda url: url,
        ):
            _, data = _post(
                server,
                "/find",
                {"contract": CONTRACT, "query": "measured answer"},
            )
        assert data["results"][0]["url"] == "https://small.example/"
    finally:
        server.shutdown()
        server.server_close()


def test_dates_require_explicit_publication_label():
    assert extract_temporal_hint("Effective date: 2026-06-30") is None
    assert extract_temporal_hint("Updated: 2026-06-30") is None
    assert extract_temporal_hint("Last updated: 2026-06-30") == "2026-06-30"
    assert extract_temporal_hint("Published on: 2026-06-30") == "2026-06-30"


def test_unheaded_text_is_not_misrepresented_as_heading():
    slices = build_slices(
        "https://example.com/page",
        "Page\n\n"
        "Tutorial Start here: learn the important features.\n\n"
        "A real paragraph with several useful words.",
    )

    assert len(slices) == 1
    assert slices[0].title == "Page"
    assert "Tutorial Start here" in slices[0].content


def test_find_times_out_with_contract_error():
    class SlowPipeline(StubPipeline):
        def search_chunks(self, *args, **kwargs):
            time.sleep(0.2)
            return super().search_chunks(*args, **kwargs)

    server = LucidHTTPServer(
        ("127.0.0.1", 0),
        SlowPipeline(),
        normal_timeout=0.02,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    request = urllib.request.Request(
        f"http://127.0.0.1:{server.server_port}/find",
        data=json.dumps(
            {"contract": CONTRACT, "query": "slow request"}
        ).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        try:
            urllib.request.urlopen(request, timeout=2)
            raise AssertionError("Expected upstream timeout")
        except urllib.error.HTTPError as exc:
            assert exc.code == 504
            assert json.loads(exc.read())["error"] == "blocked"
    finally:
        server.shutdown()
        server.server_close()

