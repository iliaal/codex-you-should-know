"""Truncation markers must remain whole without scanning an unrelated prefix."""

import pytest

from you_should_know.transcript import _TRUNCATED, _clip, _marker_boundary


class _SearchTrackedText(str):
    def rfind(self, sub, start=0, end=None):
        stop = len(self) if end is None else end
        assert stop - start <= 2 * len(_TRUNCATED)
        return super().rfind(sub, start, stop)


def test_clipping_long_tool_output_only_searches_near_each_cut():
    text = _SearchTrackedText("shipment confirmed\n" * 5000)
    clipped = _clip(text, 1000)
    remaining = 1000 - len(_TRUNCATED)
    start = (remaining + 1) // 2
    assert clipped == text[:start] + _TRUNCATED + text[-(remaining - start) :]


@pytest.mark.parametrize("left", [True, False])
def test_marker_edges_and_every_internal_position(left):
    prefix = "a" * 1000
    text = prefix + _TRUNCATED + _TRUNCATED + "z" * 1000
    for position in range(len(prefix) - 1, len(prefix) + 2 * len(_TRUNCATED) + 1):
        start = text.rfind(_TRUNCATED, 0, position + len(_TRUNCATED))
        expected = position
        if start >= 0 and start < position < start + len(_TRUNCATED):
            expected = start if left else start + len(_TRUNCATED)
        assert _marker_boundary(text, position, left=left) == expected


@pytest.mark.parametrize("left", [True, False])
@pytest.mark.parametrize("text", ["", _TRUNCATED, "é" + _TRUNCATED + "京"])
def test_marker_at_string_boundaries(left, text):
    for position in range(-1, len(text) + 1):
        start = text.rfind(_TRUNCATED, 0, position + len(_TRUNCATED))
        expected = position
        if start >= 0 and start < position < start + len(_TRUNCATED):
            expected = start if left else start + len(_TRUNCATED)
        assert _marker_boundary(text, position, left=left) == expected
