import io
import json
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from you_should_know import cli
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
