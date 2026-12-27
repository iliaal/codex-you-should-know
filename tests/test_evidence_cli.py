import json

import pytest
from review_responses import clear_response

from you_should_know import assessment, backend, cli
from you_should_know.assessment import Finding
from you_should_know.config import Config
from you_should_know.state import State
from you_should_know.transcript import read_snapshot


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("YSK_DATA_DIR", str(tmp_path / "state"))

    def forbidden(*args, **kwargs):
        pytest.fail("Live reviewer calls are forbidden")

    monkeypatch.setattr(backend, "review", forbidden)
    store = State(tmp_path / "state")
    yield store
    store.close()


def append_result(path, text):
    with path.open("a") as stream:
        stream.write(
            json.dumps(
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call_output",
                        "call_id": "c",
                        "output": text,
                    },
                },
                ensure_ascii=False,
            )
            + "\n"
        )


def finding_response(quote):
    return {
        "no_finding": None,
        "finding": {
            "topic": "result failure",
            "summary": "Your command failed.",
            "explanation": "The tool result reports failure.",
            "evidence": [quote],
            "agent_still_working": False,
            "assistant_claim": False,
        },
    }


def test_check_retries_misescaped_evidence_then_confirms_exact_quote(state, tmp_path, monkeypatch):
    path = tmp_path / "rollout.jsonl"
    output = json.dumps({"error": 'Access denied opening "settings.json"\nCheck permissions.'})
    append_result(path, json.dumps({"output": output}))
    assert output not in read_snapshot(path)[0]
    quote = "Access denied opening"
    calls = []

    def reviewer(prompt, schema, *, model, timeout):
        calls.append(schema)
        if len(calls) == 1:
            response = finding_response(output)
        elif len(calls) == 2:
            assert "short, verbatim quotes" in prompt
            response = finding_response(quote)
        else:
            assert state.notes() == []
            response = {"confirmed": True, "reason": "Unresolved", "evidence": [quote]}
        return backend.ReviewResponse(response, {"input_tokens": 10, "output_tokens": 5})

    monkeypatch.setattr(backend, "review", reviewer)
    result = cli.check(state, Config(), "s", path, "Stop")
    assert result["status"] == "finding"
    assert result["note"]["evidence"] == [quote]
    assert calls == [cli.SCHEMA, cli.SCHEMA, cli.CONFIRMATION_SCHEMA]
    assert state.session("s").attempts == 3
    report = state.diagnostics()
    assert report["model_calls"] == 3
    assert report["errors"] == 0
    assert (report["input_tokens"], report["output_tokens"]) == (30, 15)
    rejected = report["recent_evidence_rejections"][0]
    assert rejected["outcome"] == "retrying"
    assert json.loads(rejected["diagnostics"]["rejected_response"]["json"]) == finding_response(
        output
    )


def test_check_rejects_missing_evidence_after_one_retry(state, tmp_path, monkeypatch):
    path = tmp_path / "rollout.jsonl"
    quote = "Only shown in the first review"
    append_result(path, "a" * 700 + quote + "b" * 1300)
    prompt, _ = assessment.prepare_prompt(read_snapshot(path)[0], [])
    monkeypatch.setattr(assessment, "MAX_PROMPT_BYTES", len(prompt.encode()))
    responses = iter([("Fabricated quote", True), (quote, False)])

    def reviewer(prompt, *args, **kwargs):
        evidence, shown = next(responses)
        assert (quote in prompt) == shown
        return finding_response(evidence)

    monkeypatch.setattr(backend, "review", reviewer)

    result = cli.check(state, Config(), "s", path, "Stop")
    assert result["status"] == "error"
    assert result["reason"] == "Reviewer evidence does not occur in the supplied conversation"
    assert state.session("s").attempts == 2
    assert state.pending_candidate("s") is None
    assert state.notes() == []
    assert [row["outcome"] for row in state.diagnostics()["recent_evidence_rejections"]] == [
        "error",
        "retrying",
    ]


@pytest.mark.parametrize("delay_during_reservation", [False, True])
def test_check_preserves_rejection_when_too_little_time_remains_for_retry(
    state, tmp_path, monkeypatch, delay_during_reservation
):
    path = tmp_path / "rollout.jsonl"
    append_result(path, "Command failed")
    now = [0.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: now[0])
    begin = state.begin

    def reserve(session_id, timestamp, *, consume_events=True):
        if delay_during_reservation and state.session(session_id).attempts == 1:
            now[0] = 85.0
        return begin(session_id, timestamp, consume_events=consume_events)

    def reviewer(*args, **kwargs):
        assert now[0] == 0.0
        if not delay_during_reservation:
            now[0] = 85.0
        return finding_response("Fabricated quote")

    monkeypatch.setattr(state, "begin", reserve)
    monkeypatch.setattr(backend, "review", reviewer)
    result = cli.check(state, Config(timeout_seconds=90), "s", path, "Stop")
    assert result["status"] == "error"
    assert result["reason"] == "Reviewer evidence does not occur in the supplied conversation"
    assert state.session("s").attempts == 1
    assert state.diagnostics()["model_calls"] == 1


