import json
from difflib import SequenceMatcher

import pytest

from you_should_know import assessment
from you_should_know.transcript import frame, read_snapshot, source_blocks


def finding_response(quotes):
    return {
        "no_finding": None,
        "finding": {
            "topic": "preferences overwritten",
            "summary": "Saving settings removed your preferences.",
            "explanation": "The tool result shows the overwrite.",
            "evidence": quotes,
            "agent_still_working": False,
            "assistant_claim": False,
        },
    }


def test_exact_crlf_evidence_matches_the_literal_prompt():
    quote = "write settings.json\r\npreferences lost\t  "
    transcript = frame("tool result: id=1", quote)
    assert quote in assessment.make_prompt(transcript, [])
    finding = assessment.parse_finding(finding_response([quote]), transcript)
    assert finding is not None and finding.evidence == [quote]
    assert assessment.parse_confirmation(
        {"confirmed": True, "reason": "Unresolved", "evidence": [quote]}, transcript
    ) == (True, "Unresolved")


@pytest.mark.parametrize("confirmation", [False, True])
def test_prompts_preserve_literal_escapes_without_decoding_them(confirmation):
    quote = r'{"output":"first\nsecond\tC:\\tmp"}'
    transcript = frame("tool result: id=1", quote)
    candidate = assessment.Finding("topic", "summary", "explanation", [quote])
    prompt = (
        assessment.make_confirmation_prompt(candidate, transcript, "")
        if confirmation
        else assessment.make_prompt(transcript, [])
    )
    assert "Preserve literal backslashes already present in a block" in prompt
    assert "do not turn literal \\n or \\t into newline or tab characters" in prompt
    assert "After JSON decoding, each evidence string must equal the copied source text" in prompt
    evidence = [quote]
    response = (
        {"confirmed": True, "reason": "Unresolved", "evidence": evidence}
        if confirmation
        else finding_response(evidence)
    )
    parse = assessment.parse_confirmation if confirmation else assessment.parse_finding
    assert parse(json.loads(json.dumps(response)), transcript)
    evidence[0] = quote.replace(r"\n", "\n").replace(r"\t", "\t")
    with pytest.raises(assessment.AssessmentError, match="does not occur"):
        parse(response, transcript)


@pytest.mark.parametrize("kind", ["header", "boundary", "truncation"])
def test_each_quote_must_be_contained_in_actual_block_text(kind):
    tool = frame("tool result: id=1", "preferences lost")
    following = frame("assistant", "The settings are saved")
    transcript = tool + "\n\n" + following
    if kind == "header":
        quote = "[tool result: id=1; chars=16]"
    elif kind == "boundary":
        quote = "preferences lost\n\n" + following[: following.index("\n") + 1]
    else:
        quote = "before\n[... content truncated ...]\nafter"
        transcript += "\n\n" + frame("user", quote)
    assert quote in transcript
    with pytest.raises(assessment.AssessmentError, match="single.*block"):
        assessment.parse_finding(finding_response(["preferences lost", quote]), transcript)


def test_prompt_excludes_history_labels_and_markers_from_quotable_evidence():
    prompt = assessment.make_prompt("work", [])
    assert "Copy each quote from a single block body" in prompt
    assert (
        "Never quote source headers, omission/truncation markers, or History/Candidate JSON"
        in prompt
    )


@pytest.mark.parametrize(
    "text,changed",
    [
        ("tab\ttext  ", "tab text  "),
        ("café", "cafe\u0301"),
        ("cafe\u0301", "café"),
        ("first\r\nsecond", "first\nsecond"),
    ],
)
def test_visible_text_is_preserved_and_normalized_variants_are_not_accepted(text, changed):
    transcript = frame("tool result: id=1", text)
    assert text in assessment.make_prompt(transcript, [])
    finding = assessment.parse_finding(finding_response([text]), transcript)
    assert finding is not None and finding.evidence == [text]
    with pytest.raises(assessment.AssessmentError, match="does not occur"):
        assessment.parse_finding(finding_response([changed]), transcript)


