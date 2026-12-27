from unittest.mock import patch

from lucidfetch.search.source import SourceSearchAdapter, _query_url


class FakeResponse:
    headers = {"Content-Type": "text/html; charset=utf-8"}
    text = '<a href="/evidence">Relevant evidence page</a>'

    def close(self):
        pass


def test_source_search_adds_query_and_extracts_same_site_results():
    response = FakeResponse()
    with (
        patch(
            "lucidfetch.search.source.validate_public_http_url",
            side_effect=lambda url: url,
        ),
        patch(
            "lucidfetch.search.source.safe_account_get",
            return_value=(response, "https://fixture.example/search?q=topic"),
        ) as get,
    ):
        adapter = SourceSearchAdapter("https://fixture.example/search")
        results = adapter.search("specific query")

    assert get.call_args.args[0] == (
        "https://fixture.example/search?q=specific+query"
    )
    assert len(results) == 1
    assert results[0].url == "https://fixture.example/evidence"
    assert results[0].title == "Relevant evidence page"


def test_source_search_fills_placeholders_and_existing_search_fields():
    assert _query_url(
        "https://fixture.example/search/{query}",
        "security deadline",
    ) == "https://fixture.example/search/security+deadline"
    assert _query_url(
        "https://fixture.example/search?term=old&lang=en",
        "security deadline",
    ) == "https://fixture.example/search?term=security+deadline&lang=en"


def test_source_search_follows_same_host_next_link():
    class PageResponse:
        headers = {"Content-Type": "text/html; charset=utf-8"}

        def __init__(self, text):
            self.text = text

        def close(self):
            pass

    responses = [
        PageResponse(
            '<a href="/first">First result</a>'
            '<a rel="next" href="/search?page=2">Next</a>'
        ),
        PageResponse('<a href="/second">Second result</a>'),
    ]
    with (
        patch(
            "lucidfetch.search.source.validate_public_http_url",
            side_effect=lambda url: url,
        ),
        patch(
            "lucidfetch.search.source.safe_account_get",
            side_effect=lambda url, account, **kwargs: (
                responses.pop(0),
                url,
            ),
        ) as get,
    ):
        results = SourceSearchAdapter(
            "https://fixture.example/search"
        ).search("topic")

    assert [item.url for item in results] == [
        "https://fixture.example/first",
        "https://fixture.example/second",
    ]
    assert get.call_count == 2


def test_source_search_parses_nested_json_results():
    class JsonResponse:
        headers = {"Content-Type": "application/json"}
        text = ""

        def json(self):
            return {
                "data": {
                    "items": [{
                        "href": "/records/decision",
                        "heading": "Deciding record",
                        "summary": "The court's deciding sentence.",
                    }],
                },
            }

        def close(self):
            pass

    with (
        patch(
            "lucidfetch.search.source.validate_public_http_url",
            side_effect=lambda url: url,
        ),
        patch(
            "lucidfetch.search.source.safe_account_get",
            return_value=(
                JsonResponse(),
                "https://fixture.example/search?q=decision",
            ),
        ),
    ):
        results = SourceSearchAdapter(
            "https://fixture.example/search"
        ).search("decision")

    assert len(results) == 1
    assert results[0].url == "https://fixture.example/records/decision"
    assert results[0].title == "Deciding record"
    assert "deciding sentence" in results[0].snippet


def test_source_search_xml_and_boolean_rel_and_nested_container():
    from lucidfetch.search.source import _json_results, _ResultLinks, _xml_results

    entries = _xml_results(
        "<rss><channel><item>"
        "<link>https://fixture.example/a</link>"
        "<title>Item A</title>"
        "<description>Important summary</description>"
        "</item></channel></rss>"
    )
    assert entries == [("https://fixture.example/a", "Item A", "Important summary")]

    parser = _ResultLinks()
    parser.feed('<a rel href="/item">Item link</a>')
    assert parser.results == [("/item", "Item link")]

    json_entries, _ = _json_results({
        "url": "https://fixture.example/search?page=1",
        "results": [{"url": "https://fixture.example/hit", "title": "Hit"}],
    })
    assert ("https://fixture.example/hit", "Hit", "") in json_entries
