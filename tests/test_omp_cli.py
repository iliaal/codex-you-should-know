"""Tests for the omp CLI subcommand (event, active, act) and engine semantics."""

from __future__ import annotations

import io
import json
import os
import runpy
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from review_responses import clear_response
from test_omp_transcript import (
    assistant_entry,
    tool_result_entry,
    user_entry,
    write_omp_session,
)

from you_should_know import backend, host
from you_should_know.assessment import Finding
from you_should_know.cli import chat_context, eligible, main
from you_should_know.config import Config
from you_should_know.state import Session, State


@pytest.fixture(autouse=True)
def forbid_unstubbed_reviews(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Each test must stub its reviewer; live reviews are forbidden")

    monkeypatch.setattr(backend, "review", forbidden)


def run_cli(
    monkeypatch,
    capsys,
    argv: list[str],
    *,
    stdin_payload: object | None = None,
    raw_stdin: str | None = None,
) -> tuple[int, str, str]:
    if raw_stdin is not None:
        monkeypatch.setattr("sys.stdin", io.StringIO(raw_stdin))
    elif stdin_payload is not None:
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(stdin_payload)))
    code = main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def omp_event(monkeypatch, capsys, data_dir: Path, payload: dict) -> tuple[int, str, str]:
    return run_cli(
        monkeypatch, capsys, ["--data-dir", str(data_dir), "omp", "event"], stdin_payload=payload
    )


def omp_active(
    monkeypatch, capsys, data_dir: Path, session: str, *extra: str
) -> tuple[int, str, str]:
    return run_cli(
        monkeypatch,
        capsys,
        ["--data-dir", str(data_dir), "omp", "active", "--session", session, *extra],
    )


def omp_act(monkeypatch, capsys, data_dir: Path, note_id: str, action: str) -> tuple[int, str, str]:
    return run_cli(
        monkeypatch,
        capsys,
        ["--data-dir", str(data_dir), "omp", "act", "--id", note_id, "--action", action],
    )


def settings_session(path: Path) -> Path:
    return write_omp_session(
        path,
        [
            user_entry("e1", None, "Update dark_mode and keep every other setting."),
            assistant_entry(
                "e2",
                "e1",
                [
                    {
                        "type": "toolCall",
                        "id": "tc1",
                        "name": "write",
                        "arguments": {"path": "settings.json"},
                    }
                ],
                stop_reason="toolUse",
            ),
            tool_result_entry("e3", "e2", "tc1", "Wrote settings.json dropping theme and font."),
            assistant_entry(
                "e4", "e3", [{"type": "text", "text": "Updated dark_mode."}], stop_reason="stop"
            ),
        ],
    )


def settings_finding() -> Finding:
    return Finding(
        "settings.json dropped existing keys",
        "Writing settings.json dropped your theme and font settings.",
        "The tool result shows theme and font were dropped despite your request.",
        ["Wrote settings.json dropping theme and font."],
    )


def stub_finding_then_confirm(finding: Finding):
    def review(prompt, schema_path, model=None, timeout=90):
        if schema_path.name == "confirmation.schema.json":
            return {
                "confirmed": True,
                "reason": "Still unresolved and undisclosed.",
                "evidence": finding.evidence,
            }
        return {
            "no_finding": None,
            "finding": {
                **finding._asdict(),
                "agent_still_working": False,
                "assistant_claim": False,
            },
        }

    return review