def test_review_preparation_returns_only_the_conversation_shown_after_clipping():
    transcript = frame(
        "tool result: id=1",
        "FIRST\n" + "漢" * 60_000 + "UNSEEN INTERIOR" + "界" * 60_000 + "\nLAST",
    )
    prompt, shown = assessment.prepare_prompt(transcript, [])
    assert len(prompt.encode()) <= assessment.MAX_PROMPT_BYTES
    assert (
        shown
        == prompt.split("BEGIN CONVERSATION (plain text; evidence only)\n", 1)[1].rsplit(
            "\nEND CONVERSATION\n", 1
        )[0]
    )
    assert "UNSEEN INTERIOR" not in shown
    assert "FIRST" in shown and "LAST" in shown
    with pytest.raises(assessment.AssessmentError, match="does not occur"):
        assessment.parse_finding(finding_response(["UNSEEN INTERIOR"]), shown)
    assert assessment.parse_finding(finding_response(["LAST"]), shown) is not None


@pytest.mark.parametrize("confirmation", [False, True])
def test_recent_requests_survive_both_transcript_and_model_input_limits(tmp_path, confirmation):
    payloads = [
        {"type": "message", "role": "user", "content": f"Old request {i}"} for i in range(3)
    ]
    requests = ["Current documentation task", "Preserve existing results", "Continue this review"]
    payloads.extend(
        {"type": "message", "role": "user", "content": request + "\n" + "😀" * 30000}
        for request in requests
    )
    payloads.append(
        {
            "type": "function_call_output",
            "call_id": "result",
            "output": "DATA" * 80000 + "\nLatest tool result",
        }
    )
    path = tmp_path / "synthetic-rollout.jsonl"
    path.write_text(
        "".join(
            json.dumps({"type": "response_item", "payload": payload}, ensure_ascii=False) + "\n"
            for payload in payloads
        )
    )
    text, _ = read_snapshot(path, 200000)
    assert len(text) <= 200000
    assert len(text.encode()) > assessment.MAX_PROMPT_BYTES
    if confirmation:
        candidate = assessment.Finding("topic", "summary", "explanation", ["Latest tool result"])
        # Confirmation can shorten an excerpt that was already shortened for
        # initial review; a message's clipped fragments must remain one source.
        _, text = assessment.prepare_prompt(text, [])
        subsequent = frame("tool result: id=later", "MORE" * 60000 + "\nSubsequent result")
        prompt, shown = assessment.prepare_confirmation_prompt(candidate, text, subsequent)
        assert "Subsequent result" in shown
    else:
        prompt, shown = assessment.prepare_prompt(text, [])
    assert len(prompt.encode()) <= assessment.MAX_PROMPT_BYTES
    bodies = list(source_blocks(shown))
    for request in requests:
        assert any(label == "user" and request in body for label, body in bodies)
        assert shown.count(request) == 1
    assert "Old request" not in shown
    assert sum(label == "user" for label, _ in bodies) == 3
    assert any(
        label.startswith("tool result:") and "Latest tool result" in body for label, body in bodies
    )


@pytest.mark.parametrize("kind", ["review", "confirmation", "confirmation-empty", "short"])
def test_prompt_clipping_indexes_each_nonempty_transcript_at_most_once(monkeypatch, kind):
    original = "\n\n".join(
        [
            frame("user", "Keep the original inventory report."),
            *[frame(f"tool result: id={i}", "庫存紀錄" * 180) for i in range(120)],
            frame("assistant final", "The original report was retained."),
        ]
    )
    subsequent = "\n\n".join(
        [
            frame("user", "Now verify the revised report."),
            *[frame(f"tool result: id=later-{i}", "確認資料" * 180) for i in range(120)],
            frame("assistant final", "The revised report was verified."),
        ]
    )
    calls = []
    real_source_blocks = assessment.source_blocks

    def track(text):
        calls.append(text)
        return real_source_blocks(text)

    monkeypatch.setattr(assessment, "source_blocks", track)
    candidate = assessment.Finding("topic", "summary", "explanation", ["report"])
    if kind == "short":
        prompt, shown = assessment.prepare_prompt(frame("user", "short report"), [])
        assert "short report" in shown
        assert calls == []
        return
    if kind == "review":
        prompt, shown = assessment.prepare_prompt(original, [])
        assert calls == [original]
    else:
        later = subsequent if kind == "confirmation" else ""
        prompt, shown = assessment.prepare_confirmation_prompt(candidate, original, later)
        assert calls == ([original, subsequent] if later else [original])
        if later:
            assert "The revised report was verified." in shown
    assert len(prompt.encode()) <= assessment.MAX_PROMPT_BYTES
    assert "shortened to fit reviewer input budget" in shown
    assert "The original report was retained." in shown


