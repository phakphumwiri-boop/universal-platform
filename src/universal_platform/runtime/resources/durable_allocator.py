"""Journal-backed resource reservations with cross-process admission serialization."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from math import isfinite
from pathlib import Path
from uuid import uuid4

from ..evidence.atomic_snapshot import AtomicSnapshotStore, SnapshotReference
from ..evidence.jsonl_journal import JsonlHashChainJournal
from ..evidence.segmented_jsonl_journal import SegmentedJsonlHashChainJournal
from ..process_identity import ProcessIdentity
from ..process_reconciliation import (
    ProcessLiveness,
    ProcessLivenessEvidence,
    WorkerReconciliationResult,
)
from .models import ResourceMetric


@dataclass(frozen=True, slots=True)
class DurableResourceLease:
    lease_id: str
    owner_id: str
    allocations: tuple[ResourceMetric, ...]
    acquired_at: datetime
    expires_at: datetime | None
    lease_kind: str = "ordinary"
    host_instance_id: str | None = None
    worker_id: str | None = None
    process_identity: ProcessIdentity | None = None

    def __post_init__(self) -> None:
        if not self.lease_id.strip() or not self.owner_id.strip():
            raise ValueError("lease_id and owner_id must be non-empty")
        if self.acquired_at.tzinfo is None or self.acquired_at.utcoffset() is None:
            raise ValueError("lease timestamps must be timezone-aware")
        if self.expires_at is not None:
            if self.expires_at.tzinfo is None or self.expires_at.utcoffset() is None:
                raise ValueError("lease timestamps must be timezone-aware")
            if self.expires_at <= self.acquired_at:
                raise ValueError("lease expiry must follow acquisition")
        if self.lease_kind not in {"ordinary", "supervised_worker"}:
            raise ValueError("unsupported lease_kind")
        if self.lease_kind == "supervised_worker":
            if self.expires_at is not None:
                raise ValueError("supervised worker leases must not expire by TTL")
            if not self.host_instance_id or not self.worker_id:
                raise ValueError("supervised worker leases require host_instance_id and worker_id")
        if self.process_identity is not None:
            if self.lease_kind != "supervised_worker":
                raise ValueError("process identity is only valid for supervised worker leases")
            if not isinstance(self.process_identity, ProcessIdentity):
                raise ValueError("process_identity must be a ProcessIdentity")
            if (
                self.process_identity.host_instance_id != self.host_instance_id
                or self.process_identity.worker_id != self.worker_id
            ):
                raise ValueError("process identity does not match the supervised worker lease")
        names = [item.name for item in self.allocations]
        if len(names) != len(set(names)):
            raise ValueError("lease allocation metric names must be unique")


class DurableResourceAllocator:
    """Durable quota pool; all admissions replay and append under one shared lock.

    The journal's hash chain protects against accidental corruption. It is not
    an authenticated trust anchor against a privileged actor who can rewrite
    the journal and recompute the chain.
    """

    _SCHEMA_VERSION = 1

    def __init__(
        self,
        root: str | Path,
        capacity: Iterable[ResourceMetric],
        *,
        pool_id: str = "local",
        max_record_bytes: int = 65_536,
        max_store_bytes: int = 16_777_216,
        segmented_journal: bool = False,
        max_journal_segments: int = 32,
    ) -> None:
        if not isinstance(pool_id, str) or not pool_id.strip():
            raise ValueError("pool_id must be non-empty")
        items = tuple(capacity)
        if not items:
            raise ValueError("at least one capacity metric is required")
        if len({item.name for item in items}) != len(items):
            raise ValueError("capacity metric names must be unique")
        self.pool_id = pool_id
        self._capacity = {item.name: item for item in items}
        canonical = [item.to_dict() for item in sorted(items, key=lambda metric: metric.name)]
        self._capacity_fingerprint = hashlib.sha256(
            json.dumps(canonical, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        ).hexdigest()
        filename = f"worker-leases-{hashlib.sha256(pool_id.encode('utf-8')).hexdigest()[:20]}.jsonl"
        if not isinstance(segmented_journal, bool):
            raise TypeError("segmented_journal must be a boolean")
        single_file_path = Path(root) / filename
        segmented_manifest_path = Path(root) / f"{filename.removesuffix('.jsonl')}.segments.json"
        if segmented_journal:
            if single_file_path.exists() or single_file_path.is_symlink():
                raise ValueError(
                    "single-file journal exists; explicit migration is required before enabling segmented mode"
                )
            self._journal = SegmentedJsonlHashChainJournal(
                root,
                filename_prefix=filename.removesuffix(".jsonl"),
                max_record_bytes=max_record_bytes,
                max_segment_bytes=max_store_bytes,
                max_segments=max_journal_segments,
            )
        else:
            if segmented_manifest_path.exists() or segmented_manifest_path.is_symlink():
                raise ValueError(
                    "segmented journal exists; segmented_journal=True is required to reopen it"
                )
            self._journal = JsonlHashChainJournal(
                root,
                filename=filename,
                max_record_bytes=max_record_bytes,
                max_store_bytes=max_store_bytes,
            )
        self._snapshot_store = AtomicSnapshotStore(root)

        def initialize(records):
            if not records:
                return (self._event("POOL_INITIALIZED", {
                    "capacity": canonical,
                    "capacity_fingerprint": self._capacity_fingerprint,
                }),)
            self._validate_pool(records)
            return ()

        self._journal.append_transaction(initialize)
        records = self._journal.read_all()
        self._validate_pool(records)
        state, _quarantined = self._replay(records)
        self._startup_reconciliation_required = any(
            lease.lease_kind == "supervised_worker" for lease in state.values()
        )

    @property
    def startup_reconciliation_required(self) -> bool:
        return self._startup_reconciliation_required

    @property
    def is_ready(self) -> bool:
        return not self._startup_reconciliation_required

    def _ensure_ready(self) -> None:
        if self._startup_reconciliation_required:
            raise RuntimeError(
                "durable worker lease startup reconciliation is required before new admissions"
            )

    def allocate(
        self,
        owner_id: str,
        requested: Iterable[ResourceMetric],
        *,
        ttl_seconds: float | None = 60.0,
        now: datetime | None = None,
        lease_kind: str = "ordinary",
        host_instance_id: str | None = None,
        worker_id: str | None = None,
    ) -> DurableResourceLease:
        self._ensure_ready()
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner_id must be non-empty")
        if ttl_seconds is not None and (
            isinstance(ttl_seconds, bool)
            or not isinstance(ttl_seconds, (int, float))
            or not isfinite(ttl_seconds)
            or ttl_seconds <= 0
        ):
            raise ValueError("ttl_seconds must be finite and positive, or None")
        if lease_kind not in {"ordinary", "supervised_worker"}:
            raise ValueError("unsupported lease_kind")
        if lease_kind == "supervised_worker":
            if ttl_seconds is not None:
                raise ValueError("supervised worker leases must use ttl_seconds=None")
            if not host_instance_id or not worker_id:
                raise ValueError("supervised worker leases require host_instance_id and worker_id")
        elif host_instance_id is not None or worker_id is not None:
            raise ValueError("worker identity fields are only valid for supervised worker leases")
        captured = now or datetime.now(UTC)
        if captured.tzinfo is None or captured.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        amounts = tuple(requested)
        if not amounts and lease_kind != "supervised_worker":
            raise ValueError("ordinary leases require at least one resource amount")
        if len({item.name for item in amounts}) != len(amounts):
            raise ValueError("requested metric names must be unique")
        for item in amounts:
            available = self._capacity.get(item.name)
            if available is None:
                raise ValueError(f"unknown capacity metric: {item.name}")
            if item.unit != available.unit:
                raise ValueError(f"unit mismatch for capacity metric: {item.name}")

        lease_id = uuid4().hex
        lease = DurableResourceLease(
            lease_id=lease_id,
            owner_id=owner_id,
            allocations=amounts,
            acquired_at=captured,
            expires_at=(captured + timedelta(seconds=float(ttl_seconds)) if ttl_seconds is not None else None),
            lease_kind=lease_kind,
            host_instance_id=host_instance_id,
            worker_id=worker_id,
        )
        result: dict[str, object] = {}

        def reserve(records):
            self._validate_pool(records)
            state, quarantined = self._replay(records)
            events = self._expiry_events(state, quarantined, captured)
            for event in events:
                self._apply_event(state, quarantined, event)
            used = {name: 0.0 for name in self._capacity}
            for active in state.values():
                for metric in active.allocations:
                    used[metric.name] += metric.value
            for metric in amounts:
                if used[metric.name] + metric.value > self._capacity[metric.name].value:
                    raise RuntimeError(f"resource capacity exceeded: {metric.name}")
            events.append(self._event("LEASE_ACQUIRED", self._lease_payload(lease)))
            result["lease"] = lease
            return tuple(events)

        self._journal.append_transaction(reserve)
        return result["lease"]  # type: ignore[return-value]

    def allocate_worker(
        self,
        owner_id: str,
        requested: Iterable[ResourceMetric],
        *,
        host_instance_id: str,
        worker_id: str,
        now: datetime | None = None,
    ) -> DurableResourceLease:
        """Persist a non-expiring supervised-worker lease with its reserved identity."""
        return self.allocate(
            owner_id,
            requested,
            ttl_seconds=None,
            now=now,
            lease_kind="supervised_worker",
            host_instance_id=host_instance_id,
            worker_id=worker_id,
        )

    def bind_process_identity(
        self,
        lease_id: str,
        identity: ProcessIdentity,
    ) -> DurableResourceLease:
        """Durably bind an OS identity to its matching, non-expiring worker lease.

        Repeating the exact same binding is idempotent. A different identity,
        mismatched worker/host, unknown lease, ordinary lease, or quarantined
        lease is rejected without changing the journal.
        """
        if not isinstance(lease_id, str) or not lease_id.strip():
            raise ValueError("lease_id must be a non-empty string")
        if not isinstance(identity, ProcessIdentity):
            raise TypeError("identity must be a ProcessIdentity")
        result: dict[str, DurableResourceLease] = {}

        def bind(records):
            self._validate_pool(records)
            state, quarantined = self._replay(records)
            lease = state.get(lease_id)
            if lease is None:
                raise ValueError("cannot bind process identity to an unknown lease")
            if lease.lease_kind != "supervised_worker":
                raise ValueError("process identity requires a supervised worker lease")
            if lease_id in quarantined:
                raise RuntimeError("cannot bind process identity to a quarantined lease")
            if (
                identity.host_instance_id != lease.host_instance_id
                or identity.worker_id != lease.worker_id
            ):
                raise ValueError("process identity does not match the lease host and worker")
            if lease.process_identity is not None:
                if lease.process_identity != identity:
                    raise RuntimeError("lease is already bound to a different process identity")
                result["lease"] = lease
                return ()
            bound = replace(lease, process_identity=identity)
            result["lease"] = bound
            return (self._event("LEASE_PROCESS_BOUND", {
                "lease_id": lease_id,
                "process_identity": identity.to_dict(),
            }),)

        self._journal.append_transaction(bind)
        return result["lease"]

    def reconcile_startup(
        self,
        inspector,
        *,
        current_host_instance_id: str,
        max_evidence_age: timedelta = timedelta(seconds=30),
        allowed_clock_skew: timedelta = timedelta(seconds=2),
        clock: Callable[[], datetime] | None = None,
    ) -> tuple[WorkerReconciliationResult, ...]:
        """Reconcile non-terminal worker leases before admitting new work.

        ABSENT identities receive a durable recovered-release event only when
        their identity-bound evidence is fresh and not future-dated. PRESENT
        identities from this same host instance remain charged. PRESENT workers
        from another host and all UNKNOWN identities are quarantined. Existing
        quarantine is never cleared by startup reconciliation.
        """
        if not callable(getattr(inspector, "inspect", None)):
            raise TypeError("inspector must provide a callable inspect(identity) method")
        if (
            not isinstance(current_host_instance_id, str)
            or not current_host_instance_id.strip()
            or "\x00" in current_host_instance_id
        ):
            raise ValueError("current_host_instance_id must be a non-empty NUL-free string")
        if not isinstance(max_evidence_age, timedelta) or max_evidence_age <= timedelta(0):
            raise ValueError("max_evidence_age must be a positive timedelta")
        if not isinstance(allowed_clock_skew, timedelta) or allowed_clock_skew < timedelta(0):
            raise ValueError("allowed_clock_skew must be a non-negative timedelta")
        if clock is not None and not callable(clock):
            raise TypeError("clock must be a trusted callable returning a timezone-aware datetime")
        trusted_clock = clock if clock is not None else lambda: datetime.now(UTC)
        outcomes: list[WorkerReconciliationResult] = []

        def reconcile(records):
            self._validate_pool(records)
            state, quarantined = self._replay(records)
            events = []
            pending_releases: list[tuple[str, ProcessLivenessEvidence]] = []
            for lease_id, lease in sorted(state.items()):
                if lease.lease_kind != "supervised_worker":
                    continue
                evidence: ProcessLivenessEvidence | None = None
                if lease.process_identity is None:
                    status = ProcessLiveness.UNKNOWN
                    reason = "worker lease has no recorded OS process identity"
                else:
                    try:
                        candidate = inspector.inspect(lease.process_identity)
                        if (
                            isinstance(candidate, ProcessLivenessEvidence)
                            and candidate.identity == lease.process_identity
                        ):
                            evidence = candidate
                            status = candidate.status
                            reason = candidate.reason
                            observed_at = candidate.observed_at.astimezone(UTC)
                            current_time = trusted_clock()
                            if (
                                not isinstance(current_time, datetime)
                                or current_time.tzinfo is None
                                or current_time.utcoffset() is None
                            ):
                                raise ValueError("trusted clock must return a timezone-aware datetime")
                            age = current_time.astimezone(UTC) - observed_at
                            if age < -allowed_clock_skew or age > max_evidence_age:
                                status = ProcessLiveness.UNKNOWN
                                reason = "process liveness evidence is stale or from the future"
                        else:
                            status = ProcessLiveness.UNKNOWN
                            reason = "process inspector returned invalid or mismatched evidence"
                    except Exception as error:  # noqa: BLE001 - unknown liveness must fail closed
                        status = ProcessLiveness.UNKNOWN
                        reason = f"process liveness inspection failed ({error.__class__.__name__})"

                if lease_id in quarantined:
                    outcomes.append(WorkerReconciliationResult(
                        lease_id, status, "retained_quarantine", reason, evidence
                    ))
                    continue
                if status is ProcessLiveness.ABSENT and evidence is not None:
                    pending_releases.append((lease_id, evidence))
                    outcomes.append(WorkerReconciliationResult(
                        lease_id, status, "released", reason, evidence
                    ))
                elif status is ProcessLiveness.PRESENT and lease.host_instance_id == current_host_instance_id:
                    outcomes.append(WorkerReconciliationResult(
                        lease_id, status, "retained", reason, evidence
                    ))
                else:
                    quarantine_reason = (
                        "startup reconciliation: worker is PRESENT but belongs to another host instance; "
                        "automatic adoption is disabled"
                        if status is ProcessLiveness.PRESENT
                        else f"startup reconciliation: {reason or 'process liveness is UNKNOWN'}"
                    )
                    events.append(self._event("LEASE_QUARANTINED", {
                        "lease_id": lease_id,
                        "reason": quarantine_reason,
                    }))
                    outcomes.append(WorkerReconciliationResult(
                        lease_id, status, "quarantined", quarantine_reason, evidence
                    ))
            if pending_releases:
                commit_time = trusted_clock()
                if (
                    not isinstance(commit_time, datetime)
                    or commit_time.tzinfo is None
                    or commit_time.utcoffset() is None
                ):
                    raise ValueError("trusted clock must return a timezone-aware datetime")
                committed_at = commit_time.astimezone(UTC)
                for lease_id, evidence in pending_releases:
                    age = committed_at - evidence.observed_at.astimezone(UTC)
                    if age < -allowed_clock_skew or age > max_evidence_age:
                        quarantine_reason = (
                            "startup reconciliation: process liveness evidence became stale "
                            "or future-dated before durable commit"
                        )
                        events.append(self._event("LEASE_QUARANTINED", {
                            "lease_id": lease_id,
                            "reason": quarantine_reason,
                        }))
                        for index, outcome in enumerate(outcomes):
                            if outcome.lease_id == lease_id:
                                outcomes[index] = WorkerReconciliationResult(
                                    lease_id,
                                    ProcessLiveness.UNKNOWN,
                                    "quarantined",
                                    quarantine_reason,
                                    evidence,
                                )
                                break
                    else:
                        events.append(self._event("LEASE_RECOVERED_RELEASED", {
                            "lease_id": lease_id,
                            "evidence": evidence.to_dict(),
                        }))
            return tuple(events)

        self._journal.append_transaction(reconcile)
        self._startup_reconciliation_required = False
        return tuple(outcomes)

    def quarantine(self, lease_id: str, reason: str) -> bool:
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("quarantine reason must be a non-empty string")
        result = {"changed": False}

        def update(records):
            self._validate_pool(records)
            state, quarantined = self._replay(records)
            if lease_id not in state:
                return ()
            if lease_id in quarantined:
                if quarantined[lease_id] != reason.strip():
                    raise RuntimeError("lease is already quarantined with a different reason")
                return ()
            result["changed"] = True
            return (self._event("LEASE_QUARANTINED", {
                "lease_id": lease_id,
                "reason": reason.strip(),
            }),)

        self._journal.append_transaction(update)
        return bool(result["changed"])

    def release(self, lease_id: str) -> bool:
        self._ensure_ready()
        result = {"changed": False}

        def update(records):
            self._validate_pool(records)
            state, quarantined = self._replay(records)
            if lease_id not in state:
                return ()
            if lease_id in quarantined:
                raise RuntimeError("quarantined lease requires audited operator recovery")
            result["changed"] = True
            return (self._event("LEASE_RELEASED", {
                "lease_id": lease_id,
                "reason": "confirmed_release",
            }),)

        self._journal.append_transaction(update)
        return bool(result["changed"])

    def _force_release_quarantined(
        self,
        lease_id: str,
        *,
        operator_subject: str,
        authentication_method: str,
        authenticated_at: datetime,
        authorization_reference: str,
        permission: str,
        reason: str,
        evidence: ProcessLivenessEvidence,
        audit_event_id: str,
        max_evidence_age_seconds: float,
        max_authentication_age_seconds: float,
        allowed_clock_skew_seconds: float,
    ) -> str | None:
        """Append an audited operator force-release event and return its chain hash.

        This private persistence primitive is called only after the host-injected
        authorization port and fresh liveness checks have succeeded. The journal
        transaction rechecks quarantine and process identity while holding the
        cross-process lock, so concurrent recovery attempts cannot double-release.
        """
        text_fields = (
            ("lease_id", lease_id),
            ("operator_subject", operator_subject),
            ("authentication_method", authentication_method),
            ("authorization_reference", authorization_reference),
            ("permission", permission),
            ("reason", reason),
            ("audit_event_id", audit_event_id),
        )
        for name, value in text_fields:
            if not isinstance(value, str) or not value.strip() or "\x00" in value:
                raise ValueError(f"{name} must be a non-empty NUL-free string")
        if permission != "runtime.worker.force_release":
            raise ValueError("operator force-release permission is invalid")
        for name, value, allow_zero in (
            ("max_evidence_age_seconds", max_evidence_age_seconds, False),
            ("max_authentication_age_seconds", max_authentication_age_seconds, False),
            ("allowed_clock_skew_seconds", allowed_clock_skew_seconds, True),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not isfinite(value)
                or value < 0
                or (not allow_zero and value == 0)
            ):
                raise ValueError(f"{name} must be finite and {'non-negative' if allow_zero else 'positive'}")
        if not isinstance(authenticated_at, datetime) or (
            authenticated_at.tzinfo is None or authenticated_at.utcoffset() is None
        ):
            raise ValueError("authenticated_at must be timezone-aware")
        if not isinstance(evidence, ProcessLivenessEvidence):
            raise TypeError("evidence must be ProcessLivenessEvidence")
        if evidence.status is not ProcessLiveness.ABSENT:
            raise ValueError("operator force release requires ABSENT liveness evidence")
        def update(records):
            self._validate_pool(records)
            state, quarantined = self._replay(records)
            lease = state.get(lease_id)
            if lease is None or lease_id not in quarantined:
                return ()
            if lease.lease_kind != "supervised_worker" or lease.process_identity is None:
                raise RuntimeError("operator force release requires a bound supervised worker lease")
            if evidence.identity != lease.process_identity:
                raise ValueError("operator force-release evidence does not match the recorded process identity")

            # Revalidate time-sensitive authorization and liveness evidence inside
            # the journal transaction. The service-level check may have happened
            # before waiting for this cross-process lock; stale proof must never
            # become releasable merely because the transaction was delayed.
            committed_at = datetime.now(UTC)
            authenticated_utc = authenticated_at.astimezone(UTC)
            evidence_observed_at = evidence.observed_at.astimezone(UTC)
            allowed_skew = timedelta(seconds=allowed_clock_skew_seconds)
            if authenticated_utc > committed_at + allowed_skew:
                raise ValueError("operator authentication became future-dated before durable commit")
            if committed_at - authenticated_utc > timedelta(
                seconds=max_authentication_age_seconds
            ):
                raise ValueError("operator authentication expired before durable commit")
            if evidence_observed_at > committed_at + allowed_skew:
                raise ValueError("process liveness evidence became future-dated before durable commit")
            if committed_at - evidence_observed_at > timedelta(
                seconds=max_evidence_age_seconds
            ):
                raise ValueError("process liveness evidence became stale before durable commit")

            event = self._event("LEASE_FORCE_RELEASED", {
                "lease_id": lease_id,
                "operator": {
                    "subject": operator_subject,
                    "authentication_method": authentication_method,
                    "authenticated_at": authenticated_at.astimezone(UTC).isoformat(),
                    "authorization_reference": authorization_reference,
                },
                "permission": permission,
                "reason": reason.strip(),
                "evidence": evidence.to_dict(),
                "audit_event_id": audit_event_id,
                "max_evidence_age_seconds": float(max_evidence_age_seconds),
                "max_authentication_age_seconds": float(max_authentication_age_seconds),
                "allowed_clock_skew_seconds": float(allowed_clock_skew_seconds),
            })
            return (event,)

        appended = self._journal.append_transaction(update)
        if not appended:
            return None
        audit_reference = appended[0].get("record_hash")
        if not isinstance(audit_reference, str) or not audit_reference:
            raise RuntimeError("durable operator audit event has no chain reference")
        return audit_reference

    def active_leases(self, *, now: datetime | None = None) -> tuple[DurableResourceLease, ...]:
        captured = now or datetime.now(UTC)
        if captured.tzinfo is None or captured.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        result: dict[str, tuple[DurableResourceLease, ...]] = {}

        def expire(records):
            self._validate_pool(records)
            state, quarantined = self._replay(records)
            events = self._expiry_events(state, quarantined, captured)
            for event in events:
                self._apply_event(state, quarantined, event)
            result["leases"] = tuple(state[key] for key in sorted(state))
            return tuple(events)

        self._journal.append_transaction(expire)
        return result["leases"]

    def quarantined_leases(self) -> tuple[tuple[DurableResourceLease, str], ...]:
        records = self._journal.read_all()
        self._validate_pool(records)
        state, quarantined = self._replay(records)
        return tuple((state[key], quarantined[key]) for key in sorted(quarantined) if key in state)

    def capacity(self) -> tuple[ResourceMetric, ...]:
        """Return the immutable host-configured pool capacity."""
        return tuple(self._capacity[key] for key in sorted(self._capacity))

    def available(self, *, now: datetime | None = None) -> tuple[ResourceMetric, ...]:
        leases = self.active_leases(now=now)
        used = {name: 0.0 for name in self._capacity}
        for lease in leases:
            for metric in lease.allocations:
                used[metric.name] += metric.value
        return tuple(
            ResourceMetric(name, max(0.0, metric.value - used[name]), metric.unit)
            for name, metric in sorted(self._capacity.items())
        )

    def verify(self) -> tuple[int, int, str]:
        records = self._journal.read_all()
        self._validate_pool(records)
        self._replay(records)
        return self._journal.verify()

    def rotate_journal(self) -> dict[str, object]:
        """Persist a checkpoint, then rotate the active segment.

        Sealed segments are retained and verified. This does not compact or
        delete history; enable segmented_journal when constructing the allocator.
        """
        if not isinstance(self._journal, SegmentedJsonlHashChainJournal):
            raise TypeError("journal segment rotation requires segmented_journal=True")
        checkpoint = self.checkpoint()
        rotation = self._journal.rotate(checkpoint_event=checkpoint)
        return {"checkpoint": checkpoint, **rotation}

    def checkpoint(self) -> dict[str, object]:
        """Append a verifiable snapshot of active and quarantined lease state.

        This is a state-checkpoint event, not compaction: all prior history is
        retained and replay still verifies the complete hash chain.
        """
        result: dict[str, object] = {}

        def create(records):
            self._validate_pool(records)
            if not records:
                raise ValueError("durable resource pool has no initialization event")
            state, quarantined = self._replay(records)
            previous = records[-1]
            # Quarantined leases remain allocated, but are represented only in
            # the quarantine collection so the checkpoint sets are disjoint.
            active_leases = [
                self._lease_payload(state[key])
                for key in sorted(state)
                if key not in quarantined
            ]
            quarantined_leases = [
                {"lease_id": key, "reason": quarantined[key]}
                for key in sorted(quarantined)
            ]
            snapshot = {
                "pool_id": self.pool_id,
                "schema_version": self._SCHEMA_VERSION,
                "capacity": [item.to_dict() for item in self.capacity()],
                "capacity_fingerprint": self._capacity_fingerprint,
                "covered_sequence": previous["sequence"],
                "covered_head_hash": previous["record_hash"],
                "active_leases": active_leases,
                "quarantined_leases": quarantined_leases,
                "snapshot_created_at": datetime.now(UTC).isoformat(),
            }
            reference = self._snapshot_store.write(snapshot)
            event = self._event("LEASE_STATE_CHECKPOINT", {
                **snapshot,
                "snapshot_filename": reference.filename,
                "snapshot_sha256": reference.sha256,
            })
            result["event"] = event
            return (event,)

        appended = self._journal.append_transaction(create)
        if len(appended) != 1:
            raise RuntimeError("durable state checkpoint was not appended")
        return appended[0]


    def _event(self, event_type: str, payload: dict[str, object]) -> dict[str, object]:
        return {
            "schema_version": self._SCHEMA_VERSION,
            "pool_id": self.pool_id,
            "event_id": uuid4().hex,
            "event_type": event_type,
            "occurred_at": datetime.now(UTC).isoformat(),
            **payload,
        }

    @staticmethod
    def _lease_payload(lease: DurableResourceLease) -> dict[str, object]:
        return {
            "lease_id": lease.lease_id,
            "owner_id": lease.owner_id,
            "allocations": [item.to_dict() for item in lease.allocations],
            "acquired_at": lease.acquired_at.isoformat(),
            "expires_at": lease.expires_at.isoformat() if lease.expires_at else None,
            "lease_kind": lease.lease_kind,
            "host_instance_id": lease.host_instance_id,
            "worker_id": lease.worker_id,
            "process_identity": (
                lease.process_identity.to_dict() if lease.process_identity is not None else None
            ),
        }

    def _validate_pool(self, records) -> None:
        if not records:
            raise ValueError("durable resource pool has no initialization event")
        first = records[0]
        if first.get("event_type") != "POOL_INITIALIZED":
            raise ValueError("durable resource pool must begin with POOL_INITIALIZED")
        if first.get("schema_version") != self._SCHEMA_VERSION or first.get("pool_id") != self.pool_id:
            raise ValueError("durable resource pool identity or schema mismatch")
        if first.get("capacity_fingerprint") != self._capacity_fingerprint:
            raise ValueError("durable resource pool capacity configuration mismatch")
        for record in records:
            if record.get("schema_version") != self._SCHEMA_VERSION or record.get("pool_id") != self.pool_id:
                raise ValueError("durable resource journal contains an incompatible event")

    def _replay(self, records):
        state: dict[str, DurableResourceLease] = {}
        quarantined: dict[str, str] = {}
        expected_segment_number = 2
        for index, record in enumerate(records[1:], start=1):
            event_type = record.get("event_type")
            lease_id = record.get("lease_id")
            if event_type == "SEGMENT_STARTED":
                previous = records[index - 1]
                segment_number = record.get("segment_number")
                if (
                    isinstance(segment_number, bool)
                    or not isinstance(segment_number, int)
                    or segment_number != expected_segment_number
                    or record.get("prior_sequence") != previous.get("sequence")
                    or record.get("prior_head_hash") != previous.get("record_hash")
                    or record.get("schema_version") != self._SCHEMA_VERSION
                    or record.get("pool_id") != self.pool_id
                ):
                    raise ValueError("durable journal segment start anchor is invalid")
                checkpoint_hash = record.get("checkpoint_event_hash")
                if checkpoint_hash is not None:
                    checkpoint = next(
                        (
                            item for item in reversed(records[:index])
                            if item.get("record_hash") == checkpoint_hash
                        ),
                        None,
                    )
                    if (
                        checkpoint is None
                        or checkpoint.get("event_type") != "LEASE_STATE_CHECKPOINT"
                        or checkpoint.get("snapshot_filename") != record.get("checkpoint_filename")
                        or checkpoint.get("snapshot_sha256") != record.get("checkpoint_sha256")
                        or checkpoint.get("covered_sequence") != record.get("checkpoint_covered_sequence")
                        or checkpoint.get("covered_head_hash") != record.get("checkpoint_covered_head_hash")
                    ):
                        raise ValueError("durable journal segment checkpoint reference is invalid")
                expected_segment_number += 1
            elif event_type == "LEASE_ACQUIRED":
                lease = self._lease_from_payload(record)
                if lease.lease_id in state:
                    raise ValueError("durable journal repeats an active lease ID")
                state[lease.lease_id] = lease
            elif event_type == "LEASE_PROCESS_BOUND":
                if not isinstance(lease_id, str) or lease_id not in state:
                    raise ValueError("durable journal binds an unknown lease identity")
                lease = state[lease_id]
                if lease.lease_kind != "supervised_worker" or lease.process_identity is not None:
                    raise ValueError("durable journal contains an invalid process identity binding")
                if lease_id in quarantined:
                    raise ValueError("durable journal binds a quarantined worker lease")
                try:
                    identity = ProcessIdentity(**record["process_identity"])
                    state[lease_id] = replace(lease, process_identity=identity)
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError("durable journal process identity binding is invalid") from exc
            elif event_type == "LEASE_QUARANTINED":
                if not isinstance(lease_id, str) or lease_id not in state:
                    raise ValueError("durable journal quarantines an unknown lease")
                reason = record.get("reason")
                if not isinstance(reason, str) or not reason.strip():
                    raise ValueError("durable journal quarantine reason is invalid")
                quarantined[lease_id] = reason
            elif event_type in {"LEASE_RELEASED", "LEASE_RECOVERED_RELEASED"}:
                if not isinstance(lease_id, str) or lease_id not in state:
                    raise ValueError("durable journal releases an unknown lease")
                if lease_id in quarantined:
                    raise ValueError("durable journal releases a quarantined lease without operator audit")
                if event_type == "LEASE_RECOVERED_RELEASED":
                    lease = state[lease_id]
                    evidence = record.get("evidence")
                    observed_at = None
                    if isinstance(evidence, dict) and isinstance(evidence.get("observed_at"), str):
                        try:
                            observed_at = datetime.fromisoformat(evidence["observed_at"])
                        except ValueError:
                            observed_at = None
                    if (
                        lease.lease_kind != "supervised_worker"
                        or lease.process_identity is None
                        or not isinstance(evidence, dict)
                        or evidence.get("status") != ProcessLiveness.ABSENT.value
                        or evidence.get("process_identity") != lease.process_identity.to_dict()
                        or not isinstance(evidence.get("method"), str)
                        or not evidence.get("method")
                        or observed_at is None
                        or observed_at.tzinfo is None
                        or observed_at.utcoffset() is None
                    ):
                        raise ValueError("durable journal recovered-release evidence is invalid")
                del state[lease_id]
            elif event_type == "LEASE_FORCE_RELEASED":
                if not isinstance(lease_id, str) or lease_id not in state or lease_id not in quarantined:
                    raise ValueError("durable journal force-releases a lease that is not quarantined")
                lease = state[lease_id]
                evidence = record.get("evidence")
                operator = record.get("operator")
                observed_at = None
                authenticated_at = None
                if isinstance(evidence, dict) and isinstance(evidence.get("observed_at"), str):
                    try:
                        observed_at = datetime.fromisoformat(evidence["observed_at"])
                    except ValueError:
                        observed_at = None
                if isinstance(operator, dict) and isinstance(operator.get("authenticated_at"), str):
                    try:
                        authenticated_at = datetime.fromisoformat(operator["authenticated_at"])
                    except ValueError:
                        authenticated_at = None
                if (
                    lease.lease_kind != "supervised_worker"
                    or lease.process_identity is None
                    or not isinstance(evidence, dict)
                    or evidence.get("status") != ProcessLiveness.ABSENT.value
                    or evidence.get("process_identity") != lease.process_identity.to_dict()
                    or not isinstance(evidence.get("method"), str)
                    or not evidence.get("method")
                    or observed_at is None
                    or observed_at.tzinfo is None
                    or observed_at.utcoffset() is None
                    or not isinstance(operator, dict)
                    or any(
                        not isinstance(operator.get(key), str) or not operator.get(key).strip()
                        for key in ("subject", "authentication_method", "authorization_reference")
                    )
                    or authenticated_at is None
                    or authenticated_at.tzinfo is None
                    or authenticated_at.utcoffset() is None
                    or record.get("permission") != "runtime.worker.force_release"
                    or not isinstance(record.get("reason"), str)
                    or not record["reason"].strip()
                    or not isinstance(record.get("audit_event_id"), str)
                    or not record["audit_event_id"].strip()
                    or not isinstance(record.get("occurred_at"), str)
                    or not isinstance(record.get("max_evidence_age_seconds"), (int, float))
                    or isinstance(record.get("max_evidence_age_seconds"), bool)
                    or not isfinite(record["max_evidence_age_seconds"])
                    or record["max_evidence_age_seconds"] <= 0
                    or not isinstance(record.get("max_authentication_age_seconds"), (int, float))
                    or isinstance(record.get("max_authentication_age_seconds"), bool)
                    or not isfinite(record["max_authentication_age_seconds"])
                    or record["max_authentication_age_seconds"] <= 0
                    or not isinstance(record.get("allowed_clock_skew_seconds"), (int, float))
                    or isinstance(record.get("allowed_clock_skew_seconds"), bool)
                    or not isfinite(record["allowed_clock_skew_seconds"])
                    or record["allowed_clock_skew_seconds"] < 0
                ):
                    raise ValueError("durable journal operator force-release audit is invalid")
                try:
                    event_at = datetime.fromisoformat(record["occurred_at"])
                except ValueError as exc:
                    raise ValueError("durable journal operator force-release timestamp is invalid") from exc
                if event_at.tzinfo is None or event_at.utcoffset() is None:
                    raise ValueError("durable journal operator force-release timestamp is naive")
                evidence_age = (event_at - observed_at).total_seconds()
                authentication_age = (event_at - authenticated_at).total_seconds()
                skew = record["allowed_clock_skew_seconds"]
                if (
                    evidence_age < -skew
                    or evidence_age > record["max_evidence_age_seconds"]
                    or authentication_age < -skew
                    or authentication_age > record["max_authentication_age_seconds"]
                ):
                    raise ValueError("durable journal operator force-release timestamps are stale or future-dated")
                del state[lease_id]
                del quarantined[lease_id]
            elif event_type == "LEASE_STATE_CHECKPOINT":
                previous = records[index - 1]
                snapshot_filename = record.get("snapshot_filename")
                # The original in-chain-only format duplicated quarantined
                # leases in active_leases. New persisted snapshots keep the
                # two collections disjoint while retaining the lease in state.
                active_leases = [
                    self._lease_payload(state[key])
                    for key in sorted(state)
                    if snapshot_filename is None or key not in quarantined
                ]
                quarantined_leases = [
                    {"lease_id": key, "reason": quarantined[key]}
                    for key in sorted(quarantined)
                ]
                legacy_snapshot = {
                    "pool_id": self.pool_id,
                    "schema_version": self._SCHEMA_VERSION,
                    "covered_sequence": previous.get("sequence"),
                    "covered_head_hash": previous.get("record_hash"),
                    "active_leases": active_leases,
                    "quarantined_leases": quarantined_leases,
                }
                if (
                    record.get("pool_id") != self.pool_id
                    or record.get("schema_version") != self._SCHEMA_VERSION
                    or record.get("covered_sequence") != previous.get("sequence")
                    or record.get("covered_head_hash") != previous.get("record_hash")
                    or record.get("active_leases") != active_leases
                    or record.get("quarantined_leases") != quarantined_leases
                ):
                    raise ValueError("durable journal state checkpoint is invalid")
                if snapshot_filename is None:
                    # Backward compatibility for the original in-chain-only checkpoint.
                    legacy_digest = hashlib.sha256(
                        json.dumps(legacy_snapshot, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
                    ).hexdigest()
                    if record.get("snapshot_sha256") != legacy_digest:
                        raise ValueError("durable journal state checkpoint is invalid")
                else:
                    snapshot = {
                        "pool_id": self.pool_id,
                        "schema_version": self._SCHEMA_VERSION,
                        "capacity": [item.to_dict() for item in self.capacity()],
                        "capacity_fingerprint": self._capacity_fingerprint,
                        "covered_sequence": previous.get("sequence"),
                        "covered_head_hash": previous.get("record_hash"),
                        "active_leases": active_leases,
                        "quarantined_leases": quarantined_leases,
                        "snapshot_created_at": record.get("snapshot_created_at"),
                    }
                    try:
                        reference = SnapshotReference(
                            filename=snapshot_filename,
                            sha256=record.get("snapshot_sha256"),
                            covered_sequence=record.get("covered_sequence"),
                            covered_head_hash=record.get("covered_head_hash"),
                        )
                        persisted = self._snapshot_store.read(reference)
                    except (TypeError, ValueError, OSError) as exc:
                        raise ValueError("durable journal persisted checkpoint snapshot is invalid") from exc
                    if persisted != snapshot or record.get("capacity_fingerprint") != self._capacity_fingerprint:
                        raise ValueError("durable journal persisted checkpoint snapshot state mismatch")
            else:
                raise ValueError(f"unsupported durable lease event: {event_type}")
        return state, quarantined

    @staticmethod
    def _lease_from_payload(record) -> DurableResourceLease:
        try:
            allocations = tuple(
                ResourceMetric(item["name"], item["value"], item["unit"])
                for item in record["allocations"]
            )
            acquired_at = datetime.fromisoformat(record["acquired_at"])
            expires_at = datetime.fromisoformat(record["expires_at"]) if record.get("expires_at") else None
            return DurableResourceLease(
                lease_id=record["lease_id"],
                owner_id=record["owner_id"],
                allocations=allocations,
                acquired_at=acquired_at,
                expires_at=expires_at,
                lease_kind=record.get("lease_kind", "ordinary"),
                host_instance_id=record.get("host_instance_id"),
                worker_id=record.get("worker_id"),
                process_identity=(
                    ProcessIdentity(**record["process_identity"])
                    if record.get("process_identity") is not None else None
                ),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("durable lease acquisition event is invalid") from exc

    def _expiry_events(self, state, quarantined, now: datetime):
        return [
            self._event("LEASE_RELEASED", {
                "lease_id": lease_id,
                "reason": "ttl_expired",
            })
            for lease_id, lease in sorted(state.items())
            if lease_id not in quarantined
            and lease.lease_kind == "ordinary"
            and lease.expires_at is not None
            and lease.expires_at <= now
        ]

    @staticmethod
    def _apply_event(state, quarantined, event):
        if event["event_type"] in {"LEASE_RELEASED", "LEASE_RECOVERED_RELEASED", "LEASE_FORCE_RELEASED"}:
            state.pop(event["lease_id"], None)
            quarantined.pop(event["lease_id"], None)


__all__ = ["DurableResourceAllocator", "DurableResourceLease"]
