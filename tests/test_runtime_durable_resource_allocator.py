import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from universal_platform.runtime.process_identity import ProcessIdentity
from universal_platform.runtime.process_reconciliation import (
    ProcessLiveness,
    ProcessLivenessEvidence,
)
from universal_platform.runtime.resources.durable_allocator import (
    DurableResourceAllocator,
)
from universal_platform.runtime.resources.models import ResourceMetric


def capacity():
    return (ResourceMetric("cpu.cores", 2, "cores"), ResourceMetric("memory.bytes", 1024, "bytes"))


def test_durable_allocator_persists_leases_across_instances_and_rejects_overcommit(tmp_path):
    first = DurableResourceAllocator(tmp_path, capacity(), pool_id="shared-host")
    lease = first.allocate("worker-a", (ResourceMetric("cpu.cores", 2, "cores"),), ttl_seconds=None)
    second = DurableResourceAllocator(tmp_path, capacity(), pool_id="shared-host")

    assert second.active_leases() == (lease,)
    assert {metric.name: metric.value for metric in second.available()}["cpu.cores"] == 0
    with pytest.raises(RuntimeError, match="capacity exceeded"):
        second.allocate("worker-b", (ResourceMetric("cpu.cores", 1, "cores"),), ttl_seconds=None)


def test_durable_allocator_serializes_concurrent_instances_without_overcommit(tmp_path):
    allocators = tuple(DurableResourceAllocator(tmp_path, capacity(), pool_id="race") for _ in range(6))

    def reserve(index):
        try:
            allocators[index % len(allocators)].allocate(
                f"worker-{index}", (ResourceMetric("cpu.cores", 1, "cores"),), ttl_seconds=None
            )
            return True
        except RuntimeError:
            return False

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(reserve, range(12)))

    assert sum(results) == 2
    assert len(allocators[0].active_leases()) == 2
    assert allocators[0].available()[0].value == 0


def test_durable_allocator_pins_capacity_configuration(tmp_path):
    DurableResourceAllocator(tmp_path, capacity(), pool_id="pinned")
    changed = (ResourceMetric("cpu.cores", 3, "cores"), ResourceMetric("memory.bytes", 1024, "bytes"))
    with pytest.raises(ValueError, match="capacity configuration mismatch"):
        DurableResourceAllocator(tmp_path, changed, pool_id="pinned")


def test_durable_quarantine_survives_restart_and_never_expires(tmp_path):
    now = datetime(2026, 11, 20, tzinfo=UTC)
    first = DurableResourceAllocator(tmp_path, capacity(), pool_id="quarantine")
    lease = first.allocate(
        "worker-a", (ResourceMetric("cpu.cores", 1, "cores"),),
        ttl_seconds=1, now=now,
    )
    assert first.quarantine(lease.lease_id, "termination could not be confirmed")

    restarted = DurableResourceAllocator(tmp_path, capacity(), pool_id="quarantine")
    assert restarted.active_leases(now=now + timedelta(days=30)) == (lease,)
    assert restarted.quarantined_leases() == ((lease, "termination could not be confirmed"),)
    with pytest.raises(RuntimeError, match="audited operator recovery"):
        restarted.release(lease.lease_id)


def test_supervised_worker_lease_is_non_expiring_and_requires_host_identity(tmp_path):
    allocator = DurableResourceAllocator(tmp_path, capacity(), pool_id="worker")
    with pytest.raises(ValueError, match="ttl_seconds=None"):
        allocator.allocate(
            "runtime", (ResourceMetric("cpu.cores", 1, "cores"),),
            lease_kind="supervised_worker", host_instance_id="host-1", worker_id="worker-1",
        )
    with pytest.raises(ValueError, match="host_instance_id and worker_id"):
        allocator.allocate(
            "runtime", (ResourceMetric("cpu.cores", 1, "cores"),),
            ttl_seconds=None, lease_kind="supervised_worker",
        )
    lease = allocator.allocate(
        "runtime", (ResourceMetric("cpu.cores", 1, "cores"),),
        ttl_seconds=None, lease_kind="supervised_worker",
        host_instance_id="host-1", worker_id="worker-1",
    )
    restarted = DurableResourceAllocator(tmp_path, capacity(), pool_id="worker")
    assert restarted.active_leases(now=lease.acquired_at + timedelta(days=90)) == (lease,)


