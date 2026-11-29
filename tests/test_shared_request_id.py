"""Tests for the shared request-correlation ID boundary."""
from __future__ import annotations

from uuid import UUID

import pytest

from universal_platform.engineering.shared_request_id import (
    REQUEST_ID_PATTERN,
    is_valid_request_id,
    resolve_request_id,
)


@pytest.mark.parametrize(
    "value",
    ["req_12345678", "calendar-request-123", "A" * 128, "x.y_z-123"],
)
def test_accepts_contract_compliant_request_ids(value: str) -> None:
    assert is_valid_request_id(value)
    assert resolve_request_id(value) == value


@pytest.mark.parametrize(
    "value",
    [None, 123, "short", "has space", "slash/value", "é" * 8, "A" * 129],
)
def test_rejects_malformed_values_and_resolves_to_uuid4(value: object) -> None:
    assert not is_valid_request_id(value)
    generated = resolve_request_id(value)
    assert str(UUID(generated)) == generated
    assert REQUEST_ID_PATTERN.fullmatch(generated)


def test_missing_request_id_generates_distinct_opaque_ids() -> None:
    first = resolve_request_id()
    second = resolve_request_id()
    assert first != second
    assert is_valid_request_id(first)
    assert is_valid_request_id(second)
