"""Durable, revisioned SQLite storage for normalized EDA schematic layouts."""
from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import RLock
from typing import Any

from universal_platform.engineering.errors import InvalidModelError
from .schematic_layout import SchematicLayout

class SchematicLayoutRevisionConflict(RuntimeError):
    """Raised when a layout write does not match its expected revision."""

class SchematicLayoutStoreIntegrityError(RuntimeError):
    """Raised when persisted layout content fails integrity verification."""

class SQLiteSchematicLayoutStore:
    """Revisioned layout snapshots stored alongside schematic documents."""

    def __init__(self, database_path: str | Path):
        raw = str(database_path)
        if not raw.strip() or raw in {":memory:", ""} or raw.startswith("file:"):
            raise ValueError("database_path must be an explicit filesystem path")
        self.database_path = Path(database_path).expanduser().resolve()
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        with closing(self._connect()) as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version > 2:
                raise SchematicLayoutStoreIntegrityError("schematic database schema is newer than this implementation")
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("""CREATE TABLE IF NOT EXISTS schematic_layouts (
                schematic_id TEXT PRIMARY KEY,
                revision INTEGER NOT NULL CHECK (revision >= 1),
                snapshot_json TEXT NOT NULL,
                content_sha256 TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )""")
            connection.execute("PRAGMA user_version = 2")

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.database_path), timeout=5.0, isolation_level=None)
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA synchronous = FULL")
        return connection

    @staticmethod
    def _encode(layout: SchematicLayout) -> tuple[str, str]:
        if not isinstance(layout, SchematicLayout):
            raise TypeError("layout must be a validated SchematicLayout")
        encoded = json.dumps(layout.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        return encoded, hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    @staticmethod
    def _decode(schematic_id: str, revision: int, encoded: str, digest: str, updated_at: str) -> dict[str, Any]:
        actual = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(actual, digest):
            raise SchematicLayoutStoreIntegrityError("stored schematic layout digest does not match")
        try:
            layout = SchematicLayout.from_dict(json.loads(encoded))
        except (InvalidModelError, ValueError, TypeError, KeyError) as exc:
            raise SchematicLayoutStoreIntegrityError("stored schematic layout snapshot is invalid") from exc
        canonical = json.dumps(layout.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        if canonical != encoded:
            raise SchematicLayoutStoreIntegrityError("stored schematic layout snapshot is not canonical")
        return {"schematic_id": schematic_id, "revision": revision, "updated_at": updated_at,
                "content_sha256": digest, "layout": layout.to_dict()}

    def save(self, schematic_id: str, layout: SchematicLayout, *, expected_revision: int | None) -> dict[str, Any]:
        if not isinstance(schematic_id, str) or not schematic_id or len(schematic_id) > 128:
            raise ValueError("schematic_id must be non-empty text of at most 128 characters")
        if expected_revision is not None and (isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 1):
            raise ValueError("expected_revision must be None or a positive integer")
        encoded, digest = self._encode(layout)
        from datetime import UTC, datetime
        updated_at = datetime.now(UTC).isoformat()
        with self._lock, closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT revision FROM schematic_layouts WHERE schematic_id = ?", (schematic_id,)).fetchone()
            current = row[0] if row else None
            if current != expected_revision:
                connection.execute("ROLLBACK")
                raise SchematicLayoutRevisionConflict(f"layout revision conflict: expected {expected_revision}, current {current}")
            revision = 1 if current is None else current + 1
            connection.execute("""INSERT INTO schematic_layouts
                (schematic_id, revision, snapshot_json, content_sha256, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(schematic_id) DO UPDATE SET revision=excluded.revision,
                snapshot_json=excluded.snapshot_json, content_sha256=excluded.content_sha256,
                updated_at=excluded.updated_at""", (schematic_id, revision, encoded, digest, updated_at))
            connection.execute("COMMIT")
        return self._decode(schematic_id, revision, encoded, digest, updated_at)

    def get(self, schematic_id: str) -> dict[str, Any]:
        with closing(self._connect()) as connection:
            row = connection.execute("SELECT revision, snapshot_json, content_sha256, updated_at FROM schematic_layouts WHERE schematic_id = ?", (schematic_id,)).fetchone()
        if row is None:
            raise KeyError(schematic_id)
        return self._decode(schematic_id, *row)
