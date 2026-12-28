import json

import pytest

from you_should_know import assessment
from you_should_know.transcript import frame, source_blocks


@pytest.mark.parametrize("retry", [False, True])
def test_review_clipping_serializes_unchanged_history_once(monkeypatch, retry):
    # Several retained notes fit initially only after trimming. Add enough
    # multilingual output to require clipping after the note history is gone,
    # while known topics stay unchanged through the clipping search.
    notes = [{"topic": "old", "summary": "以前の記録", "status": "known"}]
    topics = ["Inventory lot " + str(i) + " 日本語" for i in range(20)]
    transcript = (
        frame("user", "Review these shipment records.")
        + "\n\n"
        + frame("tool result: id=lots", "倉庫在庫の記録\n" * 25_000)
        + "\n\n"
        + frame("assistant final", "The comparison finished.")
    )
    original_dumps = json.dumps
    histories = []

    def tracked(value, *args, **kwargs):
        if isinstance(value, dict) and set(value) == {"previous_notes", "known_topics"}:
            histories.append((len(value["previous_notes"]), len(value["known_topics"])))
        return original_dumps(value, *args, **kwargs)

    monkeypatch.setattr(assessment.json, "dumps", tracked)
    prompt, shown = assessment.prepare_prompt(transcript, notes, topics, retry_evidence=retry)

    assert len(prompt.encode()) <= assessment.MAX_PROMPT_BYTES
    assert prompt.endswith(shown + "\nEND CONVERSATION\n")
    assert list(source_blocks(shown))[0] == ("user", "Review these shipment records.")
    assert list(source_blocks(shown))[-1] == ("assistant final", "The comparison finished.")
    assert histories == [(1, 20), (0, 20)]
    payload = json.loads(prompt.split("History (JSON):\n", 1)[1].split("\n", 1)[0])
    assert payload == {
        "previous_notes": [],
        "known_topics": [assessment.topic_key(topic) for topic in topics],
    }
