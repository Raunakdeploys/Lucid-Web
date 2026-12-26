"""Contract tests for the agent-search/1 HTTP API."""

import json
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from lucidfetch.api import LucidHTTPServer, create_server
from lucidfetch.contracts import CONTRACT
from lucidfetch.pipeline import SearchChunksResult
from lucidfetch.rank.base import Chunk
from lucidfetch.search.base import SearchResult
from lucidfetch.slices import build_slices, extract_temporal_hint


class StubPipeline:
    def __init__(self, text=""):
        self.text = text
        self.calls = []

    def search_chunks(self, query, n_results=10, use_cache=True,
                      freshness=None, **kwargs):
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

    def fetch_page(self, url, use_cache=True, account=None):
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
        assert set(data) == {"results"}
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
        assert set(inspected) == {"outline", "warnings"}
        assert inspected["outline"]
        assert len(inspected["outline"]) <= 200
        assert set(inspected["outline"][0]) == {
            "slice_id", "kind", "title", "tokens",
        }
        assert all(
            set(warning) == {"code", "detail"}
            for warning in inspected["warnings"]
        )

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
        assert set(opened) == {
            "slice_id", "kind", "content", "date", "warnings",
        }
        assert opened["slice_id"] == section["slice_id"]
        assert opened["kind"] in {"section", "table", "chart"}
        assert "warnings" in opened
        assert all(
            set(warning) == {"code", "detail"}
            for warning in opened["warnings"]
        )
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


def test_account_inspections_keep_slice_ids_isolated():
    class AccountPipeline(StubPipeline):
        def fetch_page(self, url, use_cache=True, account=None):
            return f"# Profile\nPrivate detail for {account['username']}."

    server = create_server("127.0.0.1", 0, pipeline=AccountPipeline())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    accounts = [
        {
            "username": "alice",
            "password": "one",
            "login_url": "https://case.sites.hack.produck.dev/login",
            "cookie": "",
        },
        {
            "username": "bob",
            "password": "two",
            "login_url": "https://case.sites.hack.produck.dev/login",
            "cookie": "",
        },
    ]
    try:
        outlines = []
        with patch(
            "lucidfetch.api.validate_public_http_url",
            side_effect=lambda url: url,
        ):
            for account in accounts:
                _, inspected = _post(
                    server,
                    "/inspect",
                    {
                        "contract": CONTRACT,
                        "url": "https://case.sites.hack.produck.dev/profile",
                        "query": "profile",
                        "account": account,
                    },
                )
                outlines.append(inspected["outline"])

        first_slice = next(
            item for item in outlines[0] if item["kind"] == "section"
        )
        second_slice = next(
            item for item in outlines[1] if item["kind"] == "section"
        )
        assert first_slice["slice_id"] != second_slice["slice_id"]

        _, opened = _post(
            server,
            "/open",
            {
                "contract": CONTRACT,
                "url": "https://case.sites.hack.produck.dev/profile",
                "slice_id": first_slice["slice_id"],
            },
        )
        assert "alice" in opened["content"]
    finally:
        server.shutdown()
        server.server_close()


def test_find_keeps_search_relevance_ahead_of_authority_tiebreaks():
    class RankedPipeline(StubPipeline):
        def search_chunks(self, query, n_results=10, use_cache=True,
                          freshness=None, **kwargs):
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


def test_find_accepts_official_source_and_freshness_shapes():
    class SourceAwarePipeline(StubPipeline):
        def search_chunks(self, query, n_results=10, use_cache=True,
                          freshness=None, search_adapter=None, **kwargs):
            self.search_adapter = search_adapter
            self.search_query = kwargs.get("search_query")
            self.rankers = kwargs.get("rankers")
            self.calls.append((query, n_results, use_cache, freshness))
            return SearchChunksResult(
                query=query,
                chunks=[
                    Chunk(
                        text="A specific recent evidence excerpt.",
                        url="https://example.com/evidence",
                        title="Recent evidence",
                    )
                ],
            )

    pipeline = SourceAwarePipeline()
    server = create_server("127.0.0.1", 0, pipeline=pipeline)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with (
            patch("lucidfetch.api.SourceSearchAdapter", return_value=object()),
            patch(
                "lucidfetch.api.validate_public_http_url",
                side_effect=lambda url: url,
            ),
        ):
            status, data = _post(
                server,
                "/find",
                {
                    "contract": CONTRACT,
                    "query": "specific evidence",
                    "role": None,
                    "freshness": {"max_age_days": 14},
                    "source": {"search_url": "https://example.com/search"},
                    "account": {
                        "username": "judge",
                        "password": "secret",
                        "login_url": "https://example.com/login",
                        "cookie": "",
                    },
                },
            )
        assert status == 200
        assert pipeline.search_adapter is not None
        assert pipeline.calls[0][2] is False
        assert pipeline.calls[0][3] == "recent"
        assert set(data) == {"results"}
    finally:
        server.shutdown()
        server.server_close()


