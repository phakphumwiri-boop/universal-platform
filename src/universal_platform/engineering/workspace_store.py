"""Durable local workspace metadata storage.

Workspace records are metadata only: this store never copies, moves, or deletes
project files. Callers remain responsible for authorization and filesystem
operations. SQLite transactions and optimistic revisions protect metadata
updates from lost writes.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from math import isfinite
from pathlib import Path
from threading import RLock
from typing import Any
from uuid import UUID, uuid4

_SCHEMA_VERSION = 1
_MAX_NAME_LENGTH = 120
_MAX_DESCRIPTION_LENGTH = 2000


class WorkspaceStoreIntegrityError(RuntimeError):
    """Raised when persisted workspace metadata cannot be trusted."""


class WorkspaceNotFoundError(KeyError):
    """Raised when a workspace identifier does not exist."""


class WorkspaceRevisionConflict(RuntimeError):
    """Raised when an update is based on a stale workspace revision."""


@dataclass(frozen=True, slots=True)
class WorkspaceRecord:
    workspace_id: str
    name: str
    description: str
    metadata: dict[str, Any]
    revision: int
    created_at: str
    updated_at: str

    def __post_init__(self) -> None:
        try:
            if not isinstance(self.workspace_id, str):
                raise TypeError("workspace_id must be a canonical UUID")
            try:
                canonical_workspace_id = str(UUID(self.workspace_id))
            except (ValueError, AttributeError) as exc:
                raise ValueError("workspace_id must be a canonical UUID") from exc
            if canonical_workspace_id != self.workspace_id:
                raise ValueError("workspace_id must be a canonical UUID")
            _validate_text(self.name, "name", _MAX_NAME_LENGTH, required=True)
            _validate_text(self.description, "description", _MAX_DESCRIPTION_LENGTH, required=False)
            if isinstance(self.revision, bool) or not isinstance(self.revision, int) or self.revision < 1:
                raise ValueError("revision must be a positive integer")
            if not isinstance(self.metadata, dict):
                raise TypeError("metadata must be an object")
            _validate_json_value(self.metadata)
            for label, value in (("created_at", self.created_at), ("updated_at", self.updated_at)):
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f"{label} must be a non-empty timestamp")
                parsed = datetime.fromisoformat(value)
                if parsed.tzinfo is None or parsed.utcoffset() is None:
                    raise ValueError(f"{label} must include a timezone")
            object.__setattr__(self, "metadata", deepcopy(self.metadata))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid workspace record: {exc}") from exc

    def __getattribute__(self, name: str) -> Any:
        value = object.__getattribute__(self, name)
        if name == "metadata":
            return deepcopy(value)
        return value

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "name": self.name,
            "description": self.description,
            "metadata": deepcopy(self.metadata),
            "revision": self.revision,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _validate_json_value(
    value: object,
    path: str = "metadata",
    *,
    _seen: set[int] | None = None,
    _depth: int = 0,
    _budget: list[int] | None = None,
) -> None:
    if _seen is None:
        _seen = set()
    if _budget is None:
        _budget = [10_000]
    _budget[0] -= 1
    if _budget[0] < 0 or _depth > 64:
        raise ValueError(f"{path} exceeds JSON validation limits")
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not isfinite(value):
            raise ValueError(f"{path} must not contain non-finite numbers")
        return
    if isinstance(value, (list, dict)):
        identity = id(value)
        if identity in _seen:
            raise ValueError(f"{path} must not contain circular references")
        _seen.add(identity)
        try:
            if isinstance(value, list):
                for index, item in enumerate(value):
                    _validate_json_value(
                        item, f"{path}[{index}]", _seen=_seen,
                        _depth=_depth + 1, _budget=_budget,
                    )
            else:
                for key, item in value.items():
                    if not isinstance(key, str):
                        raise TypeError(f"{path} object keys must be strings")
                    _validate_json_value(
                        item, f"{path}.{key}", _seen=_seen,
                        _depth=_depth + 1, _budget=_budget,
                    )
        finally:
            _seen.remove(identity)
        return
    raise ValueError(f"{path} must contain only JSON-compatible values")


def _canonical_json(value: object) -> str:
    _validate_json_value(value)
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False,
    )


def _validate_text(value: object, field: str, maximum: int, *, required: bool) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string")
    normalized = value.strip()
    if required and not normalized:
        raise ValueError(f"{field} must not be empty")
    if len(normalized) > maximum:
        raise ValueError(f"{field} must be at most {maximum} characters")
    if "\x00" in normalized:
        raise ValueError(f"{field} must not contain NUL")
    return normalized


class SQLiteWorkspaceStore:
    """SQLite-backed workspace metadata store with revision-checked updates."""

    def __init__(self, database_path: str | Path):
        raw = str(database_path)
        if not raw.strip() or raw in {":memory:", ""} or raw.startswith("file:"):
            raise ValueError("database_path must be an explicit filesystem path")
        self.database_path = Path(database_path).expanduser().resolve()
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            str(self.database_path), timeout=5.0, isolation_level=None
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA synchronous = FULL")
        return connection

    def _initialize(self) -> None:
        with self._lock, closing(self._connect()) as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version > _SCHEMA_VERSION:
                raise WorkspaceStoreIntegrityError(
                    "workspace database schema is newer than this implementation"
                )
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS workspaces (
                    workspace_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    revision INTEGER NOT NULL CHECK (revision >= 1),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )"""
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_workspaces_updated "
                "ON workspaces(updated_at DESC, workspace_id)"
            )
            connection.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

    @staticmethod
    def _decode(row: sqlite3.Row) -> WorkspaceRecord:
        encoded_metadata = row["metadata_json"]
        try:
            metadata = json.loads(encoded_metadata)
        except (TypeError, json.JSONDecodeError) as exc:
            raise WorkspaceStoreIntegrityError(
                "stored workspace metadata is invalid JSON"
            ) from exc
        if not isinstance(metadata, dict):
            raise WorkspaceStoreIntegrityError(
                "stored workspace metadata must be a JSON object"
            )
        try:
            canonical_metadata = _canonical_json(metadata)
        except (TypeError, ValueError) as exc:
            raise WorkspaceStoreIntegrityError(
                "stored workspace metadata contains invalid JSON values"
            ) from exc
        if canonical_metadata != encoded_metadata:
            raise WorkspaceStoreIntegrityError(
                "stored workspace metadata is not canonical JSON"
            )
        try:
            return WorkspaceRecord(
                workspace_id=row["workspace_id"],
                name=row["name"],
                description=row["description"],
                metadata=metadata,
                revision=int(row["revision"]),
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
        except (TypeError, ValueError, OverflowError) as exc:
            raise WorkspaceStoreIntegrityError(
                "stored workspace record violates its data contract"
            ) from exc

    def create(
        self,
        name: str,
        *,
        description: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> WorkspaceRecord:
        normalized_name = _validate_text(
            name, "name", _MAX_NAME_LENGTH, required=True
        )
        normalized_description = _validate_text(
            description, "description", _MAX_DESCRIPTION_LENGTH, required=False
        )
        if metadata is None:
            metadata = {}
        if not isinstance(metadata, dict):
            raise TypeError("metadata must be an object")
        metadata_json = _canonical_json(metadata)

        workspace_id = str(uuid4())
        now = datetime.now(UTC).isoformat()
        with self._lock, closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """INSERT INTO workspaces
                   (workspace_id, name, description, metadata_json, revision,
                    created_at, updated_at)
                   VALUES (?, ?, ?, ?, 1, ?, ?)""",
                (
                    workspace_id, normalized_name, normalized_description,
                    metadata_json, now, now,
                ),
            )
            row = connection.execute(
                "SELECT * FROM workspaces WHERE workspace_id = ?",
                (workspace_id,),
            ).fetchone()
            connection.commit()
        return self._decode(row)

    def get(self, workspace_id: str) -> WorkspaceRecord:
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise ValueError("workspace_id must be a non-empty string")
        with self._lock, closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM workspaces WHERE workspace_id = ?",
                (workspace_id,),
            ).fetchone()
        if row is None:
            raise WorkspaceNotFoundError(workspace_id)
        return self._decode(row)

    def list(
        self, *, limit: int = 100, offset: int = 0
    ) -> tuple[WorkspaceRecord, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit must be an integer from 1 through 500")
        if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 1_000_000:
            raise ValueError("offset must be an integer from 0 through 1000000")
        with self._lock, closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM workspaces "
                "ORDER BY updated_at DESC, workspace_id LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return tuple(self._decode(row) for row in rows)

    def list_page(
        self, *, limit: int = 100, offset: int = 0
    ) -> tuple[tuple[WorkspaceRecord, ...], bool]:
        """Return one stable page and an exact has-more flag from one SQL read."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit must be an integer from 1 through 500")
        if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 1_000_000:
            raise ValueError("offset must be an integer from 0 through 1000000")
        with self._lock, closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM workspaces "
                "ORDER BY updated_at DESC, workspace_id LIMIT ? OFFSET ?",
                (limit + 1, offset),
            ).fetchall()
        has_more = len(rows) > limit
        return tuple(self._decode(row) for row in rows[:limit]), has_more

    def update(
        self,
        workspace_id: str,
        *,
        expected_revision: int,
        name: str,
        description: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> WorkspaceRecord:
        if (
            isinstance(expected_revision, bool)
            or not isinstance(expected_revision, int)
            or expected_revision < 1
        ):
            raise ValueError("expected_revision must be a positive integer")
        normalized_name = _validate_text(
            name, "name", _MAX_NAME_LENGTH, required=True
        )
        normalized_description = _validate_text(
            description, "description", _MAX_DESCRIPTION_LENGTH, required=False
        )
        if metadata is None:
            metadata = {}
        if not isinstance(metadata, dict):
            raise TypeError("metadata must be an object")
        metadata_json = _canonical_json(metadata)

        now = datetime.now(UTC).isoformat()
        with self._lock, closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT revision FROM workspaces WHERE workspace_id = ?",
                (workspace_id,),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise WorkspaceNotFoundError(workspace_id)
            current_revision = int(row["revision"])
            if current_revision != expected_revision:
                connection.rollback()
                raise WorkspaceRevisionConflict(
                    f"expected revision {expected_revision}, found {current_revision}"
                )
            connection.execute(
                """UPDATE workspaces
                   SET name = ?, description = ?, metadata_json = ?,
                       revision = revision + 1, updated_at = ?
                   WHERE workspace_id = ? AND revision = ?""",
                (
                    normalized_name, normalized_description, metadata_json,
                    now, workspace_id, expected_revision,
                ),
            )
            updated = connection.execute(
                "SELECT * FROM workspaces WHERE workspace_id = ?",
                (workspace_id,),
            ).fetchone()
            connection.commit()
        return self._decode(updated)


__all__ = [
    "SQLiteWorkspaceStore",
    "WorkspaceNotFoundError",
    "WorkspaceRecord",
    "WorkspaceRevisionConflict",
    "WorkspaceStoreIntegrityError",
]
