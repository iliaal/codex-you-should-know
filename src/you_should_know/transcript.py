"""Read bounded, visible conversation text from Codex and omp JSONL sessions."""

from __future__ import annotations

import json
import os
import re
from bisect import bisect_left
from collections import deque
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO, NamedTuple

_MAX_LINE_BYTES = 1_048_576
_TRUNCATED = "\n[... content truncated ...]\n"
_OMITTED = "[... earlier conversation omitted ...]"
_INCOMPLETE = "[Incomplete final transcript record omitted]"
_OVERSIZED = "[Oversized transcript record omitted]"
_FINAL_ASSISTANT = "assistant final"
_READERS = frozenset({"codex", "omp"})
_ROLLOUT_TYPES = {
    "session_meta",
    "response_item",
    "event_msg",
    "turn_context",
    "world_state",
    "compacted",
    "inter_agent_communication_metadata",
    "token_usage_record",
}
_OMP_SKIP_TYPES = frozenset(
    {
        "session",
        "title",
        "model_usage",
        "thinking_level_change",
        "model_change",
        "service_tier_change",
        "model_preset",
        "sampling_change",
        "compaction",
        "branch_summary",
        "reset_boundary",
        "custom",
        "label",
        "title_change",
        "ttsr_injection",
        "credential_pin",
        "session_init",
        "mode_change",
    }
)
_OMP_SKIP_ROLES = frozenset(
    {
        "developer",
        "bashExecution",
        "pythonExecution",
        "hookMessage",
        "fileMention",
        "branchSummary",
        "compactionSummary",
    }
)
_FRAME = re.compile(r"^\[([^\n\]]+); chars=(\d+)\]\n", re.MULTILINE)
_CONTROLS = tuple(chr(code) for code in range(32) if chr(code) not in "\t\n\r")
# An escape sequence, or a control character on its own. An unfinished title or device
# string must not swallow the lines after it.
_TERMINAL_CODE = re.compile(
    r"""(?x)
    \x1b (?:
        \[ [0-?]* [\x20-/]* [@-~]                  # colors and cursor movement
      | \] [^\x07\x1b\n]* (?: \x07 | \x1b\\ )     # titles and links
      | [PX^_] [^\x1b\n]* \x1b\\                  # device strings
      | [\x20-/]* [0-~]                          # character sets and single functions
    )
    | [\x00-\x08\x0b\x0c\x0e-\x1f]
    """
)


class TranscriptError(ValueError):
    """The supplied path is unreadable or is not a supported session transcript."""

    def __init__(self, message: str, *, diagnostics: dict[str, Any] | None = None):
        super().__init__(message)
        self.diagnostics = diagnostics or {}


class TranscriptUnavailable(TranscriptError):
    """The transcript file cannot be read or the requested leaf is not yet present."""


class TranscriptFormatError(TranscriptError):
    """The transcript file is malformed or is not a supported session format."""


class TranscriptDuplicateEntry(TranscriptFormatError):
    """Two physical omp records claim the same branch identity."""


class TranscriptChanged(TranscriptError):
    """A saved cursor no longer identifies the reviewed transcript prefix."""


class TranscriptAmbiguousLeaf(TranscriptChanged):
    """New records prevent safely continuing with the supplied active leaf."""


class _OmpEntry(NamedTuple):
    row: dict[str, Any]
    entry_id: str
    start: int
    line_number: int
    line_prefix: bytes | str | None


def _location(path: Path) -> dict[str, Any]:
    location: dict[str, Any] = {
        "path": str(path),
        "file_size": None,
        "mtime_ns": None,
        "line_number": None,
        "line_prefix": None,
    }
    try:
        stat = path.stat()
        location.update(file_size=stat.st_size, mtime_ns=stat.st_mtime_ns)
    except OSError:
        pass
    return location


def _format_line_prefix(location: dict[str, Any]) -> None:
    prefix = location["line_prefix"]
    if isinstance(prefix, bytes):
        location["line_prefix"] = repr(prefix)


@contextmanager
def _stream(path: Path, location: dict[str, Any]) -> Generator[BinaryIO]:
    try:
        with path.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            location.update(file_size=stat.st_size, mtime_ns=stat.st_mtime_ns)
            try:
                yield stream
            except TranscriptError as error:
                remaining = location.get("byte_offset", 0)
                if location["line_number"] is not None:
                    stream.seek(0)
                    line = 1
                    while remaining:
                        chunk = stream.read(min(remaining, _MAX_LINE_BYTES))
                        if not chunk:
                            break
                        line += chunk.count(b"\n")
                        remaining -= len(chunk)
                    location["line_number"] = line
                    error.args = (re.sub(r"(?<=line )\d+$", str(line), str(error)),)
                _format_line_prefix(location)
                error.diagnostics = location
                raise
    except OSError as error:
        _format_line_prefix(location)
        raise TranscriptError(
            f"Cannot read transcript: {error.strerror or type(error).__name__}",
            diagnostics=location,
        ) from error


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit < len(_TRUNCATED) + 2:
        return text[: _marker_boundary(text, limit - 1, left=True)] + "…"
    remaining = limit - len(_TRUNCATED)
    start = (remaining + 1) // 2
    end = len(text) - (remaining - start)
    start = _marker_boundary(text, start, left=True)
    end = _marker_boundary(text, end, left=False)
    return text[:start] + _TRUNCATED + text[end:]


def _marker_boundary(text: str, position: int, *, left: bool) -> int:
    """Never leave a piece of an earlier truncation marker inside evidence."""
    # A marker can cross the cut only if it starts within its own length of it.
    start = text.rfind(
        _TRUNCATED, max(0, position - len(_TRUNCATED) + 1), position + len(_TRUNCATED)
    )
    if start < position < start + len(_TRUNCATED) and start >= 0:
        return start if left else start + len(_TRUNCATED)
    return position


def source_blocks(text: str) -> Iterator[tuple[str, str]]:
    """Read length-framed sources without interpreting labels inside their text."""
    offset = 0
    while match := _FRAME.search(text, offset):
        end = match.end() + int(match[2])
        if end > len(text):
            return
        yield match[1], text[match.end() : end]
        offset = end


