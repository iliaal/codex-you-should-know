import json

import pytest

from you_should_know import backend


def category(message):
    event = {"type": "turn.failed", "error": {"message": message}}
    with pytest.raises(backend.BackendError) as caught:
        backend._event(json.dumps(event).encode())
    return caught.value.diagnostics["category"]


# omp 19.9.2 threw these from ctx.runEphemeralTurn() when a mock server returned each error.
@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            '529 {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}',
            "connection",
        ),
        ("500 Internal server error (type=api_error)", "connection"),
        ("520 example.com | 520: Web server error", "connection"),
        ("408 status code (no body)", "connection"),
        ("Google API error (503): Unknown error", "connection"),
        ("Anthropic stream error (overloaded_error): Overloaded", "connection"),
        ("Internal server error (api_error)", "connection"),
        ("429 status code (no body)", "rate_limit"),
        ("Google API error (429): Number of request tokens has exceeded your limit", "rate_limit"),
        ("401 status code (no body)", "authentication"),
        ("Google API error (401): invalid x-api-key", "authentication"),
        ("400 status code (no body)", "unknown"),
        ("403 Not allowed. (type=permission_error)", "unknown"),
        ("404 status code (no body)", "unknown"),
        ("407 status code (no body)", "unknown"),
    ],
)
def test_provider_errors_are_classed_by_status(message, expected):
    assert category(message) == expected


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("399", "unknown"),
        ("407", "unknown"),
        ("408", "connection"),
        ("409", "unknown"),
        ("499", "unknown"),
        ("500", "connection"),
        ("599", "connection"),
        ("600", "unknown"),
        ("5000", "unknown"),
        ("50", "unknown"),
    ],
)
@pytest.mark.parametrize(
    "form", ["{} refused", "HTTP {}", "status code: {}", "status={}", "error ({}): x"]
)
def test_status_range(form, status, expected):
    assert category(form.format(status)) == expected


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        # Text that names a cause is more precise than the status.
        ("503 You exceeded your current quota.", "rate_limit"),
        ("500 The model does not exist.", "model_unavailable"),
        ("401 You have reached your usage limit.", "rate_limit"),
        ("unexpected status 502: upstream status 429", "rate_limit"),
        # Otherwise the first error status counts, and only where a status is written.
        ("unexpected status 400 Bad Request: upstream error 503", "unknown"),
        ("unexpected status 520: upstream error 401", "connection"),
        ("HTTP 200 OK, then error 503", "connection"),
        ("Bad input: 503 items", "unknown"),
    ],
)
def test_error_text_and_first_status_decide(message, expected):
    assert category(message) == expected
