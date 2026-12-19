import errno
import io
import json
from pathlib import Path

import pytest

from you_should_know.transcript import (
    TranscriptError,
    last_assistant_message,
    read_since_snapshot,
    read_snapshot,
)


def rollout(tmp_path: Path) -> Path:
    path = tmp_path / "rollout.jsonl"
    rows = [
        {"type": "session_meta", "payload": {"id": "synthetic"}},
        {
            "type": "response_item",
            "payload": {"type": "message", "role": "assistant", "content": "Synthetic reply"},
        },
        {
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": "Synthetic request"},
        },
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


READERS = {
    "read_snapshot": lambda path: read_snapshot(path, checkpoint={}),
    "read_since_snapshot": lambda path: read_since_snapshot(path, 0, checkpoint={}),
    "last_assistant_message": last_assistant_message,
}


@pytest.mark.parametrize("reader", READERS.values(), ids=READERS)
@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (OSError(), "OSError"),
        (OSError(errno.EIO, "synthetic read failure"), "synthetic read failure"),
    ],
)
def test_read_errors_become_transcript_errors_with_diagnostics(
    tmp_path, monkeypatch, reader, error, reason
):
    path = rollout(tmp_path)

    class FailingRead(io.BufferedReader):
        records = 0

        def readline(self, size=-1):
            if self.records == 2:
                raise error
            self.records += 1
            return super().readline(size)

    monkeypatch.setattr(Path, "open", lambda file, *_: FailingRead(io.FileIO(file)))
    with pytest.raises(TranscriptError) as caught:
        reader(path)
    assert str(caught.value) == f"Cannot read transcript: {reason}"
    assert caught.value.__cause__ is error
    details = json.loads(json.dumps(caught.value.diagnostics))
    assert details["path"] == str(path)
    assert details["file_size"] == path.stat().st_size
    assert details["line_number"] == 2


@pytest.mark.parametrize("reader", ["read_snapshot", "read_since_snapshot"])
def test_checkpoint_path_errors_become_transcript_errors(tmp_path, monkeypatch, reader):
    path = rollout(tmp_path)
    error = OSError(errno.ELOOP, "synthetic symlink loop")

    def failing_resolve(self, strict=False):
        raise error

    monkeypatch.setattr(Path, "resolve", failing_resolve)
    with pytest.raises(TranscriptError) as caught:
        READERS[reader](path)
    assert str(caught.value) == "Cannot read transcript: synthetic symlink loop"
    assert caught.value.__cause__ is error
    assert caught.value.diagnostics["path"] == str(path)


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (OSError(), "OSError"),
        (OSError(errno.EACCES, "synthetic stat failure"), "synthetic stat failure"),
    ],
)
def test_cursor_stat_errors_name_their_reason(tmp_path, monkeypatch, error, reason):
    path = rollout(tmp_path)
    original = Path.stat

    def failing_stat(self, *args, **kwargs):
        if self == path:
            raise error
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", failing_stat)
    with pytest.raises(TranscriptError) as caught:
        read_since_snapshot(path, 0)
    assert str(caught.value) == f"Cannot read transcript: {reason}"
    assert caught.value.__cause__ is error
