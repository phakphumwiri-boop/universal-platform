import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from universal_platform.runtime.operator_recovery import (
    FORCE_RELEASE_PERMISSION,
    OperatorAuthorizationError,
    OperatorPrincipal,
    OperatorRecoveryService,
)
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


class StaticAuthorizer:
    def __init__(self, *, denied=False, authenticated_at=None):
        self.denied = denied
        self.authenticated_at = authenticated_at or datetime.now(UTC)
        self.calls = []

    def authenticate_and_authorize(self, context, *, permission):
        self.calls.append((context, permission))
        if self.denied:
            raise OperatorAuthorizationError("operator is not authorized")
        assert permission == FORCE_RELEASE_PERMISSION
        return OperatorPrincipal(
            subject="operator:alice",
            authentication_method="test-host-sso",
            authenticated_at=self.authenticated_at,
            authorization_reference="authz-decision-123",
        )


class StaticInspector:
    def __init__(self, status, *, observed_at=None, mismatch=False, error=None):
        self.status = status
        self.observed_at = observed_at or datetime.now(UTC)
        self.mismatch = mismatch
        self.error = error
        self.calls = 0

    def inspect(self, identity):
        self.calls += 1
        if self.error:
            raise self.error
        if self.mismatch:
            identity = worker_identity(pid=identity.pid + 1)
        return ProcessLivenessEvidence(
            identity=identity,
            status=self.status,
            method="test.exact-process-tree-inspection",
            observed_at=self.observed_at,
            reason="test evidence",
        )


def quarantined_worker(tmp_path, *, pool_id="operator-recovery"):
    allocator = DurableResourceAllocator(tmp_path, capacity(), pool_id=pool_id)
    lease = allocator.allocate_worker(
        "runtime",
        (ResourceMetric("cpu.cores", 1, "cores"),),
        host_instance_id="host-1",
        worker_id="worker-1",
    )
    identity = worker_identity()
    lease = allocator.bind_process_identity(lease.lease_id, identity)
    allocator.quarantine(lease.lease_id, "worker termination could not be confirmed")
    return allocator, lease, identity


def service_for(allocator, inspector, authorizer, *, clock=None):
    return OperatorRecoveryService(
        allocator,
        inspector,
        authorizer,
        max_evidence_age=timedelta(seconds=10),
        max_authentication_age=timedelta(minutes=2),
        clock=clock,
    )




def test_operator_cannot_override_trusted_recovery_clock(tmp_path):
    allocator, lease, _identity = quarantined_worker(tmp_path, pool_id="clock-override")
    inspector = StaticInspector(ProcessLiveness.ABSENT)
    fixed_now = datetime.now(UTC)
    service = service_for(
        allocator,
        inspector,
        StaticAuthorizer(authenticated_at=fixed_now - timedelta(hours=1)),
        clock=lambda: fixed_now,
    )

    with pytest.raises(TypeError):
        service.recover(
            lease.lease_id,
            "attempted caller clock override",
            object(),
            now=fixed_now + timedelta(days=365),
        )
    with pytest.raises(OperatorAuthorizationError, match="stale"):
        service.recover(
            lease.lease_id,
            "trusted clock must reject stale authentication",
            object(),
        )

    assert inspector.calls == 0
    assert allocator.active_leases() == (lease,)


def test_operator_recovery_rejects_naive_trusted_clock(tmp_path):
    allocator, lease, _identity = quarantined_worker(tmp_path, pool_id="naive-clock")
    service = service_for(
        allocator,
        StaticInspector(ProcessLiveness.ABSENT),
        StaticAuthorizer(),
        clock=lambda: datetime(2026, 11, 29),
    )

    with pytest.raises(ValueError, match="trusted clock"):
        service.recover(lease.lease_id, "invalid host clock", object())

    assert allocator.active_leases() == (lease,)

def test_operator_recovery_requires_host_authorization_before_inspection(tmp_path):
    allocator, lease, _identity = quarantined_worker(tmp_path)
    inspector = StaticInspector(ProcessLiveness.ABSENT)
    authorizer = StaticAuthorizer(denied=True)
    service = service_for(allocator, inspector, authorizer)

    with pytest.raises(OperatorAuthorizationError, match="not authorized"):
        service.recover(lease.lease_id, "operator verified cleanup", {"session": "opaque"})

    assert inspector.calls == 0
    assert allocator.quarantined_leases()[0][0].lease_id == lease.lease_id


