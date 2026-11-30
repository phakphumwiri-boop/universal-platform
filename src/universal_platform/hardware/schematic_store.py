"""Durable, revisioned SQLite storage for normalized EDA schematics."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import RLock
from typing import Any

from universal_platform.engineering.errors import InvalidModelError

from .schematic import SchematicModel

_ID = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*$")
_SCHEMA_VERSION = 1


class SchematicRevisionConflict(RuntimeError):
    """Raised when a schematic write does not match its expected revision."""


class SchematicStoreIntegrityError(RuntimeError):
    """Raised when persisted schematic content fails integrity verification."""


class SQLiteSchematicStore:
    """SQLite document store with optimistic revisions and content digests.

    The store persists only validated SchematicModel snapshots. It never runs
    user code, accesses hardware, or interprets a schematic as an executable.
    """

    def __init__(self, database_path: str | Path):
        raw = str(database_path)
        if not raw.strip() or raw in {":memory:", ""} or raw.startswith("file:"):
            raise ValueError("database_path must be an explicit filesystem path")
        self.database_path = Path(database_path).expanduser().resolve()
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.database_path), timeout=5.0, isolation_level=None)
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA synchronous = FULL")
        return connection

    def _initialize(self) -> None:
        with closing(self._connect()) as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version > _SCHEMA_VERSION:
                raise SchematicStoreIntegrityError("schematic database schema is newer than this implementation")
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS schematic_documents (
                    schematic_id TEXT PRIMARY KEY,
                    revision INTEGER NOT NULL CHECK (revision >= 1),
                    snapshot_json TEXT NOT NULL,
                    content_sha256 TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )"""
            )
            connection.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

    @staticmethod
    def _validate_id(schematic_id: str) -> None:
        if not isinstance(schematic_id, str) or not _ID.fullmatch(schematic_id):
            raise ValueError("schematic_id must be a stable lowercase identifier")

    @staticmethod
    def _encode(model: SchematicModel) -> tuple[str, str]:
        if not isinstance(model, SchematicModel):
            raise TypeError("schematic must be a validated SchematicModel")
        encoded = json.dumps(
            model.to_dict(), sort_keys=True, separators=(",", ":"),
            ensure_ascii=False, allow_nan=False,
        )
        return encoded, hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    @staticmethod
    def _decode(schematic_id: str, revision: int, encoded: str, digest: str, updated_at: str) -> dict[str, Any]:
        actual = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(actual, digest):
            raise SchematicStoreIntegrityError("stored schematic content digest does not match")
        try:
            snapshot = json.loads(encoded)
            model = SchematicModel.from_dict(snapshot)
        except (InvalidModelError, ValueError, TypeError, KeyError) as exc:
            raise SchematicStoreIntegrityError("stored schematic snapshot is invalid") from exc
        if json.dumps(model.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False) != encoded:
            raise SchematicStoreIntegrityError("stored schematic snapshot is not canonical")
        return {
            "schematic_id": schematic_id,
            "revision": revision,
            "updated_at": updated_at,
            "content_sha256": digest,
            "schematic": model.to_dict(),
        }

    def save(self, schematic_id: str, model: SchematicModel, *, expected_revision: int | None) -> dict[str, Any]:
        self._validate_id(schematic_id)
        if expected_revision is not None and (
            isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 1
        ):
            raise ValueError("expected_revision must be None or a positive integer")
        encoded, digest = self._encode(model)
        from datetime import UTC, datetime
        updated_at = datetime.now(UTC).isoformat()
        with self._lock, closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT revision FROM schematic_documents WHERE schematic_id = ?", (schematic_id,)
            ).fetchone()
            current = row[0] if row else None
            if current != expected_revision:
                connection.execute("ROLLBACK")
                raise SchematicRevisionConflict(
                    f"schematic revision conflict: expected {expected_revision}, current {current}"
                )
            revision = 1 if current is None else current + 1
            connection.execute(
                """INSERT INTO schematic_documents
                   (schematic_id, revision, snapshot_json, content_sha256, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(schematic_id) DO UPDATE SET
                   revision=excluded.revision, snapshot_json=excluded.snapshot_json,
                   content_sha256=excluded.content_sha256, updated_at=excluded.updated_at""",
                (schematic_id, revision, encoded, digest, updated_at),
            )
            connection.execute("COMMIT")
        return self._decode(schematic_id, revision, encoded, digest, updated_at)

    def get(self, schematic_id: str) -> dict[str, Any]:
        self._validate_id(schematic_id)
        with closing(self._connect()) as connection:
            row = connection.execute(
                """SELECT revision, snapshot_json, content_sha256, updated_at
                   FROM schematic_documents WHERE schematic_id = ?""", (schematic_id,)
            ).fetchone()
        if row is None:
            raise KeyError(schematic_id)
        return self._decode(schematic_id, *row)

    def list(self, *, limit: int = 100) -> tuple[dict[str, Any], ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit must be an integer between 1 and 500")
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """SELECT schematic_id, revision, snapshot_json, content_sha256, updated_at
                   FROM schematic_documents ORDER BY schematic_id LIMIT ?""", (limit,)
            ).fetchall()
        return tuple(self._decode(*row) for row in rows)
