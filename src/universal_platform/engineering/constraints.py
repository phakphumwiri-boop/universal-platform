"""Traceable hard constraints and a fail-closed evaluation report."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from math import isfinite

from .errors import InvalidModelError
from .provenance import SourceRef
from .quantity import Quantity


class ConstraintKind(str, Enum):
    MINIMUM = "MINIMUM"
    MAXIMUM = "MAXIMUM"
    EQUAL = "EQUAL"


@dataclass(frozen=True, slots=True)
class Constraint:
    constraint_id: str
    variable: str
    kind: ConstraintKind
    bound: Quantity
    hard: bool = True
    source: SourceRef | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.constraint_id, str) or not self.constraint_id.strip():
            raise InvalidModelError("constraint_id must be a non-empty string")
        if not isinstance(self.variable, str) or not self.variable.strip():
            raise InvalidModelError("constraint variable must be a non-empty string")
        if not isinstance(self.kind, ConstraintKind):
            raise InvalidModelError("constraint kind must use ConstraintKind")
        if not isinstance(self.bound, Quantity):
            raise InvalidModelError("constraint bound must be a Quantity")
        if not isinstance(self.hard, bool):
            raise InvalidModelError("constraint hard flag must be boolean")
        if self.source is not None and not isinstance(self.source, SourceRef):
            raise InvalidModelError("constraint source must be a SourceRef or None")


@dataclass(frozen=True, slots=True)
class ConstraintResult:
    constraint_id: str
    status: str
    message: str

    def __post_init__(self) -> None:
        if not isinstance(self.constraint_id, str) or not self.constraint_id.strip():
            raise InvalidModelError("constraint result ID must be a non-empty string")
        if not isinstance(self.status, str) or self.status not in {"PASS", "FAIL", "UNKNOWN"}:
            raise InvalidModelError("constraint result status is unsupported")
        if not isinstance(self.message, str) or not self.message.strip():
            raise InvalidModelError("constraint result message must be non-empty")


def evaluate_constraints(
    values: Mapping[str, Quantity],
    constraints: tuple[Constraint, ...] | list[Constraint],
    *,
    tolerance: float = 1e-9,
) -> tuple[ConstraintResult, ...]:
    if not isinstance(values, Mapping):
        raise InvalidModelError("constraint values must be a mapping")
    if any(
        not isinstance(key, str) or not key.strip() or not isinstance(value, Quantity)
        for key, value in values.items()
    ):
        raise InvalidModelError("constraint values must map non-empty names to Quantity records")
    if not isinstance(constraints, (tuple, list)) or any(
        not isinstance(item, Constraint) for item in constraints
    ):
        raise InvalidModelError("constraints must be a sequence of Constraint records")
    identifiers = [item.constraint_id for item in constraints]
    if len(identifiers) != len(set(identifiers)):
        raise InvalidModelError("constraint identifiers must be unique")
    if isinstance(tolerance, bool) or not isinstance(tolerance, (int, float)):
        raise InvalidModelError("constraint tolerance must be a finite non-negative number")
    try:
        tolerance_value = float(tolerance)
    except (OverflowError, TypeError, ValueError) as exc:
        raise InvalidModelError(
            "constraint tolerance must be a finite non-negative number"
        ) from exc
    if not isfinite(tolerance_value) or tolerance_value < 0:
        raise InvalidModelError("constraint tolerance must be a finite non-negative number")

    results = []
    for item in constraints:
        value = values.get(item.variable)
        if value is None:
            results.append(ConstraintResult(item.constraint_id, "UNKNOWN", "Variable is missing"))
            continue
        if value.dimension != item.bound.dimension:
            results.append(ConstraintResult(item.constraint_id, "FAIL", "Dimension mismatch"))
            continue
        delta = value.si_value - item.bound.si_value
        ok = (
            delta >= -tolerance_value
            if item.kind is ConstraintKind.MINIMUM
            else delta <= tolerance_value
            if item.kind is ConstraintKind.MAXIMUM
            else abs(delta) <= tolerance_value
        )
        results.append(
            ConstraintResult(
                item.constraint_id,
                "PASS" if ok else "FAIL",
                "Constraint satisfied" if ok else "Hard/soft bound violated",
            )
        )
    return tuple(results)