def test_find_excludes_dated_results_outside_the_requested_age():
    class DatedPipeline(StubPipeline):
        def search_chunks(self, *args, **kwargs):
            recent = (datetime.now(timezone.utc).date() - timedelta(days=2))
            old = (datetime.now(timezone.utc).date() - timedelta(days=20))
            return SearchChunksResult(
                query="current notice",
                chunks=[
                    Chunk(
                        f"Published on: {old.isoformat()}. Old notice.",
                        "https://example.com/old",
                        "Old notice",
                    ),
                    Chunk(
                        f"Published on: {recent.isoformat()}. Current notice.",
                        "https://example.com/recent",
                        "Current notice",
                    ),
                ],
            )

    server = create_server("127.0.0.1", 0, pipeline=DatedPipeline())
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
                {
                    "contract": CONTRACT,
                    "query": "current notice",
                    "freshness": {"max_age_days": 7},
                },
            )
        assert [item["url"] for item in data["results"]] == [
            "https://example.com/recent"
        ]
    finally:
        server.shutdown()
        server.server_close()


def test_find_uses_role_to_select_different_relevant_sources():
    class RolePipeline(StubPipeline):
        def __init__(self):
            super().__init__()
            self.search_queries = []

        def search_chunks(self, *args, **kwargs):
            self.search_queries.append(kwargs.get("search_query"))
            chunks = [
                Chunk(
                    "Cloudflare Workers paid plan financial cost and revenue.",
                    "https://investor.example/plan",
                    "Financial plan",
                ),
                Chunk(
                    "Cloudflare Workers API documentation implementation details.",
                    "https://developer.example/plan",
                    "Engineering documentation",
                ),
            ]
            chunks.extend(
                Chunk("Unrelated background.", "https://example.com/other", "Other")
                for _ in range(98)
            )
            return SearchChunksResult(query="Cloudflare Workers paid plan",
                                      chunks=chunks)

    server = create_server("127.0.0.1", 0, pipeline=RolePipeline())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with patch(
            "lucidfetch.api.validate_public_http_url",
            side_effect=lambda url: url,
        ):
            _, finance = _post(
                server,
                "/find",
                {
                    "contract": CONTRACT,
                    "query": "Cloudflare Workers paid plan",
                    "role": "finance",
                },
            )
            _, engineering = _post(
                server,
                "/find",
                {
                    "contract": CONTRACT,
                    "query": "Cloudflare Workers paid plan",
                    "role": "engineering",
                },
            )
        assert finance["results"][0]["url"] == "https://investor.example/plan"
        assert engineering["results"][0]["url"] == (
            "https://developer.example/plan"
        )
        assert "pricing" in server.pipeline.search_queries[0]
        assert "memory" in server.pipeline.search_queries[1]
    finally:
        server.shutdown()
        server.server_close()


def test_find_returns_search_candidates_when_full_ranking_misses_deadline():
    entered = threading.Event()
    release = threading.Event()

    class SlowAfterSearchPipeline(StubPipeline):
        def search_chunks(self, *args, on_search_results=None, **kwargs):
            assert on_search_results is not None
            on_search_results([
                SearchResult(
                    url="https://example.com/security",
                    title="Security patch deadline",
                    snippet="Published on: 2026-06-30. Apply the required patch.",
                    rank=1,
                )
            ])
            entered.set()
            release.wait(timeout=2)
            return SearchChunksResult(
                query="security patch deadline",
                chunks=[],
            )

    server = LucidHTTPServer(
        ("127.0.0.1", 0),
        SlowAfterSearchPipeline(),
        find_timeout=0.03,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with patch(
            "lucidfetch.api.validate_public_http_url",
            side_effect=lambda url: url,
        ):
            status, data = _post(
                server,
                "/find",
                {"contract": CONTRACT, "query": "security patch deadline"},
            )
        assert entered.is_set()
        assert status == 200
        assert data["results"][0]["url"] == (
            "https://example.com/security"
        )
        assert data["results"][0]["date"] == "2026-06-30"
    finally:
        release.set()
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
        find_timeout=0.02,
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
            assert json.loads(exc.read())["error"]["code"] == "blocked"
    finally:
        server.shutdown()
        server.server_close()


def test_upstream_capacity_waits_for_a_slot_within_the_deadline():
    server = LucidHTTPServer(("127.0.0.1", 0), StubPipeline())
    server._upstream_slots = threading.BoundedSemaphore(1)
    entered = threading.Event()
    release = threading.Event()
    outcomes = []

    def first_work():
        entered.set()
        release.wait(timeout=2)
        return "first"

    first = threading.Thread(
        target=lambda: outcomes.append(server.run_upstream(first_work, 1))
    )
    second = threading.Thread(
        target=lambda: outcomes.append(
            server.run_upstream(lambda: "second", 1)
        )
    )
    first.start()
    try:
        assert entered.wait(timeout=1)
        second.start()
        time.sleep(0.05)
        assert second.is_alive()
        release.set()
        first.join(timeout=1)
        second.join(timeout=1)
        assert sorted(outcomes) == ["first", "second"]
    finally:
        release.set()
        first.join(timeout=1)
        second.join(timeout=1)
        server.server_close()

