"""Validated application and workbench inventory for the local Control Center.

The registry is descriptive: registering an application never imports code,
starts a process, grants permissions, or claims that lifecycle control exists.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from threading import RLock

_APP_ID = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_ALLOWED_REGISTRATION = frozenset({"REGISTERED", "NOT_REGISTERED"})
_ALLOWED_IMPLEMENTATION = frozenset({"IMPLEMENTED", "PARTIAL", "PLANNED"})
_ALLOWED_LIFECYCLE_MODE = frozenset({"EMBEDDED", "MANAGED", "UNAVAILABLE"})
_ALLOWED_RUNTIME_STATUS = frozenset({"RUNNING", "STOPPED", "NOT_MANAGED", "NOT_INSTALLED"})
_ALLOWED_ACTIONS = frozenset({"start", "stop", "restart"})


@dataclass(frozen=True, slots=True)
class AppDescriptor:
    """Immutable, validated metadata for one application/workbench."""

    app_id: str
    display_name: str
    workbench: str
    summary: str
    registration_status: str
    implementation_status: str
    lifecycle_mode: str
    runtime_status: str
    health_endpoint: str | None = None
    available_actions: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.app_id, str) or not _APP_ID.fullmatch(self.app_id):
            raise ValueError("app_id must be a stable lowercase kebab-case identifier")
        for name in ("display_name", "workbench", "summary"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        if self.registration_status not in _ALLOWED_REGISTRATION:
            raise ValueError("registration_status is unsupported")
        if self.implementation_status not in _ALLOWED_IMPLEMENTATION:
            raise ValueError("implementation_status is unsupported")
        if self.lifecycle_mode not in _ALLOWED_LIFECYCLE_MODE:
            raise ValueError("lifecycle_mode is unsupported")
        if self.runtime_status not in _ALLOWED_RUNTIME_STATUS:
            raise ValueError("runtime_status is unsupported")
        if self.health_endpoint is not None:
            if not isinstance(self.health_endpoint, str) or not self.health_endpoint.startswith("/"):
                raise ValueError("health_endpoint must be a local absolute path or None")
            if "?" in self.health_endpoint or "#" in self.health_endpoint:
                raise ValueError("health_endpoint must not contain query or fragment data")
        if not isinstance(self.available_actions, tuple) or any(
            action not in _ALLOWED_ACTIONS for action in self.available_actions
        ):
            raise ValueError("available_actions contains an unsupported lifecycle action")
        if len(set(self.available_actions)) != len(self.available_actions):
            raise ValueError("available_actions must be unique")
        if not isinstance(self.limitations, tuple) or any(
            not isinstance(item, str) or not item.strip() for item in self.limitations
        ):
            raise ValueError("limitations must contain non-empty strings")
        if self.registration_status == "NOT_REGISTERED" and self.available_actions:
            raise ValueError("unregistered applications cannot expose lifecycle actions")
        if self.lifecycle_mode == "UNAVAILABLE" and self.available_actions:
            raise ValueError("unavailable applications cannot expose lifecycle actions")
        if self.lifecycle_mode == "EMBEDDED" and self.available_actions:
            raise ValueError("embedded host applications cannot manage their own lifecycle")

    def to_dict(self) -> dict[str, object]:
        return {
            "app_id": self.app_id,
            "display_name": self.display_name,
            "workbench": self.workbench,
            "summary": self.summary,
            "registration_status": self.registration_status,
            "implementation_status": self.implementation_status,
            "lifecycle_mode": self.lifecycle_mode,
            "runtime_status": self.runtime_status,
            "health_endpoint": self.health_endpoint,
            "available_actions": list(self.available_actions),
            "limitations": list(self.limitations),
        }


class AppRegistry:
    """Thread-safe metadata registry; it deliberately has no process execution API."""

    SCHEMA_VERSION = "1.0"

    def __init__(self, descriptors: tuple[AppDescriptor, ...] = ()) -> None:
        self._lock = RLock()
        self._apps: dict[str, AppDescriptor] = {}
        for descriptor in descriptors:
            self.register(descriptor)

    def register(self, descriptor: AppDescriptor) -> None:
        if not isinstance(descriptor, AppDescriptor):
            raise TypeError("only validated AppDescriptor records can be registered")
        with self._lock:
            if descriptor.app_id in self._apps:
                raise ValueError(f"application already registered: {descriptor.app_id}")
            self._apps[descriptor.app_id] = descriptor

    def get(self, app_id: str) -> AppDescriptor:
        with self._lock:
            try:
                return self._apps[app_id]
            except KeyError as exc:
                raise KeyError(f"unknown application: {app_id}") from exc

    def list_apps(self) -> tuple[AppDescriptor, ...]:
        with self._lock:
            return tuple(self._apps[key] for key in sorted(self._apps))

    def snapshot(self) -> dict[str, object]:
        apps = [item.to_dict() for item in self.list_apps()]
        registered = sum(item["registration_status"] == "REGISTERED" for item in apps)
        return {
            "schema_version": self.SCHEMA_VERSION,
            "apps": apps,
            "count": len(apps),
            "registered_count": registered,
            "unregistered_count": len(apps) - registered,
            "limitations": [
                "The registry is descriptive metadata; it does not import or execute application code.",
                "Lifecycle actions are exposed only when a host-authorized lifecycle adapter is configured.",
                "Registration does not grant permissions or establish application health.",
            ],
        }


def create_builtin_app_registry() -> AppRegistry:
    """Return the honest first-party workbench inventory for this host."""
    return AppRegistry((
        AppDescriptor(
            app_id="cad-generator",
            display_name="CAD Generator",
            workbench="CAD / 3D",
            summary="Existing local CAD workbench and authenticated API host.",
            registration_status="REGISTERED",
            implementation_status="PARTIAL",
            lifecycle_mode="EMBEDDED",
            runtime_status="RUNNING",
            health_endpoint="/health",
            limitations=(
                "The workbench runs inside this foreground API host.",
                "It cannot safely stop or restart its own host through this API.",
                "Start/stop/restart require a separately supervised host adapter.",
            ),
        ),
        AppDescriptor(
            app_id="mechanics",
            display_name="Mechanics",
            workbench="Mechanics",
            summary="Mechanism and constraint-solving capabilities are not packaged as a standalone workbench.",
            registration_status="NOT_REGISTERED",
            implementation_status="PARTIAL",
            lifecycle_mode="UNAVAILABLE",
            runtime_status="NOT_INSTALLED",
            limitations=("No standalone application entry point or lifecycle adapter is registered.",),
        ),
        AppDescriptor(
            app_id="physics",
            display_name="Physics & Simulation",
            workbench="Circuit Simulation / Physics",
            summary="Some solver and module primitives exist; a standalone simulation workbench is not registered.",
            registration_status="NOT_REGISTERED",
            implementation_status="PARTIAL",
            lifecycle_mode="UNAVAILABLE",
            runtime_status="NOT_INSTALLED",
            limitations=("No standalone application entry point or lifecycle adapter is registered.",),
        ),
        AppDescriptor(
            app_id="electronics-eda",
            display_name="Electronics / EDA",
            workbench="Electronics / EDA / PCB",
            summary="A complete standalone schematic and PCB workbench is not registered.",
            registration_status="NOT_REGISTERED",
            implementation_status="PARTIAL",
            lifecycle_mode="UNAVAILABLE",
            runtime_status="NOT_INSTALLED",
            limitations=("No standalone application entry point or lifecycle adapter is registered.",),
        ),
        AppDescriptor(
            app_id="hardware-drivers",
            display_name="Hardware & Drivers",
            workbench="Drivers / Devices",
            summary="Physical device control is not exposed by this local host.",
            registration_status="NOT_REGISTERED",
            implementation_status="PLANNED",
            lifecycle_mode="UNAVAILABLE",
            runtime_status="NOT_INSTALLED",
            limitations=("No device transport, driver package or safe device adapter is registered.",),
        ),
    ))
