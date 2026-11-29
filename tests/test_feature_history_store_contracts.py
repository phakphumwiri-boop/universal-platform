from __future__ import annotations

import pytest

from universal_platform.engineering.errors import InvalidModelError
from universal_platform.engineering.feature_history import (
    FeatureHistory,
    FeatureKind,
    FeatureNode,
)
from universal_platform.engineering.feature_history_store import (
    FeatureHistoryBranch,
    FeatureHistoryMergeProvenance,
    FeatureHistoryNavigationState,
    FeatureHistoryRevision,
)


def _history(history_id: str = "part.root") -> FeatureHistory:
    return FeatureHistory(history_id, (FeatureNode.create("body", FeatureKind.MESH),), ("body",))


def _revision(**overrides) -> FeatureHistoryRevision:
    values = {
        "history_id": "part.root",
        "revision": 1,
        "parent_sha256": None,
        "content_sha256": "a" * 64,
        "created_at": "2026-11-29T00:00:00+00:00",
        "history": _history(),
        "operation": "create",
    }
    values.update(overrides)
    return FeatureHistoryRevision(**values)


def _provenance(**overrides) -> FeatureHistoryMergeProvenance:
    values = {
        "source_history_id": "part.branch",
        "source_revision": 2,
        "source_sha256": "b" * 64,
        "root_history_id": "part.root",
        "fork_revision": 1,
        "fork_sha256": "c" * 64,
        "algorithm_version": "feature-history-merge-v1",
    }
    values.update(overrides)
    return FeatureHistoryMergeProvenance(**values)


@pytest.mark.parametrize(
    "overrides",
    [
        {"history_id": "../escape"},
        {"revision": True},
        {"revision": 0},
        {"parent_sha256": "not-a-digest"},
        {"content_sha256": "F" * 64},
        {"created_at": ""},
        {"created_at": "not-a-timestamp"},
        {"created_at": "2026-11-29T00:00:00"},
        {"history": object()},
        {"history": _history("part.other")},
        {"operation": "execute"},
        {"operation": []},
    ],
)
def test_revision_rejects_malformed_public_metadata(overrides):
    with pytest.raises(InvalidModelError):
        _revision(**overrides)


def test_revision_enforces_operation_specific_provenance():
    with pytest.raises(InvalidModelError, match="merge provenance"):
        _revision(revision=2, operation="merge", source_revision=1)
    with pytest.raises(InvalidModelError, match="non-merge"):
        _revision(merge_provenance=_provenance())


@pytest.mark.parametrize(
    "overrides",
    [
        {"source_history_id": "part.root"},
        {"source_revision": True},
        {"source_revision": 0},
        {"source_sha256": "bad"},
        {"root_history_id": "INVALID"},
        {"fork_revision": 3},
        {"fork_sha256": "bad"},
        {"algorithm_version": " "},
    ],
)
def test_merge_provenance_rejects_malformed_public_metadata(overrides):
    with pytest.raises(InvalidModelError):
        _provenance(**overrides)


@pytest.mark.parametrize(
    "overrides",
    [
        {"branch_history_id": "../branch"},
        {"branch_history_id": "part.root"},
        {"branch_name": "Bad Name"},
        {"fork_revision": False},
        {"fork_sha256": "bad"},
        {"created_at": ""},
        {"created_at": "not-a-timestamp"},
        {"created_at": "2026-11-29T00:00:00"},
    ],
)
def test_branch_rejects_malformed_public_metadata(overrides):
    values = {
        "branch_history_id": "part.branch",
        "root_history_id": "part.root",
        "branch_name": "experiment",
        "fork_revision": 1,
        "fork_sha256": "d" * 64,
        "created_at": "2026-11-29T00:00:00+00:00",
    }
    values.update(overrides)
    with pytest.raises(InvalidModelError):
        FeatureHistoryBranch(**values)


@pytest.mark.parametrize(
    "values",
    [
        ("part.root", 1, True, True, 0, 0),
        ("part.root", 1, False, False, 1, 0),
        ("part.root", 2, True, False, 1, 1),
        ("../root", 1, False, False, 0, 0),
        ("part.root", True, False, False, 0, 0),
        ("part.root", 1, False, False, -1, 0),
    ],
)
def test_navigation_state_rejects_inconsistent_or_invalid_values(values):
    with pytest.raises(InvalidModelError):
        FeatureHistoryNavigationState(*values)


def test_public_contract_records_accept_valid_metadata():
    provenance = _provenance()
    revision = _revision(
        revision=3,
        operation="merge",
        source_revision=2,
        merge_provenance=provenance,
    )
    branch = FeatureHistoryBranch(
        "part.branch", "part.root", "experiment", 1, "c" * 64,
        "2026-11-29T00:00:00+00:00",
    )
    navigation = FeatureHistoryNavigationState("part.root", 3, True, False, 2, 0)

    assert revision.merge_provenance == provenance
    assert branch.branch_history_id == "part.branch"
    assert navigation.to_dict()["undo_depth"] == 2
