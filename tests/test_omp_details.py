"""Structured tool details are not visible evidence, but remain checkpointed."""

from __future__ import annotations

import hashlib
import json
import tracemalloc
from copy import deepcopy
from pathlib import Path

import pytest
from test_omp_transcript import (
    _content_entry,
    assistant_entry,
    user_entry,
    write_omp_session,
)

from you_should_know.transcript import (
    TranscriptChanged,
    TranscriptFormatError,
    last_assistant_message,
    read_since_snapshot,
    read_snapshot,
    read_transcript,
)

ROLES = ["assistant", "user", "toolResult", "custom", "custom_message"]


def _payload(entry: dict) -> dict:
    return entry if entry["type"] == "custom_message" else entry["message"]


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("details", [None, 123, [None, {"data": "metadata"}], {"data": "metadata"}])
def test_details_do_not_change_frames_or_checkpoint(
    tmp_path: Path, role: str, details: object
) -> None:
    entry = _content_entry(role, "entry", "root", [{"type": "text", "text": "Visible result."}])
    if role == "assistant":
        _payload(entry)["content"].append(
            {
                "type": "toolCall",
                "name": "read",
                "id": "call",
                "arguments": {"path": "inventory.json", "details": {"value": "argument data"}},
            }
        )
    plain = [user_entry("root", None, "Inspect records."), entry]
    enriched = deepcopy(plain)
    _payload(enriched[-1])["details"] = details
    path = write_omp_session(tmp_path / "with.jsonl", enriched)
    control = write_omp_session(tmp_path / "plain.jsonl", plain)

    checkpoint: dict[str, str] = {}
    unknown: dict[str, int] = {}
    text, offset = read_snapshot(path, reader="omp", checkpoint=checkpoint, unknown_types=unknown)
    clean_unknown: dict[str, int] = {}
    assert text == read_snapshot(control, reader="omp", unknown_types=clean_unknown)[0]
    assert unknown == clean_unknown
    if role == "assistant":
        assert "argument data" in text
    assert read_transcript(path, reader="omp") == text
    assert last_assistant_message(path, reader="omp") == last_assistant_message(
        control, reader="omp"
    )
    assert checkpoint["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert offset == path.stat().st_size
    assert checkpoint["leaf_id"] == "entry"

    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(assistant_entry("next", "entry", "Next.")) + "\n")
    assert (
        "Next."
        in read_since_snapshot(
            path, offset, reader="omp", expected_checkpoint=checkpoint, adopt_advanced_leaf=True
        )[0]
    )
    # Details are discarded only from the branch index, not the raw-byte identity.
    raw = path.read_bytes()
    changed = raw.replace(b'"details":', b'"detailS":', 1)
    assert changed != raw
    path.write_bytes(changed)
    with pytest.raises(TranscriptChanged, match="prefix changed"):
        read_since_snapshot(path, offset, reader="omp", expected_checkpoint=checkpoint)


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize(
    "bad", [None, 42, [None], [{"type": "text", "text": None}], [{"type": "text", "text": [None]}]]
)
def test_details_do_not_hide_malformed_content(tmp_path: Path, role: str, bad: object) -> None:
    entry = _content_entry(role, "entry", None, bad)
    _payload(entry)["details"] = {"content": [{"type": "text", "text": "not the content"}]}
    path = write_omp_session(tmp_path / "bad.jsonl", [entry])
    with pytest.raises(TranscriptFormatError):
        read_snapshot(path, reader="omp")
    with pytest.raises(TranscriptFormatError):
        last_assistant_message(path, reader="omp")


def test_task_details_do_not_accumulate_in_branch_index(tmp_path: Path) -> None:
    entries = [user_entry("root", None, "Review the inventory importer.")]
    parent = "root"
    for index in range(96):
        call_id = f"task-{index}"
        assistant = f"call-{index}"
        entries.append(
            assistant_entry(
                assistant,
                parent,
                [
                    {
                        "type": "toolCall",
                        "id": call_id,
                        "name": "task",
                        "arguments": {"task": "review"},
                    }
                ],
                stop_reason="toolUse",
            )
        )
        entry_id = f"result-{index}"
        row = _content_entry(
            "toolResult",
            entry_id,
            assistant,
            [{"type": "text", "text": f"Reviewed batch {index}; no errors."}],
        )
        row["message"]["toolCallId"] = call_id
        row["message"]["toolName"] = "task"
        row["message"]["details"] = {
            "structuredOutput": {
                "data": [
                    {"row": n, "status": "ok", "trace": "warehouse-inventory" * 16}
                    for n in range(100)
                ],
                "validation": "valid",
            }
        }
        entries.append(row)
        parent = entry_id
    entries.append(assistant_entry("leaf", parent, "All batches reviewed."))
    path = write_omp_session(tmp_path / "details.jsonl", entries)
    del entries
    checkpoint: dict[str, str] = {}
    tracemalloc.start()
    try:
        text, offset = read_snapshot(path, reader="omp", checkpoint=checkpoint)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert "All batches reviewed." in text and "warehouse-inventory" not in text
    assert checkpoint["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert offset == path.stat().st_size
    assert peak < 3 * 1024 * 1024
