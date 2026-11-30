# Durable Journal Failure-Injection and Acceptance Matrix
## Current implementation coverage (PR #4; CI pending)

The following executable tests have been added on `feat/journal-segment-rotation`. Their status remains **pending exact-head CI**; no PASS is recorded here until the workflow result is complete.

| Risk / acceptance | Executable test |
|---|---|
| Continuous global sequence/hash across segment boundary | `test_segment_rotation_preserves_global_sequence_and_hash_continuity` |
| Verified transaction snapshot includes prior segments | `test_segment_transaction_receives_verified_records_from_all_segments` |
| Segment count quota fails closed while active segment remains appendable | `test_segment_rotation_retention_quota_fails_closed_without_losing_append` |
| Sealed manifest endpoint tampering | `test_segment_manifest_endpoint_tampering_is_detected` |
| Concurrent writers across journal instances | `test_segmented_journal_serializes_concurrent_writers_across_instances` |
| Crash/failure before manifest switch preserves old manifest authority | `test_manifest_switch_failure_keeps_previous_manifest_authoritative` |
| Allocator checkpoint reference bound to segment anchor and restart lease preservation | `test_allocator_segment_rotation_preserves_leases_across_restart` |
| State change after checkpoint but before segment switch is replayed | `test_checkpoint_bound_rotation_replays_events_after_checkpoint_before_switch` |
| Implicit single-file/segmented mode switch rejected | `test_allocator_refuses_implicit_single_file_segmented_mode_switch` |

These tests do not yet cover real power-loss behavior, automatic rotation thresholds, archive deletion/compaction, or every platform-specific crash point in the full matrix.



**Status:** Required test specification; rows are not PASS until executable tests and CI evidence exist.  
**Implementation under test:** `JsonlHashChainJournal`, `DurableResourceAllocator`, checkpoint persistence, segment rotation and archive retention.

## 1. Evidence rules

Every case records the exact source SHA, OS/runner, Python version, test ID, injected failure point, expected state, actual state, exit code and artifact/log reference. PASS requires the test to execute and meet the criterion. SKIPPED requires a platform-specific reason and is never counted as PASS. UNKNOWN means evidence is absent or inconclusive.

Tests must use isolated temporary directories and deterministic fault hooks. Do not rely on timing races or monkeypatch private implementation details as the only acceptance evidence. Fault hooks must be disabled in production builds and must not create a production bypass.

## 2. State and replay matrix

| ID | Scenario | Required assertion |
|---|---|---|
| DJ-001 | Empty pool initialization | Exactly one valid `POOL_INITIALIZED`; capacity and fingerprint are pinned. |
| DJ-002 | Active ordinary lease in checkpoint | Restart restores the same allocation and owner; capacity is not double-counted. |
| DJ-003 | Bound supervised-worker lease in checkpoint | Restart restores host ID, worker ID and complete process identity; lease has no TTL. |
| DJ-004 | Quarantined lease in checkpoint | Restart restores quarantine reason and allocation accounting before readiness/admission. |
| DJ-005 | Active and quarantined state | Snapshot sets are complete, deterministic and disjoint. |
| DJ-006 | State change after checkpoint | Later acquire/bind/quarantine/release events replay to the exact expected state. |
| DJ-007 | Checkpoint digest mismatch | Startup fails closed; no allocation is admitted. |
| DJ-008 | Covered sequence or head mismatch | Startup fails closed; no fallback to unverified state. |
| DJ-009 | Pool ID or capacity fingerprint mismatch | Startup fails closed and preserves existing files. |
| DJ-010 | Unknown checkpoint/segment schema | Startup fails closed without rewriting or deleting evidence. |

## 3. Persistence crash-point matrix

| ID | Injected failure | Required recovery result |
|---|---|---|
| DJ-020 | Temporary snapshot creation fails | Previous journal remains authoritative; no new segment is activated. |
| DJ-021 | Snapshot write fails part-way | Partial temporary file is ignored/quarantined; previous verified state remains authoritative. |
| DJ-022 | Snapshot file fsync fails | Checkpoint is not committed; admissions fail closed if storage safety cannot be established. |
| DJ-023 | Snapshot close/verification fails | No segment switch; original journal remains intact. |
| DJ-024 | Atomic replacement fails | Old checkpoint/manifest remains valid; no ambiguous active pointer. |
| DJ-025 | Directory fsync fails | Rotation is not reported committed; recovery re-verifies filesystem state before admission. |
| DJ-026 | Segment anchor append/write fails | Checkpoint may remain as an unused artifact, but previous segment remains the active recovery source. |
| DJ-027 | Segment fsync fails | New segment is not activated; no event is acknowledged as durable. |
| DJ-028 | Active-segment pointer update fails | Startup deterministically selects only a fully verified generation or fails closed. |
| DJ-029 | Process terminates between every adjacent commit step | Restart finds one unambiguous complete recovery path; no lease is lost or duplicated. |