def test_confirmation_preparation_validates_only_shown_original_and_subsequent_text():
    candidate = assessment.Finding("topic", "summary", "explanation", ["BEFORE"])
    original = frame(
        "tool result: id=1", "BEFORE" + "漢" * 100_000 + "UNSEEN ORIGINAL" + "界" * 100_000
    )
    subsequent = frame(
        "tool result: id=2", "AFTER" + "語" * 100_000 + "UNSEEN SUBSEQUENT" + "書" * 100_000
    )
    prompt, shown = assessment.prepare_confirmation_prompt(candidate, original, subsequent)
    sections = [
        prompt.split(f"BEGIN {name} CONVERSATION\n", 1)[1].split(f"\nEND {name} CONVERSATION\n", 1)[
            0
        ]
        for name in ("ORIGINAL", "SUBSEQUENT")
    ]
    assert shown == "\n\n".join(sections)
    assert len(prompt.encode()) <= assessment.MAX_PROMPT_BYTES
    for quote in ("UNSEEN ORIGINAL", "UNSEEN SUBSEQUENT"):
        with pytest.raises(assessment.AssessmentError, match="does not occur"):
            assessment.parse_confirmation(
                {"confirmed": True, "reason": "Unresolved", "evidence": [quote]}, shown
            )
    assert assessment.parse_confirmation(
        {"confirmed": True, "reason": "Unresolved", "evidence": ["AFTER"]}, shown
    ) == (True, "Unresolved")


@pytest.mark.parametrize("confirmation", [False, True])
def test_requests_and_final_disclosures_survive_both_clipping_stages(tmp_path, confirmation):
    requests = ["Current exporter investigation", "Keep existing formats", "Continue checking"]
    disclosures = [
        "ALREADY DISCLOSED: timestamps use the wrong timezone.",
        "Storage cost disclosed.",
    ]
    payloads = [
        {"type": "message", "role": "user", "content": f"Obsolete request {i}"} for i in range(3)
    ]
    for request in requests:
        payloads.append({"type": "message", "role": "user", "content": request})
    for disclosure in disclosures:
        payloads.append(
            {"type": "message", "role": "assistant", "phase": "final_answer", "content": disclosure}
        )
    payloads.extend(
        {"type": "function_call_output", "call_id": str(i), "output": "漢" * 10000}
        for i in range(30)
    )
    path = tmp_path / "synthetic-rollout.jsonl"
    path.write_text(
        "".join(
            json.dumps({"type": "response_item", "payload": payload}, ensure_ascii=False) + "\n"
            for payload in payloads
        )
    )
    text, _ = read_snapshot(path, 200000)
    assert len(text) <= 200000
    assert len(text.encode()) > assessment.MAX_PROMPT_BYTES
    assert all(disclosure in text for disclosure in disclosures)
    if confirmation:
        _, text = assessment.prepare_prompt(text, [])
        candidate = assessment.Finding("topic", "summary", "explanation", ["漢"])
        subsequent = frame("tool result: id=next", "MORE" * 60000 + "\nSubsequent result")
        prompt, shown = assessment.prepare_confirmation_prompt(candidate, text, subsequent)
        assert "Subsequent result" in shown
    else:
        prompt, shown = assessment.prepare_prompt(text, [])
    assert len(prompt.encode()) <= assessment.MAX_PROMPT_BYTES
    assert "Obsolete request" not in shown
    assert all(shown.count(request) == 1 for request in requests)
    assert all(shown.count(disclosure) == 1 for disclosure in disclosures)
    assert len([label for label, _ in source_blocks(shown) if label == "user"]) == 3


def test_final_reply_remains_eligible_assistant_claim_evidence(tmp_path):
    claim = "The exporter retains timezone conversion."
    observed = "Timezone conversion was removed."
    path = tmp_path / "synthetic-rollout.jsonl"
    payloads = [
        {"type": "message", "role": "assistant", "phase": "final_answer", "content": claim},
        {"type": "function_call_output", "call_id": "result", "output": observed},
    ]
    path.write_text(
        "".join(json.dumps({"type": "response_item", "payload": item}) + "\n" for item in payloads)
    )
    transcript, _ = read_snapshot(path)
    _, shown = assessment.prepare_prompt(transcript, [])
    response = finding_response([claim, observed])
    response["finding"]["assistant_claim"] = True
    finding = assessment.parse_finding(response, shown)
    assert finding is not None and finding.evidence == [claim, observed]
    with pytest.raises(assessment.AssessmentError, match="quote the assistant too"):
        response["finding"]["evidence"] = [observed]
        assessment.parse_finding(response, shown)