@pytest.mark.parametrize("status", [ProcessLiveness.PRESENT, ProcessLiveness.UNKNOWN])
def test_present_or_unknown_evidence_never_releases_quarantine(tmp_path, status):
    allocator, lease, _identity = quarantined_worker(tmp_path, pool_id=f"status-{status.value}")
    service = service_for(
        allocator,
        StaticInspector(status),
        StaticAuthorizer(),
    )

    result = service.recover(lease.lease_id, "operator reviewed process", object())

    assert result.status is status
    assert result.action == "retained_quarantine"
    assert result.audit_reference is None
    assert allocator.active_leases() == (lease,)


def test_stale_or_future_liveness_evidence_is_reported_unknown_and_retained(tmp_path):
    allocator, lease, _identity = quarantined_worker(tmp_path, pool_id="stale-evidence")
    old = datetime.now(UTC) - timedelta(minutes=1)
    service = service_for(
        allocator,
        StaticInspector(ProcessLiveness.ABSENT, observed_at=old),
        StaticAuthorizer(),
    )

    result = service.recover(lease.lease_id, "stale evidence must not release", object())

    assert result.status is ProcessLiveness.UNKNOWN
    assert result.action == "retained_quarantine"
    assert "stale" in result.reason
    assert allocator.active_leases() == (lease,)


def test_mismatched_identity_and_inspector_errors_fail_closed(tmp_path):
    allocator, lease, _identity = quarantined_worker(tmp_path, pool_id="mismatched-evidence")
    mismatch = service_for(
        allocator,
        StaticInspector(ProcessLiveness.ABSENT, mismatch=True),
        StaticAuthorizer(),
    )
    result = mismatch.recover(lease.lease_id, "review identity", object())
    assert result.status is ProcessLiveness.UNKNOWN
    assert result.action == "retained_quarantine"

    failing = service_for(
        allocator,
        StaticInspector(ProcessLiveness.ABSENT, error=OSError("procfs unavailable")),
        StaticAuthorizer(),
    )
    failed = failing.recover(lease.lease_id, "inspection failed", object())
    assert failed.status is ProcessLiveness.UNKNOWN
    assert failed.action == "retained_quarantine"
    assert allocator.active_leases() == (lease,)


def test_successful_force_release_persists_operator_and_evidence_audit_reference(tmp_path):
    allocator, lease, identity = quarantined_worker(tmp_path, pool_id="success")
    service = service_for(
        allocator,
        StaticInspector(ProcessLiveness.ABSENT),
        StaticAuthorizer(),
    )

    result = service.recover(lease.lease_id, "confirmed orphaned process tree", {"session": "opaque"})

    assert result.status is ProcessLiveness.ABSENT
    assert result.action == "released"
    assert result.audit_reference
    assert allocator.active_leases() == ()
    assert allocator.quarantined_leases() == ()
    event = next(
        record for record in allocator._journal.read_all()
        if record["event_type"] == "LEASE_FORCE_RELEASED"
    )
    assert event["record_hash"] == result.audit_reference
    assert event["operator"]["subject"] == "operator:alice"
    assert event["operator"]["authentication_method"] == "test-host-sso"
    assert event["operator"]["authorization_reference"] == "authz-decision-123"
    assert event["permission"] == FORCE_RELEASE_PERMISSION
    assert event["reason"] == "confirmed orphaned process tree"
    assert event["evidence"]["process_identity"] == identity.to_dict()

    restarted = DurableResourceAllocator(tmp_path, capacity(), pool_id="success")
    assert restarted.active_leases() == ()
    assert restarted.verify()[0] >= 5


def test_stale_operator_authentication_is_rejected_before_inspection(tmp_path):
    allocator, lease, _identity = quarantined_worker(tmp_path, pool_id="stale-auth")
    stale = StaticAuthorizer(authenticated_at=datetime.now(UTC) - timedelta(hours=1))
    inspector = StaticInspector(ProcessLiveness.ABSENT)
    service = service_for(allocator, inspector, stale)

    with pytest.raises(OperatorAuthorizationError, match="stale"):
        service.recover(lease.lease_id, "re-authentication required", object())

    assert inspector.calls == 0
    assert allocator.active_leases() == (lease,)