## 4. Integrity and ordering matrix

| ID | Scenario | Required assertion |
|---|---|---|
| DJ-040 | Missing segment | Startup fails closed; later segments are not replayed alone. |
| DJ-041 | Duplicate segment or anchor | Startup rejects ambiguous lineage. |
| DJ-042 | Reordered segments | Sequence/head continuity check fails. |
| DJ-043 | Modified archived record | Archive verification fails; archive is not silently ignored. |
| DJ-044 | Modified checkpoint | Digest/anchor verification fails. |
| DJ-045 | Modified segment anchor | Checkpoint reference mismatch fails. |
| DJ-046 | Truncated JSONL record | Startup fails closed; no automatic truncation. |
| DJ-047 | Duplicate JSON keys/non-finite values | Canonical parsing rejects the record. |
| DJ-048 | Unkeyed chain recomputed by privileged writer | Documentation and tests must not claim this is detected; strong mode separately verifies external signature/trust anchor. |

## 5. Retention and resource-bound matrix

| ID | Scenario | Required assertion |
|---|---|---|
| DJ-060 | Active segment approaches byte limit | Rotation begins before hard cap or new admissions stop. |
| DJ-061 | Archive count limit reached | No archive containing the only lease history is deleted. |
| DJ-062 | Total archive-byte limit reached | Admission stops before unsafe deletion or overflow. |
| DJ-063 | Checkpoint cannot fit configured budget | Admission fails closed; current verified journal is preserved. |
| DJ-064 | Quarantined lease survives multiple rotations | Quarantine and reason remain durable across every restart. |
| DJ-065 | Active lease survives multiple rotations | Allocation accounting remains exact; no double allocation. |
| DJ-066 | Release after checkpoint | Release proof and durable release event are required; replay removes only the intended lease. |
| DJ-067 | Retention cleanup interrupted | Cleanup is idempotent; recovery retains at least one verified state lineage. |

## 6. Cross-platform acceptance matrix

Run the applicable cases on each explicitly supported filesystem/OS combination:

| Platform | Required coverage |
|---|---|
| Linux | File fsync, directory fsync, same-filesystem atomic replace, cross-process locking, crash/restart recovery. |
| Windows | Write-through/replace semantics, handle closure, cross-process locking, sharing violations, crash/restart recovery. |
| macOS | File/directory durability semantics, atomic replace, cross-process locking and crash/restart recovery, if macOS is a supported runtime target. |

A platform must not inherit PASS from another OS. If the CI runner cannot establish a required filesystem guarantee, record UNKNOWN/SKIPPED with the limitation and keep the capability unsupported there.

## 7. Concurrency and admission tests

- Two or more allocator processes contend for the final available capacity while rotation is triggered; no over-allocation is permitted.
- Append, checkpoint, rotate, release and startup replay serialize against the same pool lock.
- A failed rotation never publishes a lease or increases available capacity.
- A successful rotation preserves monotonic sequence numbers and a verifiable head chain.
- Retention cleanup cannot race with replay or remove a segment still referenced by the active manifest.
- Admission stops before the configured hard cap when safe rotation/retention cannot finish.

## 8. Release gate

The durable-journal rotation capability remains PARTIAL until:

1. The segment/checkpoint schema is implemented and versioned.
2. All required state, persistence, integrity, retention and concurrency cases have executable tests.
3. Required Linux and Windows CI checks pass on the exact PR head; macOS is included if claimed as supported.
4. Fault-injection artifacts are retained and linked from the implementation ledger.
5. Post-merge CI passes on the exact merge SHA.
6. Documentation states the actual filesystem and integrity guarantees without overstating them.

The current `LEASE_STATE_CHECKPOINT` event is not evidence that these rotation acceptance gates have passed.