def test_durable_release_is_persisted_and_idempotent(tmp_path):
    allocator = DurableResourceAllocator(tmp_path, capacity(), pool_id="release")
    lease = allocator.allocate("worker", (ResourceMetric("cpu.cores", 1, "cores"),), ttl_seconds=None)
    assert allocator.release(lease.lease_id)
    assert not allocator.release(lease.lease_id)
    restarted = DurableResourceAllocator(tmp_path, capacity(), pool_id="release")
    assert restarted.active_leases() == ()
    assert restarted.available()[0].value == 2


def test_expired_ordinary_lease_is_released_as_a_durable_event(tmp_path):
    now = datetime(2026, 11, 20, tzinfo=UTC)
    allocator = DurableResourceAllocator(tmp_path, capacity(), pool_id="expiry")
    allocator.allocate(
        "worker", (ResourceMetric("cpu.cores", 1, "cores"),), ttl_seconds=5, now=now,
    )
    assert allocator.active_leases(now=now + timedelta(seconds=5)) == ()
    restarted = DurableResourceAllocator(tmp_path, capacity(), pool_id="expiry")
    assert restarted.active_leases(now=now) == ()
    events = [json.loads(line) for line in next(tmp_path.glob("worker-leases-*.jsonl")).read_text().splitlines()]
    assert any(event.get("event_type") == "LEASE_RELEASED" and event.get("reason") == "ttl_expired" for event in events)


def test_durable_allocator_fails_closed_on_corrupt_journal(tmp_path):
    allocator = DurableResourceAllocator(tmp_path, capacity(), pool_id="corrupt")
    allocator.allocate("worker", (ResourceMetric("cpu.cores", 1, "cores"),), ttl_seconds=None)
    path = next(tmp_path.glob("worker-leases-*.jsonl"))
    records = path.read_text(encoding="utf-8").splitlines()
    damaged = json.loads(records[0])
    damaged["capacity_fingerprint"] = "0" * 64
    records[0] = json.dumps(damaged, sort_keys=True, separators=(",", ":"))
    path.write_text("\n".join(records) + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match="hash-chain"):
        DurableResourceAllocator(tmp_path, capacity(), pool_id="corrupt")


def worker_identity(*, pid=1234, worker_id="worker-1", host_instance_id="host-1"):
    return ProcessIdentity(
        platform="linux",
        pid=pid,
        creation_token=str(pid * 10),
        host_boot_id="boot-token",
        worker_id=worker_id,
        host_instance_id=host_instance_id,
        process_group_id=pid,
        session_id=pid,
    )


def test_process_identity_binding_is_durable_and_idempotent(tmp_path):
    allocator = DurableResourceAllocator(tmp_path, capacity(), pool_id="identity-bound")
    lease = allocator.allocate_worker(
        "runtime",
        (ResourceMetric("cpu.cores", 1, "cores"),),
        host_instance_id="host-1",
        worker_id="worker-1",
    )
    identity = worker_identity()

    bound = allocator.bind_process_identity(lease.lease_id, identity)
    assert bound.process_identity == identity
    assert allocator.bind_process_identity(lease.lease_id, identity) == bound

    restarted = DurableResourceAllocator(tmp_path, capacity(), pool_id="identity-bound")
    recovered = restarted.active_leases()
    assert len(recovered) == 1
    assert recovered[0].process_identity == identity
    assert restarted.verify()[0] >= 3


