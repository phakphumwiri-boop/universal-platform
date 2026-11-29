from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest

from universal_platform.runtime.resources.models import (
    ResourceMetric,
    ResourceRecord,
    ResourceSnapshot,
    ResourceState,
)
from universal_platform.runtime.resources.registry import ResourceRegistry


def make_record(**overrides):
    values = {
        "resource_id": "host-1", "resource_kind": "host",
        "adapter_id": "local", "required_capabilities": ("cpu", "memory"),
    }
    values.update(overrides)
    return ResourceRecord(**values)


def make_snapshot(sequence=1, resource_id="host-1"):
    return ResourceSnapshot(
        resource_id, sequence, datetime(2026, 11, 29, tzinfo=UTC),
        (ResourceMetric("cpu.load", 0.5, "ratio"),),
    )


@pytest.mark.parametrize(
    "field,value,error",
    [
        ("required_capabilities", ["cpu"], TypeError),
        ("required_capabilities", ("cpu", 1), ValueError),
        ("state", "ACTIVE", TypeError),
        ("generation", True, TypeError),
        ("generation", 1.5, TypeError),
    ],
)
def test_resource_record_rejects_invalid_runtime_types(field, value, error):
    with pytest.raises(error):
        make_record(**{field: value})


@pytest.mark.parametrize(
    "factory,error",
    [
        (lambda: ResourceMetric(None, 1, "bytes"), ValueError),
        (lambda: ResourceMetric("memory", 1, None), ValueError),
        (lambda: ResourceMetric("memory", "high", "bytes"), TypeError),
        (lambda: ResourceSnapshot("host", True, datetime.now(UTC), ()), TypeError),
        (lambda: ResourceSnapshot("host", 1, "now", ()), TypeError),
        (lambda: ResourceSnapshot("host", 1, datetime.now(UTC), []), TypeError),
        (lambda: ResourceSnapshot("host", 1, datetime.now(UTC), (object(),)), TypeError),
    ],
)
def test_resource_models_reject_malformed_values(factory, error):
    with pytest.raises(error):
        factory()


def test_registry_rejects_wrong_objects_without_mutating_state():
    registry = ResourceRegistry()
    with pytest.raises(TypeError, match="ResourceRecord"):
        registry.register(object())
    registry.register(make_record())
    with pytest.raises(TypeError, match="ResourceSnapshot"):
        registry.record_snapshot(object())
    assert registry.snapshot() == (make_record(),)
    with pytest.raises(KeyError, match="no resource snapshot"):
        registry.latest_resource_snapshot("host-1")


def test_registry_snapshot_sequence_is_monotonic_and_rejected_write_is_atomic():
    registry = ResourceRegistry()
    registry.register(make_record())
    first = make_snapshot(2)
    registry.record_snapshot(first)
    with pytest.raises(ValueError, match="monotonically"):
        registry.record_snapshot(make_snapshot(2))
    with pytest.raises(ValueError, match="monotonically"):
        registry.record_snapshot(make_snapshot(1))
    assert registry.latest_resource_snapshot("host-1") is first


def test_registry_lifecycle_rejects_stale_or_invalid_transition_without_generation_change():
    registry = ResourceRegistry()
    registry.register(make_record())
    moved = registry.transition("host-1", ResourceState.SUSPECT, expected=ResourceState.ACTIVE)
    assert moved.generation == 1
    with pytest.raises(RuntimeError, match="stale resource state"):
        registry.transition("host-1", ResourceState.QUIESCING, expected=ResourceState.ACTIVE)
    with pytest.raises(TypeError, match="target"):
        registry.transition("host-1", "QUARANTINED")
    with pytest.raises(ValueError, match="invalid resource transition"):
        registry.transition("host-1", ResourceState.ACTIVE)
    assert registry.get("host-1") == moved


def test_registry_quarantine_is_terminal_and_adapter_swap_requires_compatible_sleep_state():
    registry = ResourceRegistry()
    registry.register(make_record())
    registry.transition("host-1", ResourceState.QUARANTINED)
    with pytest.raises(ValueError, match="invalid resource transition"):
        registry.transition("host-1", ResourceState.ACTIVE)

    sleeping = ResourceRegistry()
    sleeping.register(make_record())
    sleeping.transition("host-1", ResourceState.QUIESCING)
    sleeping.transition("host-1", ResourceState.SLEEP)
    with pytest.raises(ValueError, match="lacks required capabilities"):
        sleeping.replace_adapter(
            "host-1", adapter_id="replacement", adapter_kind="host",
            adapter_capabilities=("cpu",),
        )
    replaced = sleeping.replace_adapter(
        "host-1", adapter_id="replacement", adapter_kind="host",
        adapter_capabilities=("cpu", "memory"),
    )
    assert replaced.adapter_id == "replacement"
    assert replaced.generation == 3
    assert replaced.state is ResourceState.SLEEP


def test_concurrent_registry_transitions_use_compare_and_swap_state_guard():
    registry = ResourceRegistry()
    registry.register(make_record())

    def transition():
        try:
            return registry.transition(
                "host-1", ResourceState.SUSPECT, expected=ResourceState.ACTIVE
            )
        except RuntimeError:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(lambda _: transition(), range(16)))
    assert sum(item is not None for item in outcomes) == 1
    assert registry.get("host-1").state is ResourceState.SUSPECT
    assert registry.get("host-1").generation == 1
