from dataclasses import FrozenInstanceError

import pytest

from universal_platform.engineering.app_registry import (
    AppDescriptor,
    AppRegistry,
    create_builtin_app_registry,
)


def test_builtin_registry_is_sorted_and_reports_only_one_registered_workbench():
    registry = create_builtin_app_registry()
    snapshot = registry.snapshot()

    assert snapshot["schema_version"] == "1.0"
    assert snapshot["count"] == 5
    assert snapshot["registered_count"] == 1
    assert snapshot["unregistered_count"] == 4
    assert [item.app_id for item in registry.list_apps()] == [
        "cad-generator",
        "electronics-eda",
        "hardware-drivers",
        "mechanics",
        "physics",
    ]
    cad = registry.get("cad-generator")
    assert cad.lifecycle_mode == "EMBEDDED"
    assert cad.available_actions == ()
    with pytest.raises(FrozenInstanceError):
        cad.runtime_status = "STOPPED"


def test_registry_rejects_duplicate_application_ids():
    descriptor = AppDescriptor(
        app_id="sample-app",
        display_name="Sample",
        workbench="Sample",
        summary="Test-only application.",
        registration_status="REGISTERED",
        implementation_status="PARTIAL",
        lifecycle_mode="UNAVAILABLE",
        runtime_status="NOT_INSTALLED",
    )
    registry = AppRegistry((descriptor,))
    with pytest.raises(ValueError, match="already registered"):
        registry.register(descriptor)


@pytest.mark.parametrize(
    "changes",
    [
        {"app_id": "Not-valid"},
        {"app_id": "two words"},
        {"available_actions": ("execute",)},
        {"registration_status": "ACTIVE"},
        {"lifecycle_mode": "SHELL"},
        {"health_endpoint": "https://example.invalid/health"},
        {"available_actions": ("start", "start")},
    ],
)
def test_descriptor_rejects_invalid_metadata(changes):
    values = {
        "app_id": "sample-app",
        "display_name": "Sample",
        "workbench": "Sample",
        "summary": "Test-only application.",
        "registration_status": "REGISTERED",
        "implementation_status": "PARTIAL",
        "lifecycle_mode": "UNAVAILABLE",
        "runtime_status": "NOT_INSTALLED",
    }
    values.update(changes)
    with pytest.raises((TypeError, ValueError)):
        AppDescriptor(**values)


def test_unregistered_apps_cannot_claim_lifecycle_actions():
    with pytest.raises(ValueError, match="unregistered"):
        AppDescriptor(
            app_id="unregistered-app",
            display_name="Unregistered",
            workbench="Sample",
            summary="Not installed.",
            registration_status="NOT_REGISTERED",
            implementation_status="PLANNED",
            lifecycle_mode="UNAVAILABLE",
            runtime_status="NOT_INSTALLED",
            available_actions=("start",),
        )


def test_unknown_application_lookup_is_explicit():
    with pytest.raises(KeyError, match="unknown application"):
        create_builtin_app_registry().get("missing-app")