def test_process_identity_binding_rejects_mismatched_host_or_worker(tmp_path):
    allocator = DurableResourceAllocator(tmp_path, capacity(), pool_id="identity-mismatch")
    lease = allocator.allocate_worker(
        "runtime",
        (ResourceMetric("cpu.cores", 1, "cores"),),
        host_instance_id="host-1",
        worker_id="worker-1",
    )
    with pytest.raises(ValueError, match="does not match"):
        allocator.bind_process_identity(
            lease.lease_id,
            worker_identity(worker_id="worker-other"),
        )
    with pytest.raises(ValueError, match="does not match"):
        allocator.bind_process_identity(
            lease.lease_id,
            worker_identity(host_instance_id="host-other"),
        )
    assert allocator.active_leases()[0].process_identity is None


def test_process_identity_binding_rejects_ordinary_or_unknown_leases(tmp_path):
    allocator = DurableResourceAllocator(tmp_path, capacity(), pool_id="identity-kind")
    ordinary = allocator.allocate(
        "runtime",
        (ResourceMetric("cpu.cores", 1, "cores"),),
        ttl_seconds=None,
    )
    with pytest.raises(ValueError, match="supervised worker"):
        allocator.bind_process_identity(ordinary.lease_id, worker_identity())
    with pytest.raises(ValueError, match="unknown lease"):
        allocator.bind_process_identity("missing-lease", worker_identity())


def test_process_identity_binding_cannot_be_replaced_or_added_after_quarantine(tmp_path):
    allocator = DurableResourceAllocator(tmp_path, capacity(), pool_id="identity-immutable")
    lease = allocator.allocate_worker(
        "runtime",
        (ResourceMetric("cpu.cores", 1, "cores"),),
        host_instance_id="host-1",
        worker_id="worker-1",
    )
    first = worker_identity(pid=1234)
    allocator.bind_process_identity(lease.lease_id, first)
    with pytest.raises(RuntimeError, match="different process identity"):
        allocator.bind_process_identity(lease.lease_id, worker_identity(pid=5678))

    other = allocator.allocate_worker(
        "runtime",
        (ResourceMetric("cpu.cores", 1, "cores"),),
        host_instance_id="host-1",
        worker_id="worker-2",
    )
    allocator.quarantine(other.lease_id, "identity capture incomplete")
    with pytest.raises(RuntimeError, match="quarantined"):
        allocator.bind_process_identity(
            other.lease_id,
            worker_identity(worker_id="worker-2"),
        )


def test_identity_only_worker_lease_allows_empty_resource_metrics_but_ordinary_lease_does_not(tmp_path):
    allocator = DurableResourceAllocator(
        tmp_path,
        capacity(),
        pool_id="identity-only-worker",
    )
    lease = allocator.allocate_worker(
        "runtime",
        (),
        host_instance_id="host-identity-only",
        worker_id="worker-identity-only",
    )
    assert lease.allocations == ()
    assert allocator.active_leases() == (lease,)
    with pytest.raises(ValueError, match="ordinary leases require"):
        allocator.allocate("ordinary-runtime", (), ttl_seconds=None)


