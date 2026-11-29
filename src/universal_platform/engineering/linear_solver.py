"""Deterministic Gaussian-elimination solver for small dense linear systems."""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

from .errors import SolverError


@dataclass(frozen=True, slots=True)
class LinearSolveResult:
    solution: tuple[float, ...]
    residual_inf: float
    method: str = "gaussian-elimination-partial-pivoting"


def _finite_number(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SolverError(f"{label} must be numeric")
    try:
        result = float(value)
    except (OverflowError, TypeError, ValueError) as exc:
        raise SolverError(f"{label} must be finite and representable") from exc
    if not isfinite(result):
        raise SolverError(f"{label} must be finite")
    return result


def solve_linear(
    matrix: list[list[float]] | tuple[tuple[float, ...], ...],
    rhs: list[float] | tuple[float, ...],
    *,
    tolerance: float = 1e-12,
) -> LinearSolveResult:
    if not isinstance(matrix, (list, tuple)) or not isinstance(rhs, (list, tuple)):
        raise SolverError("Matrix and rhs must be finite numeric sequences")
    n = len(rhs)
    if n == 0 or len(matrix) != n or any(
        not isinstance(row, (list, tuple)) or len(row) != n for row in matrix
    ):
        raise SolverError("Expected a non-empty square matrix matching rhs length")

    tolerance_value = _finite_number(tolerance, "Tolerance")
    if tolerance_value <= 0:
        raise SolverError("Tolerance must be finite and positive")

    coefficients = [
        [_finite_number(value, f"Matrix entry [{i}][{j}]") for j, value in enumerate(row)]
        for i, row in enumerate(matrix)
    ]
    right_hand_side = [
        _finite_number(value, f"rhs entry [{i}]") for i, value in enumerate(rhs)
    ]
    scale = max(abs(value) for row in coefficients for value in row)
    if scale == 0:
        raise SolverError("Singular matrix")

    a = [row + [right_hand_side[i]] for i, row in enumerate(coefficients)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda row: abs(a[row][col]))
        if abs(a[pivot][col]) <= tolerance_value * scale:
            raise SolverError("Singular or numerically rank-deficient matrix")
        a[col], a[pivot] = a[pivot], a[col]
        pivot_value = a[col][col]
        for j in range(col, n + 1):
            a[col][j] /= pivot_value
        if not all(isfinite(value) for value in a[col][col:]):
            raise SolverError("Numerically invalid pivot normalization")
        for row in range(n):
            if row == col:
                continue
            factor = a[row][col]
            for j in range(col, n + 1):
                a[row][j] -= factor * a[col][j]
            if not all(isfinite(value) for value in a[row][col:]):
                raise SolverError("Numerically invalid elimination result")

    solution = tuple(a[i][n] for i in range(n))
    residual = max(
        abs(
            sum(coefficients[i][j] * solution[j] for j in range(n))
            - right_hand_side[i]
        )
        for i in range(n)
    )
    if not all(isfinite(value) for value in solution) or not isfinite(residual):
        raise SolverError("Numerically invalid solution")
    return LinearSolveResult(solution, residual)