def test_omp_event_finding_confirmation_active_and_act_lifecycle(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    data_dir = tmp_path / "data"
    transcript = settings_session(tmp_path / "omp-session.jsonl")
    finding = settings_finding()
    monkeypatch.setattr(backend, "review", stub_finding_then_confirm(finding))
    monkeypatch.setattr(host, "process_info", lambda pid: (1, "/bin/codex", ["codex", "exec"]))

    base = {
        "session_id": "omp-s1",
        "transcript_path": str(transcript),
        "leaf_id": "e4",
        "cwd": str(tmp_path),
    }
    code, out, err = omp_event(
        monkeypatch, capsys, data_dir, {**base, "hook_event_name": "PostToolUse", "tool_count": 6}
    )
    assert code == 0, err
    assert json.loads(out)["status"] == "pending"

    code, out, err = omp_event(monkeypatch, capsys, data_dir, {**base, "hook_event_name": "Stop"})
    assert code == 0, err
    note_id = json.loads(out)["note"]["id"]

    state = State(data_dir)
    try:
        state.queue_error("omp-s1", "You Should Know: sample notice")
    finally:
        state.close()

    code, out, _ = omp_active(monkeypatch, capsys, data_dir, "omp-s1", "--cwd", str(tmp_path))
    assert code == 0
    active1 = json.loads(out)
    assert active1 == {
        "notes": [
            {"id": note_id, "topic": finding.topic, "summary": finding.summary, "expanded": False}
        ],
        "notices": ["You Should Know: sample notice"],
    }
    code, out, _ = omp_active(monkeypatch, capsys, data_dir, "omp-s1")
    assert code == 0
    assert json.loads(out) == {"notes": active1["notes"], "notices": []}

    code, out, _ = omp_act(monkeypatch, capsys, data_dir, note_id, "more")
    assert code == 0
    assert json.loads(out) == {
        "id": note_id,
        "summary": finding.summary,
        "explanation": finding.explanation,
        "evidence": finding.evidence,
    }
    _, out, _ = omp_active(monkeypatch, capsys, data_dir, "omp-s1")
    assert json.loads(out)["notes"][0]["expanded"] is True

    code, out, _ = omp_act(monkeypatch, capsys, data_dir, note_id, "chat")
    assert code == 0
    chat_out = json.loads(out)
    state = State(data_dir)
    try:
        stored = state.note(note_id)
        assert stored["status"] == "new"
        assert chat_out["chat_text"] == chat_context(stored)
    finally:
        state.close()

    code, out, _ = omp_act(monkeypatch, capsys, data_dir, note_id, "known")
    assert code == 0
    assert json.loads(out)["status"] == "known"

    code, out, err = omp_act(monkeypatch, capsys, data_dir, note_id, "dismissed")
    assert code == 66 and out == "" and "no longer new" in err.lower()
    code, _, _ = omp_act(monkeypatch, capsys, data_dir, "nonexistent", "known")
    assert code == 66

    code, out, _ = omp_event(
        monkeypatch, capsys, data_dir, {**base, "session_id": "omp-s2", "hook_event_name": "Stop"}
    )
    assert code == 0
    assert json.loads(out)["status"] == "duplicate"


def test_omp_act_dismissed_updates_memory_and_suppresses_repeat(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    data_dir = tmp_path / "data"
    transcript = settings_session(tmp_path / "s.jsonl")
    monkeypatch.setattr(backend, "review", stub_finding_then_confirm(settings_finding()))
    base = {
        "hook_event_name": "Stop",
        "transcript_path": str(transcript),
        "leaf_id": "e4",
        "cwd": str(tmp_path),
    }
    code, out, _ = omp_event(monkeypatch, capsys, data_dir, {**base, "session_id": "omp-d1"})
    assert code == 0
    note_id = json.loads(out)["note"]["id"]

    code, out, _ = omp_act(monkeypatch, capsys, data_dir, note_id, "dismissed")
    assert code == 0 and json.loads(out)["status"] == "dismissed"

    code, out, _ = omp_event(monkeypatch, capsys, data_dir, {**base, "session_id": "omp-d2"})
    assert code == 0 and json.loads(out)["status"] == "duplicate"


def test_omp_event_exit_69_for_unreadable_or_missing_leaf_and_records_failure(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    data_dir = tmp_path / "data"
    valid = settings_session(tmp_path / "valid.jsonl")
    cases = [
        (tmp_path / "missing.jsonl", "e1"),
        (tmp_path, "e1"),
        (valid, "not-in-file"),
    ]
    for path, leaf in cases:
        code, out, _ = omp_event(
            monkeypatch,
            capsys,
            data_dir,
            {
                "session_id": "unavail",
                "hook_event_name": "Stop",
                "transcript_path": str(path),
                "leaf_id": leaf,
                "cwd": str(tmp_path),
            },
        )
        assert code == 69 and json.loads(out)["status"] == "transcript_unavailable"

    expected = len(cases)
    if os.geteuid() != 0:
        denied = settings_session(tmp_path / "denied.jsonl")
        denied.chmod(0)
        try:
            code, out, _ = omp_event(
                monkeypatch,
                capsys,
                data_dir,
                {
                    "session_id": "unavail",
                    "hook_event_name": "Stop",
                    "transcript_path": str(denied),
                    "leaf_id": "e4",
                    "cwd": str(tmp_path),
                },
            )
            assert code == 69 and json.loads(out)["status"] == "transcript_unavailable"
            expected += 1
        finally:
            denied.chmod(stat.S_IRUSR | stat.S_IWUSR)

    state = State(data_dir)
    try:
        assert state.session("unavail").consecutive_transcript_failures == expected
    finally:
        state.close()


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("malformed", '{"type":"session","version":3,"id":"s"}\n{not json\n'),
        ("wrong_first", '{"type":"unknown_first","id":"s"}\n'),
        ("codex_rollout", '{"type":"session_meta","payload":{"cli_version":"0.162.1"}}\n'),
        (
            "cycle",
            '{"type":"session","version":3,"id":"s"}\n'
            '{"type":"message","id":"a","parentId":"b","message":{"role":"user","content":"x"}}\n'
            '{"type":"message","id":"b","parentId":"a","message":{"role":"user","content":"y"}}\n',
        ),
        (
            "missing_ancestor",
            '{"type":"session","version":3,"id":"s"}\n'
            '{"type":"message","id":"b","parentId":"nope","message":{"role":"user","content":"y"}}\n',
        ),
    ],
)
def test_omp_event_exit_65_for_format_and_tree_errors(
    tmp_path: Path, monkeypatch, capsys, name: str, content: str
) -> None:
    data_dir = tmp_path / "data"
    transcript = tmp_path / f"{name}.jsonl"
    transcript.write_text(content, encoding="utf-8")
    code, out, _ = omp_event(
        monkeypatch,
        capsys,
        data_dir,
        {
            "session_id": f"fmt-{name}",
            "hook_event_name": "Stop",
            "transcript_path": str(transcript),
            "leaf_id": "b",
            "cwd": str(tmp_path),
        },
    )
    assert code == 65 and json.loads(out)["status"] == "transcript_unavailable"
    state = State(data_dir)
    try:
        assert state.session(f"fmt-{name}").consecutive_transcript_failures == 1
    finally:
        state.close()


@pytest.mark.parametrize(
    "payload",
    [
        {
            "session_id": "s",
            "hook_event_name": "PostToolUse",
            "transcript_path": "/a",
            "leaf_id": "l",
            "tool_count": 0,
        },
        {
            "session_id": "s",
            "hook_event_name": "PostToolUse",
            "transcript_path": "/a",
            "leaf_id": "l",
            "tool_count": 1001,
        },
        {
            "session_id": "s",
            "hook_event_name": "PostToolUse",
            "transcript_path": "/a",
            "leaf_id": "l",
            "tool_count": True,
        },
        {
            "session_id": "s",
            "hook_event_name": "Stop",
            "transcript_path": "/a",
            "leaf_id": "l",
            "tool_count": 2,
        },
        {
            "session_id": "s",
            "hook_event_name": "PostToolUse",
            "transcript_path": "/a",
            "leaf_id": "l",
            "ignored_in_a_row": 9,
        },
        {
            "session_id": "s",
            "hook_event_name": "PostToolUse",
            "transcript_path": "/a",
            "leaf_id": "l",
            "ignored_in_a_row": -1,
        },
        {
            "session_id": "s",
            "hook_event_name": "PostToolUse",
            "transcript_path": "/a",
            "leaf_id": "l",
            "ignored_in_a_row": True,
        },
        {"session_id": "s", "hook_event_name": "PostToolUse", "transcript_path": "/a"},
        {"session_id": "s", "hook_event_name": "Stop", "transcript_path": "/a"},
        {
            "session_id": "s",
            "hook_event_name": "UnknownEvent",
            "transcript_path": "/a",
            "leaf_id": "l",
        },
        {"session_id": "s", "hook_event_name": "UserPromptSubmit", "prompt": "ysk 1"},
        {"session_id": "s", "hook_event_name": "UserPromptSubmit", "prompt": "hello world"},
        {"session_id": "s", "hook_event_name": "UserPromptSubmit"},
        {
            "session_id": "s",
            "hook_event_name": "PostToolUse",
            "transcript_path": "/a",
            "leaf_id": "l",
            "prompt": "ysk off",
        },
    ],
)
def test_omp_event_out_of_domain_exits_64(
    tmp_path: Path, monkeypatch, capsys, payload: dict
) -> None:
    data_dir = tmp_path / "data"
    code, out, err = omp_event(monkeypatch, capsys, data_dir, payload)
    assert code == 64 and out == "" and err != ""
    assert not (data_dir / "state.sqlite3").exists()


def test_omp_usage_errors_exit_64_and_codex_unknown_hook_stays_empty_json(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    data_dir = tmp_path / "data"
    for bad_argv in (
        ["omp"],
        ["omp", "bogus"],
        ["--data-dir", str(data_dir), "omp", "act", "--id", "x", "--action", "bogus"],
        ["--data-dir", str(data_dir), "omp", "active"],
    ):
        with pytest.raises(SystemExit) as caught:
            main(bad_argv)
        assert caught.value.code == 64
        capsys.readouterr()

    monkeypatch.setattr(host, "process_info", lambda pid: (1, "/bin/codex", ["codex"]))
    code, out, _ = run_cli(
        monkeypatch,
        capsys,
        ["--data-dir", str(data_dir), "hook"],
        stdin_payload={"session_id": "c1", "hook_event_name": "UnknownEvent"},
    )
    assert code == 0 and json.loads(out) == {}

    monkeypatch.setenv("YSK_REVIEWER_ACTIVE", "1")
    code, out, _ = run_cli(
        monkeypatch, capsys, ["--data-dir", str(data_dir), "omp", "event"], raw_stdin="not read"
    )
    assert code == 0 and json.loads(out) == {}


def test_omp_confirmation_advancing_same_branch_branch_divergence_and_clear(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    data_dir = tmp_path / "data"
    finding = settings_finding()

    # 1. Same branch advances during confirmation -> withdrawn.
    adv = settings_session(tmp_path / "adv.jsonl")

    def review_with_advance(prompt, schema_path, model=None, timeout=90):
        if schema_path.name == "confirmation.schema.json":
            with adv.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        assistant_entry("e5", "e4", [{"type": "text", "text": "Fixed it now."}])
                    )
                    + "\n"
                )
            return {"confirmed": True, "reason": "Still unresolved", "evidence": finding.evidence}
        return {
            "no_finding": None,
            "finding": {
                **finding._asdict(),
                "agent_still_working": False,
                "assistant_claim": False,
            },
        }

    monkeypatch.setattr(backend, "review", review_with_advance)
    code, out, _ = omp_event(
        monkeypatch,
        capsys,
        data_dir,
        {
            "session_id": "adv-1",
            "hook_event_name": "Stop",
            "transcript_path": str(adv),
            "leaf_id": "e4",
            "cwd": str(tmp_path),
        },
    )
    assert code == 0
    res = json.loads(out)
    assert (
        res["status"] == "withdrawn"
        and "Conversation advanced during confirmation" in res["reason"]
    )

    # 2. Branch divergence and /clear both withdraw obsolete pending candidate and restart review.
    for sid, append_rows, next_leaf in (
        (
            "br-1",
            [user_entry("b1", "e1", "Other branch"), tool_result_entry("b2", "b1", "tc2", "OK")],
            "b2",
        ),
        (
            "clr-1",
            [
                {"type": "reset_boundary", "id": "clr1", "parentId": "e4"},
                user_entry("n1", "clr1", "Fresh"),
                tool_result_entry("n2", "n1", "tc2", "OK"),
            ],
            "n2",
        ),
    ):
        tpath = settings_session(tmp_path / f"{sid}.jsonl")
        monkeypatch.setattr(backend, "review", stub_finding_then_confirm(finding))
        code, out, _ = omp_event(
            monkeypatch,
            capsys,
            data_dir,
            {
                "session_id": sid,
                "hook_event_name": "PostToolUse",
                "transcript_path": str(tpath),
                "leaf_id": "e4",
                "cwd": str(tmp_path),
                "tool_count": 6,
            },
        )
        assert code == 0 and json.loads(out)["status"] == "pending"
        with tpath.open("a", encoding="utf-8") as handle:
            for row in append_rows:
                handle.write(json.dumps(row) + "\n")
        monkeypatch.setattr(backend, "review", lambda *args, **kwargs: clear_response())
        code, out, _ = omp_event(
            monkeypatch,
            capsys,
            data_dir,
            {
                "session_id": sid,
                "hook_event_name": "Stop",
                "transcript_path": str(tpath),
                "leaf_id": next_leaf,
                "cwd": str(tmp_path),
            },
        )
        assert code == 0 and json.loads(out)["status"] == "clear"
        state = State(data_dir)
        try:
            cands = [c for c in state.candidates(all_candidates=True) if c["session_id"] == sid]
            assert len(cands) == 1 and cands[0]["status"] == "withdrawn"
        finally:
            state.close()


def test_omp_mute_productions_and_active_honoring(tmp_path: Path, monkeypatch, capsys) -> None:
    data_dir = tmp_path / "data"
    transcript = settings_session(tmp_path / "m.jsonl")
    monkeypatch.setattr(backend, "review", stub_finding_then_confirm(settings_finding()))
    stop_payload = {
        "session_id": "mute-s",
        "hook_event_name": "Stop",
        "transcript_path": str(transcript),
        "leaf_id": "e4",
        "cwd": str(tmp_path),
    }
    code, out, _ = omp_event(monkeypatch, capsys, data_dir, stop_payload)
    assert code == 0 and json.loads(out)["status"] == "finding"

    code, out, _ = omp_event(
        monkeypatch,
        capsys,
        data_dir,
        {
            "session_id": "mute-s",
            "hook_event_name": "UserPromptSubmit",
            "prompt": "  YSK   OFF!  ",
            "cwd": str(tmp_path),
        },
    )
    assert code == 0 and "muted for this session" in json.loads(out)["systemMessage"]
    _, out, _ = omp_active(monkeypatch, capsys, data_dir, "mute-s", "--cwd", str(tmp_path))
    assert json.loads(out) == {"notes": [], "notices": []}
    _, out, _ = omp_event(monkeypatch, capsys, data_dir, stop_payload)
    assert json.loads(out)["status"] == "skipped"

    _, out, _ = omp_event(
        monkeypatch,
        capsys,
        data_dir,
        {
            "session_id": "mute-s",
            "hook_event_name": "UserPromptSubmit",
            "prompt": "ysk on.",
            "cwd": str(tmp_path),
        },
    )
    assert "enabled for this session" in json.loads(out)["systemMessage"]
    _, out, _ = omp_active(monkeypatch, capsys, data_dir, "mute-s", "--cwd", str(tmp_path))
    assert len(json.loads(out)["notes"]) == 1

    _, out, _ = omp_event(
        monkeypatch,
        capsys,
        data_dir,
        {
            "session_id": "mute-s",
            "hook_event_name": "UserPromptSubmit",
            "prompt": "ysk off project",
            "cwd": str(tmp_path),
        },
    )
    assert "muted for project" in json.loads(out)["systemMessage"]
    _, out, _ = omp_active(monkeypatch, capsys, data_dir, "mute-s", "--cwd", str(tmp_path))
    assert json.loads(out) == {"notes": [], "notices": []}


@pytest.mark.parametrize(
    ("ignored", "expected_tools", "expected_interval"),
    [(0, 6, 120), (1, 12, 240), (2, 24, 480), (3, 48, 960), (8, 48, 960)],
)
def test_omp_ignored_backoff_thresholds_failure_cooldown_and_stop_exemption(
    ignored: int, expected_tools: int, expected_interval: int
) -> None:
    config = Config()
    s_short = Session("s", expected_tools - 1, 0, 0, 0, 0, "", "")
    s_exact = Session("s", expected_tools, 0, 0, 0, 0, "", "")
    assert not eligible(s_short, config, "PostToolUse", 10_000, False, ignored_in_a_row=ignored)
    assert eligible(s_exact, config, "PostToolUse", 10_000, False, ignored_in_a_row=ignored)

    s_recent = Session("s", 100, 0, 1, 10_000, 0, "", "")
    s_failed = Session("s", 100, 0, 0, 0, 0, "", "", last_transcript_failure=10_000)
    for session in (s_recent, s_failed):
        assert not eligible(
            session,
            config,
            "PostToolUse",
            10_000 + expected_interval - 1,
            False,
            ignored_in_a_row=ignored,
        )
        assert eligible(
            session,
            config,
            "PostToolUse",
            10_000 + expected_interval,
            False,
            ignored_in_a_row=ignored,
        )
        assert eligible(
            session,
            config._replace(min_interval_seconds=0),
            "PostToolUse",
            10_000,
            False,
            ignored_in_a_row=ignored,
        )

    assert eligible(s_short, config, "Stop", 10_000, False, ignored_in_a_row=ignored)
    assert eligible(s_recent, config, "Stop", 10_001, False, ignored_in_a_row=ignored)


def test_omp_two_notes_queued_oldest_first_and_skip_flag(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    data_dir = tmp_path / "data"
    state = State(data_dir)
    try:
        id1 = state.save(
            "q1", Finding("topic one", "First.", "Expl 1.", ["q1"]), 1000.0, notify=True
        )
        id2 = state.save(
            "q1", Finding("topic two", "Second.", "Expl 2.", ["q2"]), 2000.0, notify=True
        )
    finally:
        state.close()
    assert id1 and id2
    _, out, _ = omp_active(monkeypatch, capsys, data_dir, "q1")
    assert [n["id"] for n in json.loads(out)["notes"]] == [id1, id2]
    _, out, _ = omp_active(monkeypatch, capsys, data_dir, "q1", "--skip", id1)
    assert [n["id"] for n in json.loads(out)["notes"]] == [id2]


def test_omp_reviewer_model_never_uses_omp_session_model(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    data_dir = tmp_path / "data"
    transcript = settings_session(tmp_path / "model.jsonl")
    seen_models: list[str | None] = []
    monkeypatch.setattr(
        backend,
        "review",
        lambda p, s, model=None, timeout=90: (seen_models.append(model), clear_response())[1],
    )

    base = {
        "hook_event_name": "Stop",
        "transcript_path": str(transcript),
        "leaf_id": "e4",
        "cwd": str(tmp_path),
    }
    code, out, _ = omp_event(
        monkeypatch,
        capsys,
        data_dir,
        {**base, "session_id": "m1", "model": "anthropic/claude-opus-4-6"},
    )
    assert code == 0
    res1 = json.loads(out)
    assert res1["model"] is None and res1["model_source"] == "cli_default"

    (data_dir / "config.toml").write_text('model = "gpt-5.4"\n', encoding="utf-8")
    code, out, _ = omp_event(
        monkeypatch,
        capsys,
        data_dir,
        {**base, "session_id": "m2", "model": "anthropic/claude-sonnet-4-6"},
    )
    assert code == 0
    res2 = json.loads(out)
    assert res2["model"] == "gpt-5.4" and res2["model_source"] == "config"
    assert seen_models == [None, "gpt-5.4"]


def test_omp_unknown_entries_succeed_and_surface_in_status(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    data_dir = tmp_path / "data"
    transcript = write_omp_session(
        tmp_path / "unk.jsonl",
        [
            {"type": "future_type", "id": "u1", "parentId": None},
            {
                "type": "message",
                "id": "u2",
                "parentId": "u1",
                "message": {"role": "mysteryRole", "content": "x"},
            },
            user_entry("e1", "u2", "Do the thing"),
            tool_result_entry("e2", "e1", "tc1", "Did the thing"),
        ],
    )
    monkeypatch.setattr(backend, "review", lambda *args, **kwargs: clear_response())
    code, out, _ = omp_event(
        monkeypatch,
        capsys,
        data_dir,
        {
            "session_id": "unk-s",
            "hook_event_name": "Stop",
            "transcript_path": str(transcript),
            "leaf_id": "e2",
            "cwd": str(tmp_path),
        },
    )
    assert code == 0 and json.loads(out)["status"] == "clear"
    code, out, _ = run_cli(monkeypatch, capsys, ["--data-dir", str(data_dir), "status"])
    assert code == 0
    session = next(s for s in json.loads(out)["sessions"] if s["session_id"] == "unk-s")
    assert session["unknown_record_types"] == {"future_type": 1, "message:mysteryRole": 1}


def test_omp_packaging_and_skill_root_resolution(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    version = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    pkg = json.loads((root / "package.json").read_text(encoding="utf-8"))
    marketplace = json.loads((root / ".omp-plugin/marketplace.json").read_text(encoding="utf-8"))
    assert pkg["version"] == version and pkg["omp"]["extensions"] == ["./omp/you-should-know.ts"]
    assert (root / pkg["omp"]["extensions"][0]).is_file()
    assert (
        marketplace["name"] == "you-should-know"
        and marketplace["owner"]["name"] == "Ilia Alshanetsky"
    )
    assert (
        marketplace["plugins"][0]["name"] == "you-should-know"
        and marketplace["plugins"][0]["source"] == "./"
    )
    assert marketplace["plugins"][0]["version"] == version

    skill_dir = root / "skills/you-should-know"
    assert (skill_dir / "SKILL.md").is_file() and skill_dir.parents[1] == root
    completed = subprocess.run(
        [
            sys.executable,
            str(skill_dir.parents[1] / "scripts/you_should_know.py"),
            "--data-dir",
            str(tmp_path / "skill-data"),
            "status",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert "sessions" in json.loads(completed.stdout)

    build_package = runpy.run_path(str(root / "scripts/package_plugin.py"))["build_package"]
    bundle = build_package(root, tmp_path / "codex-bundle")
    assert not any(
        (bundle / name).exists() for name in ("omp", "package.json", ".omp-plugin", "plugin.json")
    )


def test_omp_active_include_muted_lists_notes_without_draining_notices(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    data_dir = tmp_path / "data"
    state = State(data_dir)
    try:
        id1 = state.save(
            "inc-m", Finding("topic one", "First.", "Expl 1.", ["q1"]), 1000.0, notify=True
        )
        id2 = state.save(
            "inc-m", Finding("topic two", "Second.", "Expl 2.", ["q2"]), 2000.0, notify=True
        )
        state.queue_error("inc-m", "You Should Know: queued notice")
    finally:
        state.close()
    assert id1 and id2

    cwd = str(tmp_path)
    mute_base = {"session_id": "inc-m", "hook_event_name": "UserPromptSubmit", "cwd": cwd}

    code, _, _ = omp_event(monkeypatch, capsys, data_dir, {**mute_base, "prompt": "ysk off"})
    assert code == 0

    code, out, _ = omp_active(monkeypatch, capsys, data_dir, "inc-m", "--cwd", cwd)
    assert code == 0 and json.loads(out) == {"notes": [], "notices": []}

    code, out, _ = omp_active(
        monkeypatch, capsys, data_dir, "inc-m", "--cwd", cwd, "--include-muted"
    )
    assert code == 0
    parsed = json.loads(out)
    assert [n["id"] for n in parsed["notes"]] == [id1, id2] and parsed["notices"] == []

    code, out, _ = omp_active(
        monkeypatch, capsys, data_dir, "inc-m", "--cwd", cwd, "--skip", id1, "--include-muted"
    )
    assert code == 0
    parsed = json.loads(out)
    assert [n["id"] for n in parsed["notes"]] == [id2] and parsed["notices"] == []

    omp_event(monkeypatch, capsys, data_dir, {**mute_base, "prompt": "ysk on"})
    omp_event(monkeypatch, capsys, data_dir, {**mute_base, "prompt": "ysk off project"})

    code, out, _ = omp_active(monkeypatch, capsys, data_dir, "inc-m", "--cwd", cwd)
    assert code == 0 and json.loads(out) == {"notes": [], "notices": []}

    code, out, _ = omp_active(
        monkeypatch, capsys, data_dir, "inc-m", "--cwd", cwd, "--include-muted"
    )
    assert code == 0
    parsed = json.loads(out)
    assert [n["id"] for n in parsed["notes"]] == [id1, id2] and parsed["notices"] == []

    omp_event(monkeypatch, capsys, data_dir, {**mute_base, "prompt": "ysk on project"})

    code, out, _ = omp_active(
        monkeypatch, capsys, data_dir, "inc-m", "--cwd", cwd, "--include-muted"
    )
    assert code == 0
    parsed = json.loads(out)
    assert [n["id"] for n in parsed["notes"]] == [id1, id2] and parsed["notices"] == []

    code, out, _ = omp_active(monkeypatch, capsys, data_dir, "inc-m", "--cwd", cwd)
    assert code == 0
    parsed = json.loads(out)
    assert [n["id"] for n in parsed["notes"]] == [id1, id2]
    assert parsed["notices"] == ["You Should Know: queued notice"]

    code, out, _ = omp_active(monkeypatch, capsys, data_dir, "inc-m", "--cwd", cwd)
    assert code == 0 and json.loads(out)["notices"] == []
