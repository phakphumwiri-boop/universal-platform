from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from universal_platform.engineering.settings_store import (
    DEFAULT_SETTING_DEFINITIONS,
    SettingDefinition,
    SettingNotFoundError,
    SettingsRevisionConflict,
    SettingsStoreIntegrityError,
    SQLiteSettingsStore,
)


def test_settings_store_initializes_typed_defaults_and_reopens(tmp_path):
    path = tmp_path / "settings.sqlite3"
    store = SQLiteSettingsStore(path)

    values = {item.key: item for item in store.list()}
    assert values["control_center.theme"].value == "dark"
    assert values["control_center.theme"].revision == 1
    assert values["control_center.workspace_page_size"].value == 50
    assert store.verify()[0] == 2

    reopened = SQLiteSettingsStore(path)
    assert reopened.list() == store.list()
    assert reopened.verify() == store.verify()


def test_update_appends_revision_and_preserves_history(tmp_path):
    store = SQLiteSettingsStore(tmp_path / "settings.sqlite3")

    updated = store.update(
        "control_center.theme", "light", expected_revision=1
    )

    assert updated.value == "light"
    assert updated.revision == 2
    assert store.get("control_center.theme") == updated
    history = store.history("control_center.theme")
    assert [(item.revision, item.value) for item in history] == [
        (1, "dark"), (2, "light")
    ]
    assert store.verify()[0] == 3


def test_stale_revision_cannot_overwrite_a_newer_setting(tmp_path):
    store = SQLiteSettingsStore(tmp_path / "settings.sqlite3")
    store.update("control_center.theme", "light", expected_revision=1)

    with pytest.raises(SettingsRevisionConflict):
        store.update("control_center.theme", "dark", expected_revision=1)

    assert store.get("control_center.theme").value == "light"


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("control_center.workspace_page_size", True, "integer"),
        ("control_center.workspace_page_size", 9, "at least"),
        ("control_center.workspace_page_size", 201, "at most"),
        ("control_center.theme", "system", "enum"),
    ],
)
def test_invalid_typed_values_are_rejected(tmp_path, key, value, message):
    store = SQLiteSettingsStore(tmp_path / "settings.sqlite3")
    with pytest.raises(ValueError, match=message):
        store.update(key, value, expected_revision=1)
    assert store.get(key).revision == 1


def test_restore_creates_a_new_revision_without_rewriting_history(tmp_path):
    store = SQLiteSettingsStore(tmp_path / "settings.sqlite3")
    store.update("control_center.theme", "light", expected_revision=1)
    restored = store.restore(
        "control_center.theme", target_revision=1, expected_revision=2
    )

    assert restored.value == "dark"
    assert restored.revision == 3
    assert [item.value for item in store.history("control_center.theme")] == [
        "dark", "light", "dark"
    ]
    assert store.verify()[0] == 4


def test_restore_rejects_unknown_target_and_stale_current_revision(tmp_path):
    store = SQLiteSettingsStore(tmp_path / "settings.sqlite3")
    with pytest.raises(ValueError, match="does not exist"):
        store.restore("control_center.theme", target_revision=99, expected_revision=1)
    with pytest.raises(ValueError, match="expected_revision"):
        store.restore("control_center.theme", target_revision=1, expected_revision=True)


def test_unknown_setting_and_secret_definition_are_rejected(tmp_path):
    store = SQLiteSettingsStore(tmp_path / "settings.sqlite3")
    with pytest.raises(SettingNotFoundError):
        store.get("credentials.api_token")

    with pytest.raises(ValueError, match="OS-backed secret provider"):
        SettingDefinition(
            "credentials.api_token", "string", "", "API token", secret=True
        )


def test_history_hash_chain_detects_value_tampering(tmp_path):
    path = tmp_path / "settings.sqlite3"
    store = SQLiteSettingsStore(path)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE settings_history SET value_json = ? WHERE setting_key = ? AND revision = ?",
            ('"light"', "control_center.theme", 1),
        )

    with pytest.raises(SettingsStoreIntegrityError, match="hash mismatch"):
        store.verify()


def test_concurrent_updates_with_same_revision_allow_only_one_writer(tmp_path):
    path = tmp_path / "settings.sqlite3"
    first = SQLiteSettingsStore(path)
    second = SQLiteSettingsStore(path)

    def update(store, value):
        try:
            return store.update(
                "control_center.theme", value, expected_revision=1
            )
        except SettingsRevisionConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda item: update(*item),
            ((first, "light"), (second, "dark")),
        ))

    assert sum(item is not None for item in results) == 1
    assert first.get("control_center.theme").revision == 2
    assert first.verify()[0] == 3


def test_settings_schema_is_host_defined_and_secret_free(tmp_path):
    store = SQLiteSettingsStore(tmp_path / "settings.sqlite3")
    schema = {item["key"]: item for item in store.schema()}

    assert set(schema) == {item.key for item in DEFAULT_SETTING_DEFINITIONS}
    assert all(item["secret"] is False for item in schema.values())
    assert schema["control_center.theme"]["choices"] == ["dark", "light"]
    assert schema["control_center.workspace_page_size"]["minimum"] == 10


def test_numeric_settings_reject_non_finite_values_and_bounds(tmp_path):
    with pytest.raises(TypeError, match="finite numeric"):
        SettingDefinition(
            "limits.minimum", "number", 1.0, "A numeric setting",
            minimum=float("nan"),
        )
    with pytest.raises(ValueError, match="finite"):
        definition = SettingDefinition(
            "limits.value", "number", 1.0, "A numeric setting"
        )
        definition.validate(float("inf"))
