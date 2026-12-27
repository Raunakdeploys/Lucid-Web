"""Search adapter for a caller-provided, public search endpoint."""

from __future__ import annotations

import hashlib
import re
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from lucidfetch.fetch.account import safe_account_get
from lucidfetch.fetch.base import BROWSER_HEADERS
from lucidfetch.search.base import AbstractSearchAdapter, SearchResult
from lucidfetch.security import validate_public_http_url


class _ResultLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[tuple[str, str]] = []
        self.next_href: str | None = None
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        values = {key.lower(): value for key, value in attrs}
        rel_value = values.get("rel") or ""
        if "next" in rel_value.lower().split():
            self.next_href = self.next_href or values.get("href")
            return
        if self._href is not None:
            return
        self._href = values.get("href")
        self._text = []

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() != "a" or self._href is None:
            return
        text = " ".join(" ".join(self._text).split())
        if re.fullmatch(r"\W*(?:next|older|more)(?: page| results)?\W*", text, re.I):
            self.next_href = self.next_href or self._href
        else:
            self.results.append((self._href, text))
        self._href = None
        self._text = []


def _query_url(search_url: str, query: str) -> str:
    encoded_query = urlencode({"q": query})[2:]
    placeholder = re.compile(
        r"\{(?:q|query|search)\}|%7B(?:q|query|search)%7D|%s",
        re.IGNORECASE,
    )
    if placeholder.search(search_url):
        return placeholder.sub(lambda _: encoded_query, search_url)

    parts = urlsplit(search_url)
    params = parse_qsl(parts.query, keep_blank_values=True)
    known_names = {"q", "query", "search", "s", "term", "keywords", "text"}
    key = next(
        (name for name, _ in params if name.lower() in known_names),
        next((name for name, value in params if not value), "q"),
    )
    if any(name == key for name, _ in params):
        params = [
            (name, query if name == key else value)
            for name, value in params
        ]
    else:
        params.append((key, query))
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(params), parts.fragment)
    )


def _json_results(
    payload: object,
) -> tuple[list[tuple[str, str, str]], str | None]:
    url_keys = ("url", "href", "link", "permalink", "uri")
    title_keys = ("title", "name", "heading", "headline")
    snippet_keys = ("snippet", "summary", "description", "excerpt", "text", "body")
    next_keys = ("next", "next_url", "nextUrl", "next_page_url", "nextPageUrl")
    results: list[tuple[str, str, str]] = []
    next_url: str | None = None
    pending: list[tuple[object, int]] = [(payload, 0)]
    while pending and len(results) < 200:
        value, depth = pending.pop()
        if isinstance(value, dict):
            for key in next_keys:
                candidate = value.get(key)
                if isinstance(candidate, dict):
                    candidate = candidate.get("href") or candidate.get("url")
                if isinstance(candidate, str) and candidate:
                    next_url = next_url or candidate

            url = next(
                (value[key] for key in url_keys if isinstance(value.get(key), str)),
                None,
            )
            if url:
                title = next(
                    (value[key] for key in title_keys
                     if isinstance(value.get(key), str)),
                    "",
                )
                snippet = next(
                    (value[key] for key in snippet_keys
                     if isinstance(value.get(key), str)),
                    "",
                )
                results.append((url, title, snippet))
            if depth < 5:
                pending.extend(
                    (child, depth + 1)
                    for child in value.values()
                    if isinstance(child, (dict, list))
                )
        elif isinstance(value, list):
            for child in reversed(value):
                if isinstance(child, dict):
                    pending.append((child, depth + 1))
                elif isinstance(child, str) and child.startswith(("http://", "https://")):
                    results.append((child, "", ""))
    return results, next_url


def _xml_results(text: str) -> list[tuple[str, str, str]]:
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return []
    results: list[tuple[str, str, str]] = []
    for item in root.iter():
        if item.tag.rsplit("}", 1)[-1].lower() not in {"item", "entry"}:
            continue
        fields = {
            child.tag.rsplit("}", 1)[-1].lower(): child
            for child in item
        }
        link_node = fields.get("link")
        link = (
            link_node.attrib.get("href", "")
            if link_node is not None
            else ""
        ) or (link_node.text or "" if link_node is not None else "")
        if not link:
            continue
        title = fields.get("title")
        snippet = next(
            (
                fields[name]
                for name in ("description", "summary", "content")
                if fields.get(name) is not None
            ),
            None,
        )
        results.append((
            link.strip(),
            (title.text or "").strip() if title is not None else "",
            (snippet.text or "").strip() if snippet is not None else "",
        ))
    return results


class SourceSearchAdapter(AbstractSearchAdapter):
    """Search a public HTML/JSON endpoint supplied in the API request."""

    def __init__(
        self,
        search_url: str,
        timeout: int = 3,
        max_pages: int = 3,
        account: dict[str, str] | None = None,
    ) -> None:
        self._search_url = validate_public_http_url(search_url)
        self._timeout = timeout
        self._max_pages = max(1, min(max_pages, 5))
        self._account = account
        self._provider_name = "source-" + hashlib.sha256(
            search_url.encode("utf-8")
        ).hexdigest()[:16]

    @property
    def provider_name(self) -> str:
        return self._provider_name

    def search(self, query: str, n_results: int = 10) -> list[SearchResult]:
        target = _query_url(self._search_url, query)
        results: list[SearchResult] = []
        seen: set[str] = set()
        visited_pages: set[str] = set()
        for _ in range(self._max_pages):
            if target in visited_pages:
                break
            visited_pages.add(target)
            response, final_url = safe_account_get(
                target,
                self._account,
                timeout=self._timeout,
                headers=BROWSER_HEADERS,
                max_redirects=3,
            )
            try:
                content_type = response.headers.get(
                    "Content-Type", ""
                ).lower()
                body = response.text[:1_000_000]
                next_href = None
                if "json" in content_type or body.lstrip().startswith(("{", "[")):
                    try:
                        entries, next_href = _json_results(response.json())
                    except ValueError:
                        parser = _ResultLinks()
                        parser.feed(body)
                        entries = [
                            (url, title, "")
                            for url, title in parser.results
                        ]
                        next_href = parser.next_href
                elif (
                    "xml" in content_type
                    or body.lstrip().startswith(("<?xml", "<rss", "<feed"))
                ):
                    entries = _xml_results(body)
                else:
                    parser = _ResultLinks()
                    parser.feed(body)
                    entries = [
                        (url, title, "")
                        for url, title in parser.results
                    ]
                    next_href = parser.next_href
            finally:
                response.close()

            base = urlsplit(final_url)
            for href, title, snippet in entries:
                url = urljoin(final_url, href)
                parts = urlsplit(url)
                if (
                    parts.scheme not in {"http", "https"}
                    or parts.hostname != base.hostname
                    or url in seen
                ):
                    continue
                seen.add(url)
                results.append(SearchResult(
                    url=url,
                    title=(
                        title.strip()
                        or parts.path.rstrip("/").rsplit("/", 1)[-1]
                    ),
                    snippet=snippet.strip(),
                    rank=len(results) + 1,
                ))
                if len(results) >= n_results:
                    return results

            if not next_href:
                break
            next_target = urljoin(final_url, next_href)
            if urlsplit(next_target).hostname != base.hostname:
                break
            target = next_target
        return results
