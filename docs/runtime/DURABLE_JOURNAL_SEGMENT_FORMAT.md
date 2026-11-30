# Durable Journal Segment Format and Rotation Design

**Status:** Partial implementation in `feat/journal-segment-rotation`; exact-head CI is pending. This document records implemented behavior and remaining acceptance gaps.  
**Related contract:** [Durable Worker Lease Recovery Contract](DURABLE_WORKER_LEASE_RECOVERY_CONTRACT.md), especially §3.4 and §4.5.


## Implementation status (2026-11-30)

The current opt-in implementation provides:

- `JsonlHashChainJournal` accepts a verified initial sequence/hash for continuation segments while preserving its default single-file behavior.
- `SegmentedJsonlHashChainJournal` maintains a canonical manifest, sealed endpoints, an active segment, cross-process locking, continuous global sequence/hash verification, and `SEGMENT_STARTED` anchors.
- `DurableResourceAllocator(..., segmented_journal=True)` uses the segmented store. `rotate_journal()` persists a checkpoint snapshot/event and passes its event hash, snapshot filename/digest and covered sequence/head into the new segment anchor.
- The manifest is switched only after the new segment anchor is fsynced. Missing/corrupt manifest-listed segments, invalid anchors, hash mismatch, and sealed-endpoint mismatch fail closed.
- `max_journal_segments` and the per-segment `max_store_bytes` bound retained journal files. Rotation stops at the segment-count quota; no sealed segment is automatically deleted.

Remaining gaps: segmented mode is opt-in; there is no automatic size-triggered rotation or admission threshold; sealed history is still fully replayed; archive deletion/compaction and a full crash/fault-injection matrix are not complete; Windows manifest replacement uses `MoveFileExW` with replace-existing and write-through flags; real power-loss testing remains required. This is a rotation foundation, not a claim that durable storage/retention is fully complete.

## 1. Purpose and safety boundary

This document defines the checkpoint payload and segment verification order. The allocator retains single-file mode by default. With `segmented_journal=True`, it uses `SegmentedJsonlHashChainJournal`, persists a checkpoint before rotation, and verifies all sealed and active segments in one continuous sequence/hash chain. The segmented mode is opt-in; mode changes are rejected when the other journal format already exists (explicit migration is required), and it does not compact history or reduce full-history replay work.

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

The allocator writes a content-addressed immutable snapshot generation through `AtomicSnapshotStore` before appending its `LEASE_STATE_CHECKPOINT` event. The snapshot includes pinned capacity and fingerprint, active and quarantined leases, covered sequence/head and a timezone-aware creation timestamp. The event references the snapshot filename and digest; replay reads the referenced file and fails closed if it is missing, altered or inconsistent. The older in-chain-only checkpoint form remains readable for compatibility. In opt-in segmented mode, the allocator then creates a `SEGMENT_STARTED` anchor bound to that checkpoint event and atomically switches the manifest. All sealed and active segments are still retained and fully replayed; the implementation does not compact or delete history. Checkpoint append and segment rotation are separate journal transactions: events appended in between remain in the sealed segment and are replayed, so this ordering is safe only while history is retained in full.

## 3. Segment anchor

The first record in a new segment must be a `SEGMENT_STARTED` event in the normal journal hash-chain envelope. Its payload must identify:

- pool ID and journal/checkpoint schema versions;
- checkpoint filename or immutable checkpoint identifier;
- checkpoint digest;
- covered sequence and covered head hash;
- previous segment identity and its terminal sequence/hash, where applicable.

The segment anchor itself receives the next monotonic sequence and links to the previous chain head using the journal's normal `previous_hash` / `record_hash` rules. Sequence continuity must be checked; a segment may not silently restart at sequence one. The anchor cannot be accepted unless its referenced checkpoint is present, readable, schema-compatible and digest-valid.

## 4. Commit and recovery ordering

The current implementation takes the exclusive journal lock separately for checkpoint append and segment rotation. Intervening events remain in the retained prior segment and are replayed before the new segment anchor; this is not a compacting transition. Before any future history truncation or archive deletion, the protocol must be upgraded to one serialized pool-level rotation transaction. The complete target protocol is:

1. Read and verify every record in the active chain; reconstruct pool state and pinned capacity.
2. Build the canonical checkpoint from that verified state and the last covered sequence/hash.
3. Create a uniquely named temporary snapshot in the protected journal directory using exclusive creation.
4. Write all bytes, flush and fsync the snapshot file; close it and verify its serialized digest.
5. Atomically replace the final checkpoint name using platform-supported same-volume semantics; fsync the containing directory where supported.
6. Create the next segment with its `SEGMENT_STARTED` anchor referencing the committed checkpoint.
7. Flush and fsync the new segment and its directory entry before switching the active-segment pointer/manifest.
8. Preserve the previous segment as a read-only archive. Only after a fresh verification pass may the implementation mark rotation complete.

The active-segment pointer is the canonical manifest, replaced only after the new segment anchor has been fsynced. The current failure path preserves the previous manifest as authoritative when replacement fails; an orphan segment is rejected rather than silently reused. Remaining work includes exhaustive injected failures at each step, directory-entry durability validation on every supported OS, deterministic orphan recovery policy, and real power-loss testing. Never infer success from the presence of a temporary file.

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
