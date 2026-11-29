"""Validated, deterministic metadata registry for offline engineering modules.

The registry stores declarations only. It never imports, loads, invokes, or grants
permissions to module code.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
from types import MappingProxyType
from typing import Any

from .errors import InvalidModelError

_IDENTIFIER = re.compile(r"^[a-z0-9]+(?:[._/-][a-z0-9]+)*$")
_SEMVER = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-[0-9A-Za-z.-]+)?$")
_SCHEMA_VERSION = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_EXECUTION_KINDS = frozenset({"ANALYSIS", "CALCULATION", "SIMULATION", "EXTERNAL_READ"})


def _freeze_schema(value: Any, path: str = "output_schema") -> Any:
    """Detach and freeze a JSON-compatible schema definition."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not isfinite(value):
            raise InvalidModelError(f"{path} contains a non-finite number")
        return value
    if isinstance(value, Mapping):
        frozen: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str) or not key:
                raise InvalidModelError(f"{path} keys must be non-empty strings")
            frozen[key] = _freeze_schema(item, f"{path}.{key}")
        return MappingProxyType(frozen)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_schema(item, f"{path}[{index}]") for index, item in enumerate(value))
    raise InvalidModelError(f"{path} contains a non-JSON value")
_MATURITY = frozenset({
    "CONCEPT", "EXPERIMENTAL", "VALIDATED", "PRODUCTION_CANDIDATE",
    "STABLE", "DEPRECATED",
})


_SCHEMA_ANNOTATIONS = frozenset({
    "$schema", "$id", "title", "description", "default", "examples",
    "x-schema-version",
})
_SCHEMA_KEYWORDS = frozenset({
    "type", "required", "properties", "additionalProperties", "items",
    "minItems", "maxItems", "minProperties", "maxProperties",
    "minLength", "maxLength", "minimum", "maximum", "enum", "const",
})
_SCHEMA_TYPES = frozenset({"object", "array", "string", "boolean", "integer", "number", "null"})


def _validate_schema_definition(schema: Mapping[str, Any], path: str) -> None:
    """Reject malformed or unsupported schema rules at manifest registration."""
    def visit(node: Mapping[str, Any], node_path: str, depth: int) -> None:
        if depth > 64:
            raise InvalidModelError(f"{node_path} exceeds schema nesting limits")
        unsupported = set(node) - _SCHEMA_KEYWORDS - _SCHEMA_ANNOTATIONS
        if unsupported:
            raise InvalidModelError(f"{node_path} uses unsupported schema keywords: {sorted(unsupported)}")
        expected = node.get("type")
        if not isinstance(expected, str) or expected not in _SCHEMA_TYPES:
            raise InvalidModelError(f"{node_path} must declare a supported type")
        if "enum" in node:
            values = node["enum"]
            if not isinstance(values, tuple) or not values:
                raise InvalidModelError(f"{node_path}.enum must be a non-empty array")
        if expected == "object":
            properties = node.get("properties", {})
            required = node.get("required", ())
            if not isinstance(properties, Mapping):
                raise InvalidModelError(f"{node_path}.properties must be an object")
            if not isinstance(required, tuple) or any(
                not isinstance(item, str) or not item for item in required
            ):
                raise InvalidModelError(f"{node_path}.required must contain non-empty strings")
            if len(required) != len(set(required)):
                raise InvalidModelError(f"{node_path}.required must not contain duplicates")
            for key, child in properties.items():
                if not isinstance(key, str) or not key or not isinstance(child, Mapping):
                    raise InvalidModelError(f"{node_path}.properties contains an invalid property schema")
                visit(child, f"{node_path}.properties.{key}", depth + 1)
            additional = node.get("additionalProperties", True)
            if isinstance(additional, Mapping):
                visit(additional, f"{node_path}.additionalProperties", depth + 1)
            elif not isinstance(additional, bool):
                raise InvalidModelError(f"{node_path}.additionalProperties must be boolean or a schema")
            elif additional not in (True, False):
                raise InvalidModelError(f"{node_path}.additionalProperties must be boolean")
            for keyword in ("minProperties", "maxProperties"):
                if keyword in node and (
                    isinstance(node[keyword], bool) or not isinstance(node[keyword], int)
                    or node[keyword] < 0
                ):
                    raise InvalidModelError(f"{node_path}.{keyword} must be a non-negative integer")
        elif expected == "array":
            if "items" in node:
                if not isinstance(node["items"], Mapping):
                    raise InvalidModelError(f"{node_path}.items must be a schema object")
                visit(node["items"], f"{node_path}.items", depth + 1)
            for keyword in ("minItems", "maxItems"):
                if keyword in node and (
                    isinstance(node[keyword], bool) or not isinstance(node[keyword], int)
                    or node[keyword] < 0
                ):
                    raise InvalidModelError(f"{node_path}.{keyword} must be a non-negative integer")
        elif expected == "string":
            for keyword in ("minLength", "maxLength"):
                if keyword in node and (
                    isinstance(node[keyword], bool) or not isinstance(node[keyword], int)
                    or node[keyword] < 0
                ):
                    raise InvalidModelError(f"{node_path}.{keyword} must be a non-negative integer")
        elif expected in {"integer", "number"}:
            for keyword in ("minimum", "maximum"):
                if keyword in node and (
                    isinstance(node[keyword], bool)
                    or not isinstance(node[keyword], (int, float))
                    or (isinstance(node[keyword], float) and not isfinite(node[keyword]))
                ):
                    raise InvalidModelError(f"{node_path}.{keyword} must be a finite number")
        for low, high in (
            ("minItems", "maxItems"), ("minProperties", "maxProperties"),
            ("minLength", "maxLength"),
        ):
            if low in node and high in node and node[low] > node[high]:
                raise InvalidModelError(f"{node_path}.{low} cannot exceed {high}")
        if "minimum" in node and "maximum" in node and node["minimum"] > node["maximum"]:
            raise InvalidModelError(f"{node_path}.minimum cannot exceed maximum")

    visit(schema, path, 0)


