import pytest

from universal_platform.hardware.schematic import Component, Pin, SchematicModel
from universal_platform.hardware.schematic_store import (
    SchematicRevisionConflict,
    SchematicStoreIntegrityError,
    SQLiteSchematicStore,
)


def sample():
    return SchematicModel((
        Component("component.r1", "R1", "resistor", (Pin("r1.1", "1", "A"),)),
    ), ())


def test_save_get_list_and_reopen_preserve_revisioned_document(tmp_path):
    path = tmp_path / "schematics.sqlite3"
    store = SQLiteSchematicStore(path)
    saved = store.save("power-board", sample(), expected_revision=None)
    assert saved["revision"] == 1
    assert saved["schematic"] == sample().to_dict()
    assert store.get("power-board") == saved
    assert store.list() == (saved,)
    reopened = SQLiteSchematicStore(path)
    assert reopened.get("power-board") == saved


def test_optimistic_revision_prevents_lost_updates(tmp_path):
    store = SQLiteSchematicStore(tmp_path / "schematics.sqlite3")
    first = store.save("power-board", sample(), expected_revision=None)
    second = store.save("power-board", sample(), expected_revision=first["revision"])
    assert second["revision"] == 2
    with pytest.raises(SchematicRevisionConflict):
        store.save("power-board", sample(), expected_revision=1)
    with pytest.raises(SchematicRevisionConflict):
        store.save("another-board", sample(), expected_revision=1)


def test_invalid_ids_and_limits_are_rejected(tmp_path):
    store = SQLiteSchematicStore(tmp_path / "schematics.sqlite3")
    with pytest.raises(ValueError, match="schematic_id"):
        store.get("../outside")
    with pytest.raises(ValueError, match="limit"):
        store.list(limit=0)


def test_tampered_snapshot_fails_integrity_check(tmp_path):
    store = SQLiteSchematicStore(tmp_path / "schematics.sqlite3")
    store.save("power-board", sample(), expected_revision=None)
    import sqlite3
    with sqlite3.connect(store.database_path) as connection:
        connection.execute(
            "UPDATE schematic_documents SET snapshot_json = ? WHERE schematic_id = ?",
            ('{"schema_version":"1.0","components":[],"nets":[]}', "power-board"),
        )
    with pytest.raises(SchematicStoreIntegrityError, match="digest"):
        store.get("power-board")
