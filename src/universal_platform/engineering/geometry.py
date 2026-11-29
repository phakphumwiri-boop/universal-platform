"""Dependency-free parametric primitives and geometric sanity checks.

These are analytic bounding primitives, not a boundary-representation CAD kernel.
No STEP/STL/mesh export or manufacturability certification is implied.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite, pi
from typing import Any

from .errors import InvalidModelError


def _finite_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidModelError(f"{label} must be a finite number")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise InvalidModelError(f"{label} must be a finite number") from exc
    if not isfinite(number):
        raise InvalidModelError(f"{label} must be a finite number")
    return number


@dataclass(frozen=True, slots=True)
class Vec3:
    x: float
    y: float
    z: float

    def __post_init__(self):
        object.__setattr__(self, "x", _finite_number(self.x, "Vector x coordinate"))
        object.__setattr__(self, "y", _finite_number(self.y, "Vector y coordinate"))
        object.__setattr__(self, "z", _finite_number(self.z, "Vector z coordinate"))

@dataclass(frozen=True, slots=True)
class BoundingBox:
    minimum: Vec3
    maximum: Vec3

    def __post_init__(self):
        if any(a > b for a, b in zip(
            (self.minimum.x, self.minimum.y, self.minimum.z),
            (self.maximum.x, self.maximum.y, self.maximum.z))):
            raise InvalidModelError("Bounding box minimum exceeds maximum")

    @property
    def volume(self) -> float:
        return ((self.maximum.x-self.minimum.x) *
                (self.maximum.y-self.minimum.y) *
                (self.maximum.z-self.minimum.z))

@dataclass(frozen=True, slots=True)
class Box:
    length: float
    width: float
    height: float

    def __post_init__(self):
        for name in ("length", "width", "height"):
            value = _finite_number(getattr(self, name), f"Box {name}")
            if value <= 0:
                raise InvalidModelError("Box dimensions must be finite and positive")
            object.__setattr__(self, name, value)

    @property
    def volume(self) -> float:
        return self.length * self.width * self.height

    @property
    def bounds(self) -> BoundingBox:
        return BoundingBox(Vec3(0, 0, 0), Vec3(self.length, self.width, self.height))

@dataclass(frozen=True, slots=True)
class Cylinder:
    radius: float
    height: float

    def __post_init__(self):
        for name in ("radius", "height"):
            value = _finite_number(getattr(self, name), f"Cylinder {name}")
            if value <= 0:
                raise InvalidModelError("Cylinder radius and height must be finite and positive")
            object.__setattr__(self, name, value)

    @property
    def volume(self) -> float:
        return pi * self.radius**2 * self.height

    @property
    def bounds(self) -> BoundingBox:
        return BoundingBox(Vec3(-self.radius, -self.radius, 0),
                           Vec3(self.radius, self.radius, self.height))
