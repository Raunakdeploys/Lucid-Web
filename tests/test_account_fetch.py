"""Account credentials are validated and isolated to benchmark test hosts."""

import requests

from lucidfetch.contracts import ContractError, optional_account
from lucidfetch.fetch.account import (
    _login_fields,
    _try_login,
    safe_account_get,
)


def _response(
    body: str = "ok",
    status: int = 200,
    headers: dict[str, str] | None = None,
) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers or {})
    response._content = body.encode("utf-8")
    response._content_consumed = True
    return response


def test_account_schema_requires_exact_four_string_fields():
    account = {
        "username": "judge",
        "password": "secret",
        "login_url": "https://test.sites.hack.produck.dev/login",
        "cookie": "",
    }

    assert optional_account({"account": account}) == account
    assert optional_account({"account": None}) is None

    try:
        optional_account({"account": {"username": "judge"}})
    except ContractError as exc:
        assert exc.code == "unsupported"
    else:
        raise AssertionError("incomplete account object was accepted")


def test_account_is_not_attached_to_non_benchmark_hosts(monkeypatch):
    observed = {}

    def fake_get(url, **kwargs):
        observed.update(kwargs)
        return _response(), url

    monkeypatch.setattr("lucidfetch.fetch.account.safe_http_get", fake_get)
    account = {
        "username": "judge",
        "password": "secret",
        "login_url": "",
        "cookie": "sessionid=private",
    }

    response, _ = safe_account_get(
        "https://example.com/page",
        account,
        timeout=1,
        headers={},
    )
    response.close()

    assert "session" not in observed


def test_account_is_not_attached_to_a_different_benchmark_site(monkeypatch):
    observed = {}

    def fake_get(url, **kwargs):
        observed.update(kwargs)
        return _response(), url

    monkeypatch.setattr("lucidfetch.fetch.account.safe_http_get", fake_get)
    account = {
        "username": "judge",
        "password": "secret",
        "login_url": "https://other.sites.hack.produck.dev/login",
        "cookie": "sessionid=private",
    }

    response, _ = safe_account_get(
        "https://this.sites.hack.produck.dev/page",
        account,
        timeout=1,
        headers={},
    )
    response.close()

    assert "session" not in observed


def test_account_is_not_attached_over_plain_http(monkeypatch):
    observed = {}

    def fake_get(url, **kwargs):
        observed.update(kwargs)
        return _response(), url

    monkeypatch.setattr("lucidfetch.fetch.account.safe_http_get", fake_get)
    account = {
        "username": "judge",
        "password": "secret",
        "login_url": "",
        "cookie": "sessionid=private",
    }

    response, _ = safe_account_get(
        "http://case-123.sites.hack.produck.dev/page",
        account,
        timeout=1,
        headers={},
    )
    response.close()

    assert "session" not in observed


def test_account_cookie_is_scoped_to_benchmark_test_host(monkeypatch):
    observed = {}
    host = "case-123.sites.hack.produck.dev"

    def fake_get(url, **kwargs):
        observed.update(kwargs)
        return _response(), url

    monkeypatch.setattr("lucidfetch.fetch.account.safe_http_get", fake_get)
    account = {
        "username": "judge",
        "password": "not-a-cookie",
        "login_url": "",
        "cookie": "sessionid=private",
    }

    response, _ = safe_account_get(
        f"https://{host}/case",
        account,
        timeout=1,
        headers={},
    )
    response.close()

    session = observed["session"]
    assert session.cookies.get("sessionid", domain=host) == "private"
    assert session.cookies.get("sessionid", domain="example.com") is None
    assert not session.cookies.get("password", domain=host)


def test_account_fetch_does_not_hide_server_errors(monkeypatch):
    host = "case-789.sites.hack.produck.dev"
    monkeypatch.setattr(
        "lucidfetch.fetch.account.safe_http_get",
        lambda url, **kwargs: (_response(status=500), url),
    )
    account = {
        "username": "judge",
        "password": "",
        "login_url": "",
        "cookie": "",
    }

    try:
        safe_account_get(
            f"https://{host}/case",
            account,
            timeout=1,
            headers={},
        )
    except requests.HTTPError as exc:
        assert "500" in str(exc)
    else:
        raise AssertionError("server error was returned as successful content")


def test_login_form_keeps_hidden_fields_and_uses_matching_credentials():
    account = {"username": "judge", "password": "secret"}
    html = (
        '<form action="/session">'
        '<input type="hidden" name="csrf" value="token">'
        '<input type="email" name="email">'
        '<input type="password" name="pass">'
        "</form>"
    )

    parsed = _login_fields(
        html,
        "https://case-123.sites.hack.produck.dev/login",
        account,
    )

    assert parsed == (
        "https://case-123.sites.hack.produck.dev/session",
        {"csrf": "token", "pass": "secret", "email": "judge"},
    )


def test_login_posts_credentials_only_to_same_host(monkeypatch):
    class FakeSession(requests.Session):
        def __init__(self):
            super().__init__()
            self.posts = []

        def post(self, url, data=None, **kwargs):
            self.posts.append((url, {"data": data, **kwargs}))
            return _response(
                status=302,
                headers={"Location": "/dashboard"},
            )

    host = "case-456.sites.hack.produck.dev"
    login_url = f"https://{host}/login"
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        if url == login_url:
            return _response(
                '<form action="/session">'
                '<input type="hidden" name="csrf" value="token">'
                '<input name="username">'
                '<input type="password" name="password">'
                "</form>"
            ), url
        return _response(), url

    monkeypatch.setattr("lucidfetch.fetch.account.safe_http_get", fake_get)
    monkeypatch.setattr(
        "lucidfetch.fetch.account.validate_public_http_url",
        lambda url: url,
    )
    session = FakeSession()
    account = {"username": "judge", "password": "private"}

    try:
        assert _try_login(
            f"https://{host}/case",
            login_url,
            account,
            session,
            timeout=1,
        )
    finally:
        session.close()

    assert calls == [login_url, f"https://{host}/dashboard"]
    assert session.posts[0][0] == f"https://{host}/session"
    assert session.posts[0][1]["data"] == {
        "csrf": "token",
        "username": "judge",
        "password": "private",
    }


def test_login_redirect_rejects_https_downgrade(monkeypatch):
    class DowngradeSession(requests.Session):
        def post(self, url, data=None, **kwargs):
            return _response(
                status=302,
                headers={"Location": "http://case-456.sites.hack.produck.dev/dashboard"},
            )

    host = "case-456.sites.hack.produck.dev"
    login_url = f"https://{host}/login"
    monkeypatch.setattr(
        "lucidfetch.fetch.account.safe_http_get",
        lambda url, **kwargs: (
            _response(
                '<form action="/session">'
                '<input name="username">'
                '<input type="password" name="password">'
                "</form>"
            ),
            url,
        ),
    )
    monkeypatch.setattr(
        "lucidfetch.fetch.account.validate_public_http_url",
        lambda url: url,
    )
    session = DowngradeSession()
    try:
        assert not _try_login(
            f"https://{host}/case",
            login_url,
            {"username": "judge", "password": "private"},
            session,
            timeout=1,
        )
    finally:
        session.close()