def test_durable_state_checkpoint_preserves_active_and_quarantined_leases(tmp_path):
    allocator = DurableResourceAllocator(tmp_path, capacity(), pool_id="state-checkpoint")
    ordinary = allocator.allocate(
        "ordinary-owner",
        (ResourceMetric("cpu.cores", 1, "cores"),),
        ttl_seconds=None,
    )
    worker = allocator.allocate_worker(
        "runtime",
        (ResourceMetric("memory.bytes", 128, "bytes"),),
        host_instance_id="host-checkpoint",
        worker_id="worker-checkpoint",
    )
    identity = worker_identity(worker_id="worker-checkpoint", host_instance_id="host-checkpoint")
    worker = allocator.bind_process_identity(worker.lease_id, identity)
    allocator.quarantine(worker.lease_id, "termination evidence unavailable")

    checkpoint = allocator.checkpoint()

    assert checkpoint["event_type"] == "LEASE_STATE_CHECKPOINT"
    assert checkpoint["covered_sequence"] == checkpoint["sequence"] - 1
    assert checkpoint["covered_head_hash"] == checkpoint["previous_hash"]
    assert [item["lease_id"] for item in checkpoint["active_leases"]] == [ordinary.lease_id]
    assert checkpoint["quarantined_leases"] == [
        {"lease_id": worker.lease_id, "reason": "termination evidence unavailable"}
    ]
    assert len(checkpoint["snapshot_sha256"]) == 64

    restarted = DurableResourceAllocator(tmp_path, capacity(), pool_id="state-checkpoint")
    assert {lease.lease_id for lease in restarted.active_leases()} == {ordinary.lease_id, worker.lease_id}
    assert restarted.quarantined_leases() == ((worker, "termination evidence unavailable"),)
    assert restarted.verify()[0] == checkpoint["sequence"]


def test_durable_state_checkpoint_tracks_subsequent_state_changes(tmp_path):
    allocator = DurableResourceAllocator(tmp_path, capacity(), pool_id="checkpoint-follow-up")
    lease = allocator.allocate(
        "owner", (ResourceMetric("cpu.cores", 1, "cores"),), ttl_seconds=None
    )
    allocator.checkpoint()
    assert allocator.release(lease.lease_id)
    allocator.checkpoint()

    restarted = DurableResourceAllocator(tmp_path, capacity(), pool_id="checkpoint-follow-up")
    assert restarted.active_leases() == ()
    events = [item["event_type"] for item in restarted._journal.read_all()]
    assert events.count("LEASE_STATE_CHECKPOINT") == 2


class StaticProcessInspector:
    def __init__(self, status, *, reason=None, mismatch=False, observed_at=None):
        self.status = status
        self.reason = reason
        self.mismatch = mismatch
        self.observed_at = observed_at or datetime.now(UTC)

    def inspect(self, identity):
        if self.mismatch:
            identity = worker_identity(pid=identity.pid + 1, worker_id=identity.worker_id,
                                       host_instance_id=identity.host_instance_id)
        return ProcessLivenessEvidence(
            identity=identity,
            status=self.status,
            method="test.static-inspector",
            observed_at=self.observed_at,
            reason=self.reason,
        )


def test_startup_reconciliation_requires_proof_before_new_admissions_and_recovers_absent_worker(tmp_path):
    original = DurableResourceAllocator(tmp_path, capacity(), pool_id="startup-absent")
    lease = original.allocate_worker(
        "runtime",
        (ResourceMetric("cpu.cores", 1, "cores"),),
        host_instance_id="host-old",
        worker_id="worker-old",
    )
    identity = worker_identity(worker_id="worker-old", host_instance_id="host-old")
    original.bind_process_identity(lease.lease_id, identity)

    restarted = DurableResourceAllocator(tmp_path, capacity(), pool_id="startup-absent")
    assert restarted.startup_reconciliation_required
    with pytest.raises(RuntimeError, match="startup reconciliation"):
        restarted.allocate("new-runtime", (ResourceMetric("cpu.cores", 1, "cores"),))
    with pytest.raises(RuntimeError, match="startup reconciliation"):
        restarted.release(lease.lease_id)

    outcomes = restarted.reconcile_startup(
        StaticProcessInspector(ProcessLiveness.ABSENT, reason="worker process tree is gone"),
        current_host_instance_id="host-new",
    )
    assert len(outcomes) == 1
    assert outcomes[0].status is ProcessLiveness.ABSENT
    assert outcomes[0].action == "released"
    assert not restarted.startup_reconciliation_required
    assert restarted.active_leases() == ()
    assert restarted.available()[0].value == 2
    recovered = next(
        event for event in restarted._journal.read_all()
        if event["event_type"] == "LEASE_RECOVERED_RELEASED"
    )
    assert recovered["evidence"]["status"] == "ABSENT"
    assert recovered["evidence"]["process_identity"] == identity.to_dict()
    replayed = DurableResourceAllocator(tmp_path, capacity(), pool_id="startup-absent")
    assert not replayed.startup_reconciliation_required
    assert replayed.active_leases() == ()
    restarted.allocate("new-runtime", (ResourceMetric("cpu.cores", 1, "cores"),))


