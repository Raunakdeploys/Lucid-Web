"""agent-search/1 HTTP API implementation."""

from __future__ import annotations

import json
import logging
import re
import threading
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from lucidfetch.contracts import (
    CONTRACT,
    FIND_MAX_BYTES,
    INSPECT_MAX_BYTES,
    OPEN_MAX_BYTES,
    ContractError,
    bounded_json_bytes,
    require_contract,
    require_string,
)
from lucidfetch.security import validate_public_http_url
from lucidfetch.slices import (
    build_slices,
    extract_temporal_hint,
    has_injection_warning,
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
    role = role.lower()
    if role == "finance":
        terms = ("financial", "revenue", "earnings", "cost", "budget", "sec ",
                 "balance sheet", "accounting")
        domains = ("sec.gov", "investor.", "finance.")
    elif role == "security":
        terms = ("vulnerability", "cve", "security", "patch", "deadline",
                 "advisory", "exploit", "authentication")
        domains = ("nist.gov", "cve.org", "cloudflare.com", "github.com")
    elif role == "engineering":
        terms = ("documentation", "implementation", "api", "benchmarks",
                 "performance", "specification", "source")
        domains = ("developer.", "docs.", "github.com", "mozilla.org")
    else:
        return 0.0
    score = sum(1 for term in terms if term in lowered)
    score += 3 if any(host == domain or host.endswith("." + domain)
                      for domain in domains) else 0
    return float(score)


def _temporal_warnings(text: str) -> list[str]:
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
        return ["outdated"]
    return []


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
            re.findall(r"[a-z0-9]+", item.content.lower())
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
        normal_timeout: int = 20,
        large_timeout: int = 60,
    ) -> None:
        super().__init__(address, LucidHTTPHandler)
        self.pipeline = pipeline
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
        if not self._upstream_slots.acquire(blocking=False):
            raise ContractError("blocked", "Server is at capacity")
        future = self._upstream_pool.submit(callback)
        future.add_done_callback(lambda _: self._upstream_slots.release())
        return future.result(timeout=timeout)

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
                    "error": "internal",
                    "message": "Response exceeds contract size limit",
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
        self._send_json(status, {"error": code, "message": message}, limit)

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
            self._error(504, "blocked", "Upstream request timed out", OPEN_MAX_BYTES)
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
        freshness = require_string(payload, "freshness", required=False)
        require_string(payload, "source", required=False)
        require_string(payload, "account", required=False)

        if freshness not in (None, "realtime", "recent", "stable"):
            raise ContractError("unsupported", "Unsupported freshness value")

        response = self.server.run_upstream(
            lambda: self._rank_find_results(query, role, freshness),
            timeout=self.server.normal_timeout,
        )
        self._send_json(200, response, FIND_MAX_BYTES)

    def _rank_find_results(
        self,
        query: str,
        role: str | None,
        freshness: str | None,
    ) -> dict[str, Any]:
        result = self.server.pipeline.search_chunks(
            query=query,
            n_results=10,
            use_cache=True,
            freshness=freshness,
        )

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
            role_match = min(_role_score(url, chunk.text, role), 3.0) / 3.0
            score = 0.80 * relevance + 0.15 * authority + 0.05 * role_match
            best_by_url[url] = (score, chunk)

        candidates = sorted(
            best_by_url.values(),
            key=lambda candidate: candidate[0],
            reverse=True,
        )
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
        return {"contract": CONTRACT, "results": results}

    def _handle_inspect(self) -> None:
        payload = self._read_payload(INSPECT_MAX_BYTES)
        require_contract(payload)
        url = require_string(payload, "url")
        query = require_string(payload, "query")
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
            lambda: self._inspect_url(url, query),
            timeout=timeout,
        )
        if slices is not None:
            self.server.remember_slices(url, slices)
        self._send_json(200, response, INSPECT_MAX_BYTES)

    def _inspect_url(
        self,
        url: str,
        query: str,
    ) -> tuple[dict[str, Any], list[Any] | None]:
        try:
            validate_public_http_url(url)
        except ValueError as exc:
            raise ContractError("blocked", str(exc)) from exc
        text = self.server.pipeline.fetch_page(url, use_cache=True)
        if not text:
            lowered = url.lower()
            warnings = ["not_found"]
            if "login" in lowered or "signin" in lowered:
                warnings.append("login_required")
            return (
                {"contract": CONTRACT, "outline": [], "warnings": warnings},
                None,
            )

        slices = build_slices(url, text)
        slices = _rank_slices(slices, query)[:200]
        warnings: list[str] = []
        if has_injection_warning(slices):
            warnings.append("injection")
        if "login" in text.lower() and "password" in text.lower():
            warnings.append("login_required")
        warnings.extend(
            warning
            for warning in _temporal_warnings(text)
            if warning not in warnings
        )

        outline = [item.outline() for item in slices]
        response = {
            "contract": CONTRACT,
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

        item = self.server.get_slice(slice_id)
        if item is None or item["url"] != url:
            raise ContractError("not_found", "Slice not found")

        content = item["content"]
        if len(content.encode("utf-8")) > OPEN_MAX_BYTES - 2048:
            content = content.encode("utf-8")[: OPEN_MAX_BYTES - 2048].decode(
                "utf-8",
                errors="ignore",
            )
            warnings = ["partial"]
        else:
            warnings = []

        from lucidfetch.security import is_prompt_injection

        if is_prompt_injection(content):
            warnings.append("injection")
        warnings.extend(
            warning
            for warning in _temporal_warnings(content)
            if warning not in warnings
        )
        return_payload = {
            "contract": CONTRACT,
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

