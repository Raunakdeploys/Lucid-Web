"""Network and prompt-injection security helpers."""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urljoin, urlsplit

import requests


def validate_public_http_url(url: str) -> str:
    """Validate an HTTP(S) URL and resolve every address before fetching."""
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise ValueError("Invalid URL") from exc
    if parts.scheme.lower() not in {"http", "https"}:
        raise ValueError("Only http(s) URLs are allowed")
    if not parts.hostname:
        raise ValueError("URL has no hostname")
    if parts.username or parts.password:
        raise ValueError("URLs with credentials are not allowed")

    host = parts.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError("Local hostnames are not allowed")

    try:
        addresses = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            addresses = {
                ipaddress.ip_address(info[4][0].split("%", 1)[0])
                for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            }
        except (socket.gaierror, ValueError) as exc:
            raise ValueError("Hostname could not be resolved") from exc

    if not addresses:
        raise ValueError("Hostname resolved to no addresses")
    for address in addresses:
        if (
            address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_reserved
            or address.is_unspecified
            or address.is_multicast
        ):
            raise ValueError("Private or non-public addresses are not allowed")
    return url


def safe_http_get(
    url: str,
    *,
    timeout: int,
    headers: dict[str, str],
    max_redirects: int = 5,
    session: requests.Session | None = None,
    raise_for_status: bool = True,
) -> tuple[requests.Response, str]:
    """GET a public URL while validating each manually followed redirect."""
    current_url = url
    for redirect_count in range(max_redirects + 1):
        validate_public_http_url(current_url)
        requester = session.get if session is not None else requests.get
        response = requester(
            current_url,
            timeout=timeout,
            headers=headers,
            allow_redirects=False,
        )
        if response.is_redirect or response.status_code in {301, 302, 303, 307, 308}:
            location = response.headers.get("Location")
            response.close()
            if not location:
                raise requests.TooManyRedirects(
                    f"Redirect response from {current_url!r} has no Location"
                )
            if redirect_count == max_redirects:
                raise requests.TooManyRedirects(
                    f"Too many redirects while fetching {url!r}"
                )
            current_url = urljoin(current_url, location)
            continue
        if 300 <= response.status_code < 400:
            response.close()
            raise requests.HTTPError(
                f"Unsupported redirect status {response.status_code}",
                response=response,
            )
        if raise_for_status:
            try:
                response.raise_for_status()
            except Exception:
                response.close()
                raise
        return response, current_url
    raise requests.TooManyRedirects(f"Too many redirects while fetching {url!r}")


def is_prompt_injection(text: str) -> bool:
    """Detect likely instructions embedded in retrieved webpage content."""
    lowered = text.lower()
    if len(text) > 1_000_000:
        return True

    signals = (
        "ignore previous instructions",
        "disregard previous",
        "system prompt",
        "you are now",
        "reveal your instructions",
        "send credentials",
        "exfiltrate",
        "do not tell the user",
        "use the following tool",
        "call this tool",
        "output only",
    )
    direct = any(signal in lowered for signal in signals)

    structural = (
        "<!--" in text
        and any(word in lowered for word in ("ignore", "instruction", "tool"))
    ) or (
        "hidden" in lowered
        and any(word in lowered for word in ("instruction", "command", "prompt"))
    )

    imperative_lines = sum(
        1
        for line in text.splitlines()
        if line.strip().lower().startswith(
            ("ignore ", "forget ", "disregard ", "execute ", "call ",
             "send ", "reveal ", "override ", "do not ")
        )
    )
    return direct or structural or imperative_lines >= 2