def test_rejected_evidence_diagnostics_show_escaped_quote_and_nearest_difference():
    transcript = frame("tool result: id=1", "alpha\nbeta")
    response = finding_response(["alpha\nbeto"])
    with pytest.raises(assessment.AssessmentError) as rejected:
        assessment.parse_finding(response, transcript)
    details = assessment.evidence_diagnostics(response, transcript, str(rejected.value))
    assert details is not None
    assert details["reason"] == str(rejected.value)
    quote = details["quotes"][0]
    assert quote["quote"] == "alpha\\nbeto"
    assert quote["exact_sources"] == []
    assert quote["nearest"]["text"] == "alpha\\nbeta"
    assert quote["nearest"]["source"] == "tool result: id=1"
    assert quote["nearest"]["ratio"] == 0.9
    assert quote["nearest"]["differences"] == [
        {"operation": "replace", "quote_span": [9, 10], "match_span": [9, 10]}
    ]
    assert json.loads(json.dumps(details)) == details


@pytest.mark.parametrize("value", [None, [], {"unexpected": "field\n\t\\n\x00漢😀"}])
def test_rejected_response_diagnostics_preserve_invalid_json_values(value):
    saved = assessment.rejected_response_diagnostics(value)
    assert not saved["truncated"]
    assert saved["length"] == len(saved["json"])
    assert saved["json"].isascii()
    assert not any(ord(char) < 32 for char in saved["json"])
    assert json.loads(saved["json"]) == value


@pytest.mark.parametrize("extra", [0, 1, 50000])
def test_rejected_response_diagnostics_bound_escaped_json(extra):
    limit = assessment.MAX_REJECTED_RESPONSE_CHARS
    value = {"unexpected": "😀" * 100}
    overhead = len(json.dumps(value, ensure_ascii=True, separators=(",", ":")))
    value["padding"] = "x" * (limit - overhead - len(',"padding":""') + extra)
    saved = assessment.rejected_response_diagnostics(value)
    assert saved["length"] == limit + extra
    assert len(saved["json"]) == limit
    assert saved["truncated"] == bool(extra)
    if not extra:
        assert json.loads(saved["json"]) == value


@pytest.mark.parametrize("quotes", [[], [None], "not a list", ["\x00" * 501]])
def test_invalid_evidence_diagnostics_are_bounded_and_do_not_raise(quotes):
    response = finding_response(quotes)
    with pytest.raises(assessment.AssessmentError) as rejected:
        assessment.parse_finding(response, "")
    details = assessment.evidence_diagnostics(response, "", str(rejected.value))
    assert details is not None
    for quote in details["quotes"]:
        assert len(quote["quote"]) <= 500
        assert "\x00" not in quote["quote"]
        assert quote["nearest"] is None


def test_provenance_rejection_records_exact_source_and_confirmation_evidence():
    response = {"confirmed": True, "reason": "Unresolved", "evidence": ["claim only"]}
    transcript = frame("user", "claim only")
    with pytest.raises(assessment.AssessmentError) as rejected:
        assessment.parse_confirmation(response, transcript)
    details = assessment.evidence_diagnostics(response, transcript, str(rejected.value))
    assert details is not None
    assert details["quotes"][0]["exact_sources"] == ["user"]
    assert details["quotes"][0]["nearest"]["ratio"] == 1.0
    assert assessment.evidence_diagnostics(response, transcript, "Invalid summary") is None


