"""Typed, local-only settings persistence with revision history.

Only non-secret settings are supported. Secret values require a separately
configured OS-backed secret provider and are rejected by this store.
"""
from __future__ import annotations

import hashlib
import json
import re
from math import isfinite
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import Any

_SCHEMA_VERSION = 1
_KEY = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")


class SettingsStoreIntegrityError(RuntimeError):
    """Persisted settings or their append-only history failed validation."""


class SettingNotFoundError(KeyError):
    """A setting key is not registered on this host."""


class SettingsRevisionConflict(RuntimeError):
    """A settings write was based on a stale revision."""


@dataclass(frozen=True, slots=True)
class SettingDefinition:
    key: str
    value_type: str
    default: Any
    description: str
    choices: tuple[str, ...] = ()
    minimum: int | float | None = None
    maximum: int | float | None = None
    secret: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not _KEY.fullmatch(self.key):
            raise ValueError("setting key must be a dotted lowercase identifier")
        if self.value_type not in {"boolean", "integer", "number", "string", "enum"}:
            raise ValueError("setting value_type is unsupported")
        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError("setting description must be non-empty")
        if not isinstance(self.secret, bool):
            raise TypeError("secret must be a boolean")
        if self.secret:
            raise ValueError("secret settings require an OS-backed secret provider")
        if self.value_type == "enum":
            if not self.choices or any(not isinstance(item, str) or not item for item in self.choices):
                raise ValueError("enum settings require non-empty string choices")
        elif self.choices:
            raise ValueError("choices are only valid for enum settings")
        if self.minimum is not None and (
            isinstance(self.minimum, bool)
            or not isinstance(self.minimum, (int, float))
            or not isfinite(self.minimum)
        ):
            raise TypeError("minimum must be finite numeric")
        if self.maximum is not None and (
            isinstance(self.maximum, bool)
            or not isinstance(self.maximum, (int, float))
            or not isfinite(self.maximum)
        ):
            raise TypeError("maximum must be finite numeric")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("minimum must not exceed maximum")
        self.validate(self.default)

    def validate(self, value: object) -> Any:
        if self.value_type == "boolean":
            valid = isinstance(value, bool)
        elif self.value_type == "integer":
            valid = isinstance(value, int) and not isinstance(value, bool)
        elif self.value_type == "number":
            valid = isinstance(value, (int, float)) and not isinstance(value, bool)
        elif self.value_type == "string":
            valid = isinstance(value, str) and len(value) <= 512 and "\x00" not in value
        else:
            valid = isinstance(value, str) and value in self.choices
        if not valid:
            raise ValueError(f"{self.key} must be a {self.value_type}")
        if self.value_type in {"integer", "number"}:
            if isinstance(value, float) and not isfinite(value):
                raise ValueError(f"{self.key} must be finite")
            if self.minimum is not None and value < self.minimum:
                raise ValueError(f"{self.key} must be at least {self.minimum}")
            if self.maximum is not None and value > self.maximum:
                raise ValueError(f"{self.key} must be at most {self.maximum}")
        return value

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "value_type": self.value_type,
            "default": self.default,
            "description": self.description,
            "choices": list(self.choices),
            "minimum": self.minimum,
            "maximum": self.maximum,
            "secret": False,
        }


DEFAULT_SETTING_DEFINITIONS = (
    SettingDefinition(
        "control_center.theme", "enum", "dark",
        "Color theme for the local Control Center.", choices=("dark", "light"),
    ),
    SettingDefinition(
        "control_center.workspace_page_size", "integer", 50,
        "Number of workspaces requested per page.", minimum=10, maximum=200,
    ),
)


@dataclass(frozen=True, slots=True)
class SettingRecord:
    key: str
    value: Any
    revision: int
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "value": self.value,
            "revision": self.revision,
            "updated_at": self.updated_at,
        }


