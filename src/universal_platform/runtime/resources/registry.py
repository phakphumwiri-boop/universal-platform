"""Thread-safe registry with guarded lifecycle and resource snapshots."""
from __future__ import annotations

from threading import RLock

from .models import ResourceRecord, ResourceSnapshot, ResourceState

_ALLOWED = {
    ResourceState.ACTIVE: {ResourceState.SUSPECT, ResourceState.QUIESCING, ResourceState.QUARANTINED},
    ResourceState.SUSPECT: {ResourceState.QUIESCING, ResourceState.QUARANTINED},
    ResourceState.QUIESCING: {ResourceState.SLEEP, ResourceState.QUARANTINED},
    ResourceState.SLEEP: {ResourceState.DIAGNOSING, ResourceState.QUARANTINED},
    ResourceState.DIAGNOSING: {ResourceState.REPAIRING, ResourceState.QUARANTINED},
    ResourceState.REPAIRING: {ResourceState.VALIDATING, ResourceState.QUARANTINED},
    ResourceState.VALIDATING: {ResourceState.CANARY, ResourceState.QUARANTINED},
    ResourceState.CANARY: {ResourceState.ACTIVE, ResourceState.QUARANTINED},
    ResourceState.QUARANTINED: set(),
}


class ResourceRegistry:
    """Central typed registry; updates are atomic within this process."""

    def __init__(self) -> None:
        self._records: dict[str, ResourceRecord] = {}
        self._snapshots: dict[str, ResourceSnapshot] = {}
        self._lock = RLock()

    def register(self, record: ResourceRecord) -> None:
        if not isinstance(record, ResourceRecord):
            raise TypeError("record must be a ResourceRecord")
        with self._lock:
            if record.resource_id in self._records:
                raise ValueError(f"resource already registered: {record.resource_id}")
            self._records[record.resource_id] = record

    def get(self, resource_id: str) -> ResourceRecord:
        if not isinstance(resource_id, str) or not resource_id.strip():
            raise ValueError("resource_id must be a non-empty string")
        with self._lock:
            try:
                return self._records[resource_id]
            except KeyError as exc:
                raise KeyError(f"unknown resource: {resource_id}") from exc

    def snapshot(self) -> tuple[ResourceRecord, ...]:
        with self._lock:
            return tuple(self._records[key] for key in sorted(self._records))

    def record_snapshot(self, snapshot: ResourceSnapshot) -> None:
        if not isinstance(snapshot, ResourceSnapshot):
            raise TypeError("snapshot must be a ResourceSnapshot")
        with self._lock:
            if snapshot.resource_id not in self._records:
                raise KeyError(f"unknown resource: {snapshot.resource_id}")
            previous = self._snapshots.get(snapshot.resource_id)
            if previous is not None and snapshot.sequence <= previous.sequence:
                raise ValueError("resource snapshot sequence must increase monotonically")
            self._snapshots[snapshot.resource_id] = snapshot

    def latest_resource_snapshot(self, resource_id: str) -> ResourceSnapshot:
        if not isinstance(resource_id, str) or not resource_id.strip():
            raise ValueError("resource_id must be a non-empty string")
        with self._lock:
            if resource_id not in self._records:
                raise KeyError(f"unknown resource: {resource_id}")
            try:
                return self._snapshots[resource_id]
            except KeyError as exc:
                raise KeyError(f"no resource snapshot recorded: {resource_id}") from exc

    def transition(
        self, resource_id: str, target: ResourceState, *,
        expected: ResourceState | None = None,
    ) -> ResourceRecord:
        if not isinstance(target, ResourceState):
            raise TypeError("target must be a ResourceState")
        if expected is not None and not isinstance(expected, ResourceState):
            raise TypeError("expected must be a ResourceState or None")
        with self._lock:
            current = self.get(resource_id)
            if expected is not None and current.state is not expected:
                raise RuntimeError(
                    f"stale resource state: expected {expected.value}, found {current.state.value}"
                )
            if target not in _ALLOWED[current.state]:
                raise ValueError(f"invalid resource transition: {current.state.value} -> {target.value}")
            updated = current.with_state(target)
            self._records[resource_id] = updated
            return updated

    def replace_adapter(
        self, resource_id: str, *, adapter_id: str, adapter_kind: str,
        adapter_capabilities: tuple[str, ...],
    ) -> ResourceRecord:
        if not isinstance(adapter_id, str) or not adapter_id.strip():
            raise ValueError("adapter_id must be a non-empty string")
        if not isinstance(adapter_kind, str) or not adapter_kind.strip():
            raise ValueError("adapter_kind must be a non-empty string")
        if not isinstance(adapter_capabilities, tuple):
            raise TypeError("adapter_capabilities must be a tuple")
        if any(not isinstance(item, str) or not item.strip() for item in adapter_capabilities):
            raise ValueError("adapter_capabilities must contain non-empty strings")
        if len(set(adapter_capabilities)) != len(adapter_capabilities):
            raise ValueError("adapter_capabilities must be unique")
        with self._lock:
            current = self.get(resource_id)
            if current.state is not ResourceState.SLEEP:
                raise RuntimeError("adapter replacement requires the resource to be asleep")
            if adapter_kind != current.resource_kind:
                raise ValueError("replacement adapter kind is incompatible")
            if not set(current.required_capabilities).issubset(adapter_capabilities):
                raise ValueError("replacement adapter lacks required capabilities")
            updated = current.with_adapter(adapter_id)
            self._records[resource_id] = updated
            return updated