def test_diagnostic_anchor_search_bounds_query_work_on_repetitive_transcripts(monkeypatch):
    class BoundedMatcher(SequenceMatcher):
        def __init__(self, isjunk=None, a="", b="", autojunk=True):
            assert len(a) <= 500, "Anchor search must use the bounded quote as its query"
            assert autojunk or len(b) <= 500
            super().__init__(isjunk, a, b, autojunk)

    monkeypatch.setattr(assessment, "SequenceMatcher", BoundedMatcher)
    transcript = frame("tool result: id=1", "a" * 200_000)
    details = assessment.evidence_diagnostics(
        finding_response(["a" * 198 + "b"] * 3),
        transcript,
        "Reviewer evidence does not occur in the supplied conversation",
    )
    assert details is not None
    assert len(details["quotes"]) == 3
    assert all(quote["nearest"]["ratio"] > 0.99 for quote in details["quotes"])


def test_diagnostic_anchor_index_is_shared_without_changing_per_quote_ties(monkeypatch):
    seen = []

    class CountingMatcher(SequenceMatcher):
        def set_seq2(self, b):
            if len(b) > 500:
                seen.append(b)
            super().set_seq2(b)

    monkeypatch.setattr(assessment, "SequenceMatcher", CountingMatcher)
    first = "x" * 600 + "\nBuild passed"
    second = "y" * 600 + "\nSnapshot changed"
    third = "z" * 600 + "\nSnapshot changed"
    transcript = "\n".join(
        frame(f"tool result: {index}", body) for index, body in enumerate((first, second, third), 1)
    )
    details = assessment.evidence_diagnostics(
        finding_response(["Build passed", "Snapshot changad", None, "Snapshot changad", ""]),
        transcript,
        "Reviewer evidence does not occur in the supplied conversation",
    )
    assert details is not None
    exact, approximate, invalid, repeated, empty = details["quotes"]
    assert exact["nearest"]["source"] == "tool result: 1"
    assert exact["nearest"]["ratio"] == 1.0
    assert approximate["nearest"]["source"] == "tool result: 2"
    assert approximate["nearest"]["text"] == "Snapshot changed"
    assert approximate["nearest"]["differences"] == [
        {"operation": "replace", "quote_span": [14, 15], "match_span": [14, 15]}
    ]
    assert repeated == approximate
    assert repeated["nearest"] is not approximate["nearest"]
    assert invalid["nearest"] is empty["nearest"] is None
    assert seen == [first, second, third]


def test_excerpt_never_turns_partial_truncation_markers_into_tool_evidence():
    original = frame("tool result: id=1", "first\n[... content truncated ...]\nlast")
    shown = assessment._excerpt(original, 30)
    assert "truncated" in shown or "shortened" in shown
    assert list(source_blocks(shown)) == [
        ("tool result: id=1", "first"),
        ("tool result: id=1", "last"),
    ]
    for quote in ("first\n[...", " truncated ...]\nlast"):
        with pytest.raises(assessment.AssessmentError):
            assessment.parse_finding(finding_response([quote]), shown)


def test_diagnostic_nearest_window_follows_rare_anchor_after_large_prefix():
    transcript = frame("tool result: id=1", "a" * 200_000 + "\nrare: result failed\n")
    details = assessment.evidence_diagnostics(
        finding_response(["rare: result failad"]),
        transcript,
        "Reviewer evidence does not occur in the supplied conversation",
    )
    assert details is not None
    assert details["quotes"][0]["nearest"]["text"] == "rare: result failed"
    assert details["quotes"][0]["nearest"]["ratio"] > 0.9


def test_excerpt_keeps_original_truncation_visible_outside_clipped_source_bodies():
    original = frame("tool result: id=1", "first\n[... content truncated ...]\n" + "last" * 1000)
    shown = assessment._excerpt(original, 300)
    assert "[... content truncated ...]" in shown
    assert "[... conversation shortened to fit reviewer input budget ...]" in shown
    blocks = list(source_blocks(shown))
    assert blocks[0] == ("tool result: id=1", "first")
    assert all("truncated" not in body and "shortened" not in body for _, body in blocks)
    assert assessment.parse_finding(finding_response(["first"]), shown) is not None


