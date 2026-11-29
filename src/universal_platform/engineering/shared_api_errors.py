"""Construct validated shared API error envelopes for new integrations.

This helper is intentionally not wired into existing domain endpoints: their
error formats remain stable until a versioned migration is approved.
"""
from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from typing import Any

from .shared_request_id import is_valid_request_id

_ERROR_CODE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_MAX_MESSAGE_LENGTH = 512
_MAX_DETAILS_BYTES = 16_384
_MAX_DETAILS_DEPTH = 8
_MAX_OBJECT_ITEMS = 128
_MAX_ARRAY_ITEMS = 256
_MAX_DETAIL_STRING_LENGTH = 4_096


def _validate_details_shape(
    value: Any,
    *,
    depth: int = 0,
    _ancestors: set[int] | None = None,
) -> None:
    """Bound caller-provided details before serializing an error response."""
    if depth > _MAX_DETAILS_DEPTH:
        raise ValueError("details exceed the maximum nesting depth")
    if _ancestors is None:
        _ancestors = set()
    if isinstance(value, (Mapping, list)):
        identity = id(value)
        if identity in _ancestors:
            raise ValueError("details must not contain circular references")
        _ancestors.add(identity)
        try:
            if isinstance(value, Mapping):
                if len(value) > _MAX_OBJECT_ITEMS:
                    raise ValueError("details object exceeds the maximum item count")
                for key, item in value.items():
                    if not isinstance(key, str):
                        raise TypeError("details object keys must be strings")
                    _validate_details_shape(item, depth=depth + 1, _ancestors=_ancestors)
            else:
                if len(value) > _MAX_ARRAY_ITEMS:
                    raise ValueError("details array exceeds the maximum item count")
                for item in value:
                    _validate_details_shape(item, depth=depth + 1, _ancestors=_ancestors)
        finally:
            _ancestors.remove(identity)
        return
    if isinstance(value, str):
        if len(value) > _MAX_DETAIL_STRING_LENGTH:
            raise ValueError("details string exceeds the maximum length")
        return
    if value is None or isinstance(value, (bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("details numbers must be finite")
        return
    raise ValueError("details must contain only JSON-compatible values")


def create_error_envelope(
    code: str,
    message: str,
    *,
    details: Mapping[str, Any] | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Return a bounded payload conforming to the shared error envelope.

    The message and details must be user-safe. Shape, bounds and JSON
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
    if request_id is not None and not is_valid_request_id(request_id):
        raise ValueError("request_id must match the shared request ID contract")

    error: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        _validate_details_shape(details)
        try:
            # Round-trip detaches nested caller-owned objects and enforces
            # JSON serialization rules (including finite numeric values).
            encoded = json.dumps(details, ensure_ascii=False, allow_nan=False)
            if len(encoded.encode("utf-8")) > _MAX_DETAILS_BYTES:
                raise ValueError("details exceed the maximum serialized size")
            error["details"] = json.loads(encoded)
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError("details must contain only bounded valid JSON values") from exc
    payload: dict[str, Any] = {"error": error}
    if request_id is not None:
        payload["request_id"] = request_id
    return payload
