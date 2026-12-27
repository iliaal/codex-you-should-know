"""Concurrent review writes must not mix database versions in one report."""

import json
import sqlite3
import time
from contextlib import closing

import pytest

from you_should_know import cli
from you_should_know.assessment import Finding
from you_should_know.state import State


def record(state, session_id, now, *, candidate_id=None):
    state.record_check(
        session_id,
        "Stop",
        "error",
        now,
        1,
        usage={"input_tokens": 10, "output_tokens": 3},
        candidate_id=candidate_id,
        diagnostics={
            "transcript_errors": [{"line_number": 1}],
            "evidence_rejection": {"reason": "fixture"},
        },
    )


def finding():
    return Finding("settings", "Settings were lost.", "Explanation", ["Evidence"])


@pytest.mark.parametrize("filtered", [False, True])
def test_diagnostics_history_and_totals_share_snapshot(tmp_path, monkeypatch, filtered):
    project = str(tmp_path / "project")
    with closing(State(tmp_path)) as reader, closing(State(tmp_path)) as writer:
        reader.connection.execute("PRAGMA journal_mode=WAL").fetchone()
        reader.observe("first", False, cwd=project)
        now = time.time()
        candidate = reader.candidate("first", finding(), now, "fixture", 0)
        record(reader, "first", now, candidate_id=candidate)
        original = reader._hydrate_checks
        changed = False

        def hydrate(rows):
            nonlocal changed
            result = original(rows)
            if not changed:
                changed = True
                writer.resolve_candidate(candidate, "withdrawn", "resolved meanwhile", now + 1)
                writer.observe("second", False, cwd=project)
                record(writer, "second", now + 1)
            return result

        with monkeypatch.context() as patch:
            patch.setattr(reader, "_hydrate_checks", hydrate)
            report = reader.diagnostics(cwd=project if filtered else None)
        assert changed
        assert report["total_checks"] == 1
        assert report["input_tokens"] == 10
        assert report["candidates"]["pending"] == 1
        for section in ("recent_checks", "recent_transcript_errors", "recent_evidence_rejections"):
            assert [row["session_id"] for row in report[section]] == ["first"]
            assert report[section][0]["candidate"]["status"] == "pending"
        assert not reader.connection.in_transaction
        updated = reader.diagnostics(cwd=project if filtered else None)
        assert updated["total_checks"] == 2
        assert updated["input_tokens"] == 20
        assert updated["candidates"]["withdrawn"] == 1
        assert [row["session_id"] for row in updated["recent_checks"]] == ["second", "first"]


@pytest.mark.parametrize("filtered", [False, True])
def test_cli_status_sessions_and_diagnostics_share_snapshot(
    tmp_path, monkeypatch, capsys, filtered
):
    project = str(tmp_path / "project")
    with closing(State(tmp_path)) as writer:
        writer.connection.execute("PRAGMA journal_mode=WAL").fetchone()
        writer.observe("first", False, cwd=project)
        now = time.time()
        record(writer, "first", now)
        original = State.status
        changed = False

        def status(reader, cwd=None):
            nonlocal changed
            rows = original(reader, cwd)
            if not changed:
                changed = True
                writer.observe("second", False, cwd=project)
                record(writer, "second", now + 1)
            return rows

        argv = ["--data-dir", str(tmp_path), "status"]
        if filtered:
            argv.extend(["--cwd", project])
        with monkeypatch.context() as patch:
            patch.setattr(State, "status", status)
            assert cli.main(argv) == 0
        report = json.loads(capsys.readouterr().out)
        assert changed
        assert [row["session_id"] for row in report["sessions"]] == ["first"]
        assert report["total_checks"] == 1
        assert [row["session_id"] for row in report["recent_checks"]] == ["first"]
        assert cli.main(argv) == 0
        updated = json.loads(capsys.readouterr().out)
        assert {row["session_id"] for row in updated["sessions"]} == {"first", "second"}
        assert updated["total_checks"] == 2