@pytest.mark.parametrize(
    "observed_at",
    [
        datetime(2026, 11, 29, tzinfo=UTC),
        datetime(2026, 12, 1, tzinfo=UTC),
    ],
    ids=["stale", "future"],
)
def test_startup_reconciliation_quarantines_stale_or_future_absent_evidence(tmp_path, observed_at):
    original = DurableResourceAllocator(tmp_path, capacity(), pool_id="startup-stale-evidence")
    lease = original.allocate_worker(
        "runtime",
        (ResourceMetric("cpu.cores", 1, "cores"),),
        host_instance_id="host-old",
        worker_id="worker-old",
    )
    original.bind_process_identity(
        lease.lease_id,
        worker_identity(worker_id="worker-old", host_instance_id="host-old"),
    )
    restarted = DurableResourceAllocator(tmp_path, capacity(), pool_id="startup-stale-evidence")
    fixed_now = datetime(2026, 11, 30, tzinfo=UTC)
    outcome = restarted.reconcile_startup(
        StaticProcessInspector(ProcessLiveness.ABSENT, observed_at=observed_at),
        current_host_instance_id="host-new",
        max_evidence_age=timedelta(seconds=30),
        allowed_clock_skew=timedelta(seconds=2),
        clock=lambda: fixed_now,
    )[0]

    assert outcome.status is ProcessLiveness.UNKNOWN
    assert outcome.action == "quarantined"
    assert "stale or from the future" in (outcome.reason or "")
    assert outcome.evidence is not None
    assert {item.lease_id for item in restarted.active_leases()} == {lease.lease_id}
    assert restarted.quarantined_leases()[0][0].lease_id == lease.lease_id
    assert not any(
        item["event_type"] == "LEASE_RECOVERED_RELEASED"
        for item in restarted._journal.read_all()
    )


def test_startup_reconciliation_rechecks_absent_evidence_at_transaction_commit(tmp_path):
    original = DurableResourceAllocator(tmp_path, capacity(), pool_id="startup-commit-stale")
    lease = original.allocate_worker(
        "runtime",
        (ResourceMetric("cpu.cores", 1, "cores"),),
        host_instance_id="host-old",
        worker_id="worker-old",
    )
    original.bind_process_identity(
        lease.lease_id,
        worker_identity(worker_id="worker-old", host_instance_id="host-old"),
    )
    restarted = DurableResourceAllocator(tmp_path, capacity(), pool_id="startup-commit-stale")
    captured = datetime(2026, 11, 30, tzinfo=UTC)
    clock_values = iter((captured, captured + timedelta(seconds=31)))
    outcome = restarted.reconcile_startup(
        StaticProcessInspector(ProcessLiveness.ABSENT, observed_at=captured),
        current_host_instance_id="host-new",
        max_evidence_age=timedelta(seconds=30),
        clock=lambda: next(clock_values),
    )[0]

    assert outcome.status is ProcessLiveness.UNKNOWN
    assert outcome.action == "quarantined"
    assert "before durable commit" in (outcome.reason or "")
    assert {item.lease_id for item in restarted.active_leases()} == {lease.lease_id}
    assert restarted.quarantined_leases()[0][0].lease_id == lease.lease_id
    assert not any(
        item["event_type"] == "LEASE_RECOVERED_RELEASED"
        for item in restarted._journal.read_all()
    )


