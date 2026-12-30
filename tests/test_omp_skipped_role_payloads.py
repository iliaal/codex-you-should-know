"""Ignored omp roles keep branch identity, not their message payloads."""

import hashlib
import json
import tracemalloc
from pathlib import Path

import pytest
from test_omp_transcript import assistant_entry, user_entry, write_omp_session

from you_should_know.transcript import (
    TranscriptChanged,
    TranscriptFormatError,
    last_assistant_message,
    read_since_snapshot,
    read_snapshot,
    read_transcript,
)

SKIPPED_ROLES = [
    "developer",
    "bashExecution",
    "pythonExecution",
    "hookMessage",
    "fileMention",
    "branchSummary",
    "compactionSummary",
]


@pytest.mark.parametrize("role", SKIPPED_ROLES)
@pytest.mark.parametrize("payload", [None, 42, [None], {"nested": {"content": [None]}}])
def test_skipped_role_preserves_branch_and_hash(tmp_path, role, payload):
    root = user_entry("root", None, "Inspect inventory.")
    ignored = {
        "type": "message",
        "id": "ignored",
        "parentId": "root",
        "message": {"role": role, "content": payload, "output": "ignored payload"},
    }
    leaf = assistant_entry("leaf", "ignored", "Checked.")
    selection = {**ignored, "id": "selection", "parentId": "root", "activeLeafId": "ignored"}
    path = write_omp_session(tmp_path / "branch.jsonl", [root, ignored, selection])
    checkpoint = {}
    unknown = {}
    text, offset = read_snapshot(path, reader="omp", checkpoint=checkpoint, unknown_types=unknown)
    assert text == read_transcript(path, reader="omp", leaf_id="root")
    assert unknown == {}
    assert checkpoint["leaf_id"] == "ignored"
    assert checkpoint["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert last_assistant_message(path, reader="omp") == ""
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(leaf) + "\n")
    delta, end = read_since_snapshot(
        path, offset, reader="omp", expected_checkpoint=checkpoint, adopt_advanced_leaf=True
    )
    assert "Checked." in delta and "ignored payload" not in delta
    assert last_assistant_message(path, reader="omp") == "Checked."
    assert end == path.stat().st_size
    path.write_bytes(path.read_bytes().replace(b"ignored payload", b"ignored payloAd", 1))
    with pytest.raises(TranscriptChanged, match="prefix changed"):
        read_since_snapshot(path, offset, reader="omp", expected_checkpoint=checkpoint)


@pytest.mark.parametrize("role", [None, 42, [], {"nested": None}, "future_message"])
def test_unknown_role_is_still_counted(tmp_path, role):
    path = write_omp_session(
        tmp_path / "unknown.jsonl",
        [
            {
                "type": "message",
                "id": "entry",
                "parentId": None,
                "message": {"role": role, "content": [None]},
            }
        ],
    )
    unknown = {}
    assert read_snapshot(path, reader="omp", unknown_types=unknown)[0] == ""
    assert unknown == {
        "message:future_message" if role == "future_message" else "message:<missing>": 1
    }


@pytest.mark.parametrize("message", [None, [None], 17])
def test_malformed_message_object_still_fails(tmp_path, message):
    row = {"type": "message", "id": "entry", "parentId": None, "message": message}
    path = write_omp_session(tmp_path / "bad.jsonl", [row])
    with pytest.raises(TranscriptFormatError, match="missing its message object"):
        read_snapshot(path, reader="omp")
    with pytest.raises(TranscriptFormatError, match="missing its message object"):
        last_assistant_message(path, reader="omp")


def test_manual_execution_output_does_not_accumulate(tmp_path: Path):
    entries = [user_entry("root", None, "Check the shipment importer.")]
    parent = "root"
    for index in range(80):
        entry_id = f"manual-{index}"
        output = "\n".join(
            f"{n:04d} inventory item {index:03d}: quantity={n % 100:02d} status=matched"
            for n in range(800)
        )
        message = {
            "role": "bashExecution" if index % 2 == 0 else "pythonExecution",
            "output": output,
            "exitCode": 0,
            "cancelled": False,
            "truncated": False,
            "timestamp": 1798600000 + index,
        }
        if index % 2 == 0:
            message["command"] = "python scripts/check_inventory.py"
        else:
            message["code"] = "check_inventory(batch)"
        entries.append({"type": "message", "id": entry_id, "parentId": parent, "message": message})
        parent = entry_id
    entries.append(assistant_entry("leaf", parent, "All batches reviewed."))
    path = write_omp_session(tmp_path / "manual.jsonl", entries)
    del entries, message, output
    checkpoint = {}
    tracemalloc.start()
    try:
        text, offset = read_snapshot(path, reader="omp", checkpoint=checkpoint)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert "All batches reviewed." in text and "inventory item" not in text
    assert checkpoint["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert offset == path.stat().st_size
    assert peak < 3 * 1024 * 1024