@pytest.mark.parametrize("all_notes", [False, True])
def test_cli_notes_and_candidates_share_snapshot(tmp_path, monkeypatch, capsys, all_notes):
    with closing(State(tmp_path)) as writer:
        writer.connection.execute("PRAGMA journal_mode=WAL").fetchone()
        now = time.time()
        writer.observe("s", False, cwd=str(tmp_path))
        candidate = writer.candidate("s", finding(), now, "fixture", 0)
        original = State.notes
        published = None

        def notes(reader, *args, **kwargs):
            nonlocal published
            result = original(reader, *args, **kwargs)
            if published is None:
                published = writer.publish_candidate(candidate, now + 1)
                assert published is not None
            return result

        argv = ["--data-dir", str(tmp_path), "notes"]
        if all_notes:
            argv.append("--all")
        with monkeypatch.context() as patch:
            patch.setattr(State, "notes", notes)
            assert cli.main(argv) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["notes"] == []
        assert [(row["id"], row["status"]) for row in report["candidates"]] == [
            (candidate, "pending")
        ]
        assert cli.main(argv) == 0
        updated = json.loads(capsys.readouterr().out)
        assert [row["id"] for row in updated["notes"]] == [published]
        assert [(row["id"], row["status"]) for row in updated["candidates"]] == (
            [(candidate, "confirmed")] if all_notes else []
        )


def test_diagnostics_inside_caller_transaction_does_not_commit(tmp_path):
    with closing(State(tmp_path)) as reader, closing(State(tmp_path)) as other:
        reader.connection.execute("BEGIN IMMEDIATE")
        reader.connection.execute("INSERT INTO sessions(session_id) VALUES (?)", ("uncommitted",))
        assert reader.diagnostics()["total_checks"] == 0
        assert reader.connection.in_transaction
        assert other.status() == []
        reader.connection.rollback()
        assert reader.status() == []


def test_diagnostics_releases_read_snapshot_after_query_error(tmp_path):
    with closing(State(tmp_path)) as reader:
        reader.connection.execute(
            "INSERT INTO checks(session_id, event, outcome, phase, reason, created_at, "
            "latency, input_tokens, cached_input_tokens, output_tokens, diagnostics) "
            "VALUES ('s', 'Stop', 'clear', 'review', '', 0, 0, 0, 0, 0, 'not JSON')"
        )
        reader.connection.commit()
        with pytest.raises((ValueError, sqlite3.Error)):
            reader.diagnostics()
        assert not reader.connection.in_transaction


def test_diagnostics_can_read_while_another_session_reserves_writer(tmp_path):
    # The default rollback journal also permits concurrent committed reads
    # during another connection's RESERVED lock. Never use BEGIN IMMEDIATE
    # just to make the report coherent.
    with closing(State(tmp_path, timeout=0)) as reader, closing(State(tmp_path)) as writer:
        now = time.time()
        record(writer, "s", now)
        with writer.connection:
            writer.connection.execute("BEGIN IMMEDIATE")
            writer.connection.execute("UPDATE checks SET input_tokens = 20")
            assert reader.diagnostics()["input_tokens"] == 10
            assert not reader.connection.in_transaction
        assert reader.diagnostics()["input_tokens"] == 20


def test_failed_nested_snapshot_does_not_rollback_caller(tmp_path):
    with closing(State(tmp_path)) as reader:
        reader.connection.execute("BEGIN IMMEDIATE")
        reader.connection.execute("INSERT INTO sessions(session_id) VALUES ('caller')")
        with pytest.raises(RuntimeError, match="fixture"):
            with reader.report_snapshot():
                raise RuntimeError("fixture")
        assert reader.connection.in_transaction
        assert [row["session_id"] for row in reader.status()] == ["caller"]
        reader.connection.rollback()
        assert reader.status() == []
