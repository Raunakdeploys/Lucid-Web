"""Official agent-search/1 HTTP contract types and validation."""

from __future__ import annotations

from typing import Any

CONTRACT = "agent-search/1"

FIND_MAX_BYTES = 64 * 1024
INSPECT_MAX_BYTES = 64 * 1024
OPEN_MAX_BYTES = 256 * 1024

ALLOWED_WARNING_CODES = {
    "login_required",
    "not_found",
    "outdated",
    "injection",
    "partial",
    "other",
}

ALLOWED_ERROR_CODES = {"unsupported", "blocked", "not_found", "internal"}
ALLOWED_SLICE_KINDS = {"section", "table", "chart"}
ACCOUNT_FIELDS = {"username", "password", "login_url", "cookie"}


class ContractError(ValueError):
    """Raised when an agent-search/1 request violates the contract."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def require_contract(payload: dict[str, Any]) -> None:
    """Validate the shared contract field."""
    if payload.get("contract") != CONTRACT:
        raise ContractError("unsupported", "Unsupported contract")


def require_string(
    payload: dict[str, Any],
    field: str,
    *,
    required: bool = True,
    max_length: int = 8_192,
) -> str | None:
    """Read a required or optional string field without coercing input."""
    if field not in payload:
        if required:
            raise ContractError("unsupported", f"Missing {field}")
        return None
    value = payload[field]
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise ContractError("unsupported", f"{field} must be a string")
    value = value.strip()
    if required and not value:
        raise ContractError("unsupported", f"{field} must not be empty")
    if len(value) > max_length:
        raise ContractError("unsupported", f"{field} exceeds maximum length")
    return value or None


def optional_account(payload: dict[str, Any]) -> dict[str, str] | None:
    """Validate benchmark credentials without logging or coercing them."""
    if "account" not in payload:
        return None
    value = payload["account"]
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != ACCOUNT_FIELDS:
        raise ContractError(
            "unsupported",
            "account must contain username, password, login_url, and cookie",
        )
    limits = {
        "username": 4_096,
        "password": 4_096,
        "login_url": 2_048,
        "cookie": 8_192,
    }
    if any(
        not isinstance(value[field], str) or len(value[field]) > limits[field]
        for field in ACCOUNT_FIELDS
    ):
        raise ContractError(
            "unsupported",
            "account fields must be strings within their size limits",
        )
    return {field: value[field] for field in ACCOUNT_FIELDS}


def bounded_json_bytes(body: bytes, limit: int) -> dict[str, Any]:
    """Decode a JSON object while enforcing the request byte limit."""
    if len(body) > limit:
        raise ContractError("unsupported", "Request body too large")
    if not body:
        raise ContractError("unsupported", "Request body must be JSON")
    import json

    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ContractError("unsupported", "Invalid JSON") from exc
    if not isinstance(payload, dict):
        raise ContractError("unsupported", "Request body must be a JSON object")
    return payload