def _require_identifier(value: str, label: str) -> None:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise InvalidModelError(f"{label} must be a non-empty stable lowercase identifier")


def _require_unique(values: tuple[str, ...], label: str) -> None:
    if not isinstance(values, tuple):
        raise InvalidModelError(f"{label} must be an immutable tuple")
    for value in values:
        if not isinstance(value, str) or not value.strip():
            raise InvalidModelError(f"{label} entries must be non-empty strings")
    if len(values) != len(set(values)):
        raise InvalidModelError(f"{label} must not contain duplicates")


@dataclass(frozen=True, slots=True)
class ModuleOperation:
    """A declared operation; this record is not an executable callback."""

    operation_id: str
    input_schema_version: str = "1.0"
    output_schema_version: str = "1.0"
    required_permissions: tuple[str, ...] = ()
    execution_kind: str = "CALCULATION"
    output_schema: Mapping[str, Any] | None = None
    input_schema: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        _require_identifier(self.operation_id, "operation_id")
        if not isinstance(self.input_schema_version, str) or not _SCHEMA_VERSION.fullmatch(self.input_schema_version):
            raise InvalidModelError("input_schema_version must use MAJOR.MINOR")
        if not isinstance(self.output_schema_version, str) or not _SCHEMA_VERSION.fullmatch(self.output_schema_version):
            raise InvalidModelError("output_schema_version must use MAJOR.MINOR")
        _require_unique(self.required_permissions, "required_permissions")
        if not isinstance(self.execution_kind, str) or self.execution_kind not in _EXECUTION_KINDS:
            raise InvalidModelError(
                "execution_kind must be ANALYSIS, CALCULATION, SIMULATION, or EXTERNAL_READ"
            )
        if self.input_schema is not None:
            if not isinstance(self.input_schema, Mapping):
                raise InvalidModelError("input_schema must be a JSON Schema object")
            frozen_input_schema = _freeze_schema(self.input_schema, "input_schema")
            if frozen_input_schema.get("type") != "object":
                raise InvalidModelError("module input schema root must have type object")
            if frozen_input_schema.get("x-schema-version") != self.input_schema_version:
                raise InvalidModelError(
                    "input_schema x-schema-version must match input_schema_version"
                )
            _validate_schema_definition(frozen_input_schema, "input_schema")
            object.__setattr__(self, "input_schema", frozen_input_schema)
        if self.output_schema is not None:
            if not isinstance(self.output_schema, Mapping):
                raise InvalidModelError("output_schema must be a JSON Schema object")
            frozen_schema = _freeze_schema(self.output_schema)
            if frozen_schema.get("type") != "object":
                raise InvalidModelError("module output schema root must have type object")
            if frozen_schema.get("x-schema-version") != self.output_schema_version:
                raise InvalidModelError(
                    "output_schema x-schema-version must match output_schema_version"
                )
            _validate_schema_definition(frozen_schema, "output_schema")
            object.__setattr__(self, "output_schema", frozen_schema)

    def to_dict(self) -> dict[str, Any]:
        result = {
            "operation_id": self.operation_id,
            "input_schema_version": self.input_schema_version,
            "output_schema_version": self.output_schema_version,
            "required_permissions": sorted(self.required_permissions),
            "execution_kind": self.execution_kind,
        }
        def thaw(value: Any) -> Any:
            if isinstance(value, Mapping):
                return {key: thaw(value[key]) for key in sorted(value)}
            if isinstance(value, tuple):
                return [thaw(item) for item in value]
            return value
        if self.input_schema is not None:
            result["input_schema"] = thaw(self.input_schema)
        if self.output_schema is not None:
            result["output_schema"] = thaw(self.output_schema)
        return result