class SQLiteSettingsStore:
    """SQLite settings store with optimistic revisions and hash-chained history."""

    def __init__(
        self,
        database_path: str | Path,
        definitions: tuple[SettingDefinition, ...] = DEFAULT_SETTING_DEFINITIONS,
    ) -> None:
        raw = str(database_path)
        if not raw.strip() or raw in {":memory:", ""} or raw.startswith("file:"):
            raise ValueError("database_path must be an explicit filesystem path")
        self.database_path = Path(database_path).expanduser().resolve()
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        if not isinstance(definitions, tuple) or not definitions:
            raise ValueError("definitions must be a non-empty tuple")
        if any(not isinstance(item, SettingDefinition) for item in definitions):
            raise TypeError("definitions must contain SettingDefinition values")
        if len({item.key for item in definitions}) != len(definitions):
            raise ValueError("setting definition keys must be unique")
        self._definitions = {item.key: item for item in definitions}
        self._lock = RLock()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            str(self.database_path), timeout=5.0, isolation_level=None
        )
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA synchronous = FULL")
        return connection

    @staticmethod
    def _canonical(value: object) -> str:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            allow_nan=False,
        )

    def _initialize(self) -> None:
        with self._lock, closing(self._connect()) as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version > _SCHEMA_VERSION:
                raise SettingsStoreIntegrityError("settings database schema is newer than this implementation")
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS settings_current (
                    setting_key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    revision INTEGER NOT NULL CHECK(revision >= 1),
                    updated_at TEXT NOT NULL
                )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS settings_history (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    setting_key TEXT NOT NULL,
                    revision INTEGER NOT NULL CHECK(revision >= 1),
                    value_json TEXT NOT NULL,
                    changed_at TEXT NOT NULL,
                    previous_sha256 TEXT,
                    event_sha256 TEXT NOT NULL UNIQUE,
                    UNIQUE(setting_key, revision)
                )"""
            )
            connection.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
            connection.execute("BEGIN IMMEDIATE")
            try:
                for definition in self._definitions.values():
                    row = connection.execute(
                        "SELECT revision FROM settings_current WHERE setting_key = ?",
                        (definition.key,),
                    ).fetchone()
                    if row is None:
                        self._append_locked(
                            connection, definition.key, definition.default, 1
                        )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        self.verify()

    def _append_locked(
        self, connection: sqlite3.Connection, key: str, value: Any, revision: int
    ) -> SettingRecord:
        encoded = self._canonical(value)
        now = datetime.now(UTC).isoformat()
        previous_row = connection.execute(
            "SELECT event_sha256 FROM settings_history ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        previous = previous_row[0] if previous_row else None
        event = {
            "setting_key": key,
            "revision": revision,
            "value_json": encoded,
            "changed_at": now,
        }
        digest = hashlib.sha256(
            ((previous or "") + self._canonical(event)).encode("utf-8")
        ).hexdigest()
        connection.execute(
            """INSERT INTO settings_history(
                setting_key, revision, value_json, changed_at,
                previous_sha256, event_sha256
            ) VALUES (?, ?, ?, ?, ?, ?)""",
            (key, revision, encoded, now, previous, digest),
        )
        connection.execute(
            """INSERT INTO settings_current(setting_key, value_json, revision, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(setting_key) DO UPDATE SET
                value_json = excluded.value_json,
                revision = excluded.revision,
                updated_at = excluded.updated_at""",
            (key, encoded, revision, now),
        )
        return SettingRecord(key, value, revision, now)

    def schema(self) -> tuple[dict[str, Any], ...]:
        return tuple(item.to_dict() for item in self._definitions.values())

    def list(self) -> tuple[SettingRecord, ...]:
        with self._lock, closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT setting_key, value_json, revision, updated_at "
                "FROM settings_current ORDER BY setting_key"
            ).fetchall()
        records = []
        for key, encoded, revision, updated_at in rows:
            definition = self._definitions.get(key)
            if definition is None:
                raise SettingsStoreIntegrityError("database contains an unregistered setting")
            try:
                value = definition.validate(json.loads(encoded))
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise SettingsStoreIntegrityError("stored setting value is invalid") from exc
            records.append(SettingRecord(key, value, revision, updated_at))
        if len(records) != len(self._definitions):
            raise SettingsStoreIntegrityError("database is missing a registered setting")
        return tuple(records)

    def get(self, key: str) -> SettingRecord:
        if key not in self._definitions:
            raise SettingNotFoundError(key)
        with self._lock, closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT value_json, revision, updated_at FROM settings_current WHERE setting_key = ?",
                (key,),
            ).fetchone()
        if row is None:
            raise SettingsStoreIntegrityError("registered setting is missing from storage")
        try:
            value = self._definitions[key].validate(json.loads(row[0]))
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise SettingsStoreIntegrityError("stored setting value is invalid") from exc
        return SettingRecord(key, value, row[1], row[2])

    def update(self, key: str, value: object, *, expected_revision: int) -> SettingRecord:
        definition = self._definitions.get(key)
        if definition is None:
            raise SettingNotFoundError(key)
        validated = definition.validate(value)
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 1:
            raise ValueError("expected_revision must be a positive integer")
        with self._lock, closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT revision FROM settings_current WHERE setting_key = ?",
                    (key,),
                ).fetchone()
                if row is None:
                    raise SettingsStoreIntegrityError("registered setting is missing from storage")
                if row[0] != expected_revision:
                    raise SettingsRevisionConflict("setting revision is stale")
                result = self._append_locked(connection, key, validated, row[0] + 1)
                connection.execute("COMMIT")
                return result
            except Exception:
                connection.execute("ROLLBACK")
                raise

    def history(self, key: str) -> tuple[SettingRecord, ...]:
        if key not in self._definitions:
            raise SettingNotFoundError(key)
        with self._lock, closing(self._connect()) as connection:
            rows = connection.execute(
                """SELECT value_json, revision, changed_at FROM settings_history
                WHERE setting_key = ? ORDER BY revision""",
                (key,),
            ).fetchall()
        records = []
        for encoded, revision, changed_at in rows:
            try:
                value = self._definitions[key].validate(json.loads(encoded))
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise SettingsStoreIntegrityError("settings history value is invalid") from exc
            records.append(SettingRecord(key, value, revision, changed_at))
        return tuple(records)

    def restore(
        self, key: str, *, target_revision: int, expected_revision: int
    ) -> SettingRecord:
        if isinstance(target_revision, bool) or not isinstance(target_revision, int) or target_revision < 1:
            raise ValueError("target_revision must be a positive integer")
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 1:
            raise ValueError("expected_revision must be a positive integer")
        if key not in self._definitions:
            raise SettingNotFoundError(key)
        with self._lock, closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                current = connection.execute(
                    "SELECT revision FROM settings_current WHERE setting_key = ?",
                    (key,),
                ).fetchone()
                if current is None:
                    raise SettingsStoreIntegrityError("registered setting is missing from storage")
                if current[0] != expected_revision:
                    raise SettingsRevisionConflict("setting revision is stale")
                historical = connection.execute(
                    """SELECT value_json FROM settings_history
                    WHERE setting_key = ? AND revision = ?""",
                    (key, target_revision),
                ).fetchone()
                if historical is None:
                    raise ValueError("target_revision does not exist for this setting")
                value = self._definitions[key].validate(json.loads(historical[0]))
                result = self._append_locked(connection, key, value, current[0] + 1)
                connection.execute("COMMIT")
                return result
            except Exception:
                connection.execute("ROLLBACK")
                raise

    def verify(self) -> tuple[int, str | None]:
        with self._lock, closing(self._connect()) as connection:
            rows = connection.execute(
                """SELECT setting_key, revision, value_json, changed_at,
                    previous_sha256, event_sha256
                FROM settings_history ORDER BY sequence"""
            ).fetchall()
            current = {
                key: (value, revision, updated_at)
                for key, value, revision, updated_at in connection.execute(
                    "SELECT setting_key, value_json, revision, updated_at FROM settings_current"
                ).fetchall()
            }
        previous = None
        latest: dict[str, tuple[str, int, str]] = {}
        for key, revision, value_json, changed_at, stored_previous, stored_hash in rows:
            if stored_previous != previous:
                raise SettingsStoreIntegrityError("settings history chain predecessor mismatch")
            event = {
                "setting_key": key,
                "revision": revision,
                "value_json": value_json,
                "changed_at": changed_at,
            }
            expected = hashlib.sha256(
                ((previous or "") + self._canonical(event)).encode("utf-8")
            ).hexdigest()
            if expected != stored_hash:
                raise SettingsStoreIntegrityError("settings history hash mismatch")
            definition = self._definitions.get(key)
            if definition is None:
                raise SettingsStoreIntegrityError("settings history contains an unregistered key")
            try:
                definition.validate(json.loads(value_json))
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise SettingsStoreIntegrityError("settings history contains an invalid value") from exc
            prior = latest.get(key)
            if revision != (prior[1] + 1 if prior else 1):
                raise SettingsStoreIntegrityError("settings history revision sequence is invalid")
            latest[key] = (value_json, revision, changed_at)
            previous = stored_hash
        if set(latest) != set(self._definitions) or set(current) != set(self._definitions):
            raise SettingsStoreIntegrityError("settings history and registry keys do not match")
        for key, (value_json, revision, changed_at) in latest.items():
            if current[key] != (value_json, revision, changed_at):
                raise SettingsStoreIntegrityError("current settings do not match the latest history")
        return len(rows), previous


__all__ = [
    "DEFAULT_SETTING_DEFINITIONS",
    "SettingDefinition",
    "SettingNotFoundError",
    "SettingRecord",
    "SettingsRevisionConflict",
    "SettingsStoreIntegrityError",
    "SQLiteSettingsStore",
]
