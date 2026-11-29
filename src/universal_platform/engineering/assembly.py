"""Validated assembly occurrence and joint contracts.

This module records nominal joint degrees of freedom. It does not solve
assembly mobility, loop closure, motion, collision, or physical feasibility.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from math import isclose, isfinite, sqrt

from .geometry import Vec3


class JointType(str, Enum):
    FIXED = "FIXED"
    REVOLUTE = "REVOLUTE"
    PRISMATIC = "PRISMATIC"
    CYLINDRICAL = "CYLINDRICAL"
    SPHERICAL = "SPHERICAL"
    PLANAR = "PLANAR"


_DOF = {
    JointType.FIXED: 0,
    JointType.REVOLUTE: 1,
    JointType.PRISMATIC: 1,
    JointType.CYLINDRICAL: 2,
    JointType.SPHERICAL: 3,
    JointType.PLANAR: 3,
}
_AXIS_JOINTS = frozenset({
    JointType.REVOLUTE,
    JointType.PRISMATIC,
    JointType.CYLINDRICAL,
})


@dataclass(frozen=True, slots=True)
class PartOccurrence:
    occurrence_id: str
    part_id: str
    revision: str


@dataclass(frozen=True, slots=True)
class Joint:
    joint_id: str
    parent_occurrence: str
    child_occurrence: str
    joint_type: JointType
    axis: Vec3 | None = None
    lower_limit: float | None = None
    upper_limit: float | None = None

    @property
    def degrees_of_freedom(self) -> int:
        try:
            return _DOF[self.joint_type]
        except KeyError as exc:
            raise ValueError(f"Unsupported joint type: {self.joint_type!r}") from exc


@dataclass(frozen=True, slots=True)
class Assembly:
    assembly_id: str
    occurrences: tuple[PartOccurrence, ...]
    joints: tuple[Joint, ...]

    def validate(self) -> tuple[str, ...]:
        errors: list[str] = []
        if not isinstance(self.assembly_id, str) or not self.assembly_id.strip():
            errors.append("Assembly identifier must be a non-empty string")

        if not isinstance(self.occurrences, tuple):
            errors.append("Occurrences must be an immutable tuple")
            occurrences: tuple[object, ...] = ()
        else:
            occurrences = self.occurrences
        occurrence_ids: list[str] = []
        for occurrence in occurrences:
            if not isinstance(occurrence, PartOccurrence):
                errors.append("Occurrences must contain PartOccurrence records")
                continue
            if not isinstance(occurrence.occurrence_id, str) or not occurrence.occurrence_id.strip():
                errors.append("Occurrence identifiers must be non-empty strings")
            else:
                occurrence_ids.append(occurrence.occurrence_id)
            if not isinstance(occurrence.part_id, str) or not occurrence.part_id.strip():
                errors.append(f"Occurrence {occurrence.occurrence_id!r} has an invalid part_id")
            if not isinstance(occurrence.revision, str) or not occurrence.revision.strip():
                errors.append(f"Occurrence {occurrence.occurrence_id!r} has an invalid revision")
        if len(occurrence_ids) != len(set(occurrence_ids)):
            errors.append("Duplicate occurrence_id")

        if not isinstance(self.joints, tuple):
            errors.append("Joints must be an immutable tuple")
            joints: tuple[object, ...] = ()
        else:
            joints = self.joints
        joint_ids: list[str] = []
        known = set(occurrence_ids)
        for joint in joints:
            if not isinstance(joint, Joint):
                errors.append("Joints must contain Joint records")
                continue
            if not isinstance(joint.joint_id, str) or not joint.joint_id.strip():
                errors.append("Joint identifiers must be non-empty strings")
            else:
                joint_ids.append(joint.joint_id)
            if not isinstance(joint.joint_type, JointType):
                errors.append(f"Joint {joint.joint_id!r} has an unsupported joint type")
                continue
            if not isinstance(joint.parent_occurrence, str) or not joint.parent_occurrence.strip():
                errors.append(f"Joint {joint.joint_id!r} must name a valid parent occurrence")
            if not isinstance(joint.child_occurrence, str) or not joint.child_occurrence.strip():
                errors.append(f"Joint {joint.joint_id!r} must name a valid child occurrence")
            if (
                isinstance(joint.parent_occurrence, str)
                and isinstance(joint.child_occurrence, str)
            ):
                if joint.parent_occurrence not in known or joint.child_occurrence not in known:
                    errors.append(f"Joint {joint.joint_id} references an unknown occurrence")
                if joint.parent_occurrence == joint.child_occurrence:
                    errors.append(f"Joint {joint.joint_id} connects an occurrence to itself")

            numeric_limits: dict[str, float] = {}
            for label, value in (("lower", joint.lower_limit), ("upper", joint.upper_limit)):
                if value is None:
                    continue
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    errors.append(f"Joint {joint.joint_id} has an invalid {label} limit")
                    continue
                try:
                    numeric = float(value)
                except (OverflowError, TypeError, ValueError):
                    errors.append(f"Joint {joint.joint_id} has an invalid {label} limit")
                    continue
                if not isfinite(numeric):
                    errors.append(f"Joint {joint.joint_id} has a non-finite {label} limit")
                    continue
                numeric_limits[label] = numeric
            if (
                "lower" in numeric_limits
                and "upper" in numeric_limits
                and numeric_limits["lower"] > numeric_limits["upper"]
            ):
                errors.append(f"Joint {joint.joint_id} has inverted limits")

            if joint.joint_type in _AXIS_JOINTS and joint.axis is None:
                errors.append(f"Joint {joint.joint_id} requires an axis")
            elif joint.axis is not None and not isinstance(joint.axis, Vec3):
                errors.append(f"Joint {joint.joint_id} axis must be a Vec3")
            elif isinstance(joint.axis, Vec3):
                magnitude = sqrt(
                    joint.axis.x ** 2 + joint.axis.y ** 2 + joint.axis.z ** 2
                )
                if magnitude <= 1e-12:
                    errors.append(f"Joint {joint.joint_id} axis must be non-zero")
                elif not isfinite(magnitude) or not isclose(
                    magnitude, 1.0, rel_tol=0.0, abs_tol=1e-9
                ):
                    errors.append(f"Joint {joint.joint_id} axis must be normalized to unit length")
        if len(joint_ids) != len(set(joint_ids)):
            errors.append("Duplicate joint_id")
        return tuple(errors)

    @property
    def nominal_joint_dof(self) -> int:
        return sum(joint.degrees_of_freedom for joint in self.joints)
