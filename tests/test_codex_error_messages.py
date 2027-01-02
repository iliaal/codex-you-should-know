import json
import time

import pytest

from you_should_know import backend, cli
from you_should_know.assessment import Finding
from you_should_know.config import Config
from you_should_know.state import State

# Printed by `codex exec --json` 0.180.0 when a mock server returned each error; the lines
# with a status are cut before their URL.
MESSAGES = [
    (
        "Codex ran out of room in the model's context window. "
        "Start a new thread or clear earlier history before retrying.",
        "context_limit",
    ),
    ("Selected model is at capacity. Please try a different model.", "connection"),
    (
        "We\u2019re currently experiencing high demand, which may cause temporary errors.",
        "connection",
    ),
    ("Policy-restricted capacity is unavailable. Please try again later.", "connection"),
    ("Flex capacity unavailable.", "connection"),
    ("unexpected status 504 Gateway Timeout: Unknown error", "connection"),
    ("unexpected status 520 <unknown status code>: Unknown error", "connection"),
    ("unexpected status 408 Request Timeout: Unknown error", "connection"),
    ("Your workspace is out of credits. Add credits to continue.", "rate_limit"),
    (
        "You hit your spend cap set in your workspace. Increase your spend cap to continue.",
        "rate_limit",
    ),
    ("Your API key has reached its spend limit.", "rate_limit"),
    (
        "To use Codex with your ChatGPT plan, upgrade to Plus: https://chatgpt.com/explore/plus.",
        "rate_limit",
    ),
]
MISSING_MODEL = "The model `mock-model` does not exist or you do not have access to it."


def failed(message):
    event = {"type": "turn.failed", "error": {"message": message}}
    with pytest.raises(backend.BackendError) as caught:
        backend._event(json.dumps(event).encode())
    return caught.value


@pytest.mark.parametrize(
    ("message", "category"),
    [
        *MESSAGES,
        (MISSING_MODEL, "model_unavailable"),
        ("unexpected status 403 Forbidden: denied", "unknown"),
        ('{"error": {"message": "Unsupported parameter"}}', "unknown"),
        ("Invalid prompt.", "unknown"),
    ],
)
def test_codex_error_messages_have_a_category(message, category):
    assert failed(message).diagnostics["category"] == category


@pytest.mark.parametrize(
    ("message", "retained"), [*((message, True) for message, _ in MESSAGES), (MISSING_MODEL, False)]
)
def test_service_errors_during_confirmation_keep_the_finding(
    tmp_path, monkeypatch, message, retained
):
    transcript = tmp_path / "rollout.jsonl"
    output = {"type": "function_call_output", "call_id": "x", "output": "Deleted settings."}
    transcript.write_text(json.dumps({"type": "response_item", "payload": output}) + "\n")
    finding = Finding("lost settings", "Settings were lost.", "Gone.", ["Deleted settings."])
    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    calls = []

    def reviewer(prompt, schema, **kwargs):
        calls.append(schema.name)
        if len(calls) == 1:
            flags = {"agent_still_working": False, "assistant_claim": False}
            return {"finding": {**finding._asdict(), **flags}, "no_finding": None}
        if len(calls) == 2:
            raise failed(message)
        return {"confirmed": True, "reason": "Still unresolved", "evidence": finding.evidence}

    monkeypatch.setattr(backend, "review", reviewer)
    state = State(tmp_path / "data")
    try:
        assert cli.check(state, Config(), "s", transcript, "Stop", "m")["status"] == "error"
        assert state.notes() == []
        assert (state.pending_candidate("s") is not None) == retained
        if retained:
            now[0] = 1300.0
            assert cli.check(state, Config(), "s", transcript, "Stop", "m")["status"] == "finding"
            assert calls[1:] == ["confirmation.schema.json"] * 2
    finally:
        state.close()
