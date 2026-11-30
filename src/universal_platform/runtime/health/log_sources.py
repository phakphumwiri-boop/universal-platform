"""Permission-bounded read-only log file source."""
from __future__ import annotations

import os
import stat
from pathlib import Path

from .log_analyzer import LogEvent, analyze_logs


class FileLogSource:
    """Read UTF-8 logs only from a configured root directory."""
    def __init__(self, root: str | Path, *, max_bytes: int = 1_048_576, source_id: str = "runtime-file-log") -> None:
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("log root must be a directory")
        if not source_id.strip():
            raise ValueError("source_id must be non-empty")
        self.max_bytes = max_bytes
        self.source_id = source_id

    def read_text(self, relative_path: str) -> str:
        if not isinstance(relative_path, str) or not relative_path.strip():
            raise ValueError("relative_path must be non-empty")
        candidate = Path(relative_path)
        if candidate.is_absolute() or ".." in candidate.parts:
            raise ValueError("log path must remain relative to the configured root")
        # Reject symlinks in every supplied path component instead of resolving
        # them silently. This keeps log reads within the configured tree and
        # avoids opening a FIFO/device in place of an ordinary log file.
        current = self.root
        for part in candidate.parts:
            if part in {"", "."}:
                continue
            current = current / part
            try:
                if current.is_symlink():
                    raise ValueError("log path must not contain symbolic links")
            except OSError as exc:
                raise ValueError("log path cannot be inspected safely") from exc
        target = current
        try:
            target.relative_to(self.root)
        except ValueError as exc:
            raise ValueError("log path escapes the configured root") from exc

        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        # O_NONBLOCK prevents a malicious FIFO from hanging the recovery path;
        # fstat below rejects it before any bytes are read.
        flags |= getattr(os, "O_NONBLOCK", 0)
        try:
            descriptor = os.open(target, flags)
        except OSError as exc:
            raise ValueError("log source cannot be opened safely") from exc
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode):
                raise ValueError("log source must be a regular file")
            if metadata.st_size > self.max_bytes:
                raise ValueError("log file exceeds the configured byte limit")
            chunks = bytearray()
            while len(chunks) <= self.max_bytes:
                chunk = os.read(descriptor, min(65536, self.max_bytes + 1 - len(chunks)))
                if not chunk:
                    break
                chunks.extend(chunk)
            if len(chunks) > self.max_bytes:
                raise ValueError("log file exceeds the configured byte limit")
            content = bytes(chunks)
        finally:
            os.close(descriptor)
        try:
            return content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("log file must be valid UTF-8") from exc

    def read_events(self, relative_path: str) -> tuple[LogEvent, ...]:
        return analyze_logs(self.read_text(relative_path), source=self.source_id)