def test_startup_reconciliation_rejects_invalid_freshness_policy(tmp_path):
    allocator = DurableResourceAllocator(tmp_path, capacity(), pool_id="startup-invalid-policy")
    with pytest.raises(ValueError, match="max_evidence_age"):
        allocator.reconcile_startup(
            StaticProcessInspector(ProcessLiveness.ABSENT),
            current_host_instance_id="host",
            max_evidence_age=timedelta(0),
        )
    with pytest.raises(ValueError, match="allowed_clock_skew"):
        allocator.reconcile_startup(
            StaticProcessInspector(ProcessLiveness.ABSENT),
            current_host_instance_id="host",
            allowed_clock_skew=timedelta(seconds=-1),
        )


def test_startup_reconciliation_quarantines_unknown_worker_without_identity(tmp_path):
    original = DurableResourceAllocator(tmp_path, capacity(), pool_id="startup-missing-identity")
    lease = original.allocate_worker(
        "runtime",
        (ResourceMetric("cpu.cores", 2, "cores"),),
        host_instance_id="host-old",
        worker_id="worker-no-identity",
    )
    restarted = DurableResourceAllocator(tmp_path, capacity(), pool_id="startup-missing-identity")
    outcome = restarted.reconcile_startup(
        StaticProcessInspector(ProcessLiveness.ABSENT),
        current_host_instance_id="host-new",
    )[0]

    assert outcome.status is ProcessLiveness.UNKNOWN
    assert outcome.action == "quarantined"
    assert "no recorded OS process identity" in (outcome.reason or "")
    assert {item.lease_id for item in restarted.active_leases()} == {lease.lease_id}
    assert restarted.available()[0].value == 0
    assert len(restarted.quarantined_leases()) == 1


def test_startup_reconciliation_retains_same_host_present_worker(tmp_path):
    original = DurableResourceAllocator(tmp_path, capacity(), pool_id="startup-present-same-host")
    lease = original.allocate_worker(
        "runtime",
        (ResourceMetric("cpu.cores", 1, "cores"),),
        host_instance_id="host-current",
        worker_id="worker-current",
    )
    original.bind_process_identity(
        lease.lease_id,
        worker_identity(worker_id="worker-current", host_instance_id="host-current"),
    )
    restarted = DurableResourceAllocator(tmp_path, capacity(), pool_id="startup-present-same-host")
    outcome = restarted.reconcile_startup(
        StaticProcessInspector(ProcessLiveness.PRESENT),
        current_host_instance_id="host-current",
    )[0]
    assert outcome.status is ProcessLiveness.PRESENT
    assert outcome.action == "retained"
    assert restarted.active_leases()[0].lease_id == lease.lease_id
    assert restarted.quarantined_leases() == ()


def test_startup_reconciliation_quarantines_present_worker_from_previous_host(tmp_path):
    original = DurableResourceAllocator(tmp_path, capacity(), pool_id="startup-present-other-host")
    lease = original.allocate_worker(
        "runtime",
        (ResourceMetric("cpu.cores", 1, "cores"),),
        host_instance_id="host-old",
        worker_id="worker-old",
    )
    original.bind_process_identity(
        lease.lease_id,
        worker_identity(worker_id="worker-old", host_instance_id="host-old"),
    )
    restarted = DurableResourceAllocator(tmp_path, capacity(), pool_id="startup-present-other-host")
    outcome = restarted.reconcile_startup(
        StaticProcessInspector(ProcessLiveness.PRESENT),
        current_host_instance_id="host-new",
    )[0]
    assert outcome.status is ProcessLiveness.PRESENT
    assert outcome.action == "quarantined"
    assert "automatic adoption is disabled" in (outcome.reason or "")
    assert len(restarted.quarantined_leases()) == 1
    assert restarted.active_leases()[0].lease_id == lease.lease_id


