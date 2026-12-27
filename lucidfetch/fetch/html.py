"""
HTML page fetcher with a multi-stage fallback chain.

Extraction order:
  1. trafilatura  - best general-purpose HTML -> clean text
  2. readability  - Mozilla reader-mode algorithm, good for product pages
  3. newspaper4k  - article/press-release optimized
  4. playwright   - JS-rendered pages
     (optional install: pip install lucidfetch[browser])

After any successful text extraction, pandas.read_html() runs in parallel on
the raw HTML to capture spec tables that prose extractors tend to mangle.
The table markdown is appended to the extracted text before returning.
"""

from __future__ import annotations

import io
import json
import logging
import re
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

import requests
import trafilatura

from lucidfetch.config import FETCH_TIMEOUT_SECS, MIN_EXTRACTED_CHARS
from lucidfetch.fetch.account import safe_account_get
from lucidfetch.fetch.base import BROWSER_HEADERS, AbstractFetcher
from lucidfetch.quality import extract_best_date, supersession_warnings
from lucidfetch.sanitizer import sanitize_html
from lucidfetch.search.records import headers_for_url
from lucidfetch.security import safe_http_get, validate_public_http_url

logger = logging.getLogger(__name__)


@dataclass
class FetchedDocument:
    """Extracted document text along with sanitized HTML and diagnostics."""

    url: str
    final_url: str
    text: str
    raw_html: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    date: str | None = None
    warnings: list[dict[str, str]] = field(default_factory=list)
    removed_snippets: list[str] = field(default_factory=list)
    has_injection: bool = False
    login_wall: bool = False
    soft_404: bool = False


def _extract_json_state_text(scripts: list[str], limit: int = 8_000) -> str:
    """Pull readable prose fields from embedded JSON-LD or app state scripts."""
    snippets: list[str] = []
    seen: set[str] = set()
    wanted_keys = (
        "text",
        "body",
        "content",
        "description",
        "answer",
        "comment",
        "message",
        "articleBody",
        "headline",
        "title",
        "summary",
        "reply",
    )
    for raw in scripts:
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue
        stack: list[object] = [payload]
        while stack and sum(len(s) for s in snippets) < limit:
            node = stack.pop()
            if isinstance(node, dict):
                for key in wanted_keys:
                    val = node.get(key)
                    if isinstance(val, str):
                        cleaned = re.sub(
                            r"\s+", " ", re.sub(r"<[^>]+>", " ", val)
                        ).strip()
                        if len(cleaned) >= 12 and cleaned not in seen:
                            seen.add(cleaned)
                            snippets.append(cleaned)
                for val in node.values():
                    if isinstance(val, (dict, list)):
                        stack.append(val)
            elif isinstance(node, list):
                stack.extend(reversed(node))
    return "\n\n".join(snippets)[:limit]


def _fetch_public_alternate(
    alternate_links: list[str],
    base_url: str,
    timeout: int,
    account: dict[str, str] | None,
) -> str:
    """Try same-host <link rel=alternate> JSON/RSS/Atom feeds for locked/JS pages."""
    base_host = (urlsplit(base_url).hostname or "").lower()
    for href in alternate_links[:3]:
        target = urljoin(base_url, href)
        parts = urlsplit(target)
        if (
            parts.scheme not in {"http", "https"}
            or (parts.hostname or "").lower() != base_host
        ):
            continue
        try:
            resp, _ = safe_account_get(
                target,
                account,
                timeout=min(timeout, 5),
                headers=headers_for_url(target, BROWSER_HEADERS),
                max_redirects=2,
            )
            try:
                ctype = resp.headers.get("Content-Type", "").lower()
                body = resp.text[:300_000]
            finally:
                resp.close()
        except (requests.RequestException, ValueError):
            continue
        if "json" in ctype or body.lstrip().startswith(("{", "[")):
            extracted = _extract_json_state_text([body])
            if extracted:
                return extracted
        elif "xml" in ctype or body.lstrip().startswith(("<?xml", "<rss", "<feed")):
            from lucidfetch.search.source import _xml_results

            entries = _xml_results(body)
            if entries:
                return "\n\n".join(
                    f"{title}\n{snippet}" if snippet else title
                    for _, title, snippet in entries[:25]
                ).strip()
    return ""


def _extract_tables_from_html(raw_html: str) -> str:
    """Parse all HTML tables and return them as markdown.

    Uses pandas.read_html() which handles complex/nested tables better
    than trafilatura's table serializer.

    Returns an empty string if pandas is not installed or no tables are found.
    """
    try:
        import pandas as pd

        tables = pd.read_html(io.StringIO(raw_html), flavor="lxml")
    except ImportError:
        logger.debug("pandas not installed - skipping table extraction")
        return ""
    except Exception:
        # read_html raises ValueError when no tables are found
        return ""

    parts: list[str] = []
    for df in tables:
        # Drop columns/rows that are entirely NaN (common in layout tables)
        df = df.dropna(how="all").dropna(axis=1, how="all")
        if df.empty:
            continue
        parts.append(df.to_markdown(index=False))

    return "\n\n".join(parts)


