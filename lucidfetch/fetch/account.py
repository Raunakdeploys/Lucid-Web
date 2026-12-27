"""Host-scoped account handling for benchmark-provided credentials."""

from __future__ import annotations

import hashlib
import re
import threading
from collections import OrderedDict
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

import requests

from lucidfetch.fetch.base import BROWSER_HEADERS
from lucidfetch.security import safe_http_get, validate_public_http_url

_SITE_SUFFIX = ".sites.hack.produck.dev"
_LOGIN_TEXT = re.compile(
    r"\b(?:login required|sign in to continue|log in to continue|"
    r"members only|authentication required)\b",
    re.IGNORECASE,
)
_SESSIONS: OrderedDict[str, tuple[requests.Session, threading.RLock]] = (
    OrderedDict()
)
_SESSIONS_LOCK = threading.Lock()
_MAX_SESSIONS = 32


class _LoginForms(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[dict[str, Any]] = []
        self._current: dict[str, Any] | None = None

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        values = {key.lower(): value or "" for key, value in attrs}
        if tag.lower() == "form":
            self._current = {"action": values.get("action", ""), "inputs": []}
        elif tag.lower() == "input" and self._current is not None:
            self._current["inputs"].append(values)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "form" and self._current is not None:
            self.forms.append(self._current)
            self._current = None


def _session_for(
    host: str,
    account: dict[str, str],
) -> tuple[requests.Session, threading.RLock]:
    secret = "\0".join(
        (host, *(account.get(key, "") for key in (
            "username", "password", "login_url", "cookie",
        )))
    )
    key = hashlib.sha256(secret.encode("utf-8")).hexdigest()
    with _SESSIONS_LOCK:
        session_info = _SESSIONS.get(key)
        if session_info is None:
            session_info = (requests.Session(), threading.RLock())
            _SESSIONS[key] = session_info
            while len(_SESSIONS) > _MAX_SESSIONS:
                _, (expired, expired_lock) = _SESSIONS.popitem(last=False)
                with expired_lock:
                    expired.close()
        else:
            _SESSIONS.move_to_end(key)
        return session_info


def _set_supplied_cookies(
    session: requests.Session,
    host: str,
    cookie_header: str,
) -> None:
    for pair in cookie_header.replace("\r", "").replace("\n", "").split(";"):
        name, separator, value = pair.strip().partition("=")
        if separator and name and not any(char in name for char in " \t,"):
            session.cookies.set(name, value, domain=host, path="/")


def _login_fields(
    html: str,
    login_url: str,
    account: dict[str, str],
) -> tuple[str, dict[str, str]] | None:
    parser = _LoginForms()
    parser.feed(html[:1_000_000])
    if parser._current is not None:
        parser.forms.append(parser._current)
        parser._current = None

    for form in parser.forms:
        inputs = form["inputs"]
        password = next(
            (
                item for item in inputs
                if item.get("type", "").lower() == "password"
                and item.get("name")
            ),
            None,
        )
        if password is None:
            continue
        username = next(
            (
                item for item in inputs
                if item.get("name")
                and (
                    item.get("autocomplete", "").lower() == "username"
                    or item.get("type", "").lower() in {"text", "email"}
                    or re.search(
                        r"user|email|login",
                        item.get("name", ""),
                        re.IGNORECASE,
                    )
                )
            ),
            None,
        )
        fields = {
            item["name"]: item.get("value", "")
            for item in inputs
            if item.get("name") and item.get("type", "").lower() == "hidden"
        }
        fields[password["name"]] = account.get("password", "")
        if username is not None:
            fields[username["name"]] = account.get("username", "")
        else:
            fields.setdefault("username", account.get("username", ""))
        action = urljoin(login_url, form.get("action") or login_url)
        return action, fields

    return None


def _try_login(
    target_url: str,
    login_url: str,
    account: dict[str, str],
    session: requests.Session,
    timeout: int,
) -> bool:
    try:
        validate_public_http_url(login_url)
        if (
            urlsplit(target_url).scheme.lower() != "https"
            or urlsplit(login_url).scheme.lower() != "https"
            or urlsplit(login_url).hostname != urlsplit(target_url).hostname
        ):
            return False
        login_page, final_login_url = safe_http_get(
            login_url,
            timeout=timeout,
            headers=BROWSER_HEADERS,
            session=session,
        )
        try:
            parsed = _login_fields(login_page.text, final_login_url, account)
        finally:
            login_page.close()
        if parsed is None:
            return False
        action, fields = parsed
        validate_public_http_url(action)
        if (
            urlsplit(action).scheme.lower() != "https"
            or urlsplit(action).hostname != urlsplit(target_url).hostname
        ):
            return False

        response = session.post(
            action,
            data=fields,
            headers={
                **BROWSER_HEADERS,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            timeout=timeout,
            allow_redirects=False,
        )
        if response.is_redirect:
            location = response.headers.get("Location")
            response.close()
            if not location:
                return False
            redirected = urljoin(action, location)
            redirected_parts = urlsplit(redirected)
            if (
                redirected_parts.scheme.lower() != "https"
                or redirected_parts.hostname != urlsplit(target_url).hostname
            ):
                return False
            response, _ = safe_http_get(
                redirected,
                timeout=timeout,
                headers=BROWSER_HEADERS,
                session=session,
            )
        try:
            return response.status_code < 400
        finally:
            response.close()
    except (requests.RequestException, ValueError):
        return False


def safe_account_get(
    url: str,
    account: dict[str, str] | None,
    *,
    timeout: int,
    headers: dict[str, str],
    max_redirects: int = 5,
) -> tuple[requests.Response, str]:
    """Fetch with supplied credentials only on their benchmark test-site host."""
    target = urlsplit(url)
    host = (target.hostname or "").lower()
    if (
        not account
        or target.scheme.lower() != "https"
        or not host.endswith(_SITE_SUFFIX)
    ):
        return safe_http_get(
            url,
            timeout=timeout,
            headers=headers,
            max_redirects=max_redirects,
        )

    login_url = account.get("login_url", "").strip()
    if login_url:
        login_url = urljoin(url, login_url)
        if (
            urlsplit(login_url).scheme.lower() != "https"
            or urlsplit(login_url).hostname != host
        ):
            return safe_http_get(
                url,
                timeout=timeout,
                headers=headers,
                max_redirects=max_redirects,
            )

    session, session_lock = _session_for(host, account)
    with session_lock:
        _set_supplied_cookies(
            session,
            host,
            account.get("cookie", ""),
        )
        response, final_url = safe_http_get(
            url,
            timeout=timeout,
            headers=headers,
            max_redirects=max_redirects,
            session=session,
            raise_for_status=False,
        )
        if (
            response.status_code >= 400
            and response.status_code not in {401, 403}
        ):
            response.close()
            response.raise_for_status()
        looks_locked = (
            response.status_code in {401, 403}
            or bool(_LOGIN_TEXT.search(response.text[:100_000]))
        )
        if not looks_locked or not account.get("password"):
            return response, final_url

        if not login_url:
            login_url = final_url
        response.close()
        if _try_login(url, login_url, account, session, timeout):
            return safe_http_get(
                url,
                timeout=timeout,
                headers=headers,
                max_redirects=max_redirects,
                session=session,
            )
        return safe_http_get(
            url,
            timeout=timeout,
            headers=headers,
            max_redirects=max_redirects,
        )
