"""agent-search/1 HTTP API implementation."""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from lucidfetch.contracts import (
    FIND_MAX_BYTES,
    INSPECT_MAX_BYTES,
    OPEN_MAX_BYTES,
    ContractError,
    bounded_json_bytes,
    optional_account,
    require_contract,
    require_string,
)
from lucidfetch.passages import select_passage
from lucidfetch.rank.bm25 import BM25Ranker
from lucidfetch.search.base import SearchResult
from lucidfetch.search.source import SourceSearchAdapter
from lucidfetch.security import validate_public_http_url
from lucidfetch.slices import (
    build_slices,
    extract_temporal_hint,
    has_injection_warning,
    make_slice_id,
    token_count,
)

logger = logging.getLogger(__name__)


def _authority(url: str) -> float:
    host = (urlsplit(url).hostname or "").lower()
    authoritative = (
        "europa.eu", "ietf.org", "rfc-editor.org", "nist.gov", "w3.org",
        "who.int", "cdc.gov", "sec.gov", "docs.python.org",
        "developer.mozilla.org", "learn.microsoft.com",
    )
    established = (
        "github.com", "stackoverflow.com", "cloudflare.com",
    )
    if host.endswith(".gov") or host.endswith(".gov.uk") or any(
        host == suffix or host.endswith("." + suffix)
        for suffix in authoritative
    ):
        return 0.92
    if host.endswith(".edu") or any(
        host == suffix or host.endswith("." + suffix)
        for suffix in established
    ):
        return 0.78
    return 0.55


def _role_score(url: str, text: str, role: str | None) -> float:
    if not role:
        return 0.0
    host = (urlsplit(url).hostname or "").lower()
    lowered = text.lower()
    role_tokens = set(re.findall(r"[a-z0-9]+", role.lower()))
    stop_words = {"a", "an", "and", "for", "in", "of", "the", "to", "with"}
    terms = role_tokens - stop_words
    domains: tuple[str, ...] = ()
    profiles = (
        (
            {"finance", "financial", "accounting", "investor"},
            (
                "financial", "revenue", "earnings", "cost", "budget",
                "balance sheet", "accounting",
            ),
            ("sec.gov", "investor.", "finance."),
        ),
        (
            {"security", "secure", "cybersecurity"},
            (
                "vulnerability", "cve", "security", "patch", "deadline",
                "advisory", "exploit", "authentication",
            ),
            ("nist.gov", "cve.org", "cloudflare.com", "github.com"),
        ),
        (
            {"engineering", "engineer", "developer", "technical"},
            (
                "documentation", "implementation", "api", "benchmarks",
                "performance", "specification", "source",
            ),
            ("developer.", "docs.", "github.com", "mozilla.org"),
        ),
    )
    for triggers, profile_terms, profile_domains in profiles:
        if role_tokens & triggers:
            terms.update(profile_terms)
            domains = profile_domains
            break
    term_matches = sum(term in lowered for term in terms)
    domain_match = any(
        host.startswith(domain)
        if domain.endswith(".")
        else host == domain or host.endswith("." + domain)
        for domain in domains
    )
    return float(min(term_matches, 3) + (3 if domain_match else 0))


def _warning(code: str, detail: str) -> dict[str, str]:
    return {"code": code, "detail": detail[:300]}


def _temporal_warnings(text: str) -> list[dict[str, str]]:
    lowered = text.lower()
    if any(marker in lowered for marker in (
        "superseded",
        "repealed",
        "no longer in effect",
        "no longer in force",
        "has been suspended",
        "was suspended",
        "outdated",
    )):
        return [_warning(
            "outdated",
            "The source indicates that this information may no longer be current.",
        )]
    return []


def _role_search_query(query: str, role: str | None) -> str | None:
    if not role:
        return None
    role_tokens = set(re.findall(r"[a-z0-9]+", role.lower()))
    profiles = (
        (
            {"finance", "financial", "accounting", "investor", "cfo"},
            ("pricing", "billing", "cost", "free tier", "minimum charge"),
        ),
        (
            {"security", "secure", "cybersecurity", "ciso", "risk"},
            ("security", "isolation", "encryption", "patches", "compliance"),
        ),
        (
            {"engineering", "engineer", "developer", "technical", "devops"},
            ("documentation", "limits", "memory", "CPU", "performance"),
        ),
    )
    additions: tuple[str, ...] = ()
    for triggers, terms in profiles:
        if role_tokens & triggers:
            additions = terms
            break
    if not additions:
        additions = tuple(
            token for token in re.findall(r"[a-z0-9]+", role.lower())
            if len(token) > 2
        )
    return " ".join(dict.fromkeys((query, *additions)))


