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


@pytest.mark.parametrize("retained", [0, 1, 20, 39, 40])
@pytest.mark.parametrize("delta", [0, 1])
def test_note_prefix_fits_exact_utf8_budget_without_rebuilding_prompt(monkeypatch, retained, delta):
    # Note bytes include non-ASCII text, escaped control characters and quotes.
    # Every note differs in size to exercise newest-first suffix removal.
    notes = [
        {
            "topic": f"配送 {i} 🧭",
            "summary": '設定"\\\n' * (i + 1),
            "status": "known" if i % 2 else "dismissed",
        }
        for i in range(40)
    ]
    transcript = assessment.frame("tool result: id=1", "配送記録を確認しました。" * 1000)
    expected = assessment.make_prompt(transcript, notes[:retained])
    monkeypatch.setattr(assessment, "MAX_PROMPT_BYTES", len(expected.encode()) + delta)
    calls = []
    dumps = json.dumps

    def tracked(value, *args, **kwargs):
        if isinstance(value, dict) and "previous_notes" in value:
            calls.append(len(value["previous_notes"]))
        return dumps(value, *args, **kwargs)

    monkeypatch.setattr(assessment.json, "dumps", tracked)
    prompt, shown = assessment.prepare_prompt(transcript, notes)
    assert prompt == expected
    assert shown == transcript
    assert len(calls) <= 2


@pytest.mark.parametrize("retained", [1, 20, 39, 40])
def test_note_trim_just_below_utf8_budget(monkeypatch, retained):
    notes = [
        assessment.Finding(f"配送 {i}", 'Report "一致"' * 8, "unused", ["unused"])
        for i in range(40)
    ]
    transcript = "Latest report 🧭"
    over = assessment.make_prompt(transcript, notes[:retained])
    expected = assessment.make_prompt(transcript, notes[: retained - 1])
    monkeypatch.setattr(assessment, "MAX_PROMPT_BYTES", len(over.encode()) - 1)
    assert assessment.prepare_prompt(transcript, notes) == (expected, transcript)


@pytest.mark.parametrize("retained", [0, 1, 63, 64, 65, 127, 128, 129])
@pytest.mark.parametrize("delta", [-1, 0])
def test_topic_history_batch_boundaries(monkeypatch, retained, delta):
    notes = [{"topic": "recent", "summary": "配送報告", "status": "known"}]
    topics = [f'lot {i:04d} 設定引用"\\🧭' for i in range(300)]
    # Choose a budget divisible by four, matching the exact serialized
    # history size after adding a small amount of ASCII padding.
    original = assessment.make_prompt("", notes, topics[:retained])
    if retained:
        topics[retained - 1] += "x" * (-len(original.encode()) % 4)
    else:
        notes[0]["summary"] += "x" * (-len(original.encode()) % 4)
    original = assessment.make_prompt("", notes, topics[:retained])
    monkeypatch.setattr(assessment, "MAX_PROMPT_BYTES", 4 * len(original.encode()) + delta)
    payload = history(assessment.make_prompt("latest", notes, [*topics, topics[0].upper()]))
    expected = max(retained - (delta < 0), 0)
    assert payload == {"previous_notes": notes, "known_topics": topics[:expected]}


def test_oversized_topics_stop_reserializing_history(monkeypatch):
    topics = [f"review {i:04d} " + '配送"\\' * 23 for i in range(2400)]
    notes = [{"topic": "prior", "summary": "known concern", "status": "dismissed"}]
    # The full history exceeds the total prompt budget, so the reference
    # behavior removes notes first, then caps the remaining topics.
    base_prompt = assessment.make_prompt("", [], [])
    empty_bytes = len(base_prompt.encode())
    budget = assessment.MAX_PROMPT_BYTES // 4 - empty_bytes
    expected = []
    cost = 0
    for topic in topics:
        item_cost = len(json.dumps(topic, ensure_ascii=False).encode()) + (2 if expected else 0)
        if cost + item_cost > budget:
            break
        cost += item_cost
        expected.append(topic)
    dumps = json.dumps
    full_histories = []
    batches = []

    def tracked(value, *args, **kwargs):
        if isinstance(value, dict) and "known_topics" in value:
            full_histories.append(len(value["known_topics"]))
        elif isinstance(value, list):
            batches.append(len(value))
        return dumps(value, *args, **kwargs)

    monkeypatch.setattr(assessment.json, "dumps", tracked)
    result = history(assessment.make_prompt("latest", notes, topics))
    assert result == {"previous_notes": [], "known_topics": expected}
    # Only the original sizing and, after removing notes, its refreshed
    # prefix see the full list. The capping pass never reserializes a
    # growing history or encodes a batch beyond the final partial batch.
    assert full_histories == [len(topics), len(topics), 0, len(expected)]
    assert batches and max(batches) <= 64
    assert sum(batches) <= len(expected) + 64
