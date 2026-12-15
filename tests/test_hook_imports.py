import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/you_should_know.py"
# A review, retention cleanup, `shortcuts`, a macOS host check or a config file needs these;
# quiet notify and prompt hooks do not.
DEFERRED = (
    "you_should_know.backend",
    "you_should_know.shortcuts",
    "ctypes",
    "you_should_know.assessment",
    "difflib",
    "hashlib",
    "tomllib",
)
PROBE = (
    "import runpy, sys\n"
    "names, sys.argv = sys.argv[3:], sys.argv[1:3]\n"
    "try:\n"
    "    runpy.run_path(sys.argv[0], run_name='__main__')\n"
    "except SystemExit as exit:\n"
    "    assert not exit.code, exit.code\n"
    "print('LOADED=' + ','.join(sorted(name for name in names if name in sys.modules)))\n"
)


def loaded(tmp_path, command, event):
    environment = {key: value for key, value in os.environ.items() if key != "YSK_REVIEWER_ACTIVE"}
    environment["YSK_DATA_DIR"] = str(tmp_path / "data")
    completed = subprocess.run(
        [sys.executable, "-I", "-c", PROBE, str(SCRIPT), command, *DEFERRED],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        env=environment,
        cwd=tmp_path,
        timeout=60,
        check=True,
    )
    marker = completed.stdout.strip().splitlines()[-1]
    assert marker.startswith("LOADED="), completed.stdout
    return [name for name in marker.removeprefix("LOADED=").split(",") if name]


@pytest.mark.parametrize(
    ("command", "event"),
    [
        ("notify", {"session_id": "s", "hook_event_name": "PostToolUse", "cwd": "/"}),
        (
            "hook",
            {
                "session_id": "s",
                "hook_event_name": "UserPromptSubmit",
                "cwd": "/",
                "turn_id": "t",
                "prompt": "run the tests",
            },
        ),
    ],
)
def test_synchronous_hooks_skip_review_only_imports(tmp_path, command, event):
    # Create the state database so notify opens it instead of returning before State.
    subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "status"],
        env={**os.environ, "YSK_DATA_DIR": str(tmp_path / "data")},
        capture_output=True,
        timeout=60,
        check=True,
    )
    assert (tmp_path / "data/state.sqlite3").exists()
    # The prompt hook checks the parent process, which uses ctypes on macOS.
    expected = ["ctypes"] if sys.platform == "darwin" and command == "hook" else []
    assert loaded(tmp_path, command, event) == expected


def test_notify_loads_tomllib_for_a_config_file(tmp_path):
    subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "status"],
        env={**os.environ, "YSK_DATA_DIR": str(tmp_path / "data")},
        capture_output=True,
        timeout=60,
        check=True,
    )
    (tmp_path / "data/config.toml").write_text("enabled = true\n")
    event = {"session_id": "s", "hook_event_name": "PostToolUse", "cwd": "/"}
    assert loaded(tmp_path, "notify", event) == ["tomllib"]


@pytest.mark.parametrize(
    ("event_name", "expected"),
    [
        # Under the default cadence, the first PostToolUse check stops before any review.
        ("PostToolUse", []),
        # With default settings, Stop goes on to read the transcript and loads the backend
        # and the assessment helpers.
        (
            "Stop",
            ["difflib", "hashlib", "you_should_know.assessment", "you_should_know.backend"],
        ),
    ],
)
def test_review_hook_loads_backend_only_past_cadence(tmp_path, event_name, expected):
    event = {
        "session_id": "s",
        "hook_event_name": event_name,
        "cwd": "/",
        "turn_id": "t",
        "transcript_path": str(tmp_path / "missing.jsonl"),
    }
    # The review hook checks the parent process, which uses ctypes on macOS.
    host = ["ctypes"] if sys.platform == "darwin" else []
    assert loaded(tmp_path, "hook", event) == sorted(expected + host)