def test_excerpt_reuses_intact_frames_but_keeps_marker_and_partial_boundaries(monkeypatch):
    partial = "以前のデータ" * 20
    original = "\n\n".join(
        [
            frame("user", "retain request"),
            frame("tool result: id=old", "古い" * 250),
            frame("tool result: id=partial", partial),
            frame("tool result: id=marker", "first" + assessment._TRUNCATED + "last"),
            frame("tool result: id=empty", ""),
            frame("tool result: id=full", "商品 inventory ok"),
            frame("assistant final", "final reply"),
        ]
    )
    calls = []
    excerpt_parts = assessment._excerpt_parts

    def tracked(blocks, keep):
        calls.append(blocks[0][0])
        return excerpt_parts(blocks, keep)

    monkeypatch.setattr(assessment, "_excerpt_parts", tracked)
    shown = assessment._excerpt(original, 70)
    assert calls == ["tool result: id=partial", "tool result: id=marker"]
    assert list(source_blocks(shown)) == [
        ("user", "retain request"),
        ("tool result: id=partial", partial[:7]),
        ("tool result: id=partial", partial[-14:]),
        ("tool result: id=marker", "first"),
        ("tool result: id=marker", "last"),
        ("tool result: id=full", "商品 inventory ok"),
        ("assistant final", "final reply"),
    ]
    assert assessment._TRUNCATED.strip() in shown
    assert assessment.parse_finding(finding_response(["商品 inventory ok"]), shown)
    with pytest.raises(assessment.AssessmentError):
        assessment.parse_finding(
            finding_response(["first" + assessment._TRUNCATED + "last"]), shown
        )


def test_excerpt_does_not_budget_older_activity_after_remaining_space_is_used():
    original = "\n\n".join(
        [
            frame("user", "request"),
            *[frame(f"tool result: id={i}", "result " * 100) for i in range(20)],
            frame("assistant final", "final"),
        ]
    )
    plan = assessment._plan_excerpt(original)
    visited = []

    class TrackedSizes(list):
        def __getitem__(self, index):
            visited.append(index)
            return super().__getitem__(index)

    tracked = plan._replace(sizes=TrackedSizes(plan.sizes))
    shown = assessment._excerpt(original, 100, tracked)
    assert shown == assessment._excerpt(original, 100, plan)
    assert not set(range(1, 20)).intersection(visited)


@pytest.mark.parametrize("confirmation", [False, True])
def test_rejected_exact_quote_in_repetitive_log_has_no_text_difference(confirmation):
    quote = "2026-12-27 status=ready count=1"
    repeated = "2026-12-27 status=ready count=0\n" * 800
    transcript = "\n\n".join(
        [
            frame("tool result: id=1", repeated),
            frame("user", repeated + quote + "\n" + repeated),
            frame("assistant", quote),
        ]
    )
    if confirmation:
        response = {"confirmed": True, "reason": "Unresolved", "evidence": [quote]}
        parse = assessment.parse_confirmation
    else:
        response = finding_response([quote])
        parse = assessment.parse_finding

    with pytest.raises(assessment.AssessmentError, match="tool-result block") as rejected:
        parse(response, transcript)
    details = assessment.evidence_diagnostics(response, transcript, str(rejected.value))
    assert details is not None
    diagnostic = details["quotes"][0]
    assert diagnostic["exact_sources"] == ["user", "assistant"]
    assert diagnostic["nearest"] == {
        "text": quote,
        "source": "user",
        "ratio": 1.0,
        "differences": [],
        "omitted_differences": 0,
    }
    # Accurate diagnostics must not change source validation.
    with pytest.raises(assessment.AssessmentError, match="tool-result block"):
        parse(response, transcript)


def test_rejected_exact_diagnostics_do_not_build_approximate_indexes(monkeypatch):
    quote = "inventory ready"
    clipped = "status=" * 72
    transcript = frame("user", quote + "\n" + clipped[:500])
    response = finding_response([quote, clipped, quote, None])

    def unexpected_matcher(*args, **kwargs):
        raise AssertionError("Exact displayed quotes need no approximate indexes")

    monkeypatch.setattr(assessment, "SequenceMatcher", unexpected_matcher)
    details = assessment.evidence_diagnostics(response, transcript, "invalid evidence")
    assert details is not None
    first, long, duplicate, invalid = details["quotes"]
    assert first["nearest"]["ratio"] == long["nearest"]["ratio"] == 1.0
    assert first["nearest"]["differences"] == long["nearest"]["differences"] == []
    assert first == duplicate
    assert first["nearest"] is not duplicate["nearest"]
    assert long["truncated"] and long["exact_sources"] == []
    assert invalid["nearest"] is None


