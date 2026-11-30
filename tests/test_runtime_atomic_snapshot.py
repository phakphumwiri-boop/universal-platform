import json

import pytest

from universal_platform.runtime.evidence.atomic_snapshot import (
    AtomicSnapshotStore,
    SnapshotReference,
)


def snapshot():
    return {
        "schema_version": 1,
        "pool_id": "test-pool",
        "capacity": [{"name": "cpu.cores", "unit": "cores", "value": 4}],
        "capacity_fingerprint": "a" * 64,
        "covered_sequence": 12,
        "covered_head_hash": "b" * 64,
        "active_leases": [
            {"lease_id": "lease-active", "owner_id": "worker", "allocations": []}
        ],
        "quarantined_leases": [
            {"lease_id": "lease-quarantined", "reason": "cleanup unknown"}
        ],
        "snapshot_created_at": "2026-11-30T10:00:00+00:00",
    }


def test_atomic_snapshot_store_publishes_and_verifies_immutable_generation(tmp_path):
    store = AtomicSnapshotStore(tmp_path)
    reference = store.write(snapshot())

    assert isinstance(reference, SnapshotReference)
    assert store.read(reference) == snapshot()
    assert reference.filename.startswith("checkpoint-00000000000000000012-")
    assert list(tmp_path.glob("checkpoint-*.json")) == [tmp_path / reference.filename]
    assert not list(tmp_path.glob("*.tmp"))


def test_atomic_snapshot_store_reuses_identical_generation(tmp_path):
    store = AtomicSnapshotStore(tmp_path)
    first = store.write(snapshot())
    second = store.write(snapshot())

    assert first == second
    assert store.read(second) == snapshot()


def test_atomic_snapshot_store_rejects_tampered_snapshot(tmp_path):
    store = AtomicSnapshotStore(tmp_path)
    reference = store.write(snapshot())
    path = tmp_path / reference.filename
    envelope = json.loads(path.read_text(encoding="utf-8"))
    envelope["snapshot"]["pool_id"] = "tampered"
    path.write_text(json.dumps(envelope), encoding="utf-8")

    with pytest.raises(ValueError, match="canonical JSON|digest"):
        store.read(reference)


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda item: item.update(covered_sequence=True), "covered_sequence"),
        (lambda item: item.update(snapshot_created_at="2026-11-30T10:00:00"), "timezone-aware"),
        (lambda item: item.update(quarantined_leases=[{"lease_id": "lease-active"}]), "disjoint"),
    ],
)
def test_atomic_snapshot_store_rejects_invalid_checkpoint_state(tmp_path, mutate, message):
    payload = snapshot()
    mutate(payload)
    with pytest.raises(ValueError, match=message):
        AtomicSnapshotStore(tmp_path).write(payload)


def test_atomic_snapshot_store_enforces_snapshot_size_limit(tmp_path):
    payload = snapshot()
    payload["active_leases"][0]["large"] = "x" * 2048
    with pytest.raises(ValueError, match="byte limit"):
        AtomicSnapshotStore(tmp_path, max_snapshot_bytes=1024).write(payload)


def test_atomic_snapshot_store_does_not_publish_when_file_fsync_fails(tmp_path, monkeypatch):
    import os

    def fail_fsync(_descriptor):
        raise OSError("simulated snapshot fsync failure")

    monkeypatch.setattr(os, "fsync", fail_fsync)
    with pytest.raises(OSError, match="simulated snapshot fsync failure"):
        AtomicSnapshotStore(tmp_path).write(snapshot())

    assert not list(tmp_path.glob("checkpoint-*.json"))
    assert not list(tmp_path.glob(".*.tmp"))