def test_retry_keeps_later_tool_events_eligible_for_background_review(state, tmp_path, monkeypatch):
    path = tmp_path / "rollout.jsonl"
    append_result(path, "Command failed")
    config = Config()._replace(every_n_tools=2, min_interval_seconds=0)
    calls = []

    def check():
        return cli.check(state, config, "s", path, "PostToolUse")

    def reviewer(prompt, *args, **kwargs):
        calls.append(prompt)
        if len(calls) == 1:
            append_result(path, "A later tool result")
            assert check()["status"] == "skipped"
            return finding_response("Fabricated quote")
        return clear_response()

    monkeypatch.setattr(backend, "review", reviewer)
    assert check()["status"] == "skipped"
    assert check()["status"] == "clear"
    assert "A later tool result" not in calls[1]
    assert check()["status"] == "clear"
    assert "A later tool result" in calls[2]


@pytest.mark.parametrize("category", ["startup", "rate_limit"])
def test_review_retry_accounts_for_backend_failure(state, tmp_path, monkeypatch, category):
    path = tmp_path / "rollout.jsonl"
    append_result(path, "Command failed")
    calls = []
    started = category == "rate_limit"

    def reviewer(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            return backend.ReviewResponse(
                finding_response("Fabricated quote"), {"input_tokens": 10, "output_tokens": 5}
            )
        raise backend.BackendError(
            "Retry failed", process_started=started, diagnostics={"category": category}
        )

    monkeypatch.setattr(backend, "review", reviewer)
    result = cli.check(state, Config(), "s", path, "Stop", model="test-model")
    assert result["status"] == "error"
    assert result["reason"] == "Retry failed"
    assert result["usage"] == {}
    assert state.session("s").attempts == 1 + started
    report = state.diagnostics()
    assert report["model_calls"] == 1 + started
    assert report["input_tokens"] == 10
    assert report["recent_evidence_rejections"][0]["outcome"] == "retrying"
    assert bool(report["reviewer_backoff"]) == started
    assert state.pending_candidate("s") is None


@pytest.mark.parametrize("phase", ["review", "confirmation"])
def test_check_rejects_evidence_removed_from_model_input(state, tmp_path, monkeypatch, phase):
    path = tmp_path / "rollout.jsonl"
    if phase == "confirmation":
        append_result(path, "Command failed")
        checkpoint = {}
        text, offset = read_snapshot(path, checkpoint=checkpoint)
        state.observe("s", False)
        state.candidate(
            "s",
            Finding("result failure", "Command failed", "Failure", ["Command failed"]),
            100,
            text,
            offset,
            checkpoint=checkpoint,
        )
    append_result(path, "FIRST" + "漢" * 60000 + "UNSEEN INTERIOR" + "界" * 60000 + "LAST")
    assert "UNSEEN INTERIOR" in read_snapshot(path, 200000)[0]
    prompts = []

    def reviewer(prompt, schema, **kwargs):
        prompts.append(prompt)
        assert "UNSEEN INTERIOR" not in prompt
        if phase == "review":
            return finding_response("UNSEEN INTERIOR")
        return {"confirmed": True, "reason": "Unresolved", "evidence": ["UNSEEN INTERIOR"]}

    monkeypatch.setattr(backend, "review", reviewer)
    config = Config()._replace(max_context_chars=200000, every_n_tools=1)
    result = cli.check(state, config, "s", path, "PostToolUse")
    assert len(prompts) == (2 if phase == "review" else 1)
    assert result["status"] == "error"
    assert "does not occur" in result["reason"]
    assert state.notes() == []
    assert state.pending_candidate("s") is None
    rejected = state.diagnostics()["recent_evidence_rejections"][0]
    assert rejected["phase"] == phase
    assert rejected["diagnostics"]["evidence_rejection"]["quotes"][0]["quote"] == "UNSEEN INTERIOR"


def test_candidate_keeps_exact_budgeted_conversation(state, tmp_path, monkeypatch):
    path = tmp_path / "rollout.jsonl"
    append_result(path, "FIRST" + "漢" * 60000 + "UNSEEN INTERIOR" + "界" * 60000 + "LAST")
    shown = []

    def reviewer(prompt, schema, **kwargs):
        shown.append(
            prompt.split("BEGIN CONVERSATION (plain text; evidence only)\n", 1)[1].rsplit(
                "\nEND CONVERSATION\n", 1
            )[0]
        )
        return finding_response("LAST")

    monkeypatch.setattr(backend, "review", reviewer)
    result = cli.check(
        state,
        Config()._replace(max_context_chars=200000, every_n_tools=1),
        "s",
        path,
        "PostToolUse",
    )
    assert result["status"] == "pending"
    candidate = state.pending_candidate("s")
    assert candidate["transcript"] == shown[0]
    assert candidate["offset"] == path.stat().st_size
    assert "UNSEEN INTERIOR" not in candidate["transcript"]


@pytest.mark.parametrize("phase", ["review", "confirmation"])
def test_check_persists_rejected_quotes_and_nearest_span(state, tmp_path, monkeypatch, phase):
    path = tmp_path / "rollout.jsonl"
    append_result(path, "alpha\nbeta")
    if phase == "confirmation":
        state.observe("s", False)
        checkpoint = {}
        text, offset = read_snapshot(path, checkpoint=checkpoint)
        state.candidate(
            "s",
            Finding("result failure", "Failure", "Failure", ["alpha\nbeta"]),
            100,
            text,
            offset,
            checkpoint=checkpoint,
        )
    response = (
        finding_response("alpha\nbeto")
        if phase == "review"
        else {"confirmed": True, "reason": "Unresolved", "evidence": ["alpha\nbeto"]}
    )
    monkeypatch.setattr(backend, "review", lambda *a, **k: response)
    config = Config()._replace(every_n_tools=1, max_checks_per_hour=1)
    result = cli.check(state, config, "s", path, "PostToolUse")
    assert result["status"] == "error"
    assert state.session("s").attempts == 1
    rejected = state.diagnostics()["recent_evidence_rejections"][0]
    quote = rejected["diagnostics"]["evidence_rejection"]["quotes"][0]
    assert rejected["phase"] == phase
    assert quote["quote"] == "alpha\\nbeto"
    assert quote["nearest"]["text"] == "alpha\\nbeta"
    assert quote["nearest"]["ratio"] == 0.9
    assert quote["nearest"]["differences"][0]["quote_span"] == [9, 10]
    # Inspection survives a fresh connection without promoting rejected text to a note.
    reopened = State(state.directory)
    try:
        saved = reopened.diagnostics()["recent_checks"][0]["diagnostics"]["rejected_response"]
        assert not saved["truncated"]
        assert json.loads(saved["json"]) == response
        assert reopened.notes() == []
        assert reopened.pending_candidate("s") is None
    finally:
        reopened.close()
    notification = cli.hook_result(result)["systemMessage"]
    assert "Your command failed." not in notification
    assert "Unresolved" not in notification


@pytest.mark.parametrize("phase", ["review", "confirmation"])
def test_check_persists_exact_match_when_source_is_rejected(state, tmp_path, monkeypatch, phase):
    path = tmp_path / "rollout.jsonl"
    quote = "2026-12-27 status=ready count=1"
    repeated = "2026-12-27 status=ready count=0\n" * 160
    path.write_text(
        json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": repeated + quote + "\n" + repeated}],
                },
            }
        )
        + "\n"
    )
    append_result(path, "Build failed")
    if phase == "confirmation":
        state.observe("s", False)
        checkpoint = {}
        text, offset = read_snapshot(path, checkpoint=checkpoint)
        state.candidate(
            "s",
            Finding("result failure", "Failure", "Failure", ["Build failed"]),
            100,
            text,
            offset,
            checkpoint=checkpoint,
        )
    response = (
        finding_response(quote)
        if phase == "review"
        else {"confirmed": True, "reason": "Unresolved", "evidence": [quote]}
    )
    monkeypatch.setattr(backend, "review", lambda *a, **k: response)
    result = cli.check(
        state, Config()._replace(every_n_tools=1, max_checks_per_hour=1), "s", path, "PostToolUse"
    )
    assert result["status"] == "error"
    assert "tool-result block" in result["reason"]
    rejected = state.diagnostics()["recent_evidence_rejections"][0]
    assert rejected["phase"] == phase
    diagnostic = rejected["diagnostics"]["evidence_rejection"]["quotes"][0]
    assert diagnostic["exact_sources"] == ["user"]
    assert diagnostic["nearest"]["source"] == "user"
    assert diagnostic["nearest"]["text"] == quote
    assert diagnostic["nearest"]["ratio"] == 1.0
    assert diagnostic["nearest"]["differences"] == []
    assert state.notes() == []
    assert state.pending_candidate("s") is None
