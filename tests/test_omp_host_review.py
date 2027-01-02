"""Tests for the omp in-process host review line protocol and engine integration."""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest
from test_omp_cli import (
    _HostStdin,
    _HostStdout,
    host_ok_reply,
    omp_event,
    settings_finding,
    settings_session,
)

from you_should_know import backend
from you_should_know.cli import main
from you_should_know.host_review import MAX_CONTEXT_FACTOR, MAX_LINE_BYTES
from you_should_know.state import State

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "you_should_know.py"


@pytest.fixture(autouse=True)
def forbid_codex_backend(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("omp host review must never call backend.review")

    monkeypatch.setattr(backend, "review", forbidden)


def stop_event(sid: str, transcript: Path, cwd: Path, **extra) -> dict:
    return {
        "session_id": sid,
        "hook_event_name": "Stop",
        "transcript_path": str(transcript),
        "leaf_id": "e4",
        "cwd": str(cwd),
        **extra,
    }


def fail_reply(
    req: dict, category: str, message: str = "", *, model: str | None = "openai/gpt-5", **extra
) -> dict:
    return {
        "ysk": "review_reply",
        "id": req["id"],
        "ok": False,
        "category": category,
        "message": message,
        "model": model,
        "usage": {},
        **extra,
    }


def raw_ok(req: dict, reply_text: str, model: str = "anthropic/claude-sonnet-4-6", **usage) -> dict:
    return {
        "ysk": "review_reply",
        "id": req["id"],
        "ok": True,
        "reply_text": reply_text,
        "model": model,
        "usage": usage,
    }


def run_host_event(
    monkeypatch, capsys, data_dir: Path, payload: dict, responder
) -> tuple[int, str, str, list[dict]]:
    stdin = _HostStdin(json.dumps(payload, ensure_ascii=False) + "\n")
    stdout = _HostStdout(stdin, responder)
    with monkeypatch.context() as scoped:
        scoped.setattr("sys.stdin", stdin)
        scoped.setattr("sys.stdout", stdout)
        code = main(["--data-dir", str(data_dir), "omp", "event"])
    return code, stdout.getvalue(), capsys.readouterr().err, stdout.requests


def finding_dict(quote: str) -> dict:
    finding = settings_finding()
    return {
        "no_finding": None,
        "finding": {
            **finding._asdict(),
            "evidence": [quote],
            "agent_still_working": False,
            "assistant_claim": False,
        },
    }


def confirmation_dict(quote: str) -> dict:
    return {"confirmed": True, "reason": "Unresolved and undisclosed.", "evidence": [quote]}


def seed_pending(
    monkeypatch, capsys, data_dir: Path, transcript: Path, sid: str, cwd: Path
) -> None:
    quote = settings_finding().evidence[0]
    ev = stop_event(sid, transcript, cwd, hook_event_name="PostToolUse", tool_count=6)
    code, out, _, _ = run_host_event(
        monkeypatch, capsys, data_dir, ev, lambda req: host_ok_reply(req, finding_dict(quote))
    )
    assert code == 0 and json.loads(out)["status"] == "pending"


def test_host_review_finding_confirmation_fenced_and_resumed_candidate(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    data_dir = tmp_path / "data"
    transcript = settings_session(tmp_path / "s.jsonl")
    quote = settings_finding().evidence[0]

    def fenced(req: dict) -> dict:
        body = finding_dict(quote) if req["kind"] == "finding" else confirmation_dict(quote)
        fence = "```json" if req["kind"] == "finding" else "```"
        return raw_ok(
            req,
            f"{fence}\n{json.dumps(body)}\n```",
            "anthropic/claude-opus-4-6",
            input_tokens=100,
            cached_input_tokens=20,
            output_tokens=30,
        )

    ev = stop_event("s-stop", transcript, tmp_path, model="anthropic/claude-opus-4-6")
    code, out, err, requests = run_host_event(monkeypatch, capsys, data_dir, ev, fenced)
    assert code == 0, err
    res = json.loads(out)
    assert (res["status"], res["model"], res["model_source"]) == (
        "finding",
        "anthropic/claude-opus-4-6",
        "host",
    )
    assert [(r["id"], r["kind"]) for r in requests] == [(1, "finding"), (2, "confirmation")]
    assert all(r["max_context_bytes"] == MAX_CONTEXT_FACTOR * 60_000 for r in requests)
    assert all(
        "Reply with exactly one JSON object matching this schema and nothing else." in r["prompt"]
        for r in requests
    )
    with closing(State(data_dir)) as state:
        assert len(state.notes()) == 1

    data_dir2 = tmp_path / "data2"
    seed_pending(monkeypatch, capsys, data_dir2, transcript, "s-resume", tmp_path)
    code, out, err, resume_reqs = run_host_event(
        monkeypatch,
        capsys,
        data_dir2,
        stop_event("s-resume", transcript, tmp_path),
        lambda req: host_ok_reply(req, confirmation_dict(quote), model="openai/gpt-5"),
    )
    assert code == 0, err
    assert json.loads(out)["status"] == "finding"
    assert [(r["id"], r["kind"]) for r in resume_reqs] == [(1, "confirmation")]


def test_host_review_missing_evidence_sends_retry_evidence_request(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    data_dir = tmp_path / "data"
    transcript = settings_session(tmp_path / "retry.jsonl")
    quote = settings_finding().evidence[0]
    calls = 0

    def responder(req: dict) -> dict:
        nonlocal calls
        calls += 1
        if calls == 1:
            return host_ok_reply(
                req,
                finding_dict("fabricated quote absent from excerpt"),
                model="anthropic/claude-opus-4-6",
                usage={"input_tokens": 50, "cached_input_tokens": 0, "output_tokens": 10},
            )
        if calls == 2:
            assert "short, verbatim quotes" in req["prompt"]
            return host_ok_reply(req, finding_dict(quote), model="anthropic/claude-sonnet-4-6")
        return host_ok_reply(req, confirmation_dict(quote), model="anthropic/claude-sonnet-4-6")

    code, out, err, requests = run_host_event(
        monkeypatch, capsys, data_dir, stop_event("s-retry", transcript, tmp_path), responder
    )
    assert code == 0, err
    assert json.loads(out)["status"] == "finding"
    assert [(r["id"], r["kind"]) for r in requests] == [
        (1, "finding"),
        (2, "finding"),
        (3, "confirmation"),
    ]
    with closing(State(data_dir)) as state:
        retrying = [r for r in state.diagnostics()["recent_checks"] if r["outcome"] == "retrying"]
        assert len(retrying) == 1
        assert (retrying[0]["model"], retrying[0]["model_source"]) == (
            "anthropic/claude-opus-4-6",
            "host",
        )


def test_host_review_end_to_end_pipes_never_spawns_codex(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    transcript = settings_session(tmp_path / "e2e.jsonl")
    quote = settings_finding().evidence[0]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "codex-was-spawned"
    shim = bin_dir / "codex"
    shim.write_text(f"#!/bin/sh\necho spawned > {str(marker)!r}\nexit 99\n", encoding="utf-8")
    shim.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "YSK_REVIEWER_ACTIVE"}
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"

    with subprocess.Popen(
        [sys.executable, str(SCRIPT), "--data-dir", str(data_dir), "omp", "event"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    ) as proc:
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        try:
            ev = stop_event("e2e-s", transcript, tmp_path, model="anthropic/claude-opus-4-6")
            proc.stdin.write(json.dumps(ev) + "\n")
            proc.stdin.flush()
            seen_kinds: list[str] = []
            result_lines: list[str] = []
            for line in proc.stdout:
                msg = json.loads(line)
                if msg.get("ysk") == "review_request":
                    seen_kinds.append(msg["kind"])
                    body = (
                        confirmation_dict(quote)
                        if msg["kind"] == "confirmation"
                        else finding_dict(quote)
                    )
                    reply = host_ok_reply(msg, body, model="anthropic/claude-opus-4-6")
                    proc.stdin.write(json.dumps(reply) + "\n")
                    proc.stdin.flush()
                else:
                    result_lines.append(line)
            proc.wait(timeout=10)
            stderr_text = proc.stderr.read()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
    assert proc.returncode == 0, stderr_text
    assert seen_kinds == ["finding", "confirmation"] and len(result_lines) == 1
    result = json.loads(result_lines[0])
    assert result["status"] == "finding" and result["note"]["summary"] == settings_finding().summary
    assert not marker.exists()


@pytest.mark.parametrize(
    "reply_text",
    [
        "",
        "   \n\t  ",
        "Sure, here is my review with no JSON.",
        '{"finding":',
        "[1, 2, 3]",
        '"just a scalar"',
        '{"finding": null, "finding": null}',
        '{"finding": null, "no_finding": {"category": "no_concern", "reason": "a", "reason": "b"}}',
        '{"finding": NaN, "no_finding": null}',
        '{"finding": Infinity, "no_finding": null}',
        '{"x":"' + ("a" * 65_540) + '"}',
    ],
)
def test_host_review_malformed_replies_keep_pending_candidate(
    tmp_path: Path, monkeypatch, capsys, reply_text: str
) -> None:
    data_dir = tmp_path / "data"
    transcript = settings_session(tmp_path / "m.jsonl")
    seed_pending(monkeypatch, capsys, data_dir, transcript, "s-mal", tmp_path)
    code, out, err, _ = run_host_event(
        monkeypatch,
        capsys,
        data_dir,
        stop_event("s-mal", transcript, tmp_path),
        lambda req: raw_ok(
            req, reply_text, input_tokens=10, cached_input_tokens=0, output_tokens=5
        ),
    )
    assert code == 0, err
    assert json.loads(out)["status"] == "error"
    with closing(State(data_dir)) as state:
        assert state.notes() == [] and state.pending_candidate("s-mal") is not None
        cat = state.diagnostics()["recent_checks"][0]["diagnostics"]["backend"]["category"]
        assert cat == "malformed_reply"


def test_host_review_wrong_shape_json_still_raises_assessment_error(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    data_dir = tmp_path / "data"
    transcript = settings_session(tmp_path / "shape.jsonl")
    seed_pending(monkeypatch, capsys, data_dir, transcript, "s-shape", tmp_path)
    code, out, err, _ = run_host_event(
        monkeypatch,
        capsys,
        data_dir,
        stop_event("s-shape", transcript, tmp_path),
        lambda req: host_ok_reply(req, {"wrong": "shape"}),
    )
    assert code == 0, err
    assert json.loads(out)["status"] == "error"
    with closing(State(data_dir)) as state:
        assert state.pending_candidate("s-shape") is None
        diag = state.diagnostics()["recent_checks"][0]["diagnostics"]
        assert "backend" not in diag and "rejected_response" in diag


@pytest.mark.parametrize(
    ("category", "message", "code", "status", "backend_cat", "keeps_cand", "cancels", "notifies"),
    [
        ("unavailable", "Host missing", 69, "unavailable", "host_unavailable", True, True, False),
        (
            "tools_unsupported",
            "no tools: false",
            69,
            "unavailable",
            "tools_unsupported",
            True,
            True,
            False,
        ),
        (
            "context_limit",
            "exceeds 960000-byte limit.",
            0,
            "error",
            "context_limit",
            True,
            True,
            True,
        ),
        ("incomplete", "stopped: length", 0, "error", "incomplete", True, False, True),
        ("model_changed", "Active model changed", 0, "error", "model_changed", True, True, False),
        (
            "error",
            "HTTP 429 rate limit; retry-after: 120",
            0,
            "error",
            "rate_limit",
            True,
            False,
            True,
        ),
        ("error", "HTTP 401 unauthorized", 0, "error", "authentication", False, False, True),
        ("error", "stream disconnected", 0, "error", "connection", True, False, True),
        ("error", "529 status code (no body)", 0, "error", "connection", True, False, True),
        ("error", "429 status code (no body)", 0, "error", "rate_limit", True, False, True),
        ("error", "mystery provider glitch", 0, "error", "unknown", False, False, True),
    ],
)
def test_host_review_failure_categories(
    tmp_path: Path,
    monkeypatch,
    capsys,
    category: str,
    message: str,
    code: int,
    status: str,
    backend_cat: str,
    keeps_cand: bool,
    cancels: bool,
    notifies: bool,
) -> None:
    data_dir = tmp_path / "data"
    transcript = settings_session(tmp_path / "fail.jsonl")
    seed_pending(monkeypatch, capsys, data_dir, transcript, "s-fail", tmp_path)
    with closing(State(data_dir)) as state:
        before = state.session("s-fail").attempts

    ev = stop_event("s-fail", transcript, tmp_path, model="anthropic/claude-opus-4-6")
    reply_model = None if category == "unavailable" else "openai/gpt-5"
    got_code, out, err, _ = run_host_event(
        monkeypatch,
        capsys,
        data_dir,
        ev,
        lambda req: fail_reply(req, category, message, model=reply_model),
    )
    assert got_code == code and json.loads(out)["status"] == status, err
    with closing(State(data_dir)) as state:
        assert (state.pending_candidate("s-fail") is not None) == keeps_cand
        assert state.notes() == []
        assert state.session("s-fail").attempts == (before if cancels else before + 1)
        cat = state.diagnostics()["recent_checks"][0]["diagnostics"]["backend"]["category"]
        assert cat == backend_cat
        notices = state.active_notes("s-fail", cwd=str(tmp_path))["notices"]
        assert bool(notices) == notifies
        if category == "context_limit":
            assert "max_context_chars" in notices[0]
        if backend_cat == "rate_limit":
            assert state.reviewer_retry_at("openai/gpt-5") > time.time()
            assert "openai/gpt-5" in state.reviewer_backoffs(time.time())

    if category == "context_limit":
        code2, out2, _, _ = run_host_event(
            monkeypatch,
            capsys,
            data_dir,
            stop_event("s-fail", transcript, tmp_path),
            lambda req: fail_reply(req, "context_limit", message),
        )
        assert code2 == 0 and json.loads(out2)["status"] == "error"
        with closing(State(data_dir)) as state:
            assert state.active_notes("s-fail", cwd=str(tmp_path))["notices"] == []


def test_host_review_backoff_map_and_per_attempt_backoff(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    data_dir = tmp_path / "data"
    transcript = settings_session(tmp_path / "backoff.jsonl")
    now = time.time()
    with closing(State(data_dir)) as state:
        state.defer_reviewer("provider/limited", now, 300)
        state.defer_reviewer(None, now, 300)
        for i in range(70):
            state.defer_reviewer(f"provider/m-{i:02d}", now, 100 + i)
        backoffs = state.reviewer_backoffs(now)
        assert len(backoffs) == 64 and "" not in backoffs and "provider/limited" in backoffs

    def backoff_reply(req: dict) -> dict:
        return fail_reply(req, "backoff", model="provider/limited", retry_at=now + 300)

    code, out, _, reqs = run_host_event(
        monkeypatch, capsys, data_dir, stop_event("b-find", transcript, tmp_path), backoff_reply
    )
    assert code == 0 and (json.loads(out)["status"], json.loads(out)["reason"]) == (
        "skipped",
        "reviewer rate limit backoff",
    )
    assert "provider/limited" in reqs[0]["backoff"]

    retry_calls = 0

    def evidence_retry_backoff(req: dict) -> dict:
        nonlocal retry_calls
        retry_calls += 1
        if retry_calls == 1:
            return host_ok_reply(req, finding_dict("absent quote"), model="provider/open")
        return backoff_reply(req)

    code, out, _, _ = run_host_event(
        monkeypatch,
        capsys,
        data_dir,
        stop_event("b-retry", transcript, tmp_path, model="provider/open"),
        evidence_retry_backoff,
    )
    assert code == 0 and (json.loads(out)["status"], json.loads(out)["reason"]) == (
        "skipped",
        "reviewer rate limit backoff",
    )

    seed_pending(monkeypatch, capsys, data_dir, transcript, "b-conf", tmp_path)
    code, out, _, _ = run_host_event(
        monkeypatch,
        capsys,
        data_dir,
        stop_event("b-conf", transcript, tmp_path, model="provider/open"),
        backoff_reply,
    )
    assert code == 0 and (json.loads(out)["status"], json.loads(out)["reason"]) == (
        "pending",
        "reviewer rate limit backoff",
    )
    with closing(State(data_dir)) as state:
        assert state.session("b-find").attempts == 0 and state.session("b-retry").attempts == 1
        assert (
            state.pending_candidate("b-conf") is not None and state.session("b-conf").attempts == 1
        )


def test_host_review_sigterm_while_waiting_cancels_attempt_and_exits_143(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    data_dir = tmp_path / "data"
    transcript = settings_session(tmp_path / "sig.jsonl")
    seed_pending(monkeypatch, capsys, data_dir, transcript, "s-sig", tmp_path)
    env = {k: v for k, v in os.environ.items() if k != "YSK_REVIEWER_ACTIVE"}
    with subprocess.Popen(
        [sys.executable, str(SCRIPT), "--data-dir", str(data_dir), "omp", "event"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    ) as proc:
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        try:
            proc.stdin.write(json.dumps(stop_event("s-sig", transcript, tmp_path)) + "\n")
            proc.stdin.flush()
            req = json.loads(proc.stdout.readline())
            assert req["ysk"] == "review_request" and req["kind"] == "confirmation"
            proc.send_signal(signal.SIGTERM)
            rest_out = proc.stdout.read()
            proc.wait(timeout=10)
            stderr_text = proc.stderr.read()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
    assert proc.returncode == 143, stderr_text
    assert json.loads(rest_out)["status"] == "error"
    with closing(State(data_dir)) as state:
        assert state.session("s-sig").attempts == 1 and state.pending_candidate("s-sig") is not None
        assert (
            state.notes() == [] and state.active_notes("s-sig", cwd=str(tmp_path))["notices"] == []
        )


@pytest.mark.parametrize(
    "raw_reply",
    [
        "not json at all",
        '{"ysk":"review_reply","id":999,"ok":true,"reply_text":"{}","model":"p/m","usage":{}}',
        '{"ysk":"wrong","id":1,"ok":true,"reply_text":"{}","model":"p/m","usage":{}}',
        '{"ysk":"review_reply","id":1,"ok":true,"model":"p/m","usage":{}}',
        '{"ysk":"review_reply","id":true,"ok":true,"reply_text":"{}","model":"p/m","usage":{}}',
        '{"ysk":"review_reply","id":1,"ok":false,"category":"bogus","message":"x","model":"p/m","usage":{}}',
        '{"ysk":"review_reply","id":1,"ok":true,"reply_text":"{}","model":"p/m","usage":{"input_tokens":-1}}',
        '{"ysk":"review_reply","id":1,"ok":true,"model":"p/m","usage":{},"reply_text":"'
        + ("x" * (MAX_LINE_BYTES + 10))
        + '"}',
    ],
)
def test_host_review_protocol_violations_and_eof(
    tmp_path: Path, monkeypatch, capsys, raw_reply: str
) -> None:
    data_dir = tmp_path / "data"
    transcript = settings_session(tmp_path / "proto.jsonl")
    seed_pending(monkeypatch, capsys, data_dir, transcript, "s-proto", tmp_path)
    code, out, err, _ = run_host_event(
        monkeypatch,
        capsys,
        data_dir,
        stop_event("s-proto", transcript, tmp_path),
        lambda _req: raw_reply,
    )
    assert code == 0 and json.loads(out)["status"] == "error", err
    with closing(State(data_dir)) as state:
        assert state.pending_candidate("s-proto") is None
        cat = state.diagnostics()["recent_checks"][0]["diagnostics"]["backend"]["category"]
        assert cat == "host_protocol"


def test_host_review_stdin_eof_while_waiting_is_unavailable_exit_69(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    data_dir = tmp_path / "data"
    transcript = settings_session(tmp_path / "eof.jsonl")
    seed_pending(monkeypatch, capsys, data_dir, transcript, "s-eof", tmp_path)
    code, out, err, _ = run_host_event(
        monkeypatch, capsys, data_dir, stop_event("s-eof", transcript, tmp_path), lambda _req: None
    )
    assert code == 69 and json.loads(out)["status"] == "unavailable", err
    with closing(State(data_dir)) as state:
        assert state.pending_candidate("s-eof") is not None and state.notes() == []
        cat = state.diagnostics()["recent_checks"][0]["diagnostics"]["backend"]["category"]
        assert cat == "host_unavailable"


def test_omp_user_prompt_submit_and_no_stdin_read_past_first_line(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    data_dir = tmp_path / "data"
    transcript = settings_session(tmp_path / "early.jsonl")
    code, out, err = omp_event(
        monkeypatch,
        capsys,
        data_dir,
        {"session_id": "m-eof", "hook_event_name": "UserPromptSubmit", "prompt": "ysk off"},
    )
    assert code == 0 and "muted for this session" in json.loads(out)["systemMessage"], err

    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    code = main(["--data-dir", str(data_dir), "omp", "event"])
    captured = capsys.readouterr()
    assert code == 64 and captured.out == "" and captured.err != ""

    class OneLineOnlyStdin:
        def __init__(self, payload: dict) -> None:
            self._line = json.dumps(payload)
            self.reads = 0

        def readline(self, limit: int = -1) -> str:
            self.reads += 1
            if self.reads > 1:
                raise AssertionError("stdin read past first line")
            return self._line

    before_handler = signal.getsignal(signal.SIGTERM)
    for label, setup_disabled, payload in (
        ("muted", False, stop_event("m-eof", transcript, tmp_path)),
        (
            "cadence",
            False,
            stop_event("cad-s", transcript, tmp_path, hook_event_name="PostToolUse", tool_count=1),
        ),
        ("disabled", True, stop_event("dis-s", transcript, tmp_path)),
    ):
        case_dir = data_dir if label == "muted" else tmp_path / f"dir-{label}"
        if setup_disabled:
            case_dir.mkdir(parents=True, exist_ok=True)
            (case_dir / "config.toml").write_text("enabled = false\n", encoding="utf-8")
        stream = OneLineOnlyStdin(payload)
        monkeypatch.setattr("sys.stdin", stream)
        code = main(["--data-dir", str(case_dir), "omp", "event"])
        assert code == 0 and json.loads(capsys.readouterr().out)["status"] == "skipped"
        assert stream.reads == 1 and signal.getsignal(signal.SIGTERM) == before_handler


@pytest.mark.parametrize("phase", ["finding", "evidence-retry", "confirmation"])
@pytest.mark.parametrize(
    ("category", "status", "exit_code"),
    [
        ("aborted", "error", 143),
        ("unavailable", "unavailable", 69),
        ("tools_unsupported", "unavailable", 69),
        ("context_limit", "error", 0),
        ("model_changed", "error", 0),
        ("backoff", None, 0),
    ],
)
@pytest.mark.parametrize("token_value", [None, 0, 22])
def test_host_failure_preserves_reported_usage_and_budget(
    tmp_path: Path, monkeypatch, capsys, phase, category, status, exit_code, token_value
) -> None:
    data_dir = tmp_path / "data"
    transcript = settings_session(tmp_path / "usage.jsonl")
    sid = "s-usage"
    pending = phase == "confirmation"
    if pending:
        seed_pending(monkeypatch, capsys, data_dir, transcript, sid, tmp_path)
    retry = phase == "evidence-retry"
    before = int(pending or retry)
    data_dir.mkdir(exist_ok=True)
    (data_dir / "config.toml").write_text(f"max_checks_per_session = {before + 1}\n")
    reported = token_value is not None
    tokens = (
        {
            "input_tokens": token_value,
            "cached_input_tokens": token_value // 5,
            "output_tokens": token_value // 7,
        }
        if token_value is not None
        else {}
    )
    backoff = category == "backoff"
    retry_at = time.time() + 300
    # A previous side-turn can report usage before a retry reaches a refusal.
    # Backoff's model identifies the blocked retry, not the model that ran.
    model = None if category == "unavailable" else "provider/limited" if backoff else "provider/m"

    calls = 0

    def respond(req):
        nonlocal calls
        calls += 1
        assert req["kind"] == ("confirmation" if pending else "finding")
        if retry and calls == 1:
            return host_ok_reply(
                req,
                finding_dict("missing quote"),
                model="provider/first",
                usage={"input_tokens": 9, "output_tokens": 2},
            )
        extra = {"retry_at": retry_at} if backoff else {}
        return fail_reply(req, category, "stopped", model=model, usage=tokens, **extra)

    event = stop_event(sid, transcript, tmp_path, model="provider/open")
    code, out, err, reqs = run_host_event(monkeypatch, capsys, data_dir, event, respond)
    result = json.loads(out)
    assert code == exit_code, err
    expected_status = ("pending" if pending else "skipped") if backoff else status
    assert result["status"] == expected_status
    assert len(reqs) == 1 + int(retry)
    assert result["usage"] == tokens
    with closing(State(data_dir)) as state:
        assert state.session(sid).attempts == before + int(reported)
        assert (state.pending_candidate(sid) is not None) == pending
        assert state.notes() == []
        rows = state.diagnostics(include_skipped=True)["recent_checks"]
        row = rows[0]
        if retry:
            assert rows[1]["outcome"] == "retrying"
            assert rows[1]["model"] == "provider/first"
            assert rows[1]["input_tokens"] == 9 and rows[1]["output_tokens"] == 2
        assert row["model_called"] is reported
        assert row["usage_reported"] is reported
        assert row["model"] == (model if reported and not backoff else None)
        assert row["model_source"] == ("host" if reported else None)
        for key in ("input_tokens", "cached_input_tokens", "output_tokens"):
            assert row[key] == tokens.get(key, 0)
        if backoff:
            assert row["diagnostics"]["reviewer_backoff"] == {
                "model": model,
                "retry_at": retry_at,
            }

    if reported:

        def unexpected(_req):
            pytest.fail("reported usage already consumed the last review attempt")

        code, out, err, reqs = run_host_event(monkeypatch, capsys, data_dir, event, unexpected)
        assert code == 0, err
        assert json.loads(out)["reason"] == "budget exhausted"
        assert reqs == []


@pytest.mark.parametrize("field", ["input_tokens", "cached_input_tokens", "output_tokens"])
def test_oversized_provider_usage_keeps_confirmed_finding(tmp_path, monkeypatch, capsys, field):
    data_dir = tmp_path / "data"
    transcript = settings_session(tmp_path / "huge-usage.jsonl")
    quote = settings_finding().evidence[0]
    usage = {"input_tokens": 7, "cached_input_tokens": 3, "output_tokens": 5}
    # A finite JavaScript Number such as 1e20 serializes to this JSON integer.
    usage[field] = 100_000_000_000_000_000_000

    def respond(req):
        response = finding_dict(quote) if req["kind"] == "finding" else confirmation_dict(quote)
        return host_ok_reply(req, response, usage=usage)

    code, out, err, requests = run_host_event(
        monkeypatch, capsys, data_dir, stop_event("huge-usage", transcript, tmp_path), respond
    )
    assert code == 0, err
    assert json.loads(out)["status"] == "finding"
    assert len(requests) == 2
    with closing(State(data_dir)) as state:
        assert len(state.notes()) == 1
        result = state.diagnostics()
        assert result["model_calls"] == 2
        assert result["usage_unknown_calls"] == (0 if field == "cached_input_tokens" else 2)
        assert result[field] == 0
        assert all(
            row["diagnostics"]["invalid_usage_fields"] == [field] for row in result["recent_checks"]
        )
        for key in usage.keys() - {field}:
            assert result[key] == 2 * usage[key]


def test_oversized_usage_on_transient_provider_error_keeps_candidate(tmp_path, monkeypatch, capsys):
    data_dir = tmp_path / "data"
    transcript = settings_session(tmp_path / "overflow-failure.jsonl")
    seed_pending(monkeypatch, capsys, data_dir, transcript, "overflow-failure", tmp_path)
    code, out, err, _ = run_host_event(
        monkeypatch,
        capsys,
        data_dir,
        stop_event("overflow-failure", transcript, tmp_path),
        lambda req: fail_reply(
            req, "error", "503 status code", usage={"input_tokens": 2**63, "output_tokens": 5}
        ),
    )
    assert code == 0 and json.loads(out)["status"] == "error", err
    with closing(State(data_dir)) as state:
        assert state.pending_candidate("overflow-failure") is not None
        assert state.session("overflow-failure").attempts == 2
        row = state.diagnostics()["recent_checks"][0]
        assert row["diagnostics"]["backend"]["category"] == "connection"
        assert row["diagnostics"]["invalid_usage_fields"] == ["input_tokens"]
        assert row["output_tokens"] == 5 and not row["usage_reported"]