def test_startup_reconciliation_never_clears_existing_quarantine(tmp_path):
    original = DurableResourceAllocator(tmp_path, capacity(), pool_id="startup-preserve-quarantine")
    lease = original.allocate_worker(
        "runtime",
        (ResourceMetric("cpu.cores", 1, "cores"),),
        host_instance_id="host-old",
        worker_id="worker-old",
    )
    original.bind_process_identity(
        lease.lease_id,
        worker_identity(worker_id="worker-old", host_instance_id="host-old"),
    )
    original.quarantine(lease.lease_id, "previous cleanup could not be confirmed")
    restarted = DurableResourceAllocator(tmp_path, capacity(), pool_id="startup-preserve-quarantine")
    outcome = restarted.reconcile_startup(
        StaticProcessInspector(ProcessLiveness.ABSENT),
        current_host_instance_id="host-new",
    )[0]
    assert outcome.status is ProcessLiveness.ABSENT
    assert outcome.action == "retained_quarantine"
    assert restarted.active_leases()[0].lease_id == lease.lease_id
    assert len(restarted.quarantined_leases()) == 1


def test_startup_reconciliation_rejects_mismatched_inspector_evidence_as_unknown(tmp_path):
    original = DurableResourceAllocator(tmp_path, capacity(), pool_id="startup-mismatched-evidence")
    lease = original.allocate_worker(
        "runtime",
        (ResourceMetric("cpu.cores", 1, "cores"),),
        host_instance_id="host-old",
        worker_id="worker-old",
    )
    original.bind_process_identity(
        lease.lease_id,
        worker_identity(worker_id="worker-old", host_instance_id="host-old"),
    )
    restarted = DurableResourceAllocator(tmp_path, capacity(), pool_id="startup-mismatched-evidence")
    outcome = restarted.reconcile_startup(
        StaticProcessInspector(ProcessLiveness.ABSENT, mismatch=True),
        current_host_instance_id="host-new",
    )[0]
    assert outcome.status is ProcessLiveness.UNKNOWN
    assert outcome.action == "quarantined"
    assert len(restarted.quarantined_leases()) == 1


def test_allocator_checkpoint_persists_snapshot_and_fails_closed_when_missing(tmp_path):
    allocator = DurableResourceAllocator(tmp_path, capacity(), pool_id="persisted-snapshot")
    lease = allocator.allocate(
        "worker-snapshot",
        (ResourceMetric("cpu.cores", 1, "cores"),),
        ttl_seconds=None,
    )
    checkpoint = allocator.checkpoint()

    snapshot_path = tmp_path / checkpoint["snapshot_filename"]
    assert snapshot_path.is_file()
    assert checkpoint["capacity_fingerprint"] == allocator._capacity_fingerprint
    assert checkpoint["active_leases"][0]["lease_id"] == lease.lease_id
    assert allocator.verify()[0] >= 3

    snapshot_path.unlink()
    with pytest.raises(ValueError, match="persisted checkpoint snapshot is invalid"):
        DurableResourceAllocator(tmp_path, capacity(), pool_id="persisted-snapshot")


def test_allocator_checkpoint_persisted_snapshot_rejects_tampering(tmp_path):
    allocator = DurableResourceAllocator(tmp_path, capacity(), pool_id="tampered-snapshot")
    allocator.allocate(
        "worker-snapshot",
        (ResourceMetric("cpu.cores", 1, "cores"),),
        ttl_seconds=None,
    )
    checkpoint = allocator.checkpoint()
    snapshot_path = tmp_path / checkpoint["snapshot_filename"]
    snapshot_path.write_text('{"snapshot":{},"snapshot_sha256":"bad"}\\n', encoding="utf-8")

    with pytest.raises(ValueError, match="persisted checkpoint snapshot is invalid"):
        DurableResourceAllocator(tmp_path, capacity(), pool_id="tampered-snapshot")


