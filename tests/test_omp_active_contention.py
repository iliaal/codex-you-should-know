"""Exercise the active-note CLI against another connection's real writer lock."""

import json
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from you_should_know.assessment import Finding
from you_should_know.state import State

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/you_should_know.py"


def finding(topic):
    return Finding(topic, f"Summary of {topic}", "Explanation", ["Evidence"])


@pytest.mark.parametrize("existing_note", [False, True])
def test_omp_active_without_pending_notifications_can_read_during_writer(tmp_path, existing_note):
    with closing(State(tmp_path)) as state:
        expected = []
        if existing_note:
            identifier = state.save("current", finding("first"), 1000.0)
            assert identifier is not None
            state.act_note(identifier, "more")
            expected = [
                {
                    "id": identifier,
                    "topic": "first",
                    "summary": "Summary of first",
                    "expanded": True,
                }
            ]
        state.queue_error("other", "Other session's pending notice")
        connection = state.connection
        version = connection.execute("PRAGMA data_version").fetchone()[0]
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            # The current session's uncommitted notice must not be drained yet.
            connection.execute(
                "INSERT INTO notifications(session_id, message) VALUES (?, ?)",
                ("current", "Not committed yet"),
            )
            completed = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(SCRIPT),
                    "--data-dir",
                    str(tmp_path),
                    "omp",
                    "active",
                    "--session",
                    "current",
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert completed.returncode == 0, completed.stderr
            assert json.loads(completed.stdout) == {"notes": expected, "notices": []}
            assert connection.execute("PRAGMA data_version").fetchone()[0] == version
        assert state.has_notifications("other")
        assert state.has_notifications("current")
        assert state.active_notes("current") == {
            "notes": expected,
            "notices": ["Not committed yet"],
        }
        assert not state.has_notifications("current")
        assert state.has_notifications("other")


def test_omp_active_empty_queue_and_notes_use_one_snapshot(tmp_path, monkeypatch):
    with closing(State(tmp_path)) as reader:
        reader.connection.execute("PRAGMA journal_mode=WAL")
        with closing(State(tmp_path)) as writer:
            original = reader.has_notifications
            identifier = None

            def publish_after_empty_queue(session_id):
                nonlocal identifier
                pending = original(session_id)
                assert not pending
                identifier = writer.save("current", finding("later"), 1000.0, notify=True)
                return pending

            with monkeypatch.context() as patch:
                patch.setattr(reader, "has_notifications", publish_after_empty_queue)
                assert reader.active_notes("current") == {"notes": [], "notices": []}

            assert identifier is not None
            assert reader.has_notifications("current")
            assert [note["id"] for note in reader.active_notes("current")["notes"]] == [identifier]
            assert not reader.has_notifications("current")


def test_matching_mutes_still_refresh_their_retention_timestamp(tmp_path, monkeypatch):
    with closing(State(tmp_path)) as state:
        project = str(tmp_path / "project")
        state.observe("current", False, cwd=project)
        state.mute("current")
        state.mute("current", project, project=True)
        state.mute("other")
        with state.connection:
            state.connection.execute("UPDATE mutes SET touched_at = 1")
        monkeypatch.setattr("you_should_know.state.time.time", lambda: 100.0)

        assert state.active_notes("current") == {"notes": [], "notices": []}
        touched = {
            (row["scope"], row["target"]): row["touched_at"]
            for row in state.connection.execute("SELECT * FROM mutes")
        }
        assert touched == {
            ("session", "current"): 100.0,
            ("project", project): 100.0,
            ("session", "other"): 1.0,
        }