def _extract_metadata_block(raw_html: str) -> str:
    """Return "title - description" from the page head, or empty string.

    Prose extractors deliberately skip <head> content, but factoid answers
    frequently live in <title> and meta/og descriptions (measured: several
    eval recall misses had the answer ONLY there, e.g. album release dates
    in og:description). Prepending this block puts that text in front of
    the ranker like any other chunk.
    """
    try:
        meta = trafilatura.extract_metadata(raw_html)
    except Exception:
        return ""
    if meta is None:
        return ""
    parts = [p for p in (meta.title, meta.description) if p]
    return " - ".join(parts)


def _fetch_with_readability(raw_html: str, url: str) -> str | None:
    """Extract main content using the readability-lxml reader-mode algorithm."""
    try:
        import html as html_lib
        import re

        from readability import Document

        doc = Document(raw_html)
        summary = re.sub(
            r"<(script|style)\b[^>]*>.*?</\1>",
            " ",
            doc.summary(),
            flags=re.IGNORECASE | re.DOTALL,
        )
        # summary() returns HTML - strip tags and unescape entities for plain text
        text = html_lib.unescape(re.sub(r"<[^>]+>", " ", summary))
        text = re.sub(r"\s+", " ", text).strip()
        return text if len(text) > 100 else None
    except ImportError:
        logger.debug("readability-lxml not installed - skipping fallback")
        return None
    except Exception as exc:
        logger.debug("readability failed for %s: %s", url, exc)
        return None


def _fetch_with_newspaper(
    url: str,
    raw_html: str | None = None,
) -> str | None:
    """Extract article text using newspaper4k without bypassing safe_http_get."""
    try:
        import newspaper

        if raw_html is None:
            response, _ = safe_http_get(
                url,
                timeout=FETCH_TIMEOUT_SECS,
                headers=BROWSER_HEADERS,
            )
            try:
                raw_html = response.text
            finally:
                response.close()
        article = newspaper.Article(url)
        article.download(input_html=raw_html)
        article.parse()
        return article.text if article.text else None
    except ImportError:
        logger.debug("newspaper4k not installed - skipping fallback")
        return None
    except Exception as exc:
        logger.debug("newspaper4k failed for %s: %s", url, exc)
        return None