def test_allocator_segment_rotation_preserves_leases_across_restart(tmp_path):
    allocator = DurableResourceAllocator(
        tmp_path, capacity(), pool_id="segmented-allocator", segmented_journal=True
    )
    first = allocator.allocate(
        "owner-one", (ResourceMetric("cpu.cores", 1, "cores"),), ttl_seconds=None
    )
    rotation = allocator.rotate_journal()
    assert rotation["segment_number"] == 2
    second = allocator.allocate(
        "owner-two", (ResourceMetric("cpu.cores", 1, "cores"),), ttl_seconds=None
    )
    restarted = DurableResourceAllocator(
        tmp_path, capacity(), pool_id="segmented-allocator", segmented_journal=True
    )
    assert {lease.lease_id for lease in restarted.active_leases()} == {
        first.lease_id, second.lease_id
    }
    assert restarted.verify()[0] >= rotation["anchor_sequence"] + 1
    segment_start = next(
        event for event in restarted._journal.read_all()
        if event["event_type"] == "SEGMENT_STARTED"
    )
    checkpoint_event = rotation["checkpoint"]
    assert segment_start["checkpoint_event_hash"] == checkpoint_event["record_hash"]
    assert segment_start["checkpoint_filename"] == checkpoint_event["snapshot_filename"]
    assert segment_start["checkpoint_sha256"] == checkpoint_event["snapshot_sha256"]


def test_allocator_segment_rotation_retention_quota_fails_closed(tmp_path):
    allocator = DurableResourceAllocator(
        tmp_path, capacity(), pool_id="segmented-retention",
        segmented_journal=True, max_journal_segments=2
    )
    allocator.allocate(
        "owner", (ResourceMetric("cpu.cores", 1, "cores"),), ttl_seconds=None
    )
    allocator.rotate_journal()
    with pytest.raises(ValueError, match="retention quota"):
        allocator._journal.rotate()
    allocator.allocate(
        "owner-two", (ResourceMetric("cpu.cores", 1, "cores"),), ttl_seconds=None
    )
    assert len(allocator.active_leases()) == 2


def test_checkpoint_bound_rotation_replays_events_after_checkpoint_before_switch(tmp_path):
    allocator = DurableResourceAllocator(
        tmp_path, capacity(), pool_id="checkpoint-rotation-race", segmented_journal=True
    )
    first = allocator.allocate(
        "before-checkpoint", (ResourceMetric("cpu.cores", 1, "cores"),), ttl_seconds=None
    )
    checkpoint = allocator.checkpoint()
    second = allocator.allocate(
        "after-checkpoint", (ResourceMetric("cpu.cores", 1, "cores"),), ttl_seconds=None
    )
    rotation = allocator._journal.rotate(checkpoint_event=checkpoint)
    assert rotation["segment_number"] == 2

    restarted = DurableResourceAllocator(
        tmp_path, capacity(), pool_id="checkpoint-rotation-race", segmented_journal=True
    )
    assert {lease.lease_id for lease in restarted.active_leases()} == {
        first.lease_id, second.lease_id
    }


def test_allocator_refuses_implicit_single_file_segmented_mode_switch(tmp_path):
    single = DurableResourceAllocator(tmp_path, capacity(), pool_id="mode-switch")
    single.allocate(
        "owner", (ResourceMetric("cpu.cores", 1, "cores"),), ttl_seconds=None
    )
    with pytest.raises(ValueError, match="explicit migration"):
        DurableResourceAllocator(
            tmp_path, capacity(), pool_id="mode-switch", segmented_journal=True
        )

    segmented_root = tmp_path / "segmented"
    segmented_root.mkdir()
    segmented = DurableResourceAllocator(
        segmented_root, capacity(), pool_id="mode-switch", segmented_journal=True
    )
    segmented.allocate(
        "owner", (ResourceMetric("cpu.cores", 1, "cores"),), ttl_seconds=None
    )
    with pytest.raises(ValueError, match="segmented_journal=True"):
        DurableResourceAllocator(segmented_root, capacity(), pool_id="mode-switch")
