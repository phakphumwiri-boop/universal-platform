from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from universal_platform.engineering.workspace_store import (
    SQLiteWorkspaceStore,
    WorkspaceNotFoundError,
    WorkspaceRevisionConflict,
    WorkspaceStoreIntegrityError,
)


def test_workspace_create_list_get_and_persist_across_reopen(tmp_path):
    database = tmp_path / "workspaces.sqlite3"
    store = SQLiteWorkspaceStore(database)

    created = store.create(
        " CAD Project ",
        description="  Main design  ",
        metadata={"domain": "cad", "tags": ["prototype", "mechanics"]},
    )

    assert created.name == "CAD Project"
    assert created.description == "Main design"
    assert created.revision == 1
    assert created.metadata == {"domain": "cad", "tags": ["prototype", "mechanics"]}
    assert store.get(created.workspace_id) == created
    assert store.list() == (created,)

    reopened = SQLiteWorkspaceStore(database)
    assert reopened.get(created.workspace_id) == created


def test_workspace_update_requires_current_revision_and_preserves_identity(tmp_path):
    store = SQLiteWorkspaceStore(tmp_path / "workspaces.sqlite3")
    created = store.create("Initial")

    updated = store.update(
        created.workspace_id,
        expected_revision=created.revision,
        name="Renamed",
        description="Updated description",
        metadata={"domain": "engineering"},
    )

    assert updated.workspace_id == created.workspace_id
    assert updated.created_at == created.created_at
    assert updated.name == "Renamed"
    assert updated.revision == 2
    assert updated.updated_at >= created.updated_at
    assert updated.metadata == {"domain": "engineering"}

    with pytest.raises(WorkspaceRevisionConflict):
        store.update(
            created.workspace_id,
            expected_revision=created.revision,
            name="Stale write",
        )
    assert store.get(created.workspace_id) == updated


def test_workspace_missing_identifier_is_not_found(tmp_path):
    store = SQLiteWorkspaceStore(tmp_path / "workspaces.sqlite3")
    with pytest.raises(WorkspaceNotFoundError):
        store.get("missing-workspace")
    with pytest.raises(WorkspaceNotFoundError):
        store.update(
            "missing-workspace", expected_revision=1, name="Missing"
        )


@pytest.mark.parametrize(
    ("name", "description"),
    [
        ("", ""),
        ("   ", ""),
        ("x" * 121, ""),
        ("Valid", "x" * 2001),
        ("bad\x00name", ""),
    ],
)
def test_workspace_rejects_invalid_text(name, description, tmp_path):
    store = SQLiteWorkspaceStore(tmp_path / "workspaces.sqlite3")
    with pytest.raises(ValueError):
        store.create(name, description=description)


def test_workspace_rejects_non_json_metadata_and_non_finite_values(tmp_path):
    store = SQLiteWorkspaceStore(tmp_path / "workspaces.sqlite3")
    with pytest.raises(TypeError, match="metadata must be an object"):
        store.create("Invalid", metadata=["not", "an", "object"])
    with pytest.raises(ValueError, match="non-finite numbers"):
        store.create("Invalid", metadata={"not_finite": float("nan")})
    with pytest.raises(TypeError, match="keys must be strings"):
        store.create("Invalid", metadata={1: "coerced"})
    with pytest.raises(TypeError, match="keys must be strings"):
        store.update(
            store.create("Valid").workspace_id,
            expected_revision=1,
            name="Invalid nested key",
            metadata={"nested": [{"another": {2: "coerced"}}]},
        )


def test_workspace_rejects_circular_and_excessively_nested_metadata(tmp_path):
    store = SQLiteWorkspaceStore(tmp_path / "workspaces.sqlite3")
    circular = {}
    circular["self"] = circular
    with pytest.raises(ValueError, match="circular references"):
        store.create("Circular", metadata=circular)

    deeply_nested = value = []
    for _ in range(66):
        child = []
        value.append(child)
        value = child
    with pytest.raises(ValueError, match="validation limits"):
        store.create("Too deep", metadata={"nested": deeply_nested})


def test_workspace_list_limit_is_bounded(tmp_path):
    store = SQLiteWorkspaceStore(tmp_path / "workspaces.sqlite3")
    store.create("One")
    store.create("Two")
    assert len(store.list(limit=1)) == 1
    for invalid in (0, -1, 501, True, 1.5):
        with pytest.raises(ValueError):
            store.list(limit=invalid)


