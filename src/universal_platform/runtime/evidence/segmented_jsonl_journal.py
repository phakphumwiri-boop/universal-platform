"""Crash-safe multi-segment JSONL journal with continuous hash-chain verification.

Rotation seals the current immutable segment and atomically switches a manifest
to a newly anchored segment. It does not delete sealed history; retention is
bounded by max_segments and fails closed when that quota is reached.
"""
from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from uuid import uuid4

from .jsonl_journal import JsonlHashChainJournal, _freeze_json_value


class SegmentedJsonlHashChainJournal:
    """A bounded segment collection implementing the journal transaction API."""

    _SCHEMA_VERSION = 1
    _ZERO_HASH = "0" * 64

    def __init__(
        self,
        root: str | Path,
        *,
        filename_prefix: str = "journal",
        max_record_bytes: int = 65_536,
        max_segment_bytes: int = 4_194_304,
        max_segments: int = 32,
    ) -> None:
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("journal root must be a directory")
        if (
            not filename_prefix
            or any(not (char.isalnum() or char in "-_") for char in filename_prefix)
        ):
            raise ValueError("filename_prefix must contain only letters, digits, dash or underscore")
        if (
            isinstance(max_record_bytes, bool)
            or not isinstance(max_record_bytes, int)
            or max_record_bytes < 256
        ):
            raise ValueError("max_record_bytes must be an integer of at least 256")
        if (
            isinstance(max_segment_bytes, bool)
            or not isinstance(max_segment_bytes, int)
            or max_segment_bytes < max_record_bytes
        ):
            raise ValueError("max_segment_bytes must be at least max_record_bytes")
        if (
            isinstance(max_segments, bool)
            or not isinstance(max_segments, int)
            or max_segments < 2
        ):
            raise ValueError("max_segments must be an integer of at least 2")
        self.filename_prefix = filename_prefix
        self.max_record_bytes = max_record_bytes
        self.max_segment_bytes = max_segment_bytes
        self.max_segments = max_segments
        self._manifest_name = f"{filename_prefix}.segments.json"
        self._lock_name = f"{filename_prefix}.segments.lock"
        self._manifest_path = self.root / self._manifest_name
        self._lock_path = self.root / self._lock_name
        self._thread_lock = Lock()

    @property
    def path(self) -> Path:
        with self._thread_lock, self._cross_process_lock():
            manifest = self._load_manifest_locked()
            return self.root / manifest["segments"][-1]["filename"]

    @staticmethod
    def _canonical(value: object) -> bytes:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")

    def append(self, record: Mapping[str, object]) -> dict[str, object]:
        appended = self.append_transaction(lambda _records: (record,))
        if len(appended) != 1:
            raise RuntimeError("single-record append unexpectedly produced no event")
        return appended[0]

    def append_transaction(self, build_records: Callable):
        if not callable(build_records):
            raise TypeError("build_records must be callable")
        with self._thread_lock, self._cross_process_lock():
            manifest = self._load_manifest_locked()
            all_records = self._read_records_locked(manifest)
            immutable_records = tuple(_freeze_json_value(item) for item in all_records)
            active = manifest["segments"][-1]
            journal = self._journal_for(active)
            return journal.append_transaction(
                lambda _active_records: tuple(build_records(immutable_records))
            )

    def read_all(self) -> tuple[dict[str, object], ...]:
        with self._thread_lock, self._cross_process_lock():
            manifest = self._load_manifest_locked()
            return tuple(self._read_records_locked(manifest))

    def verify(self) -> tuple[int, int, str]:
        with self._thread_lock, self._cross_process_lock():
            manifest = self._load_manifest_locked()
            records = self._read_records_locked(manifest)
            legacy_count = sum(
                self._journal_for(segment).verify()[1]
                for segment in manifest["segments"]
            )
            active = self._journal_for(manifest["segments"][-1])
            sequence, _active_legacy, head_hash = active.verify()
            if sequence != len(records):
                raise ValueError("segment manifest and journal sequence count mismatch")
            return sequence, legacy_count, head_hash

    def rotate(
        self, *, checkpoint_event: Mapping[str, object] | None = None
    ) -> dict[str, object]:
        """Seal the active segment and atomically publish a chained successor.

        Allocator rotations pass the durable checkpoint event so the segment
        start anchor binds to the persisted snapshot generation.
        """
        with self._thread_lock, self._cross_process_lock():
            manifest = self._load_manifest_locked()
            if len(manifest["segments"]) >= self.max_segments:
                raise ValueError("journal segment retention quota reached; rotation is fail-closed")
            records = self._read_records_locked(manifest)
            if not records:
                raise ValueError("cannot rotate an empty journal")
            current = manifest["segments"][-1]
            current_journal = self._journal_for(current)
            sequence, _legacy_count, head_hash = current_journal.verify()
            segment_number = len(manifest["segments"]) + 1
            filename = f"{self.filename_prefix}-segment-{segment_number:06d}.jsonl"
            destination = self.root / filename
            if destination.exists() or destination.is_symlink():
                raise ValueError("orphan journal segment exists; refusing to reuse its filename")
            next_segment = {
                "filename": filename,
                "initial_sequence": sequence,
                "initial_hash": head_hash,
                "status": "active",
            }
            next_journal = self._journal_for(next_segment)
            first_record = records[0]
            anchor = {
                "event_type": "SEGMENT_STARTED",
                "segment_number": segment_number,
                "prior_sequence": sequence,
                "prior_head_hash": head_hash,
            }
            if isinstance(first_record.get("schema_version"), int):
                anchor["schema_version"] = first_record["schema_version"]
            if isinstance(first_record.get("pool_id"), str):
                anchor["pool_id"] = first_record["pool_id"]
            if checkpoint_event is not None:
                required = (
                    "record_hash", "snapshot_filename", "snapshot_sha256",
                    "covered_sequence", "covered_head_hash",
                )
                if (
                    checkpoint_event.get("event_type") != "LEASE_STATE_CHECKPOINT"
                    or any(key not in checkpoint_event for key in required)
                ):
                    raise ValueError("segment rotation checkpoint event is incomplete")
                anchor.update({
                    "checkpoint_event_hash": checkpoint_event["record_hash"],
                    "checkpoint_filename": checkpoint_event["snapshot_filename"],
                    "checkpoint_sha256": checkpoint_event["snapshot_sha256"],
                    "checkpoint_covered_sequence": checkpoint_event["covered_sequence"],
                    "checkpoint_covered_head_hash": checkpoint_event["covered_head_hash"],
                })
            appended = next_journal.append(anchor)
            current["status"] = "sealed"
            current["end_sequence"] = sequence
            current["end_hash"] = head_hash
            next_segment["anchor_sequence"] = appended["sequence"]
            next_segment["anchor_hash"] = appended["record_hash"]
            manifest["segments"].append(next_segment)
            self._write_manifest_locked(manifest)
            return {
                "segment_number": segment_number,
                "anchor_sequence": appended["sequence"],
                "anchor_hash": appended["record_hash"],
                "sealed_sequence": sequence,
                "sealed_head_hash": head_hash,
            }

    def _journal_for(self, segment: dict[str, object]) -> JsonlHashChainJournal:
        filename = segment["filename"]
        path = self.root / filename
        if path.is_symlink():
            raise ValueError("journal segment must not be a symbolic link")
        if path.exists() and not path.is_file():
            raise ValueError("journal segment must be a regular file")
        initial_hash = segment["initial_hash"]
        if (
            not isinstance(initial_hash, str)
            or len(initial_hash) != 64
            or any(character not in "0123456789abcdef" for character in initial_hash)
        ):
            raise ValueError("journal segment initial hash must be lowercase SHA-256 hex")
        return JsonlHashChainJournal(
            self.root,
            filename=filename,
            max_record_bytes=self.max_record_bytes,
            max_store_bytes=self.max_segment_bytes,
            initial_sequence=segment["initial_sequence"],
            initial_hash=initial_hash,
        )

    def _read_records_locked(self, manifest: dict[str, object]) -> list[dict[str, object]]:
        combined: list[dict[str, object]] = []
        previous_sequence = 0
        previous_hash = self._ZERO_HASH
        for index, segment in enumerate(manifest["segments"]):
            # Validate each segment's own metadata before comparing it with the
            # preceding chain head. This keeps malformed hashes distinguishable
            # from a valid-but-discontinuous segment boundary.
            journal = self._journal_for(segment)
            if (
                segment["initial_sequence"] != previous_sequence
                or segment["initial_hash"] != previous_hash
            ):
                raise ValueError("journal segment anchor does not continue the previous chain")
            records = list(journal.read_all())
            sequence, _legacy_count, head_hash = journal.verify()
            if index:
                if not records or records[0].get("event_type") != "SEGMENT_STARTED":
                    raise ValueError("journal segment is missing its start anchor event")
                anchor = records[0]
                if (
                    anchor.get("segment_number") != index + 1
                    or anchor.get("prior_sequence") != previous_sequence
                    or anchor.get("prior_head_hash") != previous_hash
                    or segment.get("anchor_sequence") != anchor.get("sequence")
                    or segment.get("anchor_hash") != anchor.get("record_hash")
                ):
                    raise ValueError("journal segment start anchor is invalid")
                if "checkpoint_event_hash" in anchor:
                    checkpoint = next(
                        (
                            record for record in reversed(combined)
                            if record.get("record_hash") == anchor.get("checkpoint_event_hash")
                        ),
                        None,
                    )
                    if (
                        checkpoint is None
                        or checkpoint.get("event_type") != "LEASE_STATE_CHECKPOINT"
                        or checkpoint.get("snapshot_filename") != anchor.get("checkpoint_filename")
                        or checkpoint.get("snapshot_sha256") != anchor.get("checkpoint_sha256")
                        or checkpoint.get("covered_sequence") != anchor.get("checkpoint_covered_sequence")
                        or checkpoint.get("covered_head_hash") != anchor.get("checkpoint_covered_head_hash")
                    ):
                        raise ValueError("segment checkpoint anchor does not match a prior checkpoint event")
            if segment["status"] == "sealed" and (
                segment.get("end_sequence") != sequence
                or segment.get("end_hash") != head_hash
            ):
                raise ValueError("sealed journal segment endpoint does not match its manifest")
            combined.extend(records)
            previous_sequence = sequence
            previous_hash = head_hash
        return combined

    def _load_manifest_locked(self) -> dict[str, object]:
        if not self._manifest_path.exists():
            orphaned = tuple(self.root.glob(f"{self.filename_prefix}-segment-*.jsonl"))
            if orphaned:
                raise ValueError("journal segment manifest is missing while segment files exist")
            manifest = {
                "schema_version": self._SCHEMA_VERSION,
                "segments": [{
                    "filename": f"{self.filename_prefix}-segment-000001.jsonl",
                    "initial_sequence": 0,
                    "initial_hash": self._ZERO_HASH,
                    "status": "active",
                }],
            }
            self._write_manifest_locked(manifest)
            return manifest
        if self._manifest_path.is_symlink():
            raise ValueError("journal segment manifest must not be a symbolic link")
        raw = self._manifest_path.read_bytes()
        if not raw.endswith(b"\n"):
            raise ValueError("journal segment manifest is incomplete")
        try:
            manifest = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("journal segment manifest is invalid JSON") from exc
        if self._canonical(manifest) + b"\n" != raw:
            raise ValueError("journal segment manifest is not canonical JSON")
        if (
            not isinstance(manifest, dict)
            or manifest.get("schema_version") != self._SCHEMA_VERSION
            or not isinstance(manifest.get("segments"), list)
            or not manifest["segments"]
            or len(manifest["segments"]) > self.max_segments
        ):
            raise ValueError("journal segment manifest schema or retention bound is invalid")
        segments = manifest["segments"]
        if any(not isinstance(item, dict) for item in segments):
            raise ValueError("journal segment manifest entries must be objects")
        if segments[-1].get("status") != "active" or any(
            item.get("status") != "sealed" for item in segments[:-1]
        ):
            raise ValueError("journal manifest must contain sealed segments followed by one active segment")
        seen = set()
        for index, item in enumerate(segments, start=1):
            expected = f"{self.filename_prefix}-segment-{index:06d}.jsonl"
            if (
                item.get("filename") != expected
                or expected in seen
                or item.get("status") not in {"sealed", "active"}
                or isinstance(item.get("initial_sequence"), bool)
                or not isinstance(item.get("initial_sequence"), int)
                or item.get("initial_sequence") < 0
                or not isinstance(item.get("initial_hash"), str)
                or len(item.get("initial_hash")) != 64
            ):
                raise ValueError("journal segment manifest entry is invalid")
            seen.add(expected)
        return manifest

    def _write_manifest_locked(self, manifest: dict[str, object]) -> None:
        payload = self._canonical(manifest) + b"\n"
        temporary = self.root / f".{self._manifest_name}.{uuid4().hex}.tmp"
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
            0o600,
        )
        try:
            view = memoryview(payload)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise OSError("incomplete journal manifest write")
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
            self._replace_manifest(temporary, self._manifest_path)
            if os.name != "nt":
                directory_fd = os.open(
                    self.root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                )
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        finally:
            if temporary.exists():
                temporary.unlink()

    @staticmethod
    def _replace_manifest(source: Path, destination: Path) -> None:
        if os.name != "nt":
            os.replace(source, destination)
            return
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        move_file = kernel32.MoveFileExW
        move_file.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
        move_file.restype = wintypes.BOOL
        # MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH
        if not move_file(str(source), str(destination), 0x1 | 0x8):
            error = ctypes.get_last_error()
            raise OSError(error, os.strerror(error), str(destination))

    @contextmanager
    def _cross_process_lock(self) -> Iterator[None]:
        if self._lock_path.is_symlink():
            raise ValueError("journal segment lock must not be a symbolic link")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(self._lock_path, flags, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError("journal segment lock target must be a regular file")
            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b"0")
                os.fsync(descriptor)
            os.lseek(descriptor, 0, os.SEEK_SET)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(descriptor, fcntl.LOCK_EX)
            try:
                yield
            finally:
                os.lseek(descriptor, 0, os.SEEK_SET)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


__all__ = ["SegmentedJsonlHashChainJournal"]