def _why(chunk_text: str, role: str | None, query: str) -> str:
    text = " ".join(chunk_text.split())
    role_prefix = (
        f"{role.title()}-relevant evidence: "
        if role
        else "Relevant evidence: "
    )
    candidate = role_prefix + text
    return candidate[:300]


def _date_hint(text: str) -> str | None:
    return extract_temporal_hint(text)


def _rank_slices(slices: list[Any], query: str) -> list[Any]:
    """Put query-relevant slices first while keeping stable page order on ties."""
    stop_words = {
        "about", "after", "before", "from", "into", "that", "this", "with",
        "what", "when", "where", "which", "who", "will", "your",
    }
    terms = {
        term
        for term in re.findall(r"[a-z0-9]+", query.lower())
        if len(term) > 2 and term not in stop_words
    }
    if not terms:
        return slices

    scored: list[tuple[float, int, Any]] = []
    for index, item in enumerate(slices):
        title_words = set(re.findall(r"[a-z0-9]+", item.title.lower()))
        content_words = Counter(
            re.findall(
                r"[a-z0-9]+",
                select_passage(query, item.title, item.kind, item.content).lower(),
            )
        )
        score = sum(
            min(content_words[term], 3) + (2 if term in title_words else 0)
            for term in terms
        )
        if query.lower() in f"{item.title} {item.content}".lower():
            score += 3
        scored.append((score, index, item))
    scored.sort(key=lambda entry: (-entry[0], entry[1]))
    return [item for _, _, item in scored]


class LucidHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        pipeline: Any,
        *,
        find_timeout: float = 12,
        normal_timeout: int = 16,
        large_timeout: int = 60,
    ) -> None:
        super().__init__(address, LucidHTTPHandler)
        self.pipeline = pipeline
        self.find_timeout = find_timeout
        self.normal_timeout = normal_timeout
        self.large_timeout = large_timeout
        self._slice_lock = threading.Lock()
        self._slices: dict[str, dict[str, Any]] = {}
        self._upstream_pool = ThreadPoolExecutor(
            max_workers=8,
            thread_name_prefix="lucidfetch-http",
        )
        self._upstream_slots = threading.BoundedSemaphore(8)

    def run_upstream(self, callback: Callable[[], Any], timeout: int) -> Any:
        """Run bounded upstream work and enforce an endpoint deadline."""
        deadline = time.monotonic() + timeout
        if not self._upstream_slots.acquire(timeout=timeout):
            raise FutureTimeoutError()
        try:
            future = self._upstream_pool.submit(callback)
        except Exception:
            self._upstream_slots.release()
            raise
        future.add_done_callback(lambda _: self._upstream_slots.release())
        return future.result(timeout=max(0, deadline - time.monotonic()))

    def server_close(self) -> None:
        self._upstream_pool.shutdown(wait=False, cancel_futures=True)
        super().server_close()

    def remember_slices(self, url: str, slices: list[Any]) -> None:
        with self._slice_lock:
            for item in slices:
                self._slices[item.slice_id] = {
                    "url": url,
                    "kind": item.kind,
                    "title": item.title,
                    "content": item.content,
                    "date": item.date,
                }
            while len(self._slices) > 10_000:
                self._slices.pop(next(iter(self._slices)))

    def get_slice(self, slice_id: str) -> dict[str, Any] | None:
        with self._slice_lock:
            return self._slices.get(slice_id)