@dataclass(frozen=True, slots=True)
class ModuleManifest:
    """Immutable, versioned declaration for one specialist module."""

    module_id: str
    version: str
    domain: str
    operations: tuple[ModuleOperation, ...]
    dependencies: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()
    license_id: str = "NOASSERTION"
    maturity: str = "EXPERIMENTAL"

    def __post_init__(self) -> None:
        _require_identifier(self.module_id, "module_id")
        if not isinstance(self.version, str) or not _SEMVER.fullmatch(self.version):
            raise InvalidModelError("version must be a semantic version (MAJOR.MINOR.PATCH)")
        if not isinstance(self.domain, str) or not self.domain.strip():
            raise InvalidModelError("domain must be a non-empty string")
        if not isinstance(self.operations, tuple):
            raise InvalidModelError("operations must be an immutable tuple")
        if not self.operations:
            raise InvalidModelError("a module must declare at least one operation")
        if any(not isinstance(item, ModuleOperation) for item in self.operations):
            raise InvalidModelError("operations must contain ModuleOperation records")
        operation_ids = tuple(item.operation_id for item in self.operations)
        _require_unique(operation_ids, "operation IDs")
        _require_unique(self.dependencies, "dependencies")
        _require_unique(self.permissions, "permissions")
        if self.module_id in self.dependencies:
            raise InvalidModelError("a module cannot depend on itself")
        for dependency in self.dependencies:
            _require_identifier(dependency, "dependency module_id")
        if not isinstance(self.license_id, str) or not self.license_id.strip():
            raise InvalidModelError("license_id must be explicit; use NOASSERTION when unknown")
        if not isinstance(self.maturity, str) or self.maturity not in _MATURITY:
            raise InvalidModelError(f"maturity must be one of {sorted(_MATURITY)}")
        declared = set(self.permissions)
        for operation in self.operations:
            undeclared = set(operation.required_permissions) - declared
            if undeclared:
                raise InvalidModelError(
                    f"operation {operation.operation_id} requires undeclared permissions: "
                    f"{sorted(undeclared)}"
                )

    def to_dict(self) -> dict[str, Any]:
        return {
            "module_id": self.module_id,
            "version": self.version,
            "domain": self.domain,
            "dependencies": sorted(self.dependencies),
            "permissions": sorted(self.permissions),
            "license_id": self.license_id,
            "maturity": self.maturity,
            "operations": [
                operation.to_dict()
                for operation in sorted(self.operations, key=lambda item: item.operation_id)
            ],
        }


class ModuleRegistry:
    """In-memory metadata registry with deterministic dependency ordering.

    Registration has no code-loading side effects. Callers must separately
    implement and govern any future adapter execution boundary.
    """

    SCHEMA_VERSION = "1.0"

    def __init__(self) -> None:
        self._modules: dict[str, ModuleManifest] = {}

    def register(self, manifest: ModuleManifest) -> None:
        if not isinstance(manifest, ModuleManifest):
            raise InvalidModelError("only validated ModuleManifest records can be registered")
        if manifest.module_id in self._modules:
            raise InvalidModelError(f"duplicate module_id: {manifest.module_id}")
        self._modules[manifest.module_id] = manifest

    def get(self, module_id: str) -> ModuleManifest:
        _require_identifier(module_id, "module_id")
        try:
            return self._modules[module_id]
        except KeyError as exc:
            raise InvalidModelError(f"unknown module_id: {module_id}") from exc

    def list_modules(self) -> tuple[ModuleManifest, ...]:
        return tuple(self._modules[key] for key in sorted(self._modules))

    def resolve_operation(self, module_id: str, operation_id: str) -> ModuleOperation:
        _require_identifier(operation_id, "operation_id")
        manifest = self.get(module_id)
        for operation in manifest.operations:
            if operation.operation_id == operation_id:
                return operation
        raise InvalidModelError(
            f"unknown operation {operation_id!r} for module {module_id!r}"
        )

    def dependency_order(self) -> tuple[str, ...]:
        """Return dependencies before dependants, or fail on missing/cyclic edges."""
        missing = sorted({
            dependency
            for manifest in self._modules.values()
            for dependency in manifest.dependencies
            if dependency not in self._modules
        })
        if missing:
            raise InvalidModelError(f"missing module dependencies: {missing}")

        remaining = {
            module_id: set(manifest.dependencies)
            for module_id, manifest in self._modules.items()
        }
        ordered: list[str] = []
        while remaining:
            ready = sorted(
                module_id for module_id, dependencies in remaining.items()
                if not dependencies
            )
            if not ready:
                raise InvalidModelError(
                    f"module dependency cycle detected among: {sorted(remaining)}"
                )
            for module_id in ready:
                ordered.append(module_id)
                del remaining[module_id]
            for dependencies in remaining.values():
                dependencies.difference_update(ready)
        return tuple(ordered)

    def snapshot(self) -> dict[str, Any]:
        """Return a deterministic JSON-compatible registry snapshot."""
        return {
            "schema_version": self.SCHEMA_VERSION,
            "modules": [manifest.to_dict() for manifest in self.list_modules()],
        }
