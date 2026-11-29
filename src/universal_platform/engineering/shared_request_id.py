"""Shared validation and resolution for API request correlation IDs."""
from __future__ import annotations

import re
from uuid import uuid4

REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{8,128}$")


def is_valid_request_id(value: object) -> bool:
    """Return whether a value satisfies the shared opaque request-ID contract."""
    return isinstance(value, str) and REQUEST_ID_PATTERN.fullmatch(value) is not None


def resolve_request_id(value: object = None) -> str:
    """Preserve a valid caller ID; replace missing or malformed values with UUID4."""
    if is_valid_request_id(value):
        return value
    return str(uuid4())
