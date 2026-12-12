import json
import sqlite3
import time
from dataclasses import replace

import pytest
from review_responses import clear_response

from you_should_know import backend, cli
from you_should_know.assessment import NO_FINDING_CATEGORIES, Finding
from you_should_know.config import Config
from you_should_know.state import State


@pytest.fixture
def state(tmp_path, monkeypatch):
    directory = tmp_path / "state"
    monkeypatch.setenv("YSK_DATA_DIR", str(directory))

    def unexpected_review(*args, **kwargs):
        pytest.fail("Listing diagnostics must not call the reviewer")

    monkeypatch.setattr(backend, "review", unexpected_review)
    store = State(directory)
    yield store
    store.close()


@pytest.fixture
def finding():
    return Finding(
        "lost settings", "Settings were lost.", "The settings are gone.", ["Deleted settings."]
    )


@pytest.fixture
def transcript(tmp_path):
    path = tmp_path / "rollout.jsonl"
    path.write_text(
        json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call_output",
                    "call_id": "c",
                    "output": "Deleted settings.",
                },
            }
        )
        + "\n"
    )
    return path


def response(finding, **flags):
    return {
        "no_finding": None,
        "finding": {
            **finding.__dict__,
            "agent_still_working": False,
            "assistant_claim": False,
            **flags,
        },
    }


@pytest.mark.parametrize("category", NO_FINDING_CATEGORIES)
def test_clear_review_diagnostics_survive_restart_and_appear_in_status(
    state, transcript, tmp_path, monkeypatch, capsys, category
):
    reason = "The assistant already explained the effect of the changed setting."
    response = clear_response(category, reason)
    calls = []

    def reviewer(*args, **kwargs):
        calls.append(args)
        return backend.ReviewResponse(response, {"input_tokens": 100, "output_tokens": 40})

    monkeypatch.setattr(backend, "review", reviewer)
    project = str(tmp_path / "project")
    state.hook_seen("s", "Stop", project)
    result = cli.check(state, Config(), "s", transcript, "Stop")
    assert result["status"] == "clear"
    assert result["reason"] == reason
    assert result["no_finding"] == response["no_finding"]
    assert len(calls) == 1
    assert state.candidates(all_candidates=True) == []
    assert state.notes() == []
    assert cli.notifications(state, "s") == {}

    # The CLI opens a separate connection; reading status must not call a reviewer.
    assert cli.main(["status", "--cwd", project]) == 0
    report = json.loads(capsys.readouterr().out)
    check = report["recent_checks"][0]
    assert check["diagnostics"]["no_finding"] == response["no_finding"]
    assert check["reason"] == reason
    assert report["no_finding_reasons"] == [{"category": category, "total": 1}]
    assert "rejected_response" not in check["diagnostics"]
    assert report["model_calls"] == 1 and report["output_tokens"] == 40
    assert len(calls) == 1


