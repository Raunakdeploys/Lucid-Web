"""Force-refresh behavior for query and page caches."""

from lucidfetch.cache import SqliteCache
from lucidfetch.pipeline import Pipeline
from lucidfetch.rank.base import AbstractRanker, Chunk
from lucidfetch.search.base import AbstractSearchAdapter, SearchResult


class FakeSearch(AbstractSearchAdapter):
    provider_name = "fake"

    def search(self, query: str, n_results: int = 10) -> list[SearchResult]:
        return [
            SearchResult(
                url="https://example.com/page",
                title="Example",
                snippet="",
                rank=1,
            )
        ]


def test_force_refresh_skips_page_cache_but_stores_new_text(
    tmp_path,
    monkeypatch,
):
    fetched = []

    def fake_fetch_all(urls, max_workers):
        fetched.append(list(urls))
        return {url: f"fresh version {len(fetched)}" for url in urls}

    monkeypatch.setattr("lucidfetch.pipeline.fetch_all", fake_fetch_all)
    cache = SqliteCache(db_path=str(tmp_path / "refresh.db"))
    pipeline = Pipeline(
        search=FakeSearch(),
        rankers=[],
        cache=cache,
        max_workers=1,
    )
    try:
        first = pipeline.search_chunks("example", use_cache=False)
        second = pipeline.search_chunks("example", use_cache=False)
        cached = pipeline.search_chunks("example", use_cache=True)

        assert len(fetched) == 2
        assert "fresh version 1" in first.chunks[0].text
        assert "fresh version 2" in second.chunks[0].text
        assert cached.from_cache
        assert "fresh version 2" in cached.chunks[0].text
    finally:
        cache.close()


def test_search_chunks_uses_a_per_call_search_adapter(monkeypatch):
    class AlternateSearch(FakeSearch):
        provider_name = "alternate"

        def __init__(self):
            self.called = False

        def search(self, query, n_results=10):
            self.called = True
            return super().search(query, n_results)

    default_search = FakeSearch()
    alternate_search = AlternateSearch()
    monkeypatch.setattr(
        "lucidfetch.pipeline.fetch_all",
        lambda urls, max_workers: {
            url: "A measured fact from the source."
            for url in urls
        },
    )
    pipeline = Pipeline(search=default_search, rankers=[])

    result = pipeline.search_chunks(
        "measured fact",
        use_cache=False,
        search_adapter=alternate_search,
    )

    assert alternate_search.called
    assert result.chunks[0].url == "https://example.com/page"


def test_search_chunks_notifies_before_fetch_and_uses_search_query(monkeypatch):
    class ObservedSearch(FakeSearch):
        def __init__(self):
            self.query = None

        def search(self, query, n_results=10):
            self.query = query
            return super().search(query, n_results)

    adapter = ObservedSearch()
    notified = []

    def fetch_after_search(urls, max_workers):
        assert notified
        return {url: "Candidate evidence." for url in urls}

    monkeypatch.setattr("lucidfetch.pipeline.fetch_all", fetch_after_search)
    pipeline = Pipeline(search=adapter, rankers=[])
    result = pipeline.search_chunks(
        "original question",
        search_query="role-specific candidate query",
        on_search_results=notified.extend,
    )

    assert adapter.query == "role-specific candidate query"
    assert len(notified) == 1
    assert notified[0].url == result.chunks[0].url
    assert result.query == "original question"


def test_custom_rankers_do_not_read_or_write_default_query_cache(
    tmp_path,
    monkeypatch,
):
    class RecordingRanker(AbstractRanker):
        def __init__(self):
            self.called = False

        def rank(self, query: str, chunks: list[Chunk]) -> list[Chunk]:
            self.called = True
            return chunks

    monkeypatch.setattr(
        "lucidfetch.pipeline.fetch_all",
        lambda urls, max_workers: {
            url: "Fresh page text." for url in urls
        },
    )
    cache = SqliteCache(db_path=str(tmp_path / "custom-rank.db"))
    query_lookups = []
    query_stores = []
    monkeypatch.setattr(
        cache,
        "lookup",
        lambda *args, **kwargs: query_lookups.append(args),
    )
    monkeypatch.setattr(
        cache,
        "store",
        lambda *args, **kwargs: query_stores.append(args),
    )
    ranker = RecordingRanker()
    pipeline = Pipeline(search=FakeSearch(), rankers=[], cache=cache)

    try:
        pipeline.search_chunks("query", rankers=[ranker])
    finally:
        cache.close()

    assert ranker.called
    assert not query_lookups
    assert not query_stores


def test_account_requests_bypass_shared_caches(tmp_path, monkeypatch):
    observed = {}

    def fake_fetch_all(urls, max_workers, account=None):
        observed["account"] = account
        return {url: "Private account page." for url in urls}

    monkeypatch.setattr("lucidfetch.pipeline.fetch_all", fake_fetch_all)
    cache = SqliteCache(db_path=str(tmp_path / "account.db"))
    query_lookups = []
    query_stores = []
    page_reads = []
    page_writes = []
    monkeypatch.setattr(
        cache, "lookup", lambda *args, **kwargs: query_lookups.append(args)
    )
    monkeypatch.setattr(
        cache, "store", lambda *args, **kwargs: query_stores.append(args)
    )
    monkeypatch.setattr(
        cache, "get_page", lambda url: page_reads.append(url)
    )
    monkeypatch.setattr(
        cache, "set_page", lambda url, text: page_writes.append(url)
    )
    pipeline = Pipeline(search=FakeSearch(), rankers=[], cache=cache)
    account = {
        "username": "judge",
        "password": "secret",
        "login_url": "https://test.sites.hack.produck.dev/login",
        "cookie": "",
    }

    try:
        result = pipeline.search_chunks("private data", account=account)
    finally:
        cache.close()

    assert result.chunks
    assert observed["account"] == account
    assert not query_lookups
    assert not query_stores
    assert not page_reads
    assert not page_writes