def test_audit_append_failure_keeps_quarantine_and_capacity_charged(tmp_path, monkeypatch):
    allocator, lease, _identity = quarantined_worker(tmp_path, pool_id="audit-write-failure")
    service = service_for(
        allocator,
        StaticInspector(ProcessLiveness.ABSENT),
        StaticAuthorizer(),
    )

    def fail_append(_callback):
        raise OSError("simulated durable journal failure")

    monkeypatch.setattr(allocator._journal, "append_transaction", fail_append)
    with pytest.raises(OSError, match="simulated"):
        service.recover(lease.lease_id, "audit write failure injection", object())
    monkeypatch.undo()

    assert allocator.quarantined_leases()[0][0] == lease
    assert allocator.active_leases() == (lease,)


def test_concurrent_operator_recovery_appends_at_most_one_force_release(tmp_path):
    allocator, lease, _identity = quarantined_worker(tmp_path, pool_id="concurrent-recovery")
    inspector = StaticInspector(ProcessLiveness.ABSENT)
    service = service_for(allocator, inspector, StaticAuthorizer())

    def recover(_index):
        return service.recover(lease.lease_id, "concurrent operator recovery", object())

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(recover, range(8)))

    assert sum(item.action == "released" for item in outcomes) == 1
    assert sum(item.action in {"already_resolved", "not_found"} for item in outcomes) == 7
    events = [
        record for record in allocator._journal.read_all()
        if record["event_type"] == "LEASE_FORCE_RELEASED"
    ]
    assert len(events) == 1


@pytest.mark.skipif(sys.platform != "linux", reason="Linux live worker recovery E2E")
def test_live_linux_worker_exit_is_verified_before_durable_operator_release(tmp_path):
    from universal_platform.runtime.process_identity import capture_process_identity
    from universal_platform.runtime.process_reconciliation import (
        ProcessIdentityInspector,
    )

    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        identity = capture_process_identity(
            process,
            worker_id="live-linux-worker",
            host_instance_id="live-linux-host",
        )
        allocator = DurableResourceAllocator(
            tmp_path, capacity(), pool_id="live-linux-operator-recovery"
        )
        lease = allocator.allocate_worker(
            "runtime",
            (ResourceMetric("cpu.cores", 1, "cores"),),
            host_instance_id=identity.host_instance_id,
            worker_id=identity.worker_id,
        )
        lease = allocator.bind_process_identity(lease.lease_id, identity)
        allocator.quarantine(lease.lease_id, "live worker exit awaits operator reconciliation")

        inspector = ProcessIdentityInspector()
        assert inspector.inspect(identity).status is ProcessLiveness.PRESENT
        process.terminate()
        process.wait(timeout=10)
        evidence = inspector.inspect(identity)
        assert evidence.status in {ProcessLiveness.ABSENT, ProcessLiveness.UNKNOWN}

        result = service_for(
            allocator, inspector, StaticAuthorizer()
        ).recover(lease.lease_id, "verified live Linux worker process-group exit", object())

        restarted = DurableResourceAllocator(
            tmp_path, capacity(), pool_id="live-linux-operator-recovery"
        )
        if evidence.status is ProcessLiveness.ABSENT:
            assert result.status is ProcessLiveness.ABSENT
            assert result.action == "released"
            assert result.audit_reference
            assert allocator.active_leases() == ()
            assert allocator.quarantined_leases() == ()
            assert restarted.active_leases() == ()
            assert restarted.quarantined_leases() == ()
            assert any(
                record["event_type"] == "LEASE_FORCE_RELEASED"
                and record["record_hash"] == result.audit_reference
                for record in restarted._journal.read_all()
            )
        else:
            # Restricted procfs visibility is not proof of process absence.
            # Recovery must retain the lease across restart rather than guess.
            assert result.status is ProcessLiveness.UNKNOWN
            assert result.action == "retained_quarantine"
            assert result.audit_reference is None
            assert allocator.active_leases() == (lease,)
            assert [item[0].lease_id for item in allocator.quarantined_leases()] == [lease.lease_id]
            assert restarted.active_leases() == (lease,)
            assert [item[0].lease_id for item in restarted.quarantined_leases()] == [lease.lease_id]
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)


