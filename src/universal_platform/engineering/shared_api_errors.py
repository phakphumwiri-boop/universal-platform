"""Construct validated shared API error envelopes for new integrations.

This helper is intentionally not wired into existing domain endpoints: their
error formats remain stable until a versioned migration is approved.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

_ERROR_CODE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,128}$")
_MAX_MESSAGE_LENGTH = 512


def create_error_envelope(
    code: str,
    message: str,
    *,
    details: Mapping[str, Any] | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Return an error payload conforming to the shared envelope contract.

    ``message`` and ``details`` must be user-safe. Shape, bounds and JSON
    compatibility are validated here; secret detection requires domain context
    and remains the caller's responsibility.
    """
    if not isinstance(code, str) or not _ERROR_CODE.fullmatch(code):
        raise ValueError("code must be a stable uppercase error identifier")
    if (
        not isinstance(message, str)
        or not message
        or len(message) > _MAX_MESSAGE_LENGTH
    ):
        raise ValueError("message must contain 1 through 512 characters")
    if details is not None and not isinstance(details, Mapping):
        raise ValueError("details must be a mapping")
    if request_id is not None and (
        not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id)
    ):
        raise ValueError("request_id must match the shared request ID contract")

    error: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        try:
            # Round-trip ensures details contain only JSON-compatible values,
            # rejects NaN/Infinity, and detaches nested caller-owned objects.
            error["details"] = json.loads(
                json.dumps(details, ensure_ascii=False, allow_nan=False)
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("details must contain only valid JSON values") from exc
    payload: dict[str, Any] = {"error": error}
    if request_id is not None:
        payload["request_id"] = request_id
    return payload
