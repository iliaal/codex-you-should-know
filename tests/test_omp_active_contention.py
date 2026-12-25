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


@pytest.mark.parametrize("excluded", ["skip", "resolved", "missing"])
def test_omp_active_with_no_drainable_queue_can_read_during_writer(tmp_path, excluded):
    with closing(State(tmp_path)) as state:
        identifier = state.save("current", finding("old branch"), 1000.0, notify=True)
        assert identifier is not None
        # A branch reset reads the existing notes without consuming queued
        # notifications, then supplies their IDs to subsequent refreshes.
        before_reset = state.active_notes("current", include_muted=True)
        assert [note["id"] for note in before_reset["notes"]] == [identifier]
        assert state.has_notifications("current")
        args = []
        with state.connection:
            if excluded == "resolved":
                # A database retained from an older release can contain a queue
                # entry for an already resolved note.
                state.connection.execute(
                    "UPDATE notes SET status = 'known' WHERE id = ?", (identifier,)
                )
            elif excluded == "missing":
                state.connection.execute("DELETE FROM notes WHERE id = ?", (identifier,))
            else:
                args = ["--skip", identifier]
        with state.connection:
            state.connection.execute("BEGIN IMMEDIATE")
            state.connection.execute(
                "INSERT INTO notifications(session_id, message) VALUES (?, ?)",
                ("other", "uncommitted notice"),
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
                    *args,
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert completed.returncode == 0, completed.stderr
            assert json.loads(completed.stdout) == {"notes": [], "notices": []}
        assert state.has_notifications("current")
        assert state.has_notifications("other")
        if excluded == "skip":
            # The note may appear again after changing branch. Do not consume
            # a notification solely because the current branch excludes it.
            assert [note["id"] for note in state.active_notes("current")["notes"]] == [identifier]
            assert not state.has_notifications("current")


@pytest.mark.parametrize("kind", ["visible", "notice", "mixed"])
def test_omp_active_drains_visible_notes_and_plain_notices_despite_skipped_queue(tmp_path, kind):
    with closing(State(tmp_path)) as state:
        skipped = state.save("current", finding("skipped"), 1000, notify=True)
        assert skipped
        visible = None
        if kind in ("visible", "mixed"):
            visible = state.save("current", finding("visible"), 2000, notify=True)
            assert visible
        notices = []
        if kind in ("notice", "mixed"):
            notices = ["First notice", "Second notice"]
            for notice in notices:
                state.queue_error("current", notice)
        state.queue_error("other", "Other session")

        assert state.active_notes("current", skip=[skipped]) == {
            "notes": [
                {
                    "id": visible,
                    "topic": "visible",
                    "summary": "Summary of visible",
                    "expanded": False,
                }
            ]
            if visible
            else [],
            "notices": notices,
        }
        rows = state.connection.execute(
            "SELECT session_id, note_id, message FROM notifications ORDER BY id"
        ).fetchall()
        assert [tuple(row) for row in rows] == [
            ("current", skipped, None),
            ("other", None, "Other session"),
        ]
        assert [note["id"] for note in state.active_notes("current")["notes"]] == (
            [skipped, visible] if visible else [skipped]
        )
        assert not state.has_notifications("current")
        assert state.has_notifications("other")


def test_omp_skipped_queue_and_notes_use_one_snapshot(tmp_path, monkeypatch):
    with closing(State(tmp_path)) as reader:
        reader.connection.execute("PRAGMA journal_mode=WAL")
        skipped = reader.save("current", finding("old branch"), 1000, notify=True)
        assert skipped
        with closing(State(tmp_path)) as writer:
            original = reader.has_notifications
            visible = None

            def publish_after_queue_read(session_id):
                nonlocal visible
                pending = original(session_id)
                assert pending
                visible = writer.save("current", finding("later"), 2000, notify=True)
                assert visible
                return pending

            with monkeypatch.context() as patch:
                patch.setattr(reader, "has_notifications", publish_after_queue_read)
                assert reader.active_notes("current", skip=[skipped]) == {
                    "notes": [],
                    "notices": [],
                }

            assert visible
            assert [
                note["id"] for note in reader.active_notes("current", skip=[skipped])["notes"]
            ] == [visible]
            assert [
                row["note_id"]
                for row in reader.connection.execute(
                    "SELECT note_id FROM notifications WHERE session_id = 'current'"
                )
            ] == [skipped]
