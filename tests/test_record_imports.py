import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from you_should_know.cli import parse_arguments, parser

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/you_should_know.py"
# Every hook starts a new interpreter; dataclasses alone pulls in inspect, ast and dis.
HEAVY = ("dataclasses", "inspect")
MODULES = ("assessment", "backend", "cli", "config", "host", "shortcuts", "state", "transcript")
PROBE = (
    "import runpy, sys\n"
    "names, sys.argv = sys.argv[3:], sys.argv[1:3]\n"
    "try:\n"
    "    runpy.run_path(sys.argv[0], run_name='__main__')\n"
    "except SystemExit as exit:\n"
    "    assert not exit.code, exit.code\n"
    "print('LOADED=' + ','.join(sorted(name for name in names if name in sys.modules)))\n"
)


def last_line(completed: subprocess.CompletedProcess[str]) -> str:
    marker = completed.stdout.strip().splitlines()[-1]
    assert marker.startswith("LOADED="), completed.stdout
    return marker.removeprefix("LOADED=")


def test_plugin_modules_do_not_import_dataclasses():
    probe = (
        "import importlib, sys\n"
        f"sys.path.insert(0, {str(ROOT / 'src')!r})\n"
        f"for name in {MODULES!r}:\n"
        "    importlib.import_module('you_should_know.' + name)\n"
        f"print('LOADED=' + ','.join(name for name in {HEAVY!r} if name in sys.modules))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-I", "-c", probe], capture_output=True, text=True, timeout=60, check=True
    )
    assert last_line(completed) == ""


@pytest.mark.parametrize(
    ("command", "event_name"),
    [
        ("notify", "PostToolUse"),
        ("hook", "PostToolUse"),
        ("hook", "UserPromptSubmit"),
        ("hook", "Stop"),
    ],
)
def test_hooks_do_not_import_dataclasses(tmp_path, command, event_name):
    environment = {key: value for key, value in os.environ.items() if key != "YSK_REVIEWER_ACTIVE"}
    environment["YSK_DATA_DIR"] = str(tmp_path / "data")
    # Create the state database so notify opens it instead of returning before State.
    subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "status"],
        env=environment,
        capture_output=True,
        timeout=60,
        check=True,
    )
    event = {
        "session_id": "s",
        "hook_event_name": event_name,
        "cwd": "/",
        "turn_id": "t",
        "prompt": "run the tests",
        "transcript_path": str(tmp_path / "missing.jsonl"),
    }
    completed = subprocess.run(
        [sys.executable, "-I", "-c", PROBE, str(SCRIPT), command, *HEAVY],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        env=environment,
        cwd=tmp_path,
        timeout=60,
        check=True,
    )
    assert last_line(completed) == ""


@pytest.mark.parametrize("command", ["hook", "notify"])
def test_bare_hook_commands_parse_as_argparse_does(command):
    assert parse_arguments([command]) == parser().parse_args([command])
