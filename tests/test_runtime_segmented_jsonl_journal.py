import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from universal_platform.runtime.evidence.segmented_jsonl_journal import (
    SegmentedJsonlHashChainJournal,
)


def make_journal(root, *, max_segments=8):
    return SegmentedJsonlHashChainJournal(
        root, filename_prefix="test-pool", max_record_bytes=4096,
        max_segment_bytes=65536, max_segments=max_segments
    )


def test_segment_rotation_preserves_global_sequence_and_hash_continuity(tmp_path):
    journal = make_journal(tmp_path)
    first = journal.append({
        "event_type": "POOL_INITIALIZED", "schema_version": 1, "pool_id": "test-pool"
    })
    rotation = journal.rotate()
    after = journal.append({
        "event_type": "LEASE_ACQUIRED", "schema_version": 1,
        "pool_id": "test-pool", "lease_id": "lease-1"
    })
    records = journal.read_all()
    assert [record["sequence"] for record in records] == [1, 2, 3]
    assert records[1]["event_type"] == "SEGMENT_STARTED"
    assert records[1]["previous_hash"] == first["record_hash"]
    assert records[1]["prior_head_hash"] == first["record_hash"]
    assert after["previous_hash"] == rotation["anchor_hash"]
    assert journal.verify() == (3, 0, after["record_hash"])


def test_segment_transaction_receives_verified_records_from_all_segments(tmp_path):
    journal = make_journal(tmp_path)
    journal.append({"event_type": "FIRST"})
    journal.rotate()

    def transaction(records):
        assert [item["event_type"] for item in records] == ["FIRST", "SEGMENT_STARTED"]
        with pytest.raises(TypeError):
            records[0]["event_type"] = "changed"
        return ({"event_type": "SECOND"},)

    appended = journal.append_transaction(transaction)
    assert appended[0]["sequence"] == 3
    assert [item["event_type"] for item in journal.read_all()] == [
        "FIRST", "SEGMENT_STARTED", "SECOND"
    ]


def test_segment_rotation_retention_quota_fails_closed_without_losing_append(tmp_path):
    journal = make_journal(tmp_path, max_segments=2)
    journal.append({"event_type": "FIRST"})
    journal.rotate()
    with pytest.raises(ValueError, match="retention quota"):
        journal.rotate()
    appended = journal.append({"event_type": "STILL_WRITABLE"})
    assert appended["sequence"] == 3
    assert journal.verify()[0] == 3


def test_segment_manifest_endpoint_tampering_is_detected(tmp_path):
    journal = make_journal(tmp_path)
    journal.append({"event_type": "FIRST"})
    journal.rotate()
    manifest_path = tmp_path / "test-pool.segments.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["segments"][0]["end_hash"] = "f" * 64
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="endpoint"):
        journal.verify()


def test_segmented_journal_serializes_concurrent_writers_across_instances(tmp_path):
    journals = tuple(make_journal(tmp_path) for _ in range(4))
    journals[0].append({"event_type": "START"})

    def append(index):
        journals[index % len(journals)].append({"event_type": f"EVENT-{index}"})

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(append, range(24)))
    records = journals[1].read_all()
    assert len(records) == 25
    assert [record["sequence"] for record in records] == list(range(1, 26))
    assert journals[2].verify()[0] == 25


def test_missing_manifest_with_orphan_segment_fails_closed(tmp_path):
    (tmp_path / "test-pool-segment-000001.jsonl").write_text("orphan\n", encoding="utf-8")
    journal = make_journal(tmp_path)
    with pytest.raises(ValueError, match="manifest is missing"):
        journal.verify()


def test_manifest_switch_failure_keeps_previous_manifest_authoritative(tmp_path, monkeypatch):
    journal = make_journal(tmp_path)
    first = journal.append({"event_type": "FIRST"})
    real_replace = SegmentedJsonlHashChainJournal._replace_manifest

    def fail_replace(_source, _destination):
        raise OSError("simulated manifest replace failure")

    monkeypatch.setattr(
        SegmentedJsonlHashChainJournal, "_replace_manifest", staticmethod(fail_replace)
    )
    with pytest.raises(OSError, match="manifest replace failure"):
        journal.rotate()

    monkeypatch.setattr(
        SegmentedJsonlHashChainJournal, "_replace_manifest", staticmethod(real_replace)
    )
    assert journal.read_all()[0]["record_hash"] == first["record_hash"]
    assert journal.verify()[0] == 1
    with pytest.raises(ValueError, match="orphan journal segment"):
        journal.rotate()


def test_segment_symlink_is_rejected_before_reading_target(tmp_path):
    journal = make_journal(tmp_path)
    journal.append({"event_type": "FIRST"})
    target = tmp_path / "outside.jsonl"
    target.write_text("must not be read\\n", encoding="utf-8")
    segment = tmp_path / "test-pool-segment-000001.jsonl"
    segment.unlink()
    try:
        segment.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is unavailable on this runner")
    with pytest.raises(ValueError, match="symbolic link"):
        journal.verify()


def test_manifest_initial_hash_requires_lowercase_sha256_hex(tmp_path):
    journal = make_journal(tmp_path)
    journal.append({"event_type": "FIRST"})
    manifest_path = tmp_path / "test-pool.segments.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["segments"][0]["initial_hash"] = "g" * 64
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="initial hash"):
        journal.verify()
