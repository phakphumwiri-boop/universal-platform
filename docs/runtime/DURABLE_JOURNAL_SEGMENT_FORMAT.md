# Durable Journal Segment Format and Rotation Design

**Status:** Implementation specification; not evidence that rotation is implemented.  
**Related contract:** [Durable Worker Lease Recovery Contract](DURABLE_WORKER_LEASE_RECOVERY_CONTRACT.md), especially §3.4 and §4.5.

## 1. Purpose and safety boundary

This document defines the data that must survive a journal checkpoint and the verification order for a future segmented journal. The current allocator has a single JSONL journal and replays its complete history. Its `LEASE_STATE_CHECKPOINT` event is an in-chain state assertion only: it does not create an independently durable snapshot, rotate a segment, compact history or reduce replay work.

The implementation must preserve the existing invariants: no double allocation, write-before-publish, fail-closed behavior, durable quarantine, no TTL expiry for supervised-worker leases, pinned pool capacity, and no silent repair. A checkpoint or segment transition is not permission to discard evidence.

## 2. Canonical checkpoint payload

A committed checkpoint snapshot must contain at least:

| Field | Requirement |
|---|---|
| `schema_version` | Explicit checkpoint schema version; unknown versions fail closed. |
| `pool_id` | Exact durable pool identity. |
| `capacity` | Canonical, deterministically ordered capacity metrics and units. |
| `capacity_fingerprint` | SHA-256 of the canonical capacity representation; must match the configured pool. |
| `covered_sequence` | Last event sequence represented by the snapshot. |
| `covered_head_hash` | Hash of the last covered event, not the checkpoint file's own digest. |
| `active_leases` | Complete canonical lease payloads, including process identity when present. |
| `quarantined_leases` | Complete quarantined lease payloads and their durable reasons. |
| `snapshot_created_at` | Timezone-aware timestamp. |
| `snapshot_sha256` | SHA-256 of the canonical snapshot payload with this digest field omitted. |

The active and quarantined sets must be disjoint and deterministic. Every lease must retain all fields needed to reconstruct allocation accounting and worker identity. A supervised-worker lease must remain non-expiring and must retain host/worker identity. A checkpoint must not turn UNKNOWN liveness into release evidence.

The allocator now writes a content-addressed immutable snapshot generation through `AtomicSnapshotStore` before appending its `LEASE_STATE_CHECKPOINT` event. The snapshot includes pinned capacity and fingerprint, active and quarantined leases, covered sequence/head and a timezone-aware creation timestamp. The event references the snapshot filename and digest; replay reads the referenced file and fails closed if it is missing, altered or inconsistent. The older in-chain-only checkpoint form remains readable for compatibility. This is **atomic snapshot persistence only**: the allocator still retains and replays the complete single-file journal; segment rotation, compaction, archive retention and active-segment manifests are not implemented.

## 3. Segment anchor

The first record in a new segment must be a `SEGMENT_STARTED` event in the normal journal hash-chain envelope. Its payload must identify:

- pool ID and journal/checkpoint schema versions;
- checkpoint filename or immutable checkpoint identifier;
- checkpoint digest;
- covered sequence and covered head hash;
- previous segment identity and its terminal sequence/hash, where applicable.

The segment anchor itself receives the next monotonic sequence and links to the previous chain head using the journal's normal `previous_hash` / `record_hash` rules. Sequence continuity must be checked; a segment may not silently restart at sequence one. The anchor cannot be accepted unless its referenced checkpoint is present, readable, schema-compatible and digest-valid.

## 4. Commit and recovery ordering

The rotation protocol must execute under the same exclusive pool lock used for admission and append:

1. Read and verify every record in the active chain; reconstruct pool state and pinned capacity.
2. Build the canonical checkpoint from that verified state and the last covered sequence/hash.
3. Create a uniquely named temporary snapshot in the protected journal directory using exclusive creation.
4. Write all bytes, flush and fsync the snapshot file; close it and verify its serialized digest.
5. Atomically replace the final checkpoint name using platform-supported same-volume semantics; fsync the containing directory where supported.
6. Create the next segment with its `SEGMENT_STARTED` anchor referencing the committed checkpoint.
7. Flush and fsync the new segment and its directory entry before switching the active-segment pointer/manifest.
8. Preserve the previous segment as a read-only archive. Only after a fresh verification pass may the implementation mark rotation complete.

The implementation must define the exact active-segment pointer and replacement protocol before coding it. A crash at any step must leave at least one complete, verifiable recovery path. Never infer success from the presence of a temporary file.

## 5. Replay algorithm

Replay must:

1. Validate the checkpoint schema, pool identity, capacity and digest.
2. Validate the checkpoint's covered sequence/head against its referenced verified prior segment or trusted external anchor.
3. Validate the new segment's first `SEGMENT_STARTED` event against the checkpoint digest and covered sequence/head.
4. Verify sequence continuity, previous-hash links and record hashes for every retained post-checkpoint event.
5. Reconstruct active and quarantined state from the checkpoint, then apply subsequent events.
6. Reject missing, duplicate, reordered, mismatched, unsupported or ambiguous segments. Do not skip a bad segment and do not silently fall back to an unverified snapshot.

When archive history is available, verify its terminal head against the checkpoint's covered head. If policy permits archive deletion, deletion must occur only after the checkpoint and segment anchor are verified and any required external trust anchor is confirmed.

## 6. Archive retention and admission control

Configure separate limits for active-segment bytes, checkpoint bytes, archive count and total archive bytes. The values must be explicit configuration with validated positive bounds; defaults must be documented and tested before release.

Retention must never remove the only verifiable representation of active or quarantined leases. If checkpoint creation, archive movement, retention cleanup or external anchoring cannot complete within the configured budget, stop new admissions before the active segment reaches its hard cap. Existing leases remain accounted for; release and recovery operations must not bypass integrity checks.

The unkeyed SHA-256 chain and local snapshot digest protect against accidental corruption only. They do not authenticate data against a privileged writer able to rewrite both snapshot and journal. Strong-integrity mode requires the separately protected key/trust-anchor flow in §3.4 of the parent contract.

## 7. Compatibility and migration

- Existing single-file journals remain readable without rewriting them during startup.
- A migration must be explicit, locked, idempotent and crash-recoverable.
- The original journal remains untouched until the checkpoint and anchored segment have been independently reopened and verified.
- Unknown event/schema versions, capacity mismatches and ambiguous migration state fail closed.
- No automatic repair, truncation, or deletion of the original journal is permitted.

## 8. Implementation exit criteria

Rotation is not complete until the failure-injection matrix in [Durable Journal Failure-Injection Matrix](../testing/DURABLE_JOURNAL_FAILURE_INJECTION_MATRIX.md) passes on every supported OS, active/quarantined leases survive restart, sequence/hash continuity is verified, storage limits are enforced, and post-merge evidence is recorded against the exact merge SHA.
