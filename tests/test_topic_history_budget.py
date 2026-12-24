import json

import pytest

from you_should_know import assessment


def history(prompt):
    return json.loads(prompt.split("History (JSON):\n", 1)[1].split("\n", 1)[0])


def test_large_known_topic_history_serializes_only_logarithmically(monkeypatch):
    topics = [f"build {i:04d} – " + '設定引用"\\' * 20 for i in range(600)]
    notes = [{"topic": "recent", "summary": "See build report", "status": "shown"}]
    baseline = assessment.make_prompt("", notes)
    # Independent byte accounting: the history already contains an empty JSON list.
    available = assessment.MAX_PROMPT_BYTES // 4 - len(baseline.encode()) + 2
    expected = []
    for topic in topics:
        if len(json.dumps([*expected, topic], ensure_ascii=False).encode()) > available:
            break
        expected.append(topic)
    assert 0 < len(expected) < len(topics)
    calls = []
    dumps = json.dumps

    def tracked(value, *args, **kwargs):
        if isinstance(value, dict) and "known_topics" in value:
            calls.append(len(value["known_topics"]))
        return dumps(value, *args, **kwargs)

    monkeypatch.setattr(assessment.json, "dumps", tracked)
    prompt = assessment.make_prompt("latest build result", notes, topics)
    assert history(prompt)["known_topics"] == expected
    assert history(prompt)["previous_notes"] == notes
    assert "latest build result" in prompt
    assert len(calls) <= 20


@pytest.mark.parametrize("delta,retained", [(0, 1), (-4, 0), (4, 1)])
def test_topic_prefix_at_exact_byte_budget(monkeypatch, delta, retained):
    notes = [{"topic": "checked", "summary": "保留", "status": "known"}]
    empty = assessment.make_prompt("", notes)
    first = 'quoted "設定"'
    encoded = len(empty.encode()) - 2 + len(json.dumps([first], ensure_ascii=False).encode())
    first += "x" * (-encoded % 4)
    encoded = len(empty.encode()) - 2 + len(json.dumps([first], ensure_ascii=False).encode())
    monkeypatch.setattr(assessment, "MAX_PROMPT_BYTES", 4 * encoded + delta)
    topics = [first, "longer subsequent topic", first.upper(), "  "]
    payload = history(assessment.make_prompt("current result", notes, iter(topics)))
    assert payload["known_topics"] == topics[:retained]
    assert payload["previous_notes"] == notes


def test_topic_budget_does_not_discard_remaining_notes(monkeypatch):
    notes = [{"topic": "recent", "summary": "報告" * 80, "status": "known"}]
    empty = assessment.make_prompt("", notes)
    # Notes alone exceed the history-quarter cap, but fit the whole prompt.
    monkeypatch.setattr(assessment, "MAX_PROMPT_BYTES", len(empty.encode()) * 2)
    payload = history(assessment.make_prompt("current result", notes, ["first", "second"]))
    assert payload == {"previous_notes": notes, "known_topics": []}
