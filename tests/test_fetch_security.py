"""Safe HTTP redirect behavior."""

import pytest
import requests

import lucidfetch.security as security


class FakeResponse:
    def __init__(self, status_code, headers=None, text="ok"):
        self.status_code = status_code
        self.headers = headers or {}
        self.text = text
        self.closed = False

    @property
    def is_redirect(self):
        return self.status_code in {301, 302, 303, 307, 308}

    def close(self):
        self.closed = True

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


def test_safe_http_get_validates_redirect_before_request(monkeypatch):
    calls = []

    def validate(url):
        if "127.0.0.1" in url:
            raise ValueError("private")
        return url

    monkeypatch.setattr(security, "validate_public_http_url", validate)
    monkeypatch.setattr(
        security.requests,
        "get",
        lambda url, **kwargs: (
            calls.append((url, kwargs))
            or FakeResponse(302, {"Location": "http://127.0.0.1/admin"})
        ),
    )

    with pytest.raises(ValueError, match="private"):
        security.safe_http_get(
            "https://example.com/redirect",
            timeout=1,
            headers={},
        )

    assert len(calls) == 1
    assert calls[0][1]["allow_redirects"] is False


def test_safe_http_get_follows_valid_redirect_manually(monkeypatch):
    calls = []
    monkeypatch.setattr(
        security,
        "validate_public_http_url",
        lambda url: url,
    )
    responses = [
        FakeResponse(302, {"Location": "/final"}),
        FakeResponse(200, text="content"),
    ]

    def get(url, **kwargs):
        calls.append((url, kwargs))
        return responses.pop(0)

    monkeypatch.setattr(security.requests, "get", get)
    response, final_url = security.safe_http_get(
        "https://example.com/start",
        timeout=1,
        headers={},
    )

    assert response.text == "content"
    assert final_url == "https://example.com/final"
    assert len(calls) == 2
    assert all(kwargs["allow_redirects"] is False for _, kwargs in calls)


def test_safe_http_get_closes_response_on_http_error(monkeypatch):
    resp = FakeResponse(500, text="error")
    monkeypatch.setattr(
        security,
        "validate_public_http_url",
        lambda url: url,
    )
    monkeypatch.setattr(
        security.requests,
        "get",
        lambda url, **kwargs: resp,
    )

    with pytest.raises(requests.HTTPError):
        security.safe_http_get(
            "https://example.com/boom",
            timeout=1,
            headers={},
        )

    assert resp.closed is True