class LucidHTTPHandler(BaseHTTPRequestHandler):
    server: LucidHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: object) -> None:
        logger.info("lucid api: " + fmt, *args)

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        limit: int,
    ) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if len(encoded) > limit:
            encoded = json.dumps(
                {
                    "error": {
                        "code": "internal",
                        "message": "Response exceeds contract size limit",
                    },
                }
            ).encode("utf-8")
            status = 500
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)

    def _error(self, status: int, code: str, message: str, limit: int) -> None:
        self._send_json(
            status,
            {"error": {"code": code, "message": message[:300]}},
            limit,
        )

    def _read_payload(self, limit: int) -> dict[str, Any]:
        length_text = self.headers.get("Content-Length")
        if not length_text:
            raise ContractError("unsupported", "Missing Content-Length")
        try:
            length = int(length_text)
        except ValueError as exc:
            raise ContractError("unsupported", "Invalid Content-Length") from exc
        if length < 0 or length > limit:
            raise ContractError("unsupported", "Request body too large")
        body = self.rfile.read(length)
        return bounded_json_bytes(body, limit)

    def do_POST(self) -> None:
        if self.path not in {"/find", "/inspect", "/open"}:
            self._error(404, "unsupported", "Unsupported endpoint", FIND_MAX_BYTES)
            return
        try:
            if self.path == "/find":
                self._handle_find()
            elif self.path == "/inspect":
                self._handle_inspect()
            else:
                self._handle_open()
        except (FutureTimeoutError, TimeoutError):
            limit = (
                OPEN_MAX_BYTES
                if self.path == "/open"
                else INSPECT_MAX_BYTES
                if self.path == "/inspect"
                else FIND_MAX_BYTES
            )
            self._error(504, "blocked", "Upstream request timed out", limit)
        except ContractError as exc:
            status = {
                "unsupported": 400,
                "blocked": 403,
                "not_found": 404,
            }.get(exc.code, 500)
            limit = OPEN_MAX_BYTES if self.path == "/open" else FIND_MAX_BYTES
            self._error(status, exc.code, str(exc), limit)
        except Exception:
            logger.exception("Unhandled Lucid API error")
            limit = OPEN_MAX_BYTES if self.path == "/open" else FIND_MAX_BYTES
            self._error(500, "internal", "Internal server error", limit)

    def _handle_find(self) -> None:
        payload = self._read_payload(FIND_MAX_BYTES)
        require_contract(payload)
        query = require_string(payload, "query")
        role = require_string(payload, "role", required=False)
        account = optional_account(payload)
        freshness_days = self._freshness_days(payload.get("freshness"))
        source_url = self._source_search_url(payload.get("source"))
        partial_response: dict[str, Any] | None = None
        partial_lock = threading.Lock()

        def remember_candidates(results: list[SearchResult]) -> None:
            nonlocal partial_response
            candidate_response = self._rank_search_results(
                results, query, role, freshness_days
            )
            with partial_lock:
                partial_response = candidate_response

        try:
            response = self.server.run_upstream(
                lambda: self._rank_find_results(
                    query,
                    role,
                    freshness_days,
                    source_url,
                    account,
                    remember_candidates,
                ),
                timeout=self.server.find_timeout,
            )
        except (FutureTimeoutError, TimeoutError):
            with partial_lock:
                response = partial_response
            if response is None:
                raise
            logger.info("Returning search candidates after /find ranking deadline")
        self._send_json(200, response, FIND_MAX_BYTES)

    @staticmethod
    def _freshness_days(value: Any) -> int | None:
        if value is None:
            return None
        if (
            not isinstance(value, dict)
            or set(value) != {"max_age_days"}
            or isinstance(value["max_age_days"], bool)
            or not isinstance(value["max_age_days"], int)
            or value["max_age_days"] <= 0
        ):
            raise ContractError(
                "unsupported",
                "freshness must be null or contain a positive max_age_days",
            )
        return value["max_age_days"]

    @staticmethod
    def _source_search_url(value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, dict) or set(value) != {"search_url"}:
            raise ContractError(
                "unsupported", "source must contain a search_url"
            )
        search_url = value["search_url"]
        if not isinstance(search_url, str) or not search_url.strip():
            raise ContractError(
                "unsupported", "source.search_url must be a non-empty string"
            )
        if len(search_url) > 2_048:
            raise ContractError(
                "unsupported", "source.search_url exceeds maximum length"
            )
        return search_url.strip()

    def _rank_find_results(
        self,
        query: str,
        role: str | None,
        freshness_days: int | None,
        source_url: str | None,
        account: dict[str, str] | None,
        on_search_results: Callable[[list[SearchResult]], None],
    ) -> dict[str, Any]:
        freshness_hint = (
            "realtime" if freshness_days is not None and freshness_days <= 1
            else "recent" if freshness_days is not None and freshness_days <= 30
            else "stable" if freshness_days is not None
            else None
        )
        search_adapter = None
        if source_url is not None:
            try:
                search_adapter = SourceSearchAdapter(
                    source_url,
                    account=account,
                )
            except ValueError as exc:
                raise ContractError("blocked", str(exc)) from exc

        # Cached pages cannot satisfy an explicit source or age constraint.
        use_cache = (
            freshness_days is None
            and source_url is None
            and account is None
        )
        search_query = _role_search_query(query, role)
        fast_rankers = (BM25Ranker(top_k=100),)
        try:
            search_options: dict[str, Any] = {
                "query": query,
                "n_results": 10,
                "use_cache": use_cache,
                "freshness": freshness_hint,
                "search_query": search_query,
                "rankers": fast_rankers,
                "on_search_results": on_search_results,
            }
            if search_adapter is not None:
                search_options["search_adapter"] = search_adapter
            if account is not None:
                search_options["account"] = account
            result = self.server.pipeline.search_chunks(**search_options)
        except Exception:
            if search_adapter is not None:
                raise ContractError("blocked", "Source search failed") from None
            raise

        best_by_url: dict[str, tuple[float, Any]] = {}
        chunk_count = max(1, len(result.chunks))
        for rank, chunk in enumerate(result.chunks):
            url = chunk.url
            if (
                len(url) > 2_048
                or not url.startswith(("http://", "https://"))
                or url in best_by_url
            ):
                continue
            try:
                validate_public_http_url(url)
            except ValueError:
                continue

            relevance = (chunk_count - rank) / chunk_count
            authority = _authority(url)
            role_match = min(_role_score(url, chunk.text, role), 6.0) / 6.0
            score = 0.80 * relevance + 0.15 * authority + 0.05 * role_match
            best_by_url[url] = (score, chunk)

        candidates = sorted(
            best_by_url.values(),
            key=lambda candidate: candidate[0],
            reverse=True,
        )
        if freshness_days is not None:
            cutoff = (
                datetime.now(timezone.utc).date()
                - timedelta(days=freshness_days)
            ).isoformat()
            fresh_candidates = []
            for candidate in candidates:
                date = _date_hint(candidate[1].text)
                if date is None or date >= cutoff:
                    fresh_candidates.append(candidate)
            candidates = fresh_candidates
        results: list[dict[str, Any]] = []
        for _, chunk in candidates[:10]:
            url = chunk.url
            results.append({
                "url": url,
                "title": (chunk.title or urlsplit(url).hostname or url)[:500],
                "date": _date_hint(chunk.text),
                "trust": round(_authority(url), 2),
                "why": _why(chunk.text, role, query),
            })
        return {"results": results}

    def _rank_search_results(
        self,
        search_results: list[SearchResult],
        query: str,
        role: str | None,
        freshness_days: int | None,
    ) -> dict[str, Any]:
        terms = {
            term for term in re.findall(r"[a-z0-9]+", query.lower())
            if len(term) > 2
        }
        count = max(1, len(search_results))
        best_by_url: dict[str, tuple[float, SearchResult]] = {}
        for index, result in enumerate(search_results):
            url = result.url
            if (
                len(url) > 2_048
                or not url.startswith(("http://", "https://"))
                or url in best_by_url
            ):
                continue
            try:
                validate_public_http_url(url)
            except ValueError:
                continue

            text = f"{result.title} {result.snippet}".strip()
            words = set(re.findall(r"[a-z0-9]+", text.lower()))
            lexical = len(terms & words) / max(1, len(terms))
            relevance = (count - index) / count
            authority = _authority(url)
            role_match = min(_role_score(url, text, role), 6.0) / 6.0
            phrase_match = 0.05 if query.lower() in text.lower() else 0.0
            score = (
                0.60 * relevance
                + 0.22 * lexical
                + 0.13 * authority
                + 0.05 * role_match
                + phrase_match
            )
            best_by_url[url] = (score, result)

        candidates = sorted(
            best_by_url.values(),
            key=lambda candidate: candidate[0],
            reverse=True,
        )
        cutoff = None
        if freshness_days is not None:
            cutoff = (
                datetime.now(timezone.utc).date()
                - timedelta(days=freshness_days)
            ).isoformat()
        results: list[dict[str, Any]] = []
        for _, candidate in candidates:
            text = f"{candidate.title} {candidate.snippet}".strip()
            date = _date_hint(text)
            if cutoff is not None and date is not None and date < cutoff:
                continue
            results.append({
                "url": candidate.url,
                "title": (
                    candidate.title
                    or urlsplit(candidate.url).hostname
                    or candidate.url
                )[:500],
                "date": date,
                "trust": round(_authority(candidate.url), 2),
                "why": _why(text, role, query),
            })
            if len(results) == 10:
                break
        return {"results": results}

    def _handle_inspect(self) -> None:
        payload = self._read_payload(INSPECT_MAX_BYTES)
        require_contract(payload)
        url = require_string(payload, "url")
        query = require_string(payload, "query")
        account = optional_account(payload)
        try:
            path = urlsplit(url).path.lower()
        except ValueError as exc:
            raise ContractError("blocked", "Invalid URL") from exc
        timeout = (
            self.server.large_timeout
            if path.endswith(".pdf")
            else self.server.normal_timeout
        )
        response, slices = self.server.run_upstream(
            lambda: self._inspect_url(url, query, account),
            timeout=timeout,
        )
        if slices is not None:
            self.server.remember_slices(url, slices)
        self._send_json(200, response, INSPECT_MAX_BYTES)

    def _inspect_url(
        self,
        url: str,
        query: str,
        account: dict[str, str] | None = None,
    ) -> tuple[dict[str, Any], list[Any] | None]:
        try:
            validate_public_http_url(url)
        except ValueError as exc:
            raise ContractError("blocked", str(exc)) from exc
        if account is None:
            text = self.server.pipeline.fetch_page(url, use_cache=True)
        else:
            text = self.server.pipeline.fetch_page(
                url,
                use_cache=True,
                account=account,
            )
        if not text:
            lowered = url.lower()
            warnings = [_warning(
                "not_found",
                "The requested page returned no extractable text.",
            )]
            if "login" in lowered or "signin" in lowered:
                warnings.append(_warning(
                    "login_required",
                    "The URL appears to point to a login page.",
                ))
            return (
                {"outline": [], "warnings": warnings},
                None,
            )

        slices = build_slices(url, text)
        injection_detected = has_injection_warning(slices)
        slices = _rank_slices(slices, query)[:200]
        account_scope = secrets.token_hex(8) if account is not None else ""
        for index, item in enumerate(slices, start=1):
            item.content = select_passage(
                query,
                item.title,
                item.kind,
                item.content,
            )
            item.tokens = token_count(item.content)
            item.slice_id = make_slice_id(
                url,
                item.kind,
                f"{item.title}|{query}|{account_scope}",
                index,
            )

        warnings: list[dict[str, str]] = []
        if injection_detected:
            warnings.append(_warning(
                "injection",
                "Potential prompt-injection content was detected in the source.",
            ))
        if "login" in text.lower() and "password" in text.lower():
            warnings.append(_warning(
                "login_required",
                "The page appears to request authentication.",
            ))
        warnings.extend(
            warning
            for warning in _temporal_warnings(text)
            if warning not in warnings
        )

        outline = [item.outline() for item in slices]
        response = {
            "outline": outline,
            "warnings": warnings,
        }
        while outline and len(
            json.dumps(response, ensure_ascii=False).encode("utf-8")
        ) > INSPECT_MAX_BYTES:
            outline.pop()
        return (
            response,
            [item for item in slices if item.slice_id in {
                entry["slice_id"] for entry in outline
            }],
        )

    def _handle_open(self) -> None:
        payload = self._read_payload(OPEN_MAX_BYTES)
        require_contract(payload)
        url = require_string(payload, "url")
        slice_id = require_string(payload, "slice_id")
        optional_account(payload)

        item = self.server.get_slice(slice_id)
        if item is None or item["url"] != url:
            raise ContractError("not_found", "Slice not found")

        content = item["content"]
        if len(content.encode("utf-8")) > OPEN_MAX_BYTES - 2048:
            content = content.encode("utf-8")[: OPEN_MAX_BYTES - 2048].decode(
                "utf-8",
                errors="ignore",
            )
            warnings = [_warning(
                "partial",
                "The slice was truncated to fit the response-size limit.",
            )]
        else:
            warnings = []

        from lucidfetch.security import is_prompt_injection

        if is_prompt_injection(content):
            warnings.append(_warning(
                "injection",
                "Potential prompt-injection content was detected in this slice.",
            ))
        warnings.extend(
            warning
            for warning in _temporal_warnings(content)
            if warning not in warnings
        )
        return_payload = {
            "slice_id": slice_id,
            "kind": item["kind"],
            "content": content,
            "date": item["date"],
            "warnings": warnings,
        }
        self._send_json(200, return_payload, OPEN_MAX_BYTES)


def create_server(
    host: str = "127.0.0.1",
    port: int = 8787,
    pipeline: Any | None = None,
) -> LucidHTTPServer:
    if pipeline is None:
        from lucidfetch.tool import get_default_pipeline

        pipeline = get_default_pipeline()
    return LucidHTTPServer((host, port), pipeline)