def test_workspace_list_offset_returns_stable_non_overlapping_pages(tmp_path):
    store = SQLiteWorkspaceStore(tmp_path / "workspaces.sqlite3")
    created = [store.create(f"Workspace {index}") for index in range(5)]

    first = store.list(limit=2, offset=0)
    second = store.list(limit=2, offset=2)
    third = store.list(limit=2, offset=4)

    assert len(first) == 2
    assert len(second) == 2
    assert len(third) == 1
    assert {item.workspace_id for item in first + second + third} == {
        item.workspace_id for item in created
    }
    for invalid in (-1, 1_000_001, True, 1.5):
        with pytest.raises(ValueError, match="offset"):
            store.list(offset=invalid)


def test_concurrent_workspace_creates_keep_all_records(tmp_path):
    store = SQLiteWorkspaceStore(tmp_path / "workspaces.sqlite3")
    with ThreadPoolExecutor(max_workers=8) as pool:
        records = list(pool.map(lambda index: store.create(f"Workspace {index}"), range(20)))
    assert len({record.workspace_id for record in records}) == 20
    assert len(store.list(limit=100)) == 20


def test_newer_workspace_schema_fails_closed(tmp_path):
    import sqlite3

    database = tmp_path / "workspaces.sqlite3"
    connection = sqlite3.connect(database)
    connection.execute("PRAGMA user_version = 99")
    connection.close()

    with pytest.raises(WorkspaceStoreIntegrityError):
        SQLiteWorkspaceStore(database)


def test_workspace_list_page_reports_exact_continuation_at_page_boundary(tmp_path):
    store = SQLiteWorkspaceStore(tmp_path / "workspaces.sqlite3")
    for index in range(4):
        store.create(f"Workspace {index}")

    first, first_has_more = store.list_page(limit=2, offset=0)
    second, second_has_more = store.list_page(limit=2, offset=2)
    empty, empty_has_more = store.list_page(limit=2, offset=4)

    assert len(first) == 2
    assert first_has_more is True
    assert len(second) == 2
    assert second_has_more is False
    assert empty == ()
    assert empty_has_more is False


@pytest.mark.parametrize(
    "corrupt_metadata",
    ['{"value":NaN}', '{"value":1,"value":2}', '{ "value": 1 }'],
)
def test_workspace_rejects_noncanonical_or_invalid_persisted_metadata(
    corrupt_metadata, tmp_path
):
    database = tmp_path / "workspaces.sqlite3"
    store = SQLiteWorkspaceStore(database)
    created = store.create("Integrity check", metadata={"value": 1})

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE workspaces SET metadata_json = ? WHERE workspace_id = ?",
            (corrupt_metadata, created.workspace_id),
        )

    with pytest.raises(WorkspaceStoreIntegrityError):
        SQLiteWorkspaceStore(database).get(created.workspace_id)



def test_workspace_record_rejects_invalid_fields_and_defensively_copies_metadata(tmp_path):
    from universal_platform.engineering.workspace_store import WorkspaceRecord

    store = SQLiteWorkspaceStore(tmp_path / "workspaces.sqlite3")
    created = store.create("Defensive", metadata={"nested": {"items": [1, 2]}})
    exposed = created.metadata
    exposed["nested"]["items"].append(4)
    assert created.metadata == {"nested": {"items": [1, 2]}}
    exported = created.to_dict()
    exported["metadata"]["nested"]["items"].append(3)
    assert store.get(created.workspace_id).metadata == {"nested": {"items": [1, 2]}}

    with pytest.raises(ValueError, match="canonical UUID"):
        WorkspaceRecord(
            "not-a-uuid", "Name", "", {}, 1,
            created.created_at, created.updated_at,
        )
    with pytest.raises(ValueError, match="timezone"):
        WorkspaceRecord(
            created.workspace_id, "Name", "", {}, 1,
            "2026-01-01T00:00:00", created.updated_at,
        )


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("name", ""),
        ("description", "x" * 2001),
        ("revision", 0),
        ("revision", 1.5),
        ("created_at", "not-a-timestamp"),
        ("updated_at", "2026-01-01T00:00:00"),
    ],
)
def test_workspace_store_rejects_corrupt_persisted_record_fields(
    column, value, tmp_path
):
    database = tmp_path / "workspaces.sqlite3"
    store = SQLiteWorkspaceStore(database)
    created = store.create("Integrity")
    allowed = {"name", "description", "revision", "created_at", "updated_at"}
    assert column in allowed
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA ignore_check_constraints = ON")
        connection.execute(
            f"UPDATE workspaces SET {column} = ? WHERE workspace_id = ?",
            (value, created.workspace_id),
        )
    with pytest.raises(WorkspaceStoreIntegrityError):
        SQLiteWorkspaceStore(database).get(created.workspace_id)
