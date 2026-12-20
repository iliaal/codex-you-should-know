import io
import json
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from you_should_know import cli, host
from you_should_know.assessment import Finding
from you_should_know.state import State

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/you_should_know.py"
EVENT = json.dumps({"session_id": "new", "hook_event_name": "PostToolUse"})


@pytest.mark.parametrize("lock", [None, "BEGIN IMMEDIATE", "BEGIN EXCLUSIVE"])
def test_empty_notify_is_read_only(tmp_path, monkeypatch, lock):
    monkeypatch.delenv("YSK_REVIEWER_ACTIVE", raising=False)
    with closing(State(tmp_path)) as state:
        state.queue_error("other", "Another session's message")
        connection = state.connection
        version = connection.execute("PRAGMA data_version").fetchone()[0]
        if lock:
            connection.execute(lock)
        result = subprocess.run(
            [sys.executable, "-I", str(SCRIPT), "--data-dir", str(tmp_path), "notify"],
            input=EVENT,
            capture_output=True,
            text=True,
            check=True,
            timeout=4,
        )
        assert json.loads(result.stdout) == {}
        assert connection.execute("PRAGMA data_version").fetchone()[0] == version
        assert state.has_notifications("other")


def test_notify_reports_invalid_database(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("YSK_REVIEWER_ACTIVE", raising=False)
    monkeypatch.setattr("sys.stdin", io.StringIO(EVENT))
    (tmp_path / "state.sqlite3").write_bytes(b"invalid SQLite database" * 10)
    assert cli.main(["--data-dir", str(tmp_path), "notify"]) == 0
    assert "not a database" in json.loads(capsys.readouterr().out)["systemMessage"]


@pytest.mark.parametrize("lock", [None, "BEGIN IMMEDIATE", "BEGIN EXCLUSIVE"])
def test_pending_notify_delivers_and_records_hook(tmp_path, monkeypatch, capsys, lock):
    monkeypatch.delenv("YSK_REVIEWER_ACTIVE", raising=False)
    monkeypatch.setattr(cli, "noninteractive_host", lambda: False)

    def notify():
        monkeypatch.setattr("sys.stdin", io.StringIO(EVENT))
        assert cli.main(["--data-dir", str(tmp_path), "notify"]) == 0
        return json.loads(capsys.readouterr().out)

    with closing(State(tmp_path)) as state:
        note = Finding("lost settings", "Settings deleted.", "Restore them.", ["Deleted."])
        state.save("new", note, time.time(), notify=True)
        if lock:
            with state.connection:
                state.connection.execute(lock)
                assert notify() == {}
                assert state.has_notifications("new")
        assert note.summary in notify()["systemMessage"]
        assert not state.has_notifications("new")
        assert "PostToolUse:notify" in state.diagnostics()["hooks"]["new"]


@pytest.mark.parametrize("argv", [["codex", "exec", "resume", "--last"], ["codex", "review"]])
def test_pending_headless_notify_preserves_interactive_project(tmp_path, monkeypatch, capsys, argv):
    monkeypatch.delenv("YSK_REVIEWER_ACTIVE", raising=False)
    monkeypatch.setattr(host.os, "getppid", lambda: 123)
    monkeypatch.setattr(host, "process_info", lambda _pid: (1, "/installed/bin/codex", argv))
    original = tmp_path / "interactive"
    other = tmp_path / "headless"
    event = json.loads(EVENT) | {"cwd": str(other)}

    def notify():
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
        assert cli.main(["--data-dir", str(tmp_path), "notify"]) == 0
        return json.loads(capsys.readouterr().out)

    with closing(State(tmp_path)) as state:
        state.hook_seen("new", "Stop", str(original))
        state.queue_error("new", "A queued warning")
        version = state.connection.execute("PRAGMA data_version").fetchone()[0]
        assert notify() == {}
        assert state.session("new").cwd == str(original)
        assert "PostToolUse:notify" not in state.diagnostics()["hooks"]["new"]
        assert state.connection.execute("PRAGMA data_version").fetchone()[0] == version
        assert state.has_notifications("new")

        monkeypatch.setattr(
            host, "process_info", lambda _pid: (1, "/installed/bin/codex", ["codex"])
        )
        assert notify() == {"systemMessage": "A queued warning"}
        assert state.session("new").cwd == str(other)
        assert not state.has_notifications("new")


@pytest.mark.parametrize("pending", [False, True])
def test_skipped_notify_does_not_upgrade_legacy_schema(tmp_path, monkeypatch, capsys, pending):
    monkeypatch.delenv("YSK_REVIEWER_ACTIVE", raising=False)
    monkeypatch.setattr(cli, "noninteractive_host", lambda: True)

    def notify():
        monkeypatch.setattr("sys.stdin", io.StringIO(EVENT))
        assert cli.main(["--data-dir", str(tmp_path), "notify"]) == 0
        return json.loads(capsys.readouterr().out)

    with closing(State(tmp_path)) as state:
        if pending:
            state.queue_error("new", "A queued warning")
        state.connection.execute("PRAGMA user_version = 0")
        assert notify() == {}
        assert state.connection.execute("PRAGMA user_version").fetchone()[0] == 0
        assert state.has_notifications("new") is pending

        monkeypatch.setattr(cli, "noninteractive_host", lambda: False)
        if not pending:
            state.queue_error("new", "A queued warning")
        assert notify() == {"systemMessage": "A queued warning"}
        assert not state.has_notifications("new")
        assert state.connection.execute("PRAGMA user_version").fetchone()[0] > 0


def test_peek_notifications_escapes_sqlite_uri_delimiters(tmp_path):
    directory = tmp_path / "queue %2F #1?"
    with closing(State(directory)) as state:
        state.queue_error("new", "A queued warning")
        assert State.peek_notifications(directory, "new")
        assert not State.peek_notifications(directory, "other")


def test_notify_leaves_database_without_queue_unmigrated(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("YSK_REVIEWER_ACTIVE", raising=False)
    monkeypatch.setattr("sys.stdin", io.StringIO(EVENT))
    directory = tmp_path / "legacy #1?"
    directory.mkdir()
    path = directory / "state.sqlite3"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE old_marker (value TEXT)")
        contents = path.read_bytes()
        assert cli.main(["--data-dir", str(directory), "notify"]) == 0
        assert json.loads(capsys.readouterr().out) == {}
        assert path.read_bytes() == contents


@pytest.mark.parametrize("action", ["know", "dismiss"])
def test_resolving_queued_note_leaves_next_notify_read_only(tmp_path, monkeypatch, capsys, action):
    monkeypatch.delenv("YSK_REVIEWER_ACTIVE", raising=False)
    monkeypatch.setattr(cli, "noninteractive_host", lambda: False)
    args = ["--data-dir", str(tmp_path)]
    with closing(State(tmp_path)) as state:
        note = Finding("lost settings", "Settings deleted.", "Restore them.", ["Deleted."])
        identifier = state.save("new", note, time.time(), notify=True)
        assert identifier is not None
        state.queue_error("other", "Another session's message")
        assert State.peek_notifications(tmp_path, "new")

        assert cli.main([*args, action, identifier]) == 0
        status = "known" if action == "know" else "dismissed"
        assert json.loads(capsys.readouterr().out)["status"] == status

        connection = state.connection
        version = connection.execute("PRAGMA data_version").fetchone()[0]
        monkeypatch.setattr("sys.stdin", io.StringIO(EVENT))
        assert cli.main([*args, "notify"]) == 0
        assert json.loads(capsys.readouterr().out) == {}
        assert connection.execute("PRAGMA data_version").fetchone()[0] == version
        assert "PostToolUse:notify" not in state.diagnostics()["hooks"].get("new", {})
        assert state.has_notifications("other")


def test_resolving_queued_note_keeps_unrelated_notifications(tmp_path):
    with closing(State(tmp_path)) as state:
        first = Finding("first", "First note.", "Review it.", ["First."])
        second = Finding("second", "Second note.", "Review it.", ["Second."])
        first_id = state.save("new", first, 100, notify=True)
        second_id = state.save("new", second, 101, notify=True)
        state.queue_error("new", "Another alert")
        assert first_id is not None and second_id is not None

        state.mark(first_id, "dismissed")
        assert state.deliver("new") == (
            [{"note": state.note(second_id)}, {"message": "Another alert"}],
            None,
        )
