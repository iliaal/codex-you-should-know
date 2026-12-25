import json

import pytest
from review_responses import clear_response

from you_should_know.assessment import Finding, prepare_prompt
from you_should_know.cli import check
from you_should_know.config import Config
from you_should_know.state import State
from you_should_know.transcript import read_snapshot


@pytest.mark.parametrize("reader", ["codex", "omp"])
@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("count", [0, 7, 45])
def test_initial_review_projects_recent_notes_without_loading_details(
    tmp_path, reader, retry, count
):
    state = State(tmp_path / "state")
    try:
        for index in range(count):
            identifier = state.save(
                "older",
                Finding(
                    f"Inventory concern {index:02d} 日本語",
                    f"Check inventory lot {index:02d}.",
                    "説明と記録 " * 100,
                    ["Detailed prior evidence " * 18],
                ),
                index // 3,  # Ties, including at the history limit.
            )
            assert identifier is not None
            if index % 3:
                state.mark(identifier, "known" if index % 3 == 1 else "dismissed")
        previous = state.previous()
        known = state.known_topics()
        assert len(previous) == min(40, count)
        assert all(note["evidence"] and note["explanation"] for note in previous)
        path = tmp_path / "rollout.jsonl"
        if reader == "codex":
            rows = [
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call_output",
                        "call_id": "out",
                        "output": "Inventory command finished.",
                    },
                },
            ]
        else:
            rows = [
                {"type": "session", "id": "s", "version": 3},
                {
                    "type": "message",
                    "id": "u",
                    "parentId": None,
                    "message": {"role": "user", "content": "Compare inventory records."},
                },
                {
                    "type": "message",
                    "id": "out",
                    "parentId": "u",
                    "message": {
                        "role": "toolResult",
                        "toolCallId": "c",
                        "toolName": "check",
                        "content": [{"type": "text", "text": "Inventory command finished."}],
                    },
                },
            ]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        transcript, _ = read_snapshot(path, reader=reader)
        expected = [prepare_prompt(transcript, previous, known)[0]]
        if retry:
            expected.append(prepare_prompt(transcript, previous, known, retry_evidence=True)[0])
        prompts = []

        def review(prompt, *args, **kwargs):
            prompts.append(prompt)
            if retry and len(prompts) == 1:
                return {
                    "no_finding": None,
                    "finding": {
                        "topic": "New inventory issue",
                        "summary": "Inventory issue.",
                        "explanation": "An unsupported claim.",
                        "evidence": ["Absent quote."],
                        "agent_still_working": False,
                        "assistant_claim": False,
                    },
                }
            return clear_response()

        queries = []
        state.connection.set_trace_callback(queries.append)
        result = check(
            state, Config(), "live", path, "Stop", force=True, reader=reader, reviewer=review
        )
        state.connection.set_trace_callback(None)
        assert result["status"] == "clear"
        assert prompts == expected
        history_queries = [
            q for q in queries if "FROM notes ORDER BY created_at DESC LIMIT 40" in q
        ]
        assert history_queries == [
            "SELECT topic, summary, status FROM notes ORDER BY created_at DESC LIMIT 40"
        ]
        assert state.previous() == previous  # Full detail remains available for other callers.
    finally:
        state.close()