def test_status_large_history_respects_sqlite_bind_limit(
    state, finding, tmp_path, monkeypatch, capsys
):
    project = str(tmp_path / "project")
    state.observe("s", False, cwd=project)
    now = time.time()
    links = []
    for i in range(9):
        candidate = state.candidate("s", replace(finding, topic=f"topic {i}"), now, "fixture", 0)
        note = state.publish_candidate(candidate, now)
        assert note is not None
        links.append((candidate, note))
        state.record_check(
            "s",
            "Stop",
            "error",
            now,
            0,
            candidate_id=candidate,
            note_id=note,
            diagnostics={
                "transcript_errors": [{"line_number": i}],
                "evidence_rejection": {"reason": "synthetic fixture"},
            },
        )

    class CappedState(State):
        def __init__(self, directory):
            super().__init__(directory)
            self.connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 4)

    monkeypatch.setattr(cli, "State", CappedState)
    assert cli.main(["status", "--cwd", project, "--limit", "12"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["total_checks"] == 9
    for section in ("recent_checks", "recent_transcript_errors", "recent_evidence_rejections"):
        records = report[section]
        assert [(row["candidate"]["id"], row["note"]["id"]) for row in records] == links[::-1]


def test_invalid_classification_records_error_instead_of_silent_clear(
    state, transcript, monkeypatch
):
    monkeypatch.setattr(backend, "review", lambda *args, **kwargs: clear_response("unknown"))
    assert cli.check(state, Config(), "s", transcript, "Stop")["status"] == "error"
    report = state.diagnostics()
    assert report["no_finding_reasons"] == []
    assert "no_finding" not in report["recent_checks"][0]["diagnostics"]
    saved = report["recent_checks"][0]["diagnostics"]["rejected_response"]
    assert not saved["truncated"]
    assert json.loads(saved["json"]) == clear_response("unknown")
    assert report["model_calls"] == 1


def test_notes_lists_pending_candidates_separately_from_confirmed_notes(
    state, finding, tmp_path, capsys
):
    project = tmp_path / "project"
    state.hook_seen("s", "Stop", str(project))
    pending = state.candidate("s", finding, time.time(), "private transcript", 18)
    withdrawn = state.candidate("s", replace(finding, topic="withdrawn"), time.time(), "secret", 6)
    state.resolve_candidate(withdrawn, "withdrawn", "already resolved", time.time())
    note = state.save("s", replace(finding, topic="published"), time.time())
    assert cli.main(["notes", "--cwd", str(project)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert [row["id"] for row in result["notes"]] == [note]
    assert [row["id"] for row in result["candidates"]] == [pending]
    assert result["candidates"][0]["status"] == "pending"
    assert set(result["candidates"][0]) == {
        "id",
        "session_id",
        "cwd",
        "status",
        "reason",
        "topic",
        "summary",
        "created_at",
        "touched_at",
    }
    assert state.pending_candidate("s")["id"] == pending
    assert state.session("s").attempts == 0


def test_notes_all_includes_candidate_history_and_disposed_notes(state, finding, capsys):
    state.observe("s", False)
    confirmed = state.candidate("s", finding, time.time(), "secret", 6)
    note = state.publish_candidate(confirmed, time.time())
    state.mark(note, "known")
    suppressed = state.candidate(
        "s",
        replace(finding, topic="suppressed"),
        time.time(),
        "secret",
        6,
        status="suppressed",
        reason="still working",
    )
    withdrawn = state.candidate("s", replace(finding, topic="withdrawn"), time.time(), "secret", 6)
    state.resolve_candidate(withdrawn, "withdrawn", "fixed", time.time())
    assert cli.main(["notes", "--all"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert [(row["id"], row["status"]) for row in result["notes"]] == [(note, "known")]
    assert {row["id"]: row["status"] for row in result["candidates"]} == {
        confirmed: "confirmed",
        suppressed: "suppressed",
        withdrawn: "withdrawn",
    }


def test_status_scopes_history_before_limiting_and_keeps_skips_in_totals(state, tmp_path, capsys):
    project = tmp_path / "project"
    other = tmp_path / "project-extra"
    state.hook_seen("s", "Stop", str(project))
    state.hook_seen("other", "Stop", str(other))
    now = time.time()
    state.record_check("s", "Stop", "clear", now, 1)
    state.record_check("s", "Stop", "unchanged", now, 0)
    state.record_check("s", "PostToolUse", "skipped", now, 0, reason="cadence or cooldown")
    state.record_check("other", "Stop", "error", now, 9, reason="other project error")
    assert cli.main(["status", "--cwd", str(project), "--limit", "1"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert [row["outcome"] for row in report["recent_checks"]] == ["unchanged"]
    assert report["total_checks"] == 3
    assert report["errors"] == 0
    assert [row["session_id"] for row in report["sessions"]] == ["s"]
    assert set(report["hooks"]) == {"s"}
    assert cli.main(["status", "--cwd", str(project), "--limit", "1", "--skipped"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert [row["outcome"] for row in report["recent_checks"]] == ["skipped"]
    assert report["total_checks"] == 3


@pytest.mark.parametrize("limit", ["1", "20", "50"])
def test_status_session_list_ignores_history_limit(state, capsys, limit):
    now = time.time()
    for index in range(25):
        state.observe(f"s{index}", False)
        state.begin(f"s{index}", now + index)
    assert cli.main(["status", "--limit", limit]) == 0
    report = json.loads(capsys.readouterr().out)
    assert [row["session_id"] for row in report["sessions"]] == [f"s{i}" for i in range(24, 4, -1)]


def test_show_help_names_current_alert(capsys):
    with pytest.raises(SystemExit):
        cli.main(["show", "--help"])
    assert "You Should Know alert" in capsys.readouterr().out


@pytest.mark.parametrize("limit", ["0", "-1", "abc", "1.5"])
def test_invalid_history_limit_fails_before_creating_state(tmp_path, monkeypatch, capsys, limit):
    directory = tmp_path / "absent"
    monkeypatch.setenv("YSK_DATA_DIR", str(directory))
    with pytest.raises(SystemExit) as raised:
        cli.main(["status", "--limit", limit])
    assert raised.value.code == 2
    assert "positive integer" in capsys.readouterr().err
    assert not directory.exists()


@pytest.mark.parametrize("confirmed", [True, False])
def test_check_history_links_review_and_confirmation_to_the_same_candidate(
    state, finding, transcript, monkeypatch, confirmed
):
    replies = iter(
        [
            response(finding),
            {"confirmed": confirmed, "reason": "Review decision.", "evidence": finding.evidence},
        ]
    )
    monkeypatch.setattr(backend, "review", lambda *a, **k: next(replies))
    result = cli.check(state, Config(), "s", transcript, "Stop")
    assert result["status"] == ("finding" if confirmed else "withdrawn")
    checks = state.diagnostics()["recent_checks"]
    assert len(checks) == 2
    assert {row["candidate_id"] for row in checks} == {result["candidate_id"]}
    assert {row["candidate"]["topic"] for row in checks} == {finding.topic}
    assert {row["candidate"]["status"] for row in checks} == {
        "confirmed" if confirmed else "withdrawn"
    }
    assert checks[1]["note"] is None
    if confirmed:
        assert checks[0]["note_id"] == result["note"]["id"]
        assert checks[0]["note"]["summary"] == finding.summary
    else:
        assert checks[0]["note_id"] is None
        assert checks[0]["note"] is None


@pytest.mark.parametrize("duplicate", [False, True])
def test_suppressed_review_history_links_the_suppressed_candidate(
    state, finding, transcript, monkeypatch, duplicate
):
    if duplicate:
        state.save("previous", finding, time.time())
    monkeypatch.setattr(
        backend, "review", lambda *a, **k: response(finding, agent_still_working=not duplicate)
    )
    result = cli.check(state, Config(), "s", transcript, "Stop")
    assert result["status"] == ("duplicate" if duplicate else "suppressed")
    check = state.diagnostics()["recent_checks"][0]
    assert check["candidate_id"] == result["candidate_id"]
    assert check["candidate"]["topic"] == finding.topic
    assert check["candidate"]["status"] == "suppressed"


def test_failed_confirmation_history_retains_candidate_link(
    state, finding, transcript, monkeypatch
):
    def reviewer(prompt, schema_path, **kwargs):
        if schema_path == cli.SCHEMA:
            return response(finding)
        raise backend.BackendError("reviewer unavailable")

    monkeypatch.setattr(backend, "review", reviewer)
    result = cli.check(state, Config(), "s", transcript, "Stop")
    assert result["status"] == "error"
    check = state.diagnostics()["recent_checks"][0]
    assert check["candidate_id"] == result["candidate_id"]
    assert check["candidate"]["status"] == "withdrawn"
    assert "reviewer unavailable" in check["candidate"]["reason"]


def test_deferred_confirmation_history_keeps_the_pending_candidate(
    state, finding, transcript, monkeypatch
):
    monkeypatch.setattr(backend, "review", lambda *a, **k: response(finding))
    config = replace(Config(), every_n_tools=1, final_check=False)
    initial = cli.check(state, config, "s", transcript, "PostToolUse")
    assert initial["status"] == "pending"
    result = cli.check(state, config, "s", transcript, "Stop")
    assert result["reason"] == "final_check is disabled"
    check = state.diagnostics()["recent_checks"][0]
    assert check["candidate_id"] == initial["candidate_id"]
    assert check["candidate"]["status"] == "pending"
    assert check["candidate"]["reason"] == result["reason"]
    assert state.session("s").attempts == 1


def test_manual_checks_are_visible_in_the_invoking_directory(
    state, transcript, tmp_path, monkeypatch, capsys
):
    project = tmp_path / "manual-project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setattr(backend, "review", lambda *a, **k: clear_response())
    assert cli.main(["check", "--session", "manual", "--transcript", str(transcript)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "clear"
    assert cli.main(["status", "--cwd", "."]) == 0
    report = json.loads(capsys.readouterr().out)
    assert [row["session_id"] for row in report["recent_checks"]] == ["manual"]
    assert report["sessions"][0]["cwd"] == str(project)
    assert report["hooks"] == {}
