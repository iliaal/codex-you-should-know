"""Colored tool output must stay quotable: evidence may not contain control characters."""

import json
from pathlib import Path

import pytest

from you_should_know import backend, cli
from you_should_know.config import Config
from you_should_know.state import State
from you_should_know.transcript import read_transcript, source_blocks

PLAIN = "FAILED tests/test_a.py::test_x - assert 1 == 2"
COLORED = "\x1b[31mFAILED\x1b[0m tests/test_a.py::\x1b[1mtest_x\x1b[0m - assert 1 == 2"


def codex(tmp_path: Path, output: object) -> Path:
    path = tmp_path / "rollout.jsonl"
    text = [{"type": "output_text", "text": "Done."}]
    payloads = [
        {"type": "message", "role": "user", "content": "Run the tests"},
        {"type": "function_call_output", "call_id": "c1", "output": output},
        {"type": "message", "role": "assistant", "phase": "final_answer", "content": text},
    ]
    rows = [{"type": "session_meta", "payload": {}}]
    rows.extend({"type": "response_item", "payload": payload} for payload in payloads)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def omp(tmp_path: Path, *messages: dict) -> Path:
    path = tmp_path / "omp.jsonl"
    rows: list[dict] = [{"type": "session", "version": 3, "id": "s1", "cwd": "/tmp"}]
    for index, message in enumerate(messages):
        parent = f"m{index - 1}" if index else None
        rows.append({"type": "message", "id": f"m{index}", "parentId": parent, "message": message})
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        (COLORED, PLAIN),
        ("\x1b[?25lhidden cursor\x1b[2 q", "hidden cursor"),
        ("\x1b]8;;https://example.com\x1b\\link\x1b]8;;\x1b\\ text", "link text"),
        ("\x1b]0;window title\x07ready", "ready"),
        ("\x1bPdevice string\x1b\\after", "after"),
        ("\x1b(Bplain\x1b7 text", "plain text"),
        ("cut \x1b[3", "cut 3"),
        ("ends with escape\x1b", "ends with escape"),
        ("\x1b]0;unfinished\nkept line\x07", "0;unfinished\nkept line"),
        ("\x1bPunfinished\nkept line\x1b\\", "unfinished\nkept line"),
        ("tab\there\r\nnext \x7f\u00e9", "tab\there\r\nnext \x7f\u00e9"),
        ("\x1b[1mtab\there\r\nnext", "tab\there\r\nnext"),
        ("[31mliteral\\u001b[0m", "[31mliteral\\u001b[0m"),
    ],
)
def test_tool_output_loses_terminal_codes_only(tmp_path: Path, raw: str, shown: str) -> None:
    items = [{"type": "input_text", "text": raw}]
    for output in (raw, items):
        blocks = list(source_blocks(read_transcript(codex(tmp_path, output))))
        assert blocks[1] == ("tool result: id=c1", shown)
    result = {"role": "toolResult", "toolCallId": "c1", "content": raw}
    blocks = list(source_blocks(read_transcript(omp(tmp_path, result), reader="omp")))
    assert blocks == [("tool result: id=c1", shown)]


@pytest.mark.parametrize("code", [code for code in range(32) if chr(code) not in "\t\n\r\x1b"])
def test_each_control_character_is_removed(tmp_path: Path, code: int) -> None:
    path = codex(tmp_path, f"before{chr(code)}after")
    assert list(source_blocks(read_transcript(path)))[1][1] == "beforeafter"


def test_output_of_only_terminal_codes_is_not_a_result(tmp_path: Path) -> None:
    labels = [label for label, _ in source_blocks(read_transcript(codex(tmp_path, "\x1b[0m")))]
    assert labels == ["user", "assistant final"]


def test_omp_assistant_text_and_string_arguments_are_cleaned(tmp_path: Path) -> None:
    call = {"type": "toolCall", "id": "c1", "name": "run", "arguments": COLORED}
    path = omp(
        tmp_path,
        {"role": "assistant", "content": [{"type": "text", "text": COLORED}, call]},
        {"role": "assistant", "content": COLORED, "stopReason": "stop"},
    )
    blocks = list(source_blocks(read_transcript(path, reader="omp")))
    assert blocks == [
        ("assistant", PLAIN),
        ("tool call: run; id=c1", PLAIN),
        ("assistant final", PLAIN),
    ]


def test_finding_in_colored_output_is_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def review(prompt: str, schema: Path, **_kwargs: object) -> backend.ReviewResponse:
        # Copy the line as the conversation shows it, as the instructions ask.
        conversation = prompt.split("CONVERSATION")[-2]
        if schema.name == "confirmation.schema.json":
            conversation = prompt.split("ORIGINAL CONVERSATION")[1]
        quote = next(line for line in conversation.split("\n") if "assert 1 == 2" in line)
        if schema.name == "confirmation.schema.json":
            return backend.ReviewResponse(
                {"confirmed": True, "reason": "Still failing", "evidence": [quote]}, {}
            )
        finding = {
            "topic": "Failing test",
            "summary": "A test still fails.",
            "explanation": "The last run reports a failure.",
            "evidence": [quote],
            "agent_still_working": False,
            "assistant_claim": False,
        }
        return backend.ReviewResponse({"finding": finding, "no_finding": None}, {})

    monkeypatch.setattr(backend, "review", review)
    state = State(tmp_path / "data")
    try:
        result = cli.check(state, Config(), "s1", codex(tmp_path, COLORED), "Stop")
    finally:
        state.close()
    assert (result["status"], result["reason"]) == ("finding", "Still failing")
    assert result["note"]["evidence"] == [PLAIN]
