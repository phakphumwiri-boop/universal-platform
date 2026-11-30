"""Crash-safe immutable JSON checkpoint snapshots.

Snapshots are stored as content-addressed generations. The active journal remains
authoritative until a caller commits and verifies a journal anchor referencing
the returned SnapshotReference.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import uuid4


@dataclass(frozen=True, slots=True)
class SnapshotReference:
    filename: str
    sha256: str
    covered_sequence: int
    covered_head_hash: str


class AtomicSnapshotStore:
    """Persist and verify immutable checkpoint generations on one filesystem."""

    _REQUIRED_FIELDS = frozenset({
        "schema_version", "pool_id", "capacity", "capacity_fingerprint",
        "covered_sequence", "covered_head_hash", "active_leases",
        "quarantined_leases", "snapshot_created_at",
    })

    def __init__(self, root: str | Path, *, max_snapshot_bytes: int = 4_194_304) -> None:
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("snapshot root must be a directory")
        if (
            isinstance(max_snapshot_bytes, bool)
            or not isinstance(max_snapshot_bytes, int)
            or max_snapshot_bytes < 512
        ):
            raise ValueError("max_snapshot_bytes must be an integer of at least 512")
        self.max_snapshot_bytes = max_snapshot_bytes

    @staticmethod
    def _canonical(value: object) -> bytes:
        try:
            return json.dumps(
                value, sort_keys=True, separators=(",", ":"),
                ensure_ascii=False, allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ValueError("snapshot must contain finite JSON-compatible values") from exc

    def write(self, snapshot: dict[str, object]) -> SnapshotReference:
        """Durably publish a complete immutable generation or raise.

        A failed write may leave an unreferenced temporary file. Such files are
        never considered snapshots; callers activate only a returned reference
        after a separately durable journal anchor has been committed.
        """
        if not isinstance(snapshot, dict) or not self._REQUIRED_FIELDS.issubset(snapshot):
            raise ValueError("snapshot is missing required checkpoint fields")
        sequence = snapshot["covered_sequence"]
        head_hash = snapshot["covered_head_hash"]
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
            raise ValueError("snapshot covered_sequence must be a non-negative integer")
        if not isinstance(head_hash, str) or len(head_hash) != 64:
            raise ValueError("snapshot covered_head_hash must be a SHA-256 hex digest")
        try:
            int(head_hash, 16)
        except ValueError as exc:
            raise ValueError("snapshot covered_head_hash must be hexadecimal") from exc
        created_at_value = snapshot["snapshot_created_at"]
        if not isinstance(created_at_value, str):
            raise TypeError("snapshot_created_at must be a timezone-aware ISO timestamp")
        try:
            created_at = datetime.fromisoformat(created_at_value)
        except ValueError as exc:
            raise ValueError("snapshot_created_at must be a timezone-aware ISO timestamp") from exc
        if created_at.tzinfo is None or created_at.utcoffset() is None:
            raise ValueError("snapshot_created_at must be a timezone-aware ISO timestamp")
        if not isinstance(snapshot["active_leases"], list) or not isinstance(snapshot["quarantined_leases"], list):
            raise TypeError("snapshot lease collections must be arrays")
        active_ids = [item.get("lease_id") for item in snapshot["active_leases"] if isinstance(item, dict)]
        quarantined_ids = [item.get("lease_id") for item in snapshot["quarantined_leases"] if isinstance(item, dict)]
        if len(active_ids) != len(snapshot["active_leases"]) or len(quarantined_ids) != len(snapshot["quarantined_leases"]):
            raise ValueError("snapshot lease entries must be objects")
        if any(not isinstance(value, str) or not value for value in active_ids + quarantined_ids):
            raise ValueError("snapshot lease IDs must be non-empty strings")
        if len(active_ids) != len(set(active_ids)) or len(quarantined_ids) != len(set(quarantined_ids)):
            raise ValueError("snapshot lease IDs must be unique")
        if set(active_ids).intersection(quarantined_ids):
            raise ValueError("active and quarantined snapshot leases must be disjoint")

        payload = self._canonical(snapshot)
        digest = hashlib.sha256(payload).hexdigest()
        envelope = self._canonical({"snapshot": snapshot, "snapshot_sha256": digest}) + b"\n"
        if len(envelope) > self.max_snapshot_bytes:
            raise ValueError("snapshot exceeds the configured byte limit")
        filename = f"checkpoint-{sequence:020d}-{digest}.json"
        destination = self.root / filename
        temporary = self.root / f".{filename}.{uuid4().hex}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        descriptor = os.open(temporary, flags, 0o600)
        try:
            view = memoryview(envelope)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise OSError("incomplete checkpoint snapshot write")
                view = view[written:]
            os.fsync(descriptor)
        except BaseException:
            os.close(descriptor)
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
            raise
        else:
            os.close(descriptor)

        try:
            if destination.is_symlink():
                raise ValueError("checkpoint destination must not be a symbolic link")
            if destination.exists():
                if destination.read_bytes() != envelope:
                    raise ValueError("existing checkpoint generation does not match its digest")
                temporary.unlink()
            else:
                os.replace(temporary, destination)
                if os.name != "nt":
                    directory_fd = os.open(self.root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
            verified = self.read(SnapshotReference(filename, digest, sequence, head_hash))
            if verified != snapshot:
                raise ValueError("published checkpoint snapshot failed read-back verification")
        finally:
            if temporary.exists():
                temporary.unlink()
        return SnapshotReference(filename, digest, sequence, head_hash)

    def read(self, reference: SnapshotReference) -> dict[str, object]:
        """Read a referenced generation and verify canonical bytes, digest and identity."""
        if not isinstance(reference, SnapshotReference):
            raise TypeError("reference must be a SnapshotReference")
        if (
            not reference.filename
            or Path(reference.filename).name != reference.filename
            or not reference.filename.startswith("checkpoint-")
            or not reference.filename.endswith(".json")
        ):
            raise ValueError("snapshot reference filename is invalid")
        path = self.root / reference.filename
        if path.is_symlink() or not path.is_file():
            raise ValueError("checkpoint snapshot is missing or not a regular file")
        if path.stat().st_size > self.max_snapshot_bytes:
            raise ValueError("snapshot exceeds the configured byte limit")
        raw = path.read_bytes()
        if not raw.endswith(b"\n"):
            raise ValueError("checkpoint snapshot is not canonical JSON (missing terminal newline)")
        try:
            envelope = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("checkpoint snapshot is invalid JSON") from exc
        if not isinstance(envelope, dict) or set(envelope) != {"snapshot", "snapshot_sha256"}:
            raise ValueError("checkpoint snapshot envelope is invalid")
        if self._canonical(envelope) + b"\n" != raw:
            raise ValueError("checkpoint snapshot is not canonical JSON")
        snapshot = envelope["snapshot"]
        if not isinstance(snapshot, dict):
            raise TypeError("checkpoint snapshot payload is invalid")
        digest = hashlib.sha256(self._canonical(snapshot)).hexdigest()
        if (
            envelope["snapshot_sha256"] != digest
            or digest != reference.sha256
            or snapshot.get("covered_sequence") != reference.covered_sequence
            or snapshot.get("covered_head_hash") != reference.covered_head_hash
        ):
            raise ValueError("checkpoint snapshot digest or covered head mismatch")
        if not self._REQUIRED_FIELDS.issubset(snapshot):
            raise ValueError("checkpoint snapshot is missing required fields")
        return snapshot


__all__ = ["AtomicSnapshotStore", "SnapshotReference"]