def _fetch_with_playwright(url: str) -> tuple[str, str] | None:
    """Fetch a JS-rendered page using playwright and return (raw_html, url).

    Returns None if playwright is not installed or the fetch fails.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.debug("playwright not installed - skipping JS fallback")
        return None

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            # Headless Chrome's default UA says "HeadlessChrome" - exactly
            # what bot walls key on. Present the normal browser UA instead.
            page = browser.new_page(
                user_agent=BROWSER_HEADERS["User-Agent"],
                locale="en-US",
            )

            def guard_request(route) -> None:
                request_url = route.request.url
                scheme = request_url.split(":", 1)[0].lower()
                if scheme in {"data", "blob", "about"}:
                    route.continue_()
                    return
                try:
                    validate_public_http_url(request_url)
                except ValueError:
                    route.abort()
                    return
                route.continue_()

            page.route("**/*", guard_request)
            resp = page.goto(url, timeout=FETCH_TIMEOUT_SECS * 1000)
            # goto() does not raise on HTTP errors - without this check,
            # 404/403 error pages would be returned as page "content".
            if resp is not None and resp.status >= 400:
                browser.close()
                logger.debug("playwright got HTTP %d for %s", resp.status, url)
                return None
            if resp is not None:
                try:
                    validate_public_http_url(resp.url)
                except ValueError as exc:
                    browser.close()
                    logger.debug("playwright redirected to unsafe URL: %s", exc)
                    return None
            html = page.content()
            browser.close()
        return html, url
    except Exception as exc:
        logger.debug("playwright failed for %s: %s", url, exc)
        return None


class HTMLFetcher(AbstractFetcher):
    """Fetches HTML pages and extracts clean text via a multi-stage fallback chain.

    Also extracts HTML tables via pandas.read_html() and appends them to the
    extracted text so spec tables are not lost during prose extraction.

    Args:
        timeout: Seconds before an HTTP request is abandoned.
        include_tables: Whether to extract and append HTML tables.
    """

    def __init__(
        self,
        timeout: int = FETCH_TIMEOUT_SECS,
        include_tables: bool = True,
    ) -> None:
        self._timeout = timeout
        self._include_tables = include_tables

    def fetch(
        self,
        url: str,
        account: dict[str, str] | None = None,
    ) -> str | None:
        """Fetch a URL and return extracted plain text plus any spec tables."""
        doc = self.fetch_document(url, account=account)
        return doc.text if doc is not None and doc.text else None

    def fetch_document(
        self,
        url: str,
        account: dict[str, str] | None = None,
    ) -> FetchedDocument | None:
        """Fetch, sanitize, extract, and diagnose an HTML page."""
        try:
            validate_public_http_url(url)
        except ValueError as exc:
            logger.warning("Blocked unsafe URL %s: %s", url, exc)
            return None

        response_headers: dict[str, str] = {}
        try:
            response, final_url = safe_account_get(
                url,
                account,
                timeout=self._timeout,
                headers=headers_for_url(url, BROWSER_HEADERS),
            )
            try:
                response_headers = {str(k): str(v) for k, v in response.headers.items()}
                raw_html = response.text
            finally:
                response.close()
        except (requests.RequestException, ValueError) as exc:
            logger.warning("Failed to fetch %s: %s", url, exc)
            raw_html = None
            final_url = url

        used_playwright = False
        if not raw_html:
            if account is not None:
                return None
            result = _fetch_with_playwright(url)
            if result is None:
                return None
            raw_html, final_url = result
            used_playwright = True

        # Strip hidden prompt-injection elements/comments before extraction.
        sanitized = sanitize_html(raw_html)
        clean_html = sanitized.clean_html

        # Step 2: extract main text from sanitized HTML.
        text = trafilatura.extract(
            clean_html,
            include_tables=False,  # we handle tables separately below
            output_format="markdown",
            favor_recall=True,
        )

        if not text:
            logger.debug("trafilatura empty for %s, trying readability", url)
            text = _fetch_with_readability(clean_html, url)

        if not text and account is None:
            logger.debug("readability empty for %s, trying newspaper4k", url)
            text = _fetch_with_newspaper(final_url, raw_html=clean_html)

        # Try public alternates exposed by the page itself (noscript, embedded
        # JSON state, same-host RSS/Atom/JSON feeds) when main text is thin.
        if not text or len(text) < MIN_EXTRACTED_CHARS:
            fallback_parts: list[str] = []
            if sanitized.noscript_text and len(sanitized.noscript_text) > 40:
                fallback_parts.append(sanitized.noscript_text)
            if sanitized.json_scripts:
                json_text = _extract_json_state_text(sanitized.json_scripts)
                if json_text:
                    fallback_parts.append(json_text)
            if sanitized.alternate_links:
                alt_text = _fetch_public_alternate(
                    sanitized.alternate_links, final_url, self._timeout, account
                )
                if alt_text:
                    fallback_parts.append(alt_text)
            if fallback_parts:
                combined = "\n\n".join(fallback_parts)
                text = f"{text}\n\n{combined}".strip() if text else combined

        # Playwright render when extraction failed OR produced suspiciously
        # little text - JS-rendered SPAs return shell HTML.
        if (
            (not text or len(text) < MIN_EXTRACTED_CHARS)
            and not used_playwright
            and account is None
        ):
            logger.debug("thin/no text for %s, trying playwright render", url)
            result = _fetch_with_playwright(url)
            if result:
                playwright_html, _ = result
                pw_sanitized = sanitize_html(playwright_html)
                rendered = trafilatura.extract(
                    pw_sanitized.clean_html,
                    include_tables=False,
                    output_format="markdown",
                    favor_recall=True,
                )
                if rendered and len(rendered) > len(text or ""):
                    sanitized = pw_sanitized
                    clean_html = pw_sanitized.clean_html
                    text = rendered

        # Head metadata (title + description) - factoid answers often live
        # ONLY there.
        meta_block = _extract_metadata_block(clean_html)
        if meta_block and text:
            text = meta_block + "\n\n" + text
        elif meta_block and not text:
            text = meta_block

        warnings: list[dict[str, str]] = []
        if sanitized.has_injection:
            warnings.append(
                {
                    "code": "injection",
                    "detail": (
                        sanitized.injection_reason
                        or "Hidden prompt-injection content was detected and removed."
                    )[:300],
                }
            )
        if sanitized.login_wall:
            warnings.append(
                {
                    "code": "login_required",
                    "detail": (
                        "The page appears to require authentication "
                        "(login wall detected)."
                    ),
                }
            )
        if sanitized.soft_404:
            warnings.append(
                {
                    "code": "not_found",
                    "detail": (
                        "The page returned HTTP 200 but appears to be a soft "
                        "404 or missing resource."
                    ),
                }
            )

        if not text and not warnings:
            logger.warning("All extraction methods failed for %s", url)
            return None

        # Step 3: extract tables from sanitized HTML and append to text
        if text and self._include_tables:
            table_md = _extract_tables_from_html(clean_html)
            if table_md:
                text = text + "\n\n## Extracted Tables\n\n" + table_md

        if text:
            for w in supersession_warnings(text):
                if w not in warnings:
                    warnings.append(w)

        doc_date = extract_best_date(
            headers=response_headers,
            url=final_url,
            meta_date=sanitized.meta_date,
            json_ld_dates=sanitized.json_ld_dates,
            text=text or "",
        )
        return FetchedDocument(
            url=url,
            final_url=final_url,
            text=text or "",
            raw_html=clean_html,
            headers=response_headers,
            date=doc_date,
            warnings=warnings,
            removed_snippets=sanitized.removed_snippets,
            has_injection=sanitized.has_injection,
            login_wall=sanitized.login_wall,
            soft_404=sanitized.soft_404,
        )