@pytest.mark.skipif(os.name != "nt", reason="Windows live Job Object recovery E2E")
def test_live_windows_worker_job_exit_is_verified_before_durable_operator_release(tmp_path):
    from universal_platform.runtime.process_identity import capture_process_identity
    from universal_platform.runtime.process_reconciliation import (
        ProcessIdentityInspector,
    )
    from universal_platform.runtime.windows_job import WindowsJob

    job = WindowsJob()
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | 0x00000004,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        job.assign_suspended(process)
        identity = capture_process_identity(
            process,
            worker_id="live-windows-worker",
            host_instance_id="live-windows-host",
            job_object_id=job.object_id,
        )
        allocator = DurableResourceAllocator(
            tmp_path, capacity(), pool_id="live-windows-operator-recovery"
        )
        lease = allocator.allocate_worker(
            "runtime",
            (ResourceMetric("cpu.cores", 1, "cores"),),
            host_instance_id=identity.host_instance_id,
            worker_id=identity.worker_id,
        )
        lease = allocator.bind_process_identity(lease.lease_id, identity)
        allocator.quarantine(lease.lease_id, "live worker Job Object exit awaits reconciliation")

        inspector = ProcessIdentityInspector()
        assert inspector.inspect(identity).status is ProcessLiveness.PRESENT
        job.terminate()
        process.wait(timeout=10)
        assert inspector.inspect(identity).status is ProcessLiveness.ABSENT

        result = service_for(
            allocator, inspector, StaticAuthorizer()
        ).recover(lease.lease_id, "verified live Windows Job Object exit", object())

        assert result.status is ProcessLiveness.ABSENT
        assert result.action == "released"
        assert result.audit_reference
        assert allocator.active_leases() == ()
        assert allocator.quarantined_leases() == ()
        restarted = DurableResourceAllocator(
            tmp_path, capacity(), pool_id="live-windows-operator-recovery"
        )
        assert restarted.active_leases() == ()
        assert restarted.quarantined_leases() == ()
        assert any(
            record["event_type"] == "LEASE_FORCE_RELEASED"
            and record["record_hash"] == result.audit_reference
            for record in restarted._journal.read_all()
        )
    finally:
        if process.poll() is None:
            job.terminate()
            process.wait(timeout=10)
        job.close()

@pytest.mark.parametrize(
    ("stale_proof", "expected_error"),
    [
        ("authentication", "authentication expired before durable commit"),
        ("evidence", "liveness evidence became stale before durable commit"),
    ],
)
def test_recovery_revalidates_time_sensitive_proof_after_journal_lock_wait(
    tmp_path, monkeypatch, stale_proof, expected_error
):
    allocator, lease, _identity = quarantined_worker(
        tmp_path, pool_id=f"commit-time-{stale_proof}"
    )
    authorizer = StaticAuthorizer()
    inspector = StaticInspector(ProcessLiveness.ABSENT)
    service = OperatorRecoveryService(
        allocator,
        inspector,
        authorizer,
        max_evidence_age=timedelta(
            milliseconds=20 if stale_proof == "evidence" else 10_000
        ),
        max_authentication_age=timedelta(
            milliseconds=20 if stale_proof == "authentication" else 10_000
        ),
    )
    append_transaction = allocator._journal.append_transaction

    def delayed_append(callback):
        # Simulate waiting behind another process holding the durable journal lock.
        time.sleep(0.05)
        return append_transaction(callback)

    monkeypatch.setattr(allocator._journal, "append_transaction", delayed_append)
    with pytest.raises(ValueError, match=expected_error):
        service.recover(
            lease.lease_id,
            "proof must still be fresh when durable release commits",
            {"session": "opaque"},
        )

    monkeypatch.undo()
    assert allocator.quarantined_leases()[0][0] == lease
    assert allocator.active_leases() == (lease,)
    assert not any(
        record["event_type"] == "LEASE_FORCE_RELEASED"
        for record in allocator._journal.read_all()
    )
