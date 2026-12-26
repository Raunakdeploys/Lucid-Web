"""Force-refresh behavior for query and page caches."""

from lucidfetch.cache import SqliteCache
from lucidfetch.pipeline import Pipeline
from lucidfetch.search.base import SearchResult


class FakeSearch:
    provider_name = "fake"

    def search(self, query, n_results=10):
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
