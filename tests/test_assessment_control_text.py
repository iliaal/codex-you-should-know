"""Reviewer text permits only the existing field-specific C0 whitespace."""

import pytest
from review_responses import clear_response

from you_should_know.assessment import AssessmentError, parse_confirmation, parse_finding
from you_should_know.transcript import frame

FIELDS = ("topic", "summary", "explanation", "evidence", "no_finding reason", "reason")


def review(field, value):
    if field == "no_finding reason":
        diagnostics = {}
        parse_finding(clear_response(reason=value), "", diagnostics=diagnostics)
        return diagnostics["no_finding"]["reason"]
    if field == "reason":
        return parse_confirmation({"confirmed": False, "reason": value, "evidence": []}, "")[1]
    evidence = "Missing shipment."
    finding = {
        "topic": "Shipment",
        "summary": "Missing row.",
        "explanation": "The export dropped a shipment.",
        "evidence": [evidence],
        "agent_still_working": False,
        "assistant_claim": False,
    }
    if field == "evidence":
        evidence = value
        finding[field] = [value]
    else:
        finding[field] = value
    result = parse_finding(
        {"finding": finding, "no_finding": None}, frame("tool result: id=1", evidence)
    )
    assert result is not None
    return result.evidence[0] if field == "evidence" else getattr(result, field)


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("code", [*range(32), 32, 0x7F, 0x80, 0x85, 0x9F, 0xA0, 0x2028, 0x1F680])
def test_every_c0_character_and_unicode_boundary(field, code):
    value = f"Missing{chr(code)}shipment."
    if code < 32 and code not in (9, 10) and not (code == 13 and field == "evidence"):
        with pytest.raises(AssessmentError, match=f"control characters in {field}$"):
            review(field, value)
    else:
        assert review(field, value) == value


@pytest.mark.parametrize("field", FIELDS)
def test_invalid_unicode_takes_precedence_over_controls(field):
    with pytest.raises(AssessmentError, match=f"invalid Unicode in {field}$"):
        review(field, "Missing\x00shipment\ud800.")
