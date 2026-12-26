"""DDGS direct-link filtering and recovery tests."""

from ddgs.exceptions import DDGSException

from lucidfetch.search.ddg import DDGSearchAdapter


class FakeDDGS:
    scripts = {}
    calls = []

    def __init__(self, timeout):
        self.timeout = timeout

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def text(self, query, **kwargs):
        backend = kwargs["backend"]
        self.calls.append(backend)
        result = self.scripts[backend]
        if isinstance(result, Exception):
            raise result
        return result


def test_invalid_primary_redirect_paths_use_bounded_fallback(monkeypatch):
    FakeDDGS.calls = []
    FakeDDGS.scripts = {
        "yahoo": [
            {"href": "/go/v1/redirect", "title": "redirect", "body": ""},
        ],
        "auto": [
            {
                "href": "https://docs.python.org/3.12/",
                "title": "Python 3.12 docs",
                "body": "Official documentation",
            },
        ],
    }
    monkeypatch.setattr("lucidfetch.search.ddg.DDGS", FakeDDGS)

    results = DDGSearchAdapter().search("Python 3.12 docs", n_results=3)

    assert FakeDDGS.calls == ["yahoo", "auto"]
    assert len(results) == 1
    assert results[0].url == "https://docs.python.org/3.12/"


def test_valid_primary_results_do_not_call_fallback(monkeypatch):
    FakeDDGS.calls = []
    FakeDDGS.scripts = {
        "yahoo": [
            {
                "href": "https://docs.python.org/3.12/",
                "title": "Python 3.12 docs",
                "body": "Official documentation",
            },
        ],
        "auto": [],
    }
    monkeypatch.setattr("lucidfetch.search.ddg.DDGS", FakeDDGS)

    results = DDGSearchAdapter().search("Python 3.12 docs", n_results=3)

    assert FakeDDGS.calls == ["yahoo"]
    assert results[0].rank == 1


def test_primary_failure_can_recover_through_direct_backend(monkeypatch):
    FakeDDGS.calls = []
    FakeDDGS.scripts = {
        "yahoo": DDGSException("blocked"),
        "auto": [
            {
                "href": "https://docs.python.org/3.12/",
                "title": "Python 3.12 docs",
                "body": "Official documentation",
            },
        ],
    }
    monkeypatch.setattr("lucidfetch.search.ddg.DDGS", FakeDDGS)

    results = DDGSearchAdapter().search("Python 3.12 docs", n_results=3)

    assert len(results) == 1
    assert results[0].url.startswith("https://")