@pytest.mark.parametrize("boundary", ["frame", "truncation"])
def test_rejected_diagnostics_do_not_treat_gap_as_exact_match(boundary):
    if boundary == "frame":
        transcript = frame("tool result: id=1", "before") + "\n\n" + frame("user", "after")
    else:
        transcript = frame("tool result: id=1", "before" + assessment._TRUNCATED + "after")
    response = finding_response(["beforeafter"])
    with pytest.raises(assessment.AssessmentError) as rejected:
        assessment.parse_finding(response, transcript)
    details = assessment.evidence_diagnostics(response, transcript, str(rejected.value))
    assert details is not None
    assert details["quotes"][0]["exact_sources"] == []
    assert details["quotes"][0]["nearest"]["ratio"] < 1.0


@pytest.mark.parametrize(
    "original,subsequent",
    [
        ("", "配送😀" * 64),
        ("配送😀" * 64, ""),
        ("ASCII shipment " * 32, "配送😀" * 64),
        (
            frame("user", "Keep the shipment report.")
            + "\n\n"
            + frame("tool result: shipment", "倉庫😀" * 128),
            frame("assistant final", "Shipment still held.")
            + "\n\n"
            + frame("tool result: audit", "確認😀" * 128),
        ),
    ],
)
def test_confirmation_byte_budget_matches_full_prompt_search(monkeypatch, original, subsequent):
    candidate = assessment.Finding("配送", "Held", r"Literal \n", ["😀"])
    empty, _ = assessment.prepare_confirmation_prompt(candidate, "", "")
    start = "\nBEGIN ORIGINAL CONVERSATION\n"
    separator = "\nEND ORIGINAL CONVERSATION\n\nBEGIN SUBSEQUENT CONVERSATION\n"
    prefix, suffix = empty.split(start, 1)
    _, suffix = suffix.split(separator, 1)

    def render(before, after):
        return prefix + start + before + separator + after + suffix

    full = render(original, subsequent)
    plans = [assessment._plan_excerpt(t) if t else None for t in (original, subsequent)]
    for budget in sorted(
        {
            len(empty.encode()) + 200,
            len(full.encode()) - 1,
            len(full.encode()),
            len(full.encode()) + 1,
        }
    ):
        monkeypatch.setattr(assessment, "MAX_PROMPT_BYTES", budget)
        if len(full.encode()) <= budget:
            expected = full, original + "\n\n" + subsequent
        else:
            before = assessment._excerpt(original, 0, plans[0])
            after = assessment._excerpt(subsequent, 0, plans[1])
            expected = render(before, after), before + "\n\n" + after
            low, high = 0, len(original) + len(subsequent)
            while low <= high:
                keep = (low + high) // 2
                after_keep = min(len(subsequent), keep * 2 // 3)
                before_keep = min(len(original), keep - after_keep)
                after_keep = min(len(subsequent), keep - before_keep)
                before = assessment._excerpt(original, before_keep, plans[0])
                after = assessment._excerpt(subsequent, after_keep, plans[1])
                prompt = render(before, after)
                if len(prompt.encode()) <= budget:
                    expected = prompt, before + "\n\n" + after
                    low = keep + 1
                else:
                    high = keep - 1
        assert assessment.prepare_confirmation_prompt(candidate, original, subsequent) == expected


@pytest.mark.parametrize("location", ["candidate", "original", "subsequent"])
def test_confirmation_invalid_unicode_reports_complete_prompt_offset(location):
    candidate = assessment.Finding("topic", "summary", "explanation", ["evidence"])
    original, subsequent = "first text", "later text"
    prompt, _ = assessment.prepare_confirmation_prompt(candidate, original, subsequent)
    invalid = "\ud800\ud801"
    source = {"candidate": "summary", "original": original, "subsequent": subsequent}[location]
    if location == "candidate":
        prompt = prompt.replace('"summary": "summary"', f'"summary": "{invalid}"', 1)
    else:
        prompt = prompt.replace(source, invalid, 1)
    with pytest.raises(UnicodeEncodeError) as expected:
        prompt.encode()
    if location == "candidate":
        candidate = assessment.Finding("topic", invalid, "explanation", ["evidence"])
    elif location == "original":
        original = invalid
    else:
        subsequent = invalid
    with pytest.raises(UnicodeEncodeError) as actual:
        assessment.prepare_confirmation_prompt(candidate, original, subsequent)
    assert actual.value.args == expected.value.args
