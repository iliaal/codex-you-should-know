"""Synthetic omp session transcript fixtures; no captured user conversations."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tracemalloc
from pathlib import Path

import pytest

from you_should_know.assessment import AssessmentError, parse_finding
from you_should_know.transcript import (
    TranscriptChanged,
    TranscriptError,
    TranscriptFormatError,
    TranscriptUnavailable,
    last_assistant_message,
    read_since_snapshot,
    read_snapshot,
    read_transcript,
)


def make_title_slot(title: str = "") -> str:
    payload = {
        "type": "title",
        "v": 1,
        "title": title,
        "updatedAt": "2026-12-20T00:00:00.000Z",
        "pad": "",
    }
    base = json.dumps(payload, separators=(",", ":"))
    pad_len = max(0, 255 - len(base))
    payload["pad"] = " " * pad_len
    line = json.dumps(payload, separators=(",", ":")) + "\n"
    assert len(line.encode("utf-8")) == 256
    return line


def make_header(session_id: str = "sess-omp-1", cwd: str = "/tmp/project") -> dict:
    return {
        "type": "session",
        "version": 3,
        "id": session_id,
        "timestamp": "2026-12-20T00:00:00.000Z",
        "cwd": cwd,
    }


def write_omp_session(
    path: Path,
    entries: list[dict],
    *,
    include_title: bool = True,
    session_id: str = "sess-omp-1",
    tail: str = "",
) -> Path:
    parts: list[str] = []
    if include_title:
        parts.append(make_title_slot())
    parts.append(json.dumps(make_header(session_id), separators=(",", ":")) + "\n")
    for entry in entries:
        parts.append(json.dumps(entry, separators=(",", ":")) + "\n")
    if tail:
        parts.append(tail)
    path.write_text("".join(parts), encoding="utf-8")
    return path


def user_entry(
    entry_id: str,
    parent_id: str | None,
    text: str,
    *,
    attribution: str | None = None,
    as_blocks: bool = True,
) -> dict:
    message: dict = {
        "role": "user",
        "content": [{"type": "text", "text": text}] if as_blocks else text,
        "timestamp": 1700000000000,
    }
    if attribution is not None:
        message["attribution"] = attribution
    return {
        "type": "message",
        "id": entry_id,
        "parentId": parent_id,
        "timestamp": "2026-12-20T00:00:01.000Z",
        "message": message,
    }


def assistant_entry(
    entry_id: str,
    parent_id: str | None,
    content: list[dict] | str,
    *,
    stop_reason: str = "stop",
) -> dict:
    return {
        "type": "message",
        "id": entry_id,
        "parentId": parent_id,
        "timestamp": "2026-12-20T00:00:02.000Z",
        "message": {
            "role": "assistant",
            "content": content,
            "stopReason": stop_reason,
            "timestamp": 1700000000001,
        },
    }


def tool_result_entry(
    entry_id: str,
    parent_id: str | None,
    call_id: str,
    text: str,
    *,
    tool_name: str = "write",
    is_error: bool = False,
) -> dict:
    return {
        "type": "message",
        "id": entry_id,
        "parentId": parent_id,
        "timestamp": "2026-12-20T00:00:03.000Z",
        "message": {
            "role": "toolResult",
            "toolCallId": call_id,
            "toolName": tool_name,
            "content": [{"type": "text", "text": text}],
            "isError": is_error,
            "timestamp": 1700000000002,
        },
    }


@pytest.mark.parametrize("include_title", [True, False])
def test_omp_reads_title_slot_and_legacy_header_with_tool_frames(
    tmp_path: Path, include_title: bool
) -> None:
    path = write_omp_session(
        tmp_path / "session.jsonl",
        [
            user_entry("e1", None, "Keep existing settings when adding dark_mode."),
            assistant_entry(
                "e2",
                "e1",
                [
                    {"type": "thinking", "thinking": "INTERNAL_THINKING_SECRET"},
                    {"type": "text", "text": "Updating settings now."},
                    {
                        "type": "toolCall",
                        "id": "tc1",
                        "name": "write",
                        "arguments": {"path": "settings.json", "content": '{"dark_mode":true}'},
                    },
                ],
                stop_reason="toolUse",
            ),
            tool_result_entry(
                "e3", "e2", "tc1", "Wrote settings.json (overwrote 4 keys).", is_error=False
            ),
            assistant_entry(
                "e4",
                "e3",
                [{"type": "text", "text": "Done, added dark_mode."}],
                stop_reason="stop",
            ),
        ],
        include_title=include_title,
    )
    rendered = read_transcript(path, reader="omp", leaf_id="e4")
    assert "INTERNAL_THINKING_SECRET" not in rendered
    assert rendered == (
        "[user; chars=45]\nKeep existing settings when adding dark_mode.\n\n"
        "[assistant; chars=22]\nUpdating settings now.\n\n"
        "[tool call: write; id=tc1; chars=60]\n"
        '{"path": "settings.json", "content": "{\\"dark_mode\\":true}"}\n\n'
        "[tool result: id=tc1; chars=39]\nWrote settings.json (overwrote 4 keys).\n\n"
        "[assistant final; chars=22]\nDone, added dark_mode."
    )


def test_omp_agent_attribution_custom_messages_thinking_and_error_tool_results(
    tmp_path: Path,
) -> None:
    path = write_omp_session(
        tmp_path / "session.jsonl",
        [
            user_entry("e1", None, "Human prompt text.", attribution=None, as_blocks=False),
            user_entry("e2", "e1", "Agent injected steering.", attribution="agent"),
            {
                "type": "custom_message",
                "id": "e3",
                "parentId": "e2",
                "timestamp": "2026-12-20T00:00:01.500Z",
                "customType": "plan-note",
                "content": "Visible extension context.",
                "display": True,
                "attribution": "agent",
            },
            {
                "type": "custom_message",
                "id": "e4",
                "parentId": "e3",
                "timestamp": "2026-12-20T00:00:01.600Z",
                "customType": "hidden-note",
                "content": "HIDDEN_CUSTOM_SECRET",
                "display": False,
                "attribution": "agent",
            },
            {
                "type": "custom_message",
                "id": "e5",
                "parentId": "e4",
                "timestamp": "2026-12-20T00:00:01.700Z",
                "customType": "ui-only",
                "content": "EXCLUDED_FROM_CONTEXT_SECRET",
                "display": True,
                "excludeFromContext": True,
                "attribution": "user",
            },
            {
                "type": "message",
                "id": "e6",
                "parentId": "e5",
                "timestamp": "2026-12-20T00:00:01.800Z",
                "message": {
                    "role": "custom",
                    "customType": "skill-prompt",
                    "content": "Displayed custom role message.",
                    "display": True,
                    "attribution": "user",
                    "timestamp": 1700000000005,
                },
            },
            assistant_entry(
                "e7",
                "e6",
                [
                    {"type": "thinking", "thinking": "SECRET_THOUGHT"},
                    {"type": "redactedThinking", "data": "SECRET_REDACTED"},
                    {"type": "image", "data": "SECRET_IMG", "mimeType": "image/png"},
                    {"type": "text", "text": "Running check."},
                ],
                stop_reason="toolUse",
            ),
            tool_result_entry(
                "e8", "e7", "tc-err", "Permission denied writing /etc/hosts", is_error=True
            ),
        ],
    )
    unknown: dict[str, int] = {}
    rendered, _ = read_snapshot(path, reader="omp", leaf_id="e8", unknown_types=unknown)
    assert unknown == {}
    assert "HIDDEN_CUSTOM_SECRET" not in rendered
    assert "EXCLUDED_FROM_CONTEXT_SECRET" not in rendered
    assert "SECRET_THOUGHT" not in rendered
    assert "SECRET_REDACTED" not in rendered
    assert "SECRET_IMG" not in rendered
    assert "[user; chars=18]\nHuman prompt text." in rendered
    assert "[agent-injected; chars=24]\nAgent injected steering." in rendered
    assert "[user; chars=24]\nAgent injected steering." not in rendered
    assert (
        "[extension message: plan-note; attribution=agent; chars=26]\nVisible extension context."
        in rendered
    )
    assert (
        "[extension message: skill-prompt; attribution=user; chars=30]\n"
        "Displayed custom role message." in rendered
    )
    assert "[tool result: id=tc-err; chars=36]\nPermission denied writing /etc/hosts" in rendered

    # Custom extension messages cannot satisfy tool-result evidence requirements.
    with pytest.raises(AssessmentError, match="tool-result"):
        parse_finding(
            {
                "no_finding": None,
                "finding": {
                    "topic": "custom message quote only",
                    "summary": "Custom message cannot be tool evidence.",
                    "explanation": "Quotes only extension context.",
                    "evidence": ["Visible extension context."],
                    "agent_still_working": False,
                    "assistant_claim": False,
                },
            },
            rendered,
        )
    # Error tool results DO satisfy tool-result evidence requirements.
    finding = parse_finding(
        {
            "no_finding": None,
            "finding": {
                "topic": "hosts write failed",
                "summary": "Writing /etc/hosts failed with permission denied.",
                "explanation": "Tool returned an error.",
                "evidence": ["Permission denied writing /etc/hosts"],
                "agent_still_working": False,
                "assistant_claim": False,
            },
        },
        rendered,
    )
    assert finding is not None


def test_omp_unknown_entry_types_and_roles_are_counted_while_known_skipped_are_silent(
    tmp_path: Path,
) -> None:
    entries: list[dict] = [
        {"type": "model_change", "id": "s1", "parentId": None, "model": "anthropic/claude"},
        {"type": "thinking_level_change", "id": "s2", "parentId": "s1", "thinkingLevel": "high"},
        {"type": "model_usage", "id": "s3", "parentId": "s2", "purpose": "title"},
        {"type": "service_tier_change", "id": "s4", "parentId": "s3", "serviceTier": None},
        {"type": "model_preset", "id": "s5", "parentId": "s4", "preset": None},
        {"type": "sampling_change", "id": "s6", "parentId": "s5", "sampling": {}},
        {"type": "compaction", "id": "s7", "parentId": "s6", "summary": "old"},
        {"type": "branch_summary", "id": "s8", "parentId": "s7", "summary": "branch"},
        {"type": "custom", "id": "s9", "parentId": "s8", "customType": "ext", "data": {}},
        {"type": "label", "id": "s10", "parentId": "s9", "targetId": "s1", "label": "pin"},
        {"type": "title_change", "id": "s11", "parentId": "s10", "title": "t", "source": "auto"},
        {"type": "ttsr_injection", "id": "s12", "parentId": "s11", "injectedRules": []},
        {"type": "credential_pin", "id": "s13", "parentId": "s12", "provider": "x", "hash": "h"},
        {"type": "session_init", "id": "s14", "parentId": "s13", "systemPrompt": []},
        {"type": "mode_change", "id": "s15", "parentId": "s14", "mode": "none"},
    ]
    prev = "s15"
    for idx, role in enumerate(
        (
            "developer",
            "bashExecution",
            "pythonExecution",
            "hookMessage",
            "fileMention",
            "branchSummary",
            "compactionSummary",
        )
    ):
        eid = f"r{idx}"
        entries.append(
            {
                "type": "message",
                "id": eid,
                "parentId": prev,
                "message": {"role": role, "content": "x"},
            }
        )
        prev = eid
    entries.extend(
        [
            {"type": "future_widget", "id": "u1", "parentId": prev},
            {"id": "u2", "parentId": "u1"},
            {
                "type": "message",
                "id": "u3",
                "parentId": "u2",
                "message": {"role": "futureRole", "content": "ignored"},
            },
            user_entry("m1", "u3", "Check my settings."),
            tool_result_entry("m2", "m1", "c1", "settings overwritten"),
        ]
    )
    path = write_omp_session(tmp_path / "unknowns.jsonl", entries)
    unknown: dict[str, int] = {}
    rendered, _ = read_snapshot(path, reader="omp", leaf_id="m2", unknown_types=unknown)
    assert unknown == {"future_widget": 1, "<missing>": 1, "message:futureRole": 1}
    assert "Check my settings." in rendered
    assert "settings overwritten" in rendered


def test_omp_active_branch_excludes_abandoned_branch_and_pre_reset_entries(
    tmp_path: Path,
) -> None:
    path = write_omp_session(
        tmp_path / "branched.jsonl",
        [
            user_entry("r1", None, "PRE_CLEAR_TEXT"),
            user_entry("abandoned1", "r1", "ABANDONED_BRANCH_TEXT"),
            {"type": "reset_boundary", "id": "clr1", "parentId": "r1"},
            user_entry("live1", "clr1", "LIVE_BRANCH_TEXT"),
            tool_result_entry("live2", "live1", "c1", "LIVE_TOOL_OUTPUT"),
            user_entry("alt1", "clr1", "ALT_BRANCH_TEXT"),
            tool_result_entry("alt2", "alt1", "c2", "ALT_TOOL_OUTPUT"),
        ],
    )
    live_text = read_transcript(path, reader="omp", leaf_id="live2")
    alt_text = read_transcript(path, reader="omp", leaf_id="alt2")
    assert "LIVE_BRANCH_TEXT" in live_text
    assert "LIVE_TOOL_OUTPUT" in live_text
    assert "PRE_CLEAR_TEXT" not in live_text
    assert "ABANDONED_BRANCH_TEXT" not in live_text
    assert "ALT_BRANCH_TEXT" not in live_text
    assert "ALT_BRANCH_TEXT" in alt_text
    assert "LIVE_BRANCH_TEXT" not in alt_text
    assert live_text != alt_text


def test_omp_unreadable_file_and_missing_leaf_raise_transcript_unavailable(
    tmp_path: Path,
) -> None:
    with pytest.raises(TranscriptUnavailable):
        read_snapshot(tmp_path / "missing.jsonl", reader="omp", leaf_id="e1")
    with pytest.raises(TranscriptUnavailable):
        read_snapshot(tmp_path, reader="omp", leaf_id="e1")

    valid = write_omp_session(tmp_path / "valid.jsonl", [user_entry("e1", None, "Hello")])
    with pytest.raises(TranscriptUnavailable, match="not found"):
        read_snapshot(valid, reader="omp", leaf_id="missing-leaf")

    if os.geteuid() != 0:
        unreadable = write_omp_session(tmp_path / "denied.jsonl", [user_entry("e1", None, "Hello")])
        unreadable.chmod(0)
        try:
            with pytest.raises(TranscriptUnavailable):
                read_snapshot(unreadable, reader="omp", leaf_id="e1")
        finally:
            unreadable.chmod(stat.S_IRUSR | stat.S_IWUSR)


@pytest.mark.parametrize(
    "content",
    [
        "",
        "not json at all\n",
        '{"type":"session_meta","payload":{"cli_version":"0.162.1"}}\n',
        '{"type":"other","id":"1"}\n',
        make_title_slot()
        + '{"type":"message","id":"e1","parentId":null,"message":{"role":"user","content":"hi"}}\n',
        make_title_slot(),
        '{"type":"session","version":3}\n',
        '["not-an-object"]\n',
    ],
)
def test_omp_rejects_malformed_wrong_header_and_codex_rollout(tmp_path: Path, content: str) -> None:
    path = tmp_path / "bad.jsonl"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(TranscriptFormatError):
        read_snapshot(path, reader="omp", leaf_id="e1")


def test_omp_rejects_malformed_completed_line_cycle_missing_ancestor_and_tolerates_incomplete_tail(
    tmp_path: Path,
) -> None:
    malformed = write_omp_session(
        tmp_path / "malformed.jsonl",
        [user_entry("e1", None, "Hello")],
        tail="{broken json\n",
    )
    with pytest.raises(TranscriptFormatError, match="Invalid JSONL"):
        read_snapshot(malformed, reader="omp", leaf_id="e1")

    cycle = write_omp_session(
        tmp_path / "cycle.jsonl",
        [
            user_entry("a", "b", "First"),
            user_entry("b", "a", "Second"),
        ],
    )
    with pytest.raises(TranscriptFormatError, match="cycle"):
        read_snapshot(cycle, reader="omp", leaf_id="b")

    missing_ancestor = write_omp_session(
        tmp_path / "orphan.jsonl",
        [user_entry("child", "gone-parent", "Orphan")],
    )
    with pytest.raises(TranscriptFormatError, match="Missing ancestor"):
        read_snapshot(missing_ancestor, reader="omp", leaf_id="child")

    incomplete = write_omp_session(
        tmp_path / "incomplete.jsonl",
        [user_entry("e1", None, "Complete message")],
        tail='{"type":"message","id":"e2","parentId":"e1"',
    )
    checkpoint: dict[str, str] = {}
    rendered, cursor = read_snapshot(incomplete, reader="omp", leaf_id="e1", checkpoint=checkpoint)
    assert "Complete message" in rendered
    assert "[Incomplete final transcript record omitted]" in rendered
    assert cursor < incomplete.stat().st_size


def test_omp_checkpoint_branch_divergence_reset_and_same_branch_advance(tmp_path: Path) -> None:
    path = write_omp_session(
        tmp_path / "ckpt.jsonl",
        [
            user_entry("e1", None, "Preserve settings."),
            tool_result_entry("e2", "e1", "c1", "Overwrote settings.json"),
        ],
    )
    checkpoint: dict[str, str] = {}
    _, offset = read_snapshot(path, reader="omp", leaf_id="e2", checkpoint=checkpoint)
    assert checkpoint["leaf_id"] == "e2"
    assert checkpoint["boundary_id"] == ""

    # Append a turn on the SAME branch -> adopted and visible in delta.
    with path.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                assistant_entry("e3", "e2", [{"type": "text", "text": "Restored settings."}]),
                separators=(",", ":"),
            )
            + "\n"
        )
    updated: dict[str, str] = {}
    delta, _ = read_since_snapshot(
        path,
        offset,
        reader="omp",
        leaf_id="e2",
        expected_checkpoint=checkpoint,
        checkpoint=updated,
        adopt_advanced_leaf=True,
    )
    assert "Restored settings." in delta
    assert "Preserve settings." not in delta
    assert updated["leaf_id"] == "e3"

    # Append a sibling branch off e1 (does NOT contain e2) -> TranscriptChanged.
    branch_path = write_omp_session(
        tmp_path / "diverge.jsonl",
        [
            user_entry("e1", None, "Preserve settings."),
            tool_result_entry("e2", "e1", "c1", "Overwrote settings.json"),
        ],
    )
    ckpt2: dict[str, str] = {}
    _, off2 = read_snapshot(branch_path, reader="omp", leaf_id="e2", checkpoint=ckpt2)
    with branch_path.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(user_entry("e3_other", "e1", "Different branch"), separators=(",", ":"))
            + "\n"
        )
    with pytest.raises(TranscriptChanged):
        read_since_snapshot(
            branch_path,
            off2,
            reader="omp",
            leaf_id="e3_other",
            expected_checkpoint=ckpt2,
            adopt_advanced_leaf=True,
        )
    with pytest.raises(TranscriptChanged):
        read_since_snapshot(
            branch_path,
            off2,
            reader="omp",
            leaf_id="e2",
            expected_checkpoint=ckpt2,
            adopt_advanced_leaf=True,
        )

    # Append /clear reset_boundary after e2 -> TranscriptChanged even with unchanged prefix!
    clear_path = write_omp_session(
        tmp_path / "clear.jsonl",
        [
            user_entry("e1", None, "Preserve settings."),
            tool_result_entry("e2", "e1", "c1", "Overwrote settings.json"),
        ],
    )
    ckpt3: dict[str, str] = {}
    _, off3 = read_snapshot(clear_path, reader="omp", leaf_id="e2", checkpoint=ckpt3)
    with clear_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"type": "reset_boundary", "id": "clr1", "parentId": "e2"}) + "\n")
        handle.write(json.dumps(user_entry("e3", "clr1", "Fresh start")) + "\n")
    with pytest.raises(TranscriptChanged):
        read_since_snapshot(
            clear_path,
            off3,
            reader="omp",
            leaf_id="e3",
            expected_checkpoint=ckpt3,
            adopt_advanced_leaf=True,
        )
    with pytest.raises(TranscriptChanged):
        read_since_snapshot(
            clear_path,
            off3,
            reader="omp",
            leaf_id="e2",
            expected_checkpoint=ckpt3,
            adopt_advanced_leaf=True,
        )


def test_omp_last_assistant_message_and_codex_reader_rejects_omp_file(tmp_path: Path) -> None:
    path = write_omp_session(
        tmp_path / "session.jsonl",
        [
            user_entry("e1", None, "Hello"),
            assistant_entry("e2", "e1", [{"type": "text", "text": "Branch A reply"}]),
            assistant_entry("e3", "e1", [{"type": "text", "text": "Branch B reply"}]),
        ],
    )
    assert last_assistant_message(path, reader="omp", leaf_id="e2") == "Branch A reply"
    assert last_assistant_message(path, reader="omp", leaf_id="e3") == "Branch B reply"
    with pytest.raises(TranscriptError):
        read_transcript(path)


def test_omp_budget_prioritizes_real_users_over_agent_injected(tmp_path: Path) -> None:
    entries: list[dict] = [
        user_entry("u1", None, "REAL_USER_1"),
        user_entry("u2", "u1", "REAL_USER_2"),
        user_entry("u3", "u2", "REAL_USER_3"),
    ]
    prev = "u3"
    for i in range(6):
        aid = f"ag{i}"
        entries.append(
            user_entry(aid, prev, f"AGENT_INJECTED_{i} " + ("x" * 200), attribution="agent")
        )
        prev = aid
    path = write_omp_session(tmp_path / "budget.jsonl", entries)
    rendered = read_transcript(path, max_chars=500, reader="omp", leaf_id=prev)
    assert "REAL_USER_1" in rendered
    assert "REAL_USER_2" in rendered
    assert "REAL_USER_3" in rendered


def test_omp_adopt_advanced_leaf_ignores_preexisting_abandoned_sibling_after_leaf(
    tmp_path: Path,
) -> None:
    path = write_omp_session(
        tmp_path / "abandoned-tail.jsonl",
        [
            user_entry("e1", None, "Preserve settings."),
            tool_result_entry("e2", "e1", "c1", "Overwrote settings.json"),
            user_entry("abandoned", "e1", "Older abandoned sibling physically after e2"),
        ],
    )
    checkpoint: dict[str, str] = {}
    _, offset = read_snapshot(path, reader="omp", leaf_id="e2", checkpoint=checkpoint)
    delta, cursor = read_since_snapshot(
        path,
        offset,
        reader="omp",
        leaf_id="e2",
        expected_checkpoint=checkpoint,
        adopt_advanced_leaf=True,
    )
    assert delta == ""
    assert cursor == offset


@pytest.mark.parametrize("include_title", [False, True])
@pytest.mark.parametrize("explicit_leaf", [False, True])
def test_omp_checkpoint_hashes_oversized_abandoned_branch(
    tmp_path: Path, include_title: bool, explicit_leaf: bool
) -> None:
    path = write_omp_session(
        tmp_path / "oversized-branch.jsonl",
        [
            user_entry("root", None, "Keep current settings."),
            tool_result_entry("abandoned", "root", "old", "x" * 2_100_000),
            assistant_entry("active", "root", "Kept current settings."),
        ],
        include_title=include_title,
    )
    leaf = "active" if explicit_leaf else None
    raw = path.read_bytes()
    checkpoint: dict[str, str] = {}
    rendered, cursor = read_snapshot(path, reader="omp", leaf_id=leaf, checkpoint=checkpoint)
    assert "Keep current settings." in rendered and "Kept current settings." in rendered
    assert "xxxxx" not in rendered
    assert cursor == len(raw)
    assert checkpoint["sha256"] == hashlib.sha256(raw).hexdigest()
    assert checkpoint["leaf_id"] == "active"

    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(assistant_entry("next", "active", "Verified settings.")) + "\n")
    updated: dict[str, str] = {}
    rendered, cursor = read_since_snapshot(
        path,
        cursor,
        reader="omp",
        leaf_id=leaf,
        expected_checkpoint=checkpoint,
        checkpoint=updated,
        adopt_advanced_leaf=True,
    )
    assert "Verified settings." in rendered and "Kept current settings." not in rendered
    assert cursor == path.stat().st_size
    assert updated["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert updated["leaf_id"] == "next"


def test_omp_checkpoint_partial_oversized_sibling_then_completed(
    tmp_path: Path,
) -> None:
    path = write_omp_session(
        tmp_path / "partial-branch.jsonl",
        [user_entry("root", None, "Review active branch.")],
    )
    prefix = path.read_bytes()
    partial = json.dumps(tool_result_entry("old", "root", "tc", "x" * 2_100_000))
    with path.open("a", encoding="utf-8") as handle:
        handle.write(partial)
    checkpoint: dict[str, str] = {}
    rendered, cursor = read_snapshot(path, reader="omp", leaf_id="root", checkpoint=checkpoint)
    assert "Incomplete final transcript record omitted" in rendered
    assert cursor == len(prefix)
    assert checkpoint["sha256"] == hashlib.sha256(prefix).hexdigest()
    with path.open("a", encoding="utf-8") as handle:
        handle.write("\n")
        handle.write(json.dumps(assistant_entry("active", "root", "Active result.")) + "\n")
    updated: dict[str, str] = {}
    rendered, cursor = read_since_snapshot(
        path,
        cursor,
        reader="omp",
        leaf_id="active",
        expected_checkpoint=checkpoint,
        checkpoint=updated,
    )
    assert "Active result." in rendered and "xxxxx" not in rendered
    assert cursor == path.stat().st_size
    assert updated["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_omp_oversized_active_ancestor_is_not_treated_as_complete_context(tmp_path: Path) -> None:
    path = write_omp_session(
        tmp_path / "oversized-active.jsonl",
        [
            user_entry("root", None, "Review my work."),
            tool_result_entry("big", "root", "tc", "x" * 1_100_000),
            assistant_entry("active", "big", "Result."),
        ],
    )
    with pytest.raises(TranscriptFormatError, match="Missing ancestor 'big'"):
        read_snapshot(path, reader="omp", leaf_id="active", checkpoint={})


def test_omp_rejects_rewrite_inside_oversized_abandoned_record(tmp_path: Path) -> None:
    path = write_omp_session(
        tmp_path / "rewritten-branch.jsonl",
        [
            user_entry("root", None, "Review current branch."),
            tool_result_entry("abandoned", "root", "old", "x" * 1_100_000),
            assistant_entry("active", "root", "Current result."),
        ],
    )
    checkpoint: dict[str, str] = {}
    _, cursor = read_snapshot(path, reader="omp", leaf_id="active", checkpoint=checkpoint)
    raw = path.read_bytes()
    path.write_bytes(raw.replace(b"xxxxx", b"yyyyy", 1))
    with pytest.raises(TranscriptChanged, match="Transcript prefix changed"):
        read_since_snapshot(
            path, cursor, reader="omp", leaf_id="active", expected_checkpoint=checkpoint
        )


@pytest.mark.parametrize("kind", ["tool", "assistant"])
def test_omp_oversized_tail_does_not_infer_an_older_leaf(tmp_path: Path, kind: str) -> None:
    large_text = "Report row\n" * 110_000
    tail = (
        tool_result_entry("large", "known", "tc", large_text)
        if kind == "tool"
        else assistant_entry("large", "known", large_text)
    )
    path = write_omp_session(
        tmp_path / "oversized-tail.jsonl",
        [
            user_entry("root", None, "Review settings."),
            assistant_entry("known", "root", "Done."),
            tail,
        ],
    )
    for reader in (read_snapshot, read_transcript, last_assistant_message):
        with pytest.raises(TranscriptUnavailable, match="oversized record"):
            reader(path, reader="omp")
    # An explicit, available leaf still selects its complete historical branch.
    assert last_assistant_message(path, reader="omp", leaf_id="known") == "Done."
    checkpoint: dict[str, str] = {}
    rendered, offset = read_snapshot(path, reader="omp", leaf_id="known", checkpoint=checkpoint)
    assert "Done." in rendered
    delta, cursor = read_since_snapshot(
        path,
        offset,
        reader="omp",
        leaf_id="known",
        expected_checkpoint=checkpoint,
        adopt_advanced_leaf=True,
    )
    assert delta == "" and cursor == offset


@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize("kind", ["tool", "assistant"])
def test_omp_oversized_new_tail_refuses_ambiguous_advancement(
    tmp_path: Path, explicit: bool, kind: str
) -> None:
    path = write_omp_session(
        tmp_path / "new-tail.jsonl",
        [user_entry("root", None, "Review settings."), assistant_entry("known", "root", "Done.")],
    )
    checkpoint: dict[str, str] = {}
    _, offset = read_snapshot(path, reader="omp", leaf_id="known", checkpoint=checkpoint)
    text = "Report row\n" * 110_000
    row = (
        tool_result_entry("large", "known", "tc", text)
        if kind == "tool"
        else assistant_entry("large", "known", text)
    )
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")
    error = TranscriptChanged if explicit else TranscriptUnavailable
    with pytest.raises(error, match="[Oo]versized") as exc:
        read_since_snapshot(
            path,
            offset,
            reader="omp",
            leaf_id="known" if explicit else None,
            expected_checkpoint=checkpoint,
            adopt_advanced_leaf=True,
        )
    assert exc.value.diagnostics["byte_offset"] == offset


def test_omp_oversized_record_cannot_hide_selected_active_leaf(tmp_path: Path) -> None:
    path = write_omp_session(
        tmp_path / "active-pointer.jsonl",
        [user_entry("root", None, "Review settings."), assistant_entry("known", "root", "Done.")],
    )
    checkpoint: dict[str, str] = {}
    _, offset = read_snapshot(path, reader="omp", leaf_id="known", checkpoint=checkpoint)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(tool_result_entry("large", "known", "tc", "Report row\n" * 110_000)) + "\n"
        )
        handle.write(
            json.dumps(
                {"type": "label", "id": "marker", "parentId": "known", "activeLeafId": "large"}
            )
            + "\n"
        )
    with pytest.raises(TranscriptUnavailable, match="active leaf"):
        read_snapshot(path, reader="omp")
    with pytest.raises(TranscriptChanged, match="active leaf"):
        read_since_snapshot(
            path,
            offset,
            reader="omp",
            leaf_id="known",
            expected_checkpoint=checkpoint,
            adopt_advanced_leaf=True,
        )
    # A fresh explicit selection may intentionally choose the older branch.
    selected: dict[str, str] = {}
    _, selected_offset = read_snapshot(path, reader="omp", leaf_id="known", checkpoint=selected)
    unchanged, cursor = read_since_snapshot(
        path,
        selected_offset,
        reader="omp",
        leaf_id="known",
        expected_checkpoint=selected,
        adopt_advanced_leaf=True,
    )
    assert unchanged == "" and cursor == selected_offset
    # A later parsed pointer to the intact branch is sufficient to disambiguate.
    with path.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {"type": "label", "id": "restored", "parentId": "known", "activeLeafId": "known"}
            )
            + "\n"
        )
    assert last_assistant_message(path, reader="omp") == "Done."
    delta, _ = read_since_snapshot(
        path,
        offset,
        reader="omp",
        leaf_id="known",
        expected_checkpoint=checkpoint,
        adopt_advanced_leaf=True,
    )
    assert delta == ""


def test_omp_oversized_only_entry_is_not_empty_history(tmp_path: Path) -> None:
    path = write_omp_session(
        tmp_path / "oversized-only.jsonl",
        [user_entry("root", None, "Report row\n" * 110_000)],
    )
    with pytest.raises(TranscriptUnavailable, match="oversized record"):
        read_snapshot(path, reader="omp")


@pytest.mark.parametrize("kind", ["message", "metadata", "identical"])
@pytest.mark.parametrize("explicit", [False, True])
def test_omp_duplicate_entry_ids_are_not_branch_aliases(
    tmp_path: Path, kind: str, explicit: bool
) -> None:
    root = user_entry("root", None, "Check the settings.")
    leaf = assistant_entry("leaf", "root", "Settings changed.")
    duplicate = {
        "message": assistant_entry("leaf", "root", "Settings restored."),
        "metadata": {"type": "label", "id": "leaf", "parentId": "root", "targetId": "root"},
        "identical": leaf,
    }[kind]
    path = write_omp_session(tmp_path / "duplicate.jsonl", [root, leaf])
    leaf_id = "leaf" if explicit else None
    checkpoint: dict[str, str] = {}
    _, offset = read_snapshot(path, reader="omp", leaf_id=leaf_id, checkpoint=checkpoint)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(duplicate) + "\n")
    for read in (
        lambda: read_snapshot(path, reader="omp", leaf_id=leaf_id),
        lambda: read_since_snapshot(
            path,
            offset,
            reader="omp",
            leaf_id=leaf_id,
            expected_checkpoint=checkpoint,
            adopt_advanced_leaf=True,
        ),
        lambda: last_assistant_message(path, reader="omp", leaf_id=leaf_id),
    ):
        with pytest.raises(TranscriptFormatError, match="Duplicate omp entry id") as exc:
            read()
        assert exc.value.diagnostics["byte_offset"] == offset
        assert exc.value.diagnostics["line_number"] == 5


def test_omp_same_text_and_nested_message_ids_do_not_alias_branch_entries(tmp_path: Path) -> None:
    first = user_entry("first", None, "Same text")
    second = user_entry("second", "first", "Same text")
    first["message"]["id"] = second["message"]["id"] = "inner"
    path = write_omp_session(
        tmp_path / "distinct.jsonl",
        [
            first,
            {"type": "unknown", "id": None},
            {"type": "unknown", "id": ["first"]},
            {"type": "unknown"},
            second,
        ],
        session_id="first",  # Header identity is not a message/branch ID.
    )
    rendered, cursor = read_snapshot(path, reader="omp")
    assert rendered.count("Same text") == 2
    assert cursor == path.stat().st_size


def test_omp_duplicate_ancestor_on_abandoned_branch_is_rejected(tmp_path: Path) -> None:
    path = write_omp_session(
        tmp_path / "ancestor.jsonl",
        [
            user_entry("root", None, "Root"),
            assistant_entry("leaf", "root", "Original"),
            user_entry("other", None, "Other branch"),
            user_entry("root", "other", "Conflicting branch identity"),
        ],
    )
    with pytest.raises(TranscriptFormatError, match="Duplicate omp entry id 'root'") as exc:
        read_snapshot(path, reader="omp", leaf_id="leaf")
    assert exc.value.diagnostics["line_number"] == 6


@pytest.mark.parametrize("include_title", [False, True])
def test_omp_new_selection_can_adopt_preexisting_descendant(
    tmp_path: Path, include_title: bool
) -> None:
    path = write_omp_session(
        tmp_path / "old-descendant.jsonl",
        [
            user_entry("root", None, "Preserve existing settings."),
            tool_result_entry("checked", "root", "tc", "Overwrote settings."),
            assistant_entry("later", "checked", "Restored settings."),
            user_entry("sibling", "root", "Unrelated branch."),
        ],
        include_title=include_title,
    )
    checkpoint: dict[str, str] = {}
    _, cursor = read_snapshot(path, reader="omp", leaf_id="checked", checkpoint=checkpoint)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "type": "model_usage",
                    "id": "usage",
                    "parentId": "sibling",
                    "activeLeafId": "later",
                }
            )
            + "\n"
        )
    adopted: dict[str, str] = {}
    delta, end = read_since_snapshot(
        path,
        cursor,
        reader="omp",
        leaf_id="checked",
        expected_checkpoint=checkpoint,
        checkpoint=adopted,
        adopt_advanced_leaf=True,
    )
    assert "Restored settings." in delta
    assert "Unrelated branch." not in delta
    assert adopted["leaf_id"] == "later"
    assert end == path.stat().st_size


@pytest.mark.parametrize("include_title", [False, True])
@pytest.mark.parametrize("nested_pointer", [None, {"id": "sibling"}, ["sibling"]])
def test_omp_late_off_branch_record_keeps_same_active_leaf(
    tmp_path: Path, include_title: bool, nested_pointer: object
) -> None:
    path = write_omp_session(
        tmp_path / "same-leaf.jsonl",
        [
            user_entry("root", None, "Preserve existing settings."),
            tool_result_entry("checked", "root", "tc", "Wrote settings."),
            user_entry("sibling", "root", "Abandoned branch."),
        ],
        include_title=include_title,
    )
    checkpoint: dict[str, str] = {}
    _, cursor = read_snapshot(path, reader="omp", leaf_id="checked", checkpoint=checkpoint)
    late = tool_result_entry("late-result", "sibling", "other-tc", "Other result.")
    late["activeLeafId"] = "checked"
    late["message"]["activeLeafId"] = nested_pointer
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(late) + "\n")
    adopted: dict[str, str] = {}
    delta, end = read_since_snapshot(
        path,
        cursor,
        reader="omp",
        leaf_id="checked",
        expected_checkpoint=checkpoint,
        checkpoint=adopted,
        adopt_advanced_leaf=True,
    )
    assert delta == ""
    assert adopted["leaf_id"] == "checked"
    assert end == path.stat().st_size


@pytest.mark.parametrize("title", [False, True])
@pytest.mark.parametrize("bad_header", [False, True])
@pytest.mark.parametrize("bad_tail", [False, True])
@pytest.mark.parametrize("reader", ["snapshot", "assistant"])
def test_omp_stream_index_preserves_error_precedence(
    tmp_path: Path, title: bool, bad_header: bool, bad_tail: bool, reader: str
) -> None:
    root = user_entry("root", None, "Review this.")
    duplicate = assistant_entry("root", None, "Duplicate.")
    header = make_header("root")
    if bad_header:
        header["id"] = None
    rows = [header, root, duplicate, duplicate]
    raw = (make_title_slot() if title else "") + "".join(json.dumps(row) + "\n" for row in rows)
    if bad_tail:
        raw += "{invalid\n"
    path = tmp_path / "session.jsonl"
    path.write_text(raw, encoding="utf-8")
    if bad_tail:
        message = "Invalid JSONL"
        expected_line = len(rows) + int(title) + 1
    elif bad_header:
        message = "Omp session header is missing its id"
        expected_line = int(title) + 1
    else:
        message = "Duplicate omp entry id 'root'"
        expected_line = int(title) + 3
    with pytest.raises(TranscriptFormatError, match=message) as caught:
        if reader == "snapshot":
            read_snapshot(path, reader="omp")
        else:
            last_assistant_message(path, reader="omp")
    lines = raw.encode().splitlines(keepends=True)
    assert caught.value.diagnostics["line_number"] == expected_line
    assert caught.value.diagnostics["byte_offset"] == sum(
        len(line) for line in lines[: expected_line - 1]
    )
    assert caught.value.diagnostics["line_prefix"] == repr(lines[expected_line - 1][:200])


@pytest.mark.parametrize("kind", ["model_usage", "compaction", "session_init", "custom"])
def test_omp_invisible_payload_still_preserves_branch_and_checkpoint(
    tmp_path: Path, kind: str
) -> None:
    root = user_entry("root", None, "Review this.")
    leaf = assistant_entry("leaf", "root", "Reviewed.")
    metadata = {
        "type": kind,
        "id": "meta",
        "parentId": "root",
        "activeLeafId": "leaf",
        "summary": "invisible " * 100,
        "data": {"nested": [None, {"message": {"content": 17}}]},
    }
    path = write_omp_session(tmp_path / "session.jsonl", [root, leaf, metadata])
    checkpoint: dict[str, str] = {}
    text, offset = read_snapshot(path, reader="omp", checkpoint=checkpoint)
    assert "Reviewed." in text and "invisible" not in text
    assert checkpoint["leaf_id"] == "leaf"
    assert checkpoint["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert last_assistant_message(path, reader="omp") == "Reviewed."
    # An invisible record can be an ancestor; its parent must not be discarded.
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(user_entry("next", "meta", "New branch.")) + "\n")
    assert "New branch." in read_snapshot(path, reader="omp")[0]
    with pytest.raises(TranscriptChanged):
        read_since_snapshot(
            path,
            offset,
            reader="omp",
            expected_checkpoint=checkpoint,
            leaf_id="leaf",
            adopt_advanced_leaf=True,
        )


@pytest.mark.parametrize("parent", [None, "missing", 5, [None], {"id": None}])
def test_omp_invisible_entry_parent_validation(tmp_path: Path, parent: object) -> None:
    path = write_omp_session(
        tmp_path / "session.jsonl",
        [{"type": "compaction", "id": "meta", "parentId": parent, "summary": "ignored"}],
    )
    if parent is None:
        assert read_snapshot(path, reader="omp")[0] == ""
    else:
        with pytest.raises(TranscriptFormatError, match="Missing ancestor|Invalid parentId"):
            read_snapshot(path, reader="omp")


def test_omp_skipped_summary_payload_does_not_accumulate(tmp_path: Path) -> None:
    # Compaction summaries stay on disk for the producer; YSK never renders
    # them, but must retain their branch identity and hash their full bytes.
    entries = [user_entry("root", None, "Review this.")]
    parent = "root"
    for index in range(192):
        entry_id = f"compact-{index}"
        entries.append(
            {
                "type": "compaction",
                "id": entry_id,
                "parentId": parent,
                "summary": f"Summary {index}: " + "Reviewed inventory. " * 1000,
                "firstKeptEntryId": "root",
                "tokensBefore": 160000,
            }
        )
        parent = entry_id
    entries.append(assistant_entry("leaf", parent, "Reviewed."))
    path = write_omp_session(tmp_path / "compacted.jsonl", entries)
    del entries
    checkpoint: dict[str, str] = {}
    tracemalloc.start()
    try:
        text, offset = read_snapshot(path, reader="omp", checkpoint=checkpoint)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert "Reviewed." in text and "Summary 0" not in text
    assert checkpoint["leaf_id"] == "leaf"
    assert offset == path.stat().st_size
    assert checkpoint["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert peak < 3 * 1024 * 1024


def _content_entry(role: str, entry_id: str, parent: str | None, content: object) -> dict:
    message = {
        "role": role,
        "content": content,
        "stopReason": "stop",
        "toolCallId": "call",
        "display": True,
        "customType": "test",
        "attribution": "agent",
    }
    if role == "custom_message":
        return {"type": role, "id": entry_id, "parentId": parent, **message}
    return {"type": "message", "id": entry_id, "parentId": parent, "message": message}


@pytest.mark.parametrize("role", ["user", "assistant", "toolResult", "custom", "custom_message"])
def test_omp_invisible_content_keeps_visible_order_and_checkpoint(
    tmp_path: Path, role: str
) -> None:
    visible = [{"type": "text", "text": "First"}]
    if role == "assistant":
        visible.append(
            {"type": "toolCall", "name": "read", "id": "call", "arguments": {"path": "x"}}
        )
    visible.append({"type": "text", "text": "Second"})
    ignored = [
        {"type": "thinking", "thinking": "private"},
        {"type": "image", "data": "pixels"},
        {"type": None, "text": [None]},
        {"type": {"nested": None}, "text": "ignored"},
    ]
    mixed = [*ignored, visible[0], *ignored, *visible[1:], *ignored]
    entries = [
        user_entry("root", None, "Please review."),
        _content_entry(role, "entry", "root", mixed),
    ]
    path = write_omp_session(tmp_path / "mixed.jsonl", entries)
    plain = write_omp_session(
        tmp_path / "plain.jsonl", [entries[0], _content_entry(role, "entry", "root", visible)]
    )
    checkpoint: dict[str, str] = {}
    text, offset = read_snapshot(path, reader="omp", checkpoint=checkpoint)
    assert text == read_snapshot(plain, reader="omp")[0]
    assert "First" in text and "Second" in text and "private" not in text
    assert read_transcript(path, reader="omp") == text
    assert last_assistant_message(path, reader="omp") == last_assistant_message(plain, reader="omp")
    assert checkpoint["leaf_id"] == "entry"
    assert checkpoint["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert offset == path.stat().st_size
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(assistant_entry("next", "entry", "Next.")) + "\n")
    subsequent, _ = read_since_snapshot(
        path,
        offset,
        reader="omp",
        expected_checkpoint=checkpoint,
        leaf_id="entry",
        adopt_advanced_leaf=True,
    )
    assert "Next." in subsequent and "First" not in subsequent


@pytest.mark.parametrize("role", ["user", "assistant", "toolResult", "custom", "custom_message"])
@pytest.mark.parametrize(
    "bad",
    [
        None,
        17,
        [None],
        {"type": "text", "text": None},
        {"type": "text", "text": [None]},
        {"type": "text"},
    ],
)
def test_omp_invisible_content_does_not_hide_malformed_items(
    tmp_path: Path, role: str, bad: object
) -> None:
    entry = _content_entry(role, "entry", None, [{"type": "thinking", "thinking": "ignored"}, bad])
    path = write_omp_session(tmp_path / "bad.jsonl", [entry])
    with pytest.raises(TranscriptFormatError, match="content item|missing its text field"):
        read_snapshot(path, reader="omp")
    with pytest.raises(TranscriptFormatError, match="content item|missing its text field"):
        last_assistant_message(path, reader="omp")


@pytest.mark.parametrize(
    "fields",
    [{}, {"message": None}, {"message": 17}, {"message": "bad"}, {"message": [None]}],
)
def test_omp_non_object_message_keeps_branch_validation(tmp_path: Path, fields: dict) -> None:
    root = user_entry("root", None, "Please review.")
    path = write_omp_session(tmp_path / "session.jsonl", [root])
    checkpoint: dict[str, str] = {}
    _, offset = read_snapshot(path, reader="omp", checkpoint=checkpoint)
    bad = {"type": "message", "id": "bad", "parentId": "root", **fields}
    good = assistant_entry("good", "root", "Verified.")
    with path.open("a", encoding="utf-8") as stream:
        for entry in (bad, good):
            stream.write(json.dumps(entry) + "\n")

    plain = write_omp_session(tmp_path / "plain.jsonl", [root, good])
    text, cursor = read_snapshot(path, reader="omp")
    assert text == read_snapshot(plain, reader="omp")[0]
    assert read_transcript(path, reader="omp") == text
    assert last_assistant_message(path, reader="omp") == "Verified."
    assert cursor == path.stat().st_size
    advanced: dict[str, str] = {}
    delta, _ = read_since_snapshot(
        path,
        offset,
        reader="omp",
        expected_checkpoint=checkpoint,
        checkpoint=advanced,
        leaf_id="root",
        adopt_advanced_leaf=True,
    )
    assert "Verified." in delta and "Please review." not in delta
    assert advanced["leaf_id"] == "good"
    assert advanced["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()

    # Pruning invisible content must leave a malformed message available for
    # the visible reader to reject when that branch is selected.
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(assistant_entry("bad-child", "bad", "Not valid.")) + "\n")
    for read in (read_snapshot, read_transcript, last_assistant_message):
        with pytest.raises(TranscriptFormatError, match="missing its message object"):
            read(path, reader="omp")
    with pytest.raises(TranscriptFormatError, match="missing its message object"):
        read_since_snapshot(
            path,
            offset,
            reader="omp",
            expected_checkpoint=checkpoint,
            leaf_id="root",
            adopt_advanced_leaf=True,
        )
    assert read_snapshot(path, reader="omp", leaf_id="good")[0] == text


def test_omp_ignored_content_payload_does_not_accumulate(tmp_path: Path) -> None:
    # A tool-heavy implementation session can contain thinking, images and
    # extension blocks that are never part of YSK's visible evidence.
    entries = [user_entry("root", None, "Review the inventory import.")]
    parent = "root"
    for index in range(128):
        role = ["assistant", "user", "toolResult", "custom", "custom_message"][index % 5]
        entry_id = f"entry-{index}"
        ignored = (
            {"type": "thinking", "thinking": "Review inventory. " * 1821}
            if role == "assistant"
            else {"type": "image", "data": "QUJD" * 8000, "mimeType": "image/png"}
        )
        entries.append(
            _content_entry(
                role,
                entry_id,
                parent,
                [ignored, {"type": "text", "text": f"Import check {index}."}],
            )
        )
        parent = entry_id
    entries.append(assistant_entry("leaf", parent, "Verified inventory."))
    path = write_omp_session(tmp_path / "content.jsonl", entries)
    del entries
    checkpoint: dict[str, str] = {}
    tracemalloc.start()
    try:
        text, offset = read_snapshot(path, reader="omp", checkpoint=checkpoint)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert "Verified inventory." in text and "QUJD" not in text and "Review inventory." not in text
    assert checkpoint["leaf_id"] == "leaf"
    assert checkpoint["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert offset == path.stat().st_size
    assert peak < 3 * 1024 * 1024


_MISSING_CUSTOM_FIELD = object()


@pytest.mark.parametrize("role", ["custom", "custom_message"])
@pytest.mark.parametrize("display", [True, False, None, 1, "true", [True], _MISSING_CUSTOM_FIELD])
@pytest.mark.parametrize("excluded", [True, False, None, 1, "true", [True], _MISSING_CUSTOM_FIELD])
@pytest.mark.parametrize(
    "content", ["Visible note.", None, [{"type": "text", "text": None}], _MISSING_CUSTOM_FIELD]
)
def test_custom_content_visibility_contract(tmp_path, role, display, excluded, content):
    entry = _content_entry(role, "entry", "root", content)
    message = entry if role == "custom_message" else entry["message"]
    for field, value in (
        ("display", display),
        ("excludeFromContext", excluded),
        ("content", content),
    ):
        if value is _MISSING_CUSTOM_FIELD:
            message.pop(field, None)
        else:
            message[field] = value
    root = user_entry("root", None, "Inspect shipments.")
    leaf = assistant_entry("leaf", "entry", "Checked.")
    path = write_omp_session(tmp_path / "custom.jsonl", [root, entry, leaf])
    visible = display is True and excluded is not True
    if visible and not isinstance(content, str):
        with pytest.raises(TranscriptFormatError):
            read_snapshot(path, reader="omp")
        with pytest.raises(TranscriptFormatError):
            last_assistant_message(path, reader="omp")
    else:
        checkpoint = {}
        unknown = {}
        text, offset = read_snapshot(
            path, reader="omp", checkpoint=checkpoint, unknown_types=unknown
        )
        assert ("Visible note." in text) is visible
        assert "Inspect shipments." in text and "Checked." in text
        assert last_assistant_message(path, reader="omp") == "Checked."
        assert checkpoint["leaf_id"] == "leaf"
        assert checkpoint["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
        assert offset == path.stat().st_size
        assert unknown == {}


@pytest.mark.parametrize("role", ["custom", "custom_message"])
@pytest.mark.parametrize("excluded", [True, False])
def test_hidden_custom_content_does_not_accumulate(tmp_path, role, excluded):
    entries = [user_entry("root", None, "Inspect inventory.")]
    parent = "root"
    for index in range(64):
        entry_id = f"hidden-{index}"
        output = "\n".join(
            f"{n:04d} inventory item {index:03d}: quantity={n % 100:02d} status=matched"
            for n in range(2400)
        )
        content = output if index % 2 else [{"type": "text", "text": output}]
        entry = _content_entry(role, entry_id, parent, content)
        message = entry if role == "custom_message" else entry["message"]
        message.update(display=excluded, excludeFromContext=excluded)
        entries.append(entry)
        parent = entry_id
    leaf = assistant_entry("leaf", parent, "Checked.")
    path = write_omp_session(tmp_path / "hidden.jsonl", entries)
    del entries, entry, message, output, content
    checkpoint = {}
    tracemalloc.start()
    try:
        text, offset = read_snapshot(path, reader="omp", checkpoint=checkpoint)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert "Inspect inventory." in text and "inventory item" not in text
    assert checkpoint["leaf_id"] == parent
    assert checkpoint["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert peak < 3 * 1024 * 1024
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(leaf) + "\n")
    delta, end = read_since_snapshot(
        path, offset, reader="omp", expected_checkpoint=checkpoint, adopt_advanced_leaf=True
    )
    assert "Checked." in delta and "inventory item" not in delta
    assert end == path.stat().st_size
    assert last_assistant_message(path, reader="omp") == "Checked."