def frame(label: str, text: str) -> str:
    label = label.replace("\n", " ").replace("\r", " ").replace("]", "")
    return f"[{label}; chars={len(text)}]\n{text}"


def _clip_block(block: str, limit: int) -> str:
    if len(block) <= limit:
        return block
    match = _FRAME.match(block)
    if match is None:
        return _clip(block, limit)
    label, text = match[1], block[match.end() :]
    budget = limit - len(frame(label, "")) - len(str(len(text))) + 1
    if budget < 1:
        return _clip("[Content omitted]", max(1, limit))
    return frame(label, _clip(text, budget))


def _recent_excerpt(
    recent: deque[tuple[int, str]],
    users: deque[tuple[int, str]],
    finals: deque[tuple[int, str]],
    max_chars: int,
) -> str:
    """Reserve recent requests and final replies, then fill with latest activity."""

    def reserve(budget: int) -> dict[int, str]:
        per_user = budget // (3 * max(1, len(users)))
        selected = {index: _clip_block(block, per_user) for index, block in users}
        if max_chars >= 1000:
            per_final = budget // (4 * max(1, len(finals)))
            selected.update((index, _clip_block(block, per_final)) for index, block in finals)
        return selected

    reserved_budget = max_chars
    selected = reserve(reserved_budget)

    def render() -> str:
        parts = []
        previous = 0
        for index, block in sorted(selected.items()):
            if index > previous + 1:
                parts.append(_OMITTED)
            parts.append(block)
            previous = index
        return "\n\n".join(parts)

    # Reclip protected messages together when gap markers consume their reserve.
    # A final reply must stay protected even when it is still in the recent deque.
    while selected and len(render()) > max_chars * 3 // 4:
        reserved_budget = max(1, reserved_budget - 2 * (len(render()) - max_chars * 3 // 4))
        selected = reserve(reserved_budget)
    indexes = sorted(selected)
    used = len(render())

    def gap(before: int, after: int) -> int:
        return len(_OMITTED) + 2 if after > before + 1 else 0

    for index, block in reversed(recent):
        if index in selected:
            available = max_chars - used + len(selected[index])
            replacement = _clip_block(block, available)
            used += len(replacement) - len(selected[index])
            selected[index] = replacement
            continue
        position = bisect_left(indexes, index)
        before = indexes[position - 1] if position else 0
        overhead = (2 if selected else 0) + gap(before, index)
        if position < len(indexes):
            after = indexes[position]
            overhead += gap(index, after) - gap(before, after)
        available = max_chars - used - overhead
        if len(block) <= available:
            selected[index] = block
            indexes.insert(position, index)
            used += overhead + len(block)
            continue
        if available > 0:
            selected[index] = _clip_block(block, available)
        break
    return render()


def _records(
    stream: BinaryIO,
    *,
    complete_only: bool = False,
    location: dict[str, Any] | None = None,
    checkpoint: dict[str, str] | None = None,
    digest: Any = None,
) -> Iterator[tuple[dict | None, str | None]]:
    line_number = 0
    position = stream.tell()
    while True:
        start = position
        raw = stream.readline(_MAX_LINE_BYTES + 1)
        if not raw:
            break
        position += len(raw)
        line_number += 1
        if location is not None:
            # Keep the observed prefix, but only format it when reporting an error.
            location["line_number"] = line_number
            location["line_prefix"] = raw[:200]
            location["byte_offset"] = start
        if len(raw) > _MAX_LINE_BYTES:
            # Only an oversized record needs a speculative hash: its first bytes
            # are consumed before we know whether the record has a newline.
            record_digest = digest.copy() if digest is not None else None
            if record_digest is not None:
                record_digest.update(raw)
            while raw and not raw.endswith(b"\n"):
                raw = stream.readline(_MAX_LINE_BYTES + 1)
                position += len(raw)
                if record_digest is not None:
                    record_digest.update(raw)
            if complete_only and not raw.endswith(b"\n"):
                stream.seek(start)
                yield None, _INCOMPLETE
                break
            digest = record_digest
            yield None, _OVERSIZED
            continue
        if complete_only and not raw.endswith(b"\n"):
            stream.seek(start)
            yield None, _INCOMPLETE
            break
        if digest is not None:
            digest.update(raw)
        if raw.isspace():
            continue
        try:
            # A compact object prefix excludes a BOM and UTF-16/32. Decode
            # it with the same surrogate policy as json.loads(bytes).
            text = raw.decode("utf-8", "surrogatepass") if raw.startswith(b'{"') else raw
            row = json.loads(text)
        except (ValueError, RecursionError) as exc:
            if not raw.endswith(b"\n"):
                yield None, _INCOMPLETE
                break
            raise TranscriptError(f"Invalid JSONL at transcript line {line_number}") from exc
        if not isinstance(row, dict):
            raise TranscriptError(f"Expected a Codex rollout object at line {line_number}")
        # The decoded object owns its data. Do not keep the raw and decoded
        # JSON buffers live while the caller renders or retains the record.
        del raw, text
        yield row, None
        del row
    if checkpoint is not None and digest is not None:
        checkpoint["sha256"] = digest.hexdigest()


def _strip_terminal_codes(text: str) -> str:
    """Drop escape sequences and the control characters evidence quotes may not contain."""
    # Plain text takes this path: substring searches scan it faster than the pattern does.
    if not any(code in text for code in _CONTROLS):
        return text
    return _TERMINAL_CODE.sub("", text)


def _text_content(value: object) -> str:
    if isinstance(value, str):
        return _strip_terminal_codes(value)
    if not isinstance(value, list):
        raise TranscriptError("Unsupported transcript content: expected text or content items")
    text = []
    for item in value:
        if not isinstance(item, dict):
            raise TranscriptError("Unsupported transcript content item")
        if item.get("type") in ("input_text", "output_text", "text"):
            if not isinstance(item.get("text"), str):
                raise TranscriptError("Transcript text item is missing its text field")
            text.append(item["text"])
    return _strip_terminal_codes("\n".join(text))


def _visible_frame(label: str, text: str, *, body_only: bool = False) -> str:
    # ASCII needs no UTF-8 validation or rendered frame when only the body is read.
    if body_only and label.isascii() and text.isascii():
        return text
    block = frame(label, text)
    try:
        block.encode("utf-8")
    except UnicodeEncodeError as error:
        raise TranscriptError("Transcript visible content contains invalid Unicode") from error
    return text if body_only else block


def _visible_item(payload: dict, *, body_only: bool = False) -> tuple[str, bool] | None:
    kind = payload.get("type")
    if kind == "message":
        role = payload.get("role")
        if role not in ("user", "assistant"):
            return None
        if payload.get("channel") == "analysis" or payload.get("phase") == "analysis":
            return None
        if "content" not in payload:
            raise TranscriptError("Transcript message is missing its content field")
        text = _text_content(payload["content"])
        label = role
        if role == "assistant" and (
            payload.get("phase") == "final_answer" or payload.get("channel") == "final"
        ):
            label = _FINAL_ASSISTANT
        return (_visible_frame(label, text, body_only=body_only), role == "user") if text else None
    if kind in {"function_call", "custom_tool_call"}:
        field = "arguments" if kind == "function_call" else "input"
        name = payload.get("name")
        if not isinstance(name, str) or field not in payload:
            raise TranscriptError("Transcript tool call is missing its name or input")
        text = _text_content(payload[field])
        call_id = payload.get("call_id", "unknown")
        return _visible_frame(f"tool call: {name}; id={call_id}", text, body_only=body_only), False
    if kind in {"function_call_output", "custom_tool_call_output"}:
        if "output" not in payload:
            raise TranscriptError("Transcript tool result is missing its output field")
        text = _text_content(payload["output"])
        call_id = payload.get("call_id", "unknown")
        return (
            (_visible_frame(f"tool result: id={call_id}", text, body_only=body_only), False)
            if text
            else None
        )
    return None


def _record_payload(row: dict) -> tuple[str, dict | None]:
    kind = row.get("type")
    if not isinstance(kind, str):
        raise TranscriptError("Unsupported transcript format; expected a Codex JSONL rollout")
    if kind not in _ROLLOUT_TYPES:
        return kind, None
    payload = row.get("payload")
    if not isinstance(payload, dict):
        raise TranscriptError("Transcript record is missing its payload object")
    if kind == "response_item" and not isinstance(payload.get("type"), str):
        raise TranscriptError("Transcript response_item is missing its payload type")
    return kind, payload


def _validate_reader(reader: str) -> None:
    if reader not in _READERS:
        raise ValueError(f"Unsupported transcript reader: {reader}")


def _verify_snapshot(
    path: Path,
    stream: BinaryIO,
    before: os.stat_result,
    cursor: int,
    expected_sha256: str,
    incomplete_tail: bool,
) -> None:
    import hashlib

    after = path.stat()
    identity = (before.st_dev, before.st_ino)
    if (after.st_dev, after.st_ino) != identity:
        raise TranscriptChanged("Transcript file was replaced; review restarted")
    if after.st_size > cursor and not incomplete_tail:
        raise TranscriptError("Transcript advanced during snapshot validation")
    # Same-size rewrites can share timestamps; validate the bytes unconditionally.
    stream.seek(0)
    digest = hashlib.sha256()
    remaining = cursor
    while remaining:
        chunk = stream.read(min(remaining, _MAX_LINE_BYTES))
        if not chunk:
            raise TranscriptChanged("Transcript was truncated; review restarted")
        digest.update(chunk)
        remaining -= len(chunk)
    if digest.hexdigest() != expected_sha256:
        raise TranscriptChanged("Transcript prefix changed; review restarted")
    current = path.stat()
    if (current.st_dev, current.st_ino) != identity:
        raise TranscriptChanged("Transcript file was replaced; review restarted")
    if (current.st_mtime_ns, current.st_ctime_ns, current.st_size) != (
        after.st_mtime_ns,
        after.st_ctime_ns,
        after.st_size,
    ):
        raise TranscriptError("Transcript changed during snapshot validation")


def _omp_text_content(value: object) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        raise TranscriptFormatError("Unsupported omp content: expected text or content items")
    text = []
    for item in value:
        if not isinstance(item, dict):
            raise TranscriptFormatError("Unsupported omp content item")
        if item.get("type") == "text":
            if not isinstance(item.get("text"), str):
                raise TranscriptFormatError("Omp text item is missing its text field")
            text.append(item["text"])
    return "\n".join(text)


def _omp_visible_frame(label: str, text: str) -> str:
    try:
        return _visible_frame(label, _strip_terminal_codes(text))
    except TranscriptError as error:
        raise TranscriptFormatError(str(error)) from error


def _omp_custom_message_visible(record: dict[str, Any]) -> bool:
    return record.get("display") is True and record.get("excludeFromContext") is not True


def _omp_custom_message_frame(record: dict[str, Any]) -> tuple[str, bool, bool] | None:
    if not _omp_custom_message_visible(record):
        return None
    if "content" not in record:
        raise TranscriptFormatError("Omp custom message is missing its content field")
    text = _omp_text_content(record["content"])
    if not text:
        return None
    custom_type = record.get("customType")
    if not isinstance(custom_type, str) or not custom_type:
        custom_type = "unknown"
    attribution = record.get("attribution")
    if not isinstance(attribution, str) or not attribution:
        attribution = "unknown"
    label = f"extension message: {custom_type}; attribution={attribution}"
    return _omp_visible_frame(label, text), False, False


def _omp_visible_frames(
    row: dict[str, Any], unknown: dict[str, int]
) -> list[tuple[str, bool, bool]]:
    kind = row.get("type")
    if not isinstance(kind, str):
        unknown["<missing>"] = unknown.get("<missing>", 0) + 1
        return []
    if kind in _OMP_SKIP_TYPES:
        return []
    if kind == "custom_message":
        item = _omp_custom_message_frame(row)
        return [item] if item is not None else []
    if kind != "message":
        unknown[kind] = unknown.get(kind, 0) + 1
        return []
    message = row.get("message")
    if not isinstance(message, dict):
        raise TranscriptFormatError("Omp message entry is missing its message object")
    role = message.get("role")
    if not isinstance(role, str) or not role:
        unknown["message:<missing>"] = unknown.get("message:<missing>", 0) + 1
        return []
    if role in _OMP_SKIP_ROLES:
        return []
    if role == "custom":
        item = _omp_custom_message_frame(message)
        return [item] if item is not None else []
    if role == "user":
        if "content" not in message:
            raise TranscriptFormatError("Omp user message is missing its content field")
        text = _omp_text_content(message["content"])
        if not text:
            return []
        if message.get("attribution") == "agent":
            return [(_omp_visible_frame("agent-injected", text), False, False)]
        return [(_omp_visible_frame("user", text), True, False)]
    if role == "assistant":
        if "content" not in message:
            raise TranscriptFormatError("Omp assistant message is missing its content field")
        content = message["content"]
        if isinstance(content, str):
            if not content:
                return []
            is_final = message.get("stopReason") == "stop"
            label = _FINAL_ASSISTANT if is_final else "assistant"
            return [(_omp_visible_frame(label, content), False, is_final)]
        if not isinstance(content, list):
            raise TranscriptFormatError("Unsupported omp assistant content")
        for item in content:
            if not isinstance(item, dict):
                raise TranscriptFormatError("Unsupported omp assistant content item")
        has_tool_call = any(item.get("type") == "toolCall" for item in content)
        is_final = message.get("stopReason") == "stop" and not has_tool_call
        assistant_label = _FINAL_ASSISTANT if is_final else "assistant"
        frames: list[tuple[str, bool, bool]] = []
        pending_text: list[str] = []

        def flush_text() -> None:
            if not pending_text:
                return
            joined = "\n".join(pending_text)
            pending_text.clear()
            if joined:
                frames.append((_omp_visible_frame(assistant_label, joined), False, is_final))

        for item in content:
            item_type = item.get("type")
            if item_type == "text":
                if not isinstance(item.get("text"), str):
                    raise TranscriptFormatError("Omp text item is missing its text field")
                pending_text.append(item["text"])
            elif item_type == "toolCall":
                flush_text()
                name = item.get("name")
                if not isinstance(name, str) or not name:
                    raise TranscriptFormatError("Omp toolCall is missing its name")
                call_id = item.get("id")
                if not isinstance(call_id, str) or not call_id:
                    call_id = "unknown"
                arguments = item.get("arguments", {})
                if isinstance(arguments, str):
                    args_text = arguments
                else:
                    args_text = json.dumps(arguments, ensure_ascii=False)
                frames.append(
                    (
                        _omp_visible_frame(f"tool call: {name}; id={call_id}", args_text),
                        False,
                        False,
                    )
                )
        flush_text()
        return frames
    if role == "toolResult":
        if "content" not in message:
            raise TranscriptFormatError("Omp toolResult is missing its content field")
        text = _omp_text_content(message["content"])
        if not text:
            return []
        call_id = message.get("toolCallId")
        if not isinstance(call_id, str) or not call_id:
            call_id = "unknown"
        return [(_omp_visible_frame(f"tool result: id={call_id}", text), False, False)]
    unknown[f"message:{role}"] = unknown.get(f"message:{role}", 0) + 1
    return []


def _omp_resolve_physical_leaf(
    all_entries: list[_OmpEntry],
    entries_by_id: dict[str, _OmpEntry],
    last_oversized: dict[str, Any] | None,
    location: dict[str, Any],
    *,
    since: int | None = None,
) -> str | None:
    # Omitted records have no parsed entry/parent/active-leaf identity. A
    # trailing one may be the actual physical leaf, so do not infer an older
    # one. During adoption an unchanged, pre-checkpoint sibling is irrelevant.
    if (
        last_oversized is not None
        and (since is None or last_oversized["byte_offset"] >= since)
        and (not all_entries or last_oversized["byte_offset"] > all_entries[-1].start)
    ):
        location.update(last_oversized)
        if since is not None:
            raise TranscriptAmbiguousLeaf(
                "Oversized omp record after reviewed leaf; review withdrawn"
            )
        raise TranscriptUnavailable("Cannot resolve omp leaf after an oversized record")
    if not all_entries:
        return None
    last = all_entries[-1]
    if "activeLeafId" in last.row:
        active = last.row["activeLeafId"]
        if active is None:
            return None
        if isinstance(active, str) and (active == last.entry_id or active in entries_by_id):
            return active
        if (
            isinstance(active, str)
            and last_oversized is not None
            and (since is None or last.start >= since)
        ):
            # The explicit pointer may identify an omitted entry; the ordinary
            # fallback cannot establish the selected branch in that case.
            location.update(last_oversized)
            if since is not None:
                raise TranscriptAmbiguousLeaf(
                    "Oversized omp record obscures active leaf; review withdrawn"
                )
            raise TranscriptUnavailable("Cannot resolve omp active leaf after an oversized record")
        for entry in reversed(all_entries):
            candidate = entry.row.get("activeLeafId", entry.entry_id)
            if candidate == entry.entry_id:
                return entry.entry_id
        return None
    return last.entry_id


def _omp_walk_chain(
    entries_by_id: dict[str, _OmpEntry],
    target_id: str,
    location: dict[str, Any],
) -> tuple[list[_OmpEntry], str]:
    if target_id not in entries_by_id:
        raise TranscriptUnavailable(f"Leaf entry {target_id!r} not found in omp session")
    chain: list[_OmpEntry] = []
    seen: set[str] = set()
    current = entries_by_id[target_id]
    while True:
        if current.entry_id in seen:
            location["byte_offset"] = current.start
            location["line_number"] = current.line_number
            location["line_prefix"] = current.line_prefix
            raise TranscriptFormatError(f"Parent cycle detected at entry {current.entry_id!r}")
        seen.add(current.entry_id)
        chain.append(current)
        parent_id = current.row.get("parentId")
        if parent_id is None:
            break
        if not isinstance(parent_id, str) or not parent_id:
            location["byte_offset"] = current.start
            location["line_number"] = current.line_number
            location["line_prefix"] = current.line_prefix
            raise TranscriptFormatError(f"Invalid parentId on entry {current.entry_id!r}")
        if parent_id not in entries_by_id:
            location["byte_offset"] = current.start
            location["line_number"] = current.line_number
            location["line_prefix"] = current.line_prefix
            raise TranscriptFormatError(
                f"Missing ancestor {parent_id!r} referenced by {current.entry_id!r}"
            )
        current = entries_by_id[parent_id]
    chain.reverse()
    boundary_index = -1
    boundary_id = ""
    for index, entry in enumerate(chain):
        if entry.row.get("type") == "reset_boundary":
            boundary_index = index
            boundary_id = entry.entry_id
    return chain[boundary_index + 1 :], boundary_id


def _omp_discard_invisible_content(row: dict[str, Any]) -> None:
    # Retain every non-object item for the active-chain reader to reject.
    # Unknown block types are ignored there; they can carry large thinking
    # traces or image data that do not need to live in the branch index.
    kind = row.get("type")
    if kind == "custom_message":
        message = row
        role = "custom"
        visible_types = ("text",)
    elif kind == "message":
        message = row.get("message")
        if not isinstance(message, dict):
            return
        role = message.get("role")
        if isinstance(role, str) and role in _OMP_SKIP_ROLES:
            # These messages never produce evidence frames. In particular,
            # manual execution output and file mentions can be large. Keep
            # the role for the reader and the outer row for branch identity.
            row["message"] = {"role": role}
            return
        if role == "assistant":
            visible_types = ("text", "toolCall")
        elif role in ("user", "custom", "toolResult"):
            visible_types = ("text",)
        else:
            return
    else:
        return
    # Tool/extension details can contain a second structured representation
    # of the result, but visible frames never use this metadata. Keep the
    # original bytes in the checkpoint hash, not the in-memory branch index.
    message.pop("details", None)
    if role == "custom" and not _omp_custom_message_visible(message):
        # Hidden custom content cannot produce a frame or a content error.
        # Keep the visibility flags and branch identity intact.
        message.pop("content", None)
        return
    content = message.get("content")
    if isinstance(content, list):
        message["content"] = [
            item
            for item in content
            if not isinstance(item, dict) or item.get("type") in visible_types
        ]


def _omp_parse_stream(
    stream: BinaryIO,
    *,
    complete_only: bool,
    location: dict[str, Any],
    checkpoint: dict[str, str] | None = None,
) -> tuple[list[_OmpEntry], dict[str, _OmpEntry], bool, dict[str, Any] | None]:
    digest = None
    if checkpoint is not None:
        import hashlib

        digest = hashlib.sha256()
    header_rows: list[tuple[dict[str, Any], int, int, bytes | str | None]] = []
    header_count = 1
    all_entries: list[_OmpEntry] = []
    entries_by_id: dict[str, _OmpEntry] = {}
    duplicate: _OmpEntry | None = None
    incomplete_tail = False
    last_oversized: dict[str, Any] | None = None
    try:
        for row, marker in _records(
            stream,
            complete_only=complete_only,
            location=location,
            checkpoint=checkpoint,
            digest=digest,
        ):
            if row is None:
                if marker == _INCOMPLETE:
                    incomplete_tail = True
                else:
                    last_oversized = location.copy()
                continue
            start = location["byte_offset"]
            line_number = location["line_number"]
            line_prefix = location["line_prefix"]
            if len(header_rows) < header_count:
                header_rows.append((row, start, line_number, line_prefix))
                if len(header_rows) == 1 and row.get("type") == "title":
                    header_count = 2
                continue
            entry_id = row.get("id")
            if isinstance(entry_id, str) and entry_id:
                # Known invisible entries still participate in physical leaf
                # selection and parent/reset validation. Their other payload
                # fields are never inspected by the visible frame reader.
                kind = row.get("type")
                if isinstance(kind, str) and kind in _OMP_SKIP_TYPES:
                    row = {
                        key: row[key] for key in ("type", "parentId", "activeLeafId") if key in row
                    }
                else:
                    _omp_discard_invisible_content(row)
                entry = _OmpEntry(row, entry_id, start, line_number, line_prefix)
                if entry_id in entries_by_id:
                    # Defer the first duplicate until the JSONL reader has
                    # finished and the header has been validated, as before.
                    if duplicate is None:
                        duplicate = entry
                    continue
                all_entries.append(entry)
                entries_by_id[entry_id] = entry
    except TranscriptError as error:
        if isinstance(error, (TranscriptChanged, TranscriptUnavailable, TranscriptFormatError)):
            raise
        raise TranscriptFormatError(str(error), diagnostics=error.diagnostics) from error
    if not header_rows:
        raise TranscriptFormatError(
            "Empty or unsupported transcript; expected an omp JSONL session"
        )
    first_row, first_start, first_line, first_prefix = header_rows[0]
    first_type = first_row.get("type")
    if first_type == "title":
        if len(header_rows) < 2:
            location["byte_offset"] = first_start
            location["line_number"] = first_line
            location["line_prefix"] = first_prefix
            raise TranscriptFormatError("Omp session is missing its header after title slot")
        header_row, header_start, header_line, header_prefix = header_rows[1]
        if header_row.get("type") != "session":
            location["byte_offset"] = header_start
            location["line_number"] = header_line
            location["line_prefix"] = header_prefix
            raise TranscriptFormatError("Expected an omp session header after title slot")
        header_id = header_row.get("id")
        if not isinstance(header_id, str) or not header_id:
            location["byte_offset"] = header_start
            location["line_number"] = header_line
            location["line_prefix"] = header_prefix
            raise TranscriptFormatError("Omp session header is missing its id")
    elif first_type == "session":
        header_id = first_row.get("id")
        if not isinstance(header_id, str) or not header_id:
            location["byte_offset"] = first_start
            location["line_number"] = first_line
            location["line_prefix"] = first_prefix
            raise TranscriptFormatError("Omp session header is missing its id")
    else:
        location["byte_offset"] = first_start
        location["line_number"] = first_line
        location["line_prefix"] = first_prefix
        raise TranscriptFormatError("Unsupported transcript format; expected an omp JSONL session")
    if duplicate is not None:
        location.update(
            byte_offset=duplicate.start,
            line_number=duplicate.line_number,
            line_prefix=duplicate.line_prefix,
        )
        raise TranscriptDuplicateEntry(f"Duplicate omp entry id {duplicate.entry_id!r}")
    return all_entries, entries_by_id, incomplete_tail, last_oversized


def _read_omp(
    path: Path,
    max_chars: int,
    *,
    offset: int = 0,
    complete_only: bool = False,
    unknown_types: dict[str, int] | None = None,
    checkpoint: dict[str, str] | None = None,
    expected_checkpoint: dict[str, str] | None = None,
    leaf_id: str | None = None,
    adopt_advanced_leaf: bool = False,
) -> tuple[str, int]:
    import hashlib

    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 256:
        raise ValueError("max_chars must be an integer of at least 256")
    if expected_checkpoint is not None and checkpoint is None:
        checkpoint = {}
    recent: deque[tuple[int, str]] = deque()
    total = 0
    users: deque[tuple[int, str]] = deque(maxlen=3)
    finals: deque[tuple[int, str]] = deque(maxlen=2)
    omitted = False
    sequence = 0
    location = _location(path)
    unknown: dict[str, int] = {}
    try:
        try:
            with _stream(path, location) as stream:
                before = os.fstat(stream.fileno())
                if expected_checkpoint is not None:
                    expected_leaf = expected_checkpoint.get("leaf_id")
                    expected_boundary = expected_checkpoint.get("boundary_id")
                    if (
                        not expected_checkpoint.get("sha256")
                        or not isinstance(expected_leaf, str)
                        or not expected_leaf
                        or not isinstance(expected_boundary, str)
                    ):
                        raise TranscriptChanged(
                            "Transcript checkpoint is unavailable; review restarted"
                        )
                    if expected_checkpoint.get("path") != str(path.resolve()):
                        raise TranscriptChanged("Transcript path changed; review restarted")
                    prefix_digest = hashlib.sha256()
                    remaining = offset
                    while remaining:
                        chunk = stream.read(min(remaining, _MAX_LINE_BYTES))
                        if not chunk:
                            raise TranscriptChanged("Transcript was truncated; review restarted")
                        prefix_digest.update(chunk)
                        remaining -= len(chunk)
                    if prefix_digest.hexdigest() != expected_checkpoint["sha256"]:
                        raise TranscriptChanged("Transcript prefix changed; review restarted")
                    stream.seek(0)
                record_checkpoint: dict[str, str] | None = {} if checkpoint is not None else None
                all_entries, entries_by_id, incomplete_tail, last_oversized = _omp_parse_stream(
                    stream,
                    complete_only=complete_only,
                    location=location,
                    checkpoint=record_checkpoint,
                )
                cursor = stream.tell()
                if expected_checkpoint is not None:
                    expected_leaf = expected_checkpoint["leaf_id"]
                    expected_boundary = expected_checkpoint["boundary_id"]
                    base_leaf = (
                        leaf_id
                        if leaf_id is not None
                        else _omp_resolve_physical_leaf(
                            all_entries, entries_by_id, last_oversized, location
                        )
                    )
                    if base_leaf is None:
                        raise TranscriptChanged("Transcript branch cleared; review restarted")
                    active_chain, boundary_id = _omp_walk_chain(entries_by_id, base_leaf, location)
                    if boundary_id != expected_boundary or (
                        expected_leaf != boundary_id
                        and not any(entry.entry_id == expected_leaf for entry in active_chain)
                    ):
                        raise TranscriptChanged(
                            "Transcript branch or boundary changed; review restarted"
                        )
                    target_leaf = base_leaf
                    if adopt_advanced_leaf:
                        phys_leaf = _omp_resolve_physical_leaf(
                            all_entries, entries_by_id, last_oversized, location, since=offset
                        )
                        # The physical record, not the selected entry, establishes
                        # when a branch became active. Late off-branch usage may
                        # name an older entry via activeLeafId.
                        latest = all_entries[-1] if all_entries else None
                        fresh_selection = latest is not None and latest.start >= offset
                        if fresh_selection and latest is not None and "activeLeafId" in latest.row:
                            selected = latest.row["activeLeafId"]
                            if selected is not None and (
                                not isinstance(selected, str) or selected not in entries_by_id
                            ):
                                raise TranscriptAmbiguousLeaf(
                                    "Cannot resolve new omp active leaf; review withdrawn"
                                )
                        if phys_leaf is None:
                            if fresh_selection:
                                raise TranscriptAmbiguousLeaf(
                                    "Omp active branch cleared; review withdrawn"
                                )
                            raise TranscriptChanged("Transcript branch cleared; review restarted")
                        if phys_leaf != base_leaf and fresh_selection:
                            phys_chain, phys_boundary = _omp_walk_chain(
                                entries_by_id, phys_leaf, location
                            )
                            if phys_boundary != expected_boundary or (
                                base_leaf != phys_boundary
                                and not any(entry.entry_id == base_leaf for entry in phys_chain)
                            ):
                                # Restarting from the still-supplied older leaf
                                # would hash the selection without reviewing it.
                                raise TranscriptAmbiguousLeaf(
                                    "Omp active branch or boundary changed; review withdrawn"
                                )
                            target_leaf = phys_leaf
                            active_chain = phys_chain
                            boundary_id = phys_boundary
                    if expected_leaf == boundary_id:
                        selected_entries = active_chain
                    else:
                        position = next(
                            index
                            for index, entry in enumerate(active_chain)
                            if entry.entry_id == expected_leaf
                        )
                        selected_entries = active_chain[position + 1 :]
                else:
                    resolved = (
                        leaf_id
                        if leaf_id is not None
                        else _omp_resolve_physical_leaf(
                            all_entries, entries_by_id, last_oversized, location
                        )
                    )
                    if resolved is None:
                        target_leaf = ""
                        boundary_id = ""
                        selected_entries = []
                    else:
                        target_leaf = resolved
                        active_chain, boundary_id = _omp_walk_chain(
                            entries_by_id, resolved, location
                        )
                        selected_entries = (
                            [entry for entry in active_chain if entry.start >= offset]
                            if offset > 0
                            else active_chain
                        )
                for entry in selected_entries:
                    location["byte_offset"] = entry.start
                    location["line_number"] = entry.line_number
                    location["line_prefix"] = entry.line_prefix
                    for block, user, final in _omp_visible_frames(entry.row, unknown):
                        sequence += 1
                        if user:
                            users.append((sequence, _clip_block(block, max_chars // 3)))
                        if final:
                            finals.append((sequence, _clip_block(block, max_chars // 4)))
                        block = _clip_block(block, max_chars)
                        total += len(block) + (2 if recent else 0)
                        recent.append((sequence, block))
                        while total > max_chars and len(recent) > 1:
                            _, removed = recent.popleft()
                            total -= len(removed) + 2
                            omitted = True
                if incomplete_tail:
                    sequence += 1
                    block = _clip_block(_INCOMPLETE, max_chars)
                    total += len(block) + (2 if recent else 0)
                    recent.append((sequence, block))
                    while total > max_chars and len(recent) > 1:
                        _, removed = recent.popleft()
                        total -= len(removed) + 2
                        omitted = True
                if checkpoint is not None:
                    # _records may replace its digest while consuming an oversized
                    # line. Its checkpoint describes exactly the complete prefix.
                    assert record_checkpoint is not None
                    sha256 = record_checkpoint["sha256"]
                    checkpoint.update(
                        path=str(path.resolve()),
                        sha256=sha256,
                        leaf_id=target_leaf,
                        boundary_id=boundary_id,
                    )
                    _verify_snapshot(path, stream, before, cursor, sha256, incomplete_tail)
        except TranscriptError as error:
            if not isinstance(
                error, (TranscriptChanged, TranscriptUnavailable, TranscriptFormatError)
            ) and isinstance(error.__cause__, OSError):
                raise TranscriptUnavailable(
                    str(error), diagnostics=error.diagnostics
                ) from error.__cause__
            raise
    except TranscriptError as exc:
        _format_line_prefix(location)
        exc.diagnostics = location
        raise
    if unknown_types is not None:
        unknown_types.update(unknown)
    if not omitted:
        return "\n\n".join(block for _, block in recent), cursor
    return _recent_excerpt(recent, users, finals, max_chars), cursor


def _read(
    path: Path,
    max_chars: int,
    *,
    offset: int = 0,
    complete_only: bool = False,
    unknown_types: dict[str, int] | None = None,
    checkpoint: dict[str, str] | None = None,
    expected_checkpoint: dict[str, str] | None = None,
) -> tuple[str, int]:
    """Return visible text, retaining recent user messages and recent work.

    A metadata-only rollout is valid empty history. Missing files, empty files,
    malformed completed records, and unsupported formats raise TranscriptError.
    An incomplete trailing record is tolerated while Codex appends to its rollout.
    """
    import hashlib

    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 256:
        raise ValueError("max_chars must be an integer of at least 256")
    if expected_checkpoint is not None and checkpoint is None:
        checkpoint = {}
    recent: deque[tuple[int, str]] = deque()
    total = 0
    users: deque[tuple[int, str]] = deque(maxlen=3)
    finals: deque[tuple[int, str]] = deque(maxlen=2)
    omitted = False
    recognized = offset > 0
    sequence = 0
    incomplete_tail = False
    location = _location(path)
    unknown: dict[str, int] = {}
    try:
        with _stream(path, location) as stream:
            before = os.fstat(stream.fileno())
            digest = hashlib.sha256()
            if expected_checkpoint is not None:
                if not expected_checkpoint.get("sha256"):
                    raise TranscriptChanged(
                        "Transcript checkpoint is unavailable; review restarted"
                    )
                if expected_checkpoint.get("path") != str(path.resolve()):
                    raise TranscriptChanged("Transcript path changed; review restarted")
            if offset and (checkpoint is not None or expected_checkpoint is not None):
                remaining = offset
                while remaining:
                    chunk = stream.read(min(remaining, _MAX_LINE_BYTES))
                    if not chunk:
                        raise TranscriptChanged("Transcript was truncated; review restarted")
                    digest.update(chunk)
                    remaining -= len(chunk)
            if (
                expected_checkpoint is not None
                and digest.hexdigest() != expected_checkpoint["sha256"]
            ):
                raise TranscriptChanged("Transcript prefix changed; review restarted")
            if checkpoint is not None:
                checkpoint.update(path=str(path.resolve()), sha256=digest.hexdigest())
            stream.seek(offset)
            for row, marker in _records(
                stream,
                complete_only=complete_only,
                location=location,
                checkpoint=checkpoint,
                digest=digest if checkpoint is not None else None,
            ):
                user = False
                final = False
                if row is None:
                    incomplete_tail = marker == _INCOMPLETE
                    block = marker or ""
                else:
                    kind, payload = _record_payload(row)
                    if payload is None:
                        unknown[kind] = unknown.get(kind, 0) + 1
                        continue
                    recognized = True
                    if kind != "response_item":
                        continue
                    visible = _visible_item(payload)
                    if visible is None:
                        continue
                    block, user = visible
                    final = (
                        payload.get("type") == "message"
                        and payload.get("role") == "assistant"
                        and (
                            payload.get("phase") == "final_answer"
                            or payload.get("channel") == "final"
                        )
                    )
                sequence += 1
                if user:
                    users.append((sequence, _clip_block(block, max_chars // 3)))
                if final:
                    finals.append((sequence, _clip_block(block, max_chars // 4)))
                block = _clip_block(block, max_chars)
                total += len(block) + (2 if recent else 0)
                recent.append((sequence, block))
                while total > max_chars and len(recent) > 1:
                    _, removed = recent.popleft()
                    total -= len(removed) + 2
                    omitted = True
            cursor = stream.tell()
            if checkpoint is not None:
                _verify_snapshot(
                    path, stream, before, cursor, checkpoint["sha256"], incomplete_tail
                )
        if not recognized:
            raise TranscriptError("Empty or unsupported transcript; expected a Codex JSONL rollout")
    except TranscriptError as exc:
        _format_line_prefix(location)
        exc.diagnostics = location
        raise
    if unknown_types is not None:
        unknown_types.update(unknown)
    if not omitted:
        return "\n\n".join(block for _, block in recent), cursor
    return _recent_excerpt(recent, users, finals, max_chars), cursor


def read_transcript(
    path: Path,
    max_chars: int = 60_000,
    *,
    reader: str = "codex",
    leaf_id: str | None = None,
) -> str:
    _validate_reader(reader)
    if reader == "omp":
        return _read_omp(path, max_chars, leaf_id=leaf_id)[0]
    return _read(path, max_chars)[0]


def read_snapshot(
    path: Path,
    max_chars: int = 60_000,
    *,
    unknown_types: dict[str, int] | None = None,
    checkpoint: dict[str, str] | None = None,
    reader: str = "codex",
    leaf_id: str | None = None,
) -> tuple[str, int]:
    """Return visible complete JSONL records and the byte cursor after them."""
    _validate_reader(reader)
    if reader == "omp":
        return _read_omp(
            path,
            max_chars,
            complete_only=True,
            unknown_types=unknown_types,
            checkpoint=checkpoint,
            leaf_id=leaf_id,
        )
    return _read(
        path, max_chars, complete_only=True, unknown_types=unknown_types, checkpoint=checkpoint
    )


def read_since(
    path: Path,
    offset: int,
    max_chars: int = 60_000,
    *,
    reader: str = "codex",
    leaf_id: str | None = None,
) -> str:
    return read_since_snapshot(path, offset, max_chars, reader=reader, leaf_id=leaf_id)[0]


def read_since_snapshot(
    path: Path,
    offset: int,
    max_chars: int = 60_000,
    *,
    expected_checkpoint: dict[str, str] | None = None,
    checkpoint: dict[str, str] | None = None,
    reader: str = "codex",
    leaf_id: str | None = None,
    adopt_advanced_leaf: bool = False,
) -> tuple[str, int]:
    _validate_reader(reader)
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be a nonnegative integer")
    try:
        if path.stat().st_size < offset:
            if expected_checkpoint is not None:
                raise TranscriptChanged("Transcript was truncated; review restarted")
            return "[Transcript was truncated; subsequent context is unavailable]", offset
    except OSError as exc:
        error_cls = TranscriptUnavailable if reader == "omp" else TranscriptError
        raise error_cls(f"Cannot read transcript: {exc.strerror or type(exc).__name__}") from exc
    if reader == "omp":
        return _read_omp(
            path,
            max_chars,
            offset=offset,
            complete_only=True,
            checkpoint=checkpoint,
            expected_checkpoint=expected_checkpoint,
            leaf_id=leaf_id,
            adopt_advanced_leaf=adopt_advanced_leaf,
        )
    return _read(
        path,
        max_chars,
        offset=offset,
        complete_only=True,
        checkpoint=checkpoint,
        expected_checkpoint=expected_checkpoint,
    )


def last_assistant_message(path: Path, *, reader: str = "codex", leaf_id: str | None = None) -> str:
    _validate_reader(reader)
    latest = ""
    location = _location(path)
    if reader == "omp":
        try:
            with _stream(path, location) as stream:
                all_entries, entries_by_id, _, last_oversized = _omp_parse_stream(
                    stream, complete_only=True, location=location
                )
                resolved = (
                    leaf_id
                    if leaf_id is not None
                    else _omp_resolve_physical_leaf(
                        all_entries, entries_by_id, last_oversized, location
                    )
                )
                if resolved is not None:
                    active_chain, _ = _omp_walk_chain(entries_by_id, resolved, location)
                    unknown: dict[str, int] = {}
                    for entry in active_chain:
                        location["byte_offset"] = entry.start
                        location["line_number"] = entry.line_number
                        location["line_prefix"] = entry.line_prefix
                        for block, _, _ in _omp_visible_frames(entry.row, unknown):
                            label, body = next(source_blocks(block))
                            if label in {"assistant", _FINAL_ASSISTANT}:
                                latest = body
        except TranscriptError as error:
            if not isinstance(
                error, (TranscriptChanged, TranscriptUnavailable, TranscriptFormatError)
            ) and isinstance(error.__cause__, OSError):
                raise TranscriptUnavailable(
                    str(error), diagnostics=error.diagnostics
                ) from error.__cause__
            raise
        return latest
    recognized = False
    last_oversized: dict[str, Any] | None = None
    # _stream turns an OSError raised inside this block into TranscriptError with diagnostics.
    with _stream(path, location) as stream:
        for row, marker in _records(stream, complete_only=True, location=location):
            if row is None:
                if marker == _OVERSIZED:
                    last_oversized = location.copy()
                continue
            kind, payload = _record_payload(row)
            if payload is None:
                continue
            recognized = True
            if kind != "response_item":
                continue
            # Tool output cannot change the latest assistant message. A string
            # containing only ASCII is valid even if it contains terminal codes;
            # with an ASCII call ID it cannot fail visible-frame validation.
            # Keep the ordinary reader for malformed or non-ASCII values.
            if payload.get("type") in ("function_call_output", "custom_tool_call_output"):
                if (
                    isinstance(payload.get("output"), str)
                    and payload["output"].isascii()
                    and isinstance(payload.get("call_id", "unknown"), str)
                    and payload.get("call_id", "unknown").isascii()
                ):
                    continue
            visible = _visible_item(payload, body_only=True)
            if visible and payload.get("type") == "message" and payload.get("role") == "assistant":
                latest = visible[0]
                last_oversized = None
        # An omitted record could have been a later assistant question. Do not
        # let a stale reply make a bare numeric note action look unambiguous.
        if last_oversized is not None:
            location.update(last_oversized)
            raise TranscriptUnavailable(
                "Cannot identify latest assistant after an oversized record"
            )
        if not recognized:
            raise TranscriptError("Empty or unsupported transcript; expected a Codex JSONL rollout")
    return latest
