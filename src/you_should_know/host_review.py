from __future__ import annotations

import json
import math
import re
import signal
import threading
from collections.abc import Callable
from pathlib import Path
from types import FrameType
from typing import Any, TextIO

from .backend import MAX_RESULT_BYTES, BackendError, ReviewResponse, _failure

MAX_LINE_BYTES = 1_048_576
MAX_CONTEXT_FACTOR = 16

_REPLY_CATEGORIES = frozenset(
    {
        "unavailable",
        "tools_unsupported",
        "context_limit",
        "model_changed",
        "aborted",
        "timeout",
        "incomplete",
        "backoff",
        "error",
    }
)
_USAGE_KEYS = frozenset({"input_tokens", "cached_input_tokens", "output_tokens"})
_OPEN_FENCE = re.compile(r"```(?:json)?[ \t]*")
_CLOSE_FENCE = re.compile(r"```[ \t]*")


class ReviewerBackoff(RuntimeError):
    """Raised when the host's live session model is currently in rate-limit backoff."""

    def __init__(
        self, model: str | None, retry_at: float, *, usage: dict[str, int] | None = None
    ) -> None:
        super().__init__("reviewer rate limit backoff")
        self.model = model
        self.retry_at = retry_at
        self.usage = dict(usage or {})


class HostBackendError(BackendError):
    """BackendError carrying the host reply's reported model identity."""

    def __init__(
        self,
        message: str,
        *,
        usage: dict[str, int] | None = None,
        diagnostics: dict[str, Any] | None = None,
        process_started: bool = True,
        model: str | None = None,
    ) -> None:
        super().__init__(
            message,
            usage=usage,
            diagnostics=diagnostics,
            process_started=process_started,
        )
        self.model = model


class HostReviewResponse(ReviewResponse):
    def __init__(self, response: dict[str, Any], usage: dict[str, int], *, model: str) -> None:
        super().__init__(response, usage)
        self.model = model


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _reject_constant(token: str) -> Any:
    raise ValueError(f"Unsupported JSON constant: {token}")


def _loads_strict(text: str) -> Any:
    return json.loads(
        text,
        object_pairs_hook=_no_duplicate_keys,
        parse_constant=_reject_constant,
    )


def _protocol_error(message: str, *, usage: dict[str, int] | None = None) -> HostBackendError:
    return HostBackendError(
        f"Host review protocol error: {message}",
        usage=usage,
        diagnostics={"category": "host_protocol"},
    )


def _validate_usage(raw: object) -> dict[str, int]:
    if not isinstance(raw, dict):
        raise _protocol_error("usage must be a JSON object")
    usage: dict[str, int] = {}
    for key, value in raw.items():
        if key not in _USAGE_KEYS or type(value) is not int or value < 0:
            raise _protocol_error(f"invalid usage field {key!r}")
        usage[key] = value
    return usage


def parse_reply_text(
    reply_text: str,
    *,
    usage: dict[str, int] | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    def malformed(message: str) -> HostBackendError:
        return HostBackendError(
            message,
            usage=usage,
            diagnostics={"category": "malformed_reply"},
            model=model,
        )

    try:
        encoded_len = len(reply_text.encode("utf-8"))
    except UnicodeError as exc:
        raise malformed("Host reviewer reply contains invalid Unicode") from exc
    if encoded_len > MAX_RESULT_BYTES:
        raise malformed("Host reviewer reply exceeded its size limit")
    text = reply_text.strip()
    if not text:
        raise malformed("Host reviewer returned an empty reply")
    if text.startswith("```"):
        lines = text.split("\n")
        if (
            len(lines) < 3
            or not _OPEN_FENCE.fullmatch(lines[0].rstrip("\r"))
            or not _CLOSE_FENCE.fullmatch(lines[-1].rstrip("\r"))
        ):
            raise malformed("Host reviewer returned a malformed code fence")
        text = "\n".join(lines[1:-1]).strip()
        if not text:
            raise malformed("Host reviewer returned an empty code fence")
    try:
        parsed = _loads_strict(text)
    except (ValueError, RecursionError) as exc:
        raise malformed("Host reviewer returned malformed JSON") from exc
    if not isinstance(parsed, dict):
        raise malformed("Host reviewer reply must be a JSON object")
    return parsed


def encode_request(request: dict[str, Any]) -> str:
    return json.dumps(request, ensure_ascii=False, separators=(",", ":")) + "\n"


_ERROR_SPECS: dict[str, tuple[str, str, bool | None]] = {
    "unavailable": ("host_unavailable", "Host reviewer is unavailable", False),
    "tools_unsupported": (
        "tools_unsupported",
        "Active model does not support tools: false for ephemeral turns",
        False,
    ),
    "context_limit": (
        "context_limit",
        "Host review exceeds the configured context limit; reduce max_context_chars",
        False,
    ),
    "model_changed": ("model_changed", "Active model changed during ephemeral turn", None),
    "aborted": ("aborted", "Host review was aborted", False),
    "timeout": ("timeout", "Host review timed out", True),
    "incomplete": ("incomplete", "Host review ended before completion", True),
}


def decode_reply(line: str, expected_id: int) -> HostReviewResponse:
    try:
        msg = _loads_strict(line)
    except (ValueError, RecursionError) as exc:
        raise _protocol_error("invalid reply JSON") from exc
    if not isinstance(msg, dict):
        raise _protocol_error("reply must be a JSON object")
    if msg.get("ysk") != "review_reply":
        raise _protocol_error("invalid reply envelope")
    if type(msg.get("id")) is not int or msg["id"] != expected_id:
        raise _protocol_error("reply id mismatch")
    ok = msg.get("ok")
    if type(ok) is not bool:
        raise _protocol_error("missing or invalid ok flag")
    if "usage" not in msg:
        raise _protocol_error("missing usage field")
    usage = _validate_usage(msg["usage"])
    if "model" not in msg:
        raise _protocol_error("missing model field", usage=usage)
    raw_model = msg["model"]
    valid_model = isinstance(raw_model, str) and bool(raw_model.strip()) and len(raw_model) <= 200
    if ok:
        if not valid_model:
            raise _protocol_error("missing or invalid reply model", usage=usage)
        reply_text = msg.get("reply_text")
        if type(reply_text) is not str:
            raise _protocol_error("missing or invalid reply_text", usage=usage)
        assert isinstance(raw_model, str)
        parsed = parse_reply_text(reply_text, usage=usage, model=raw_model)
        return HostReviewResponse(parsed, usage, model=raw_model)

    if raw_model is not None and not valid_model:
        raise _protocol_error("invalid reply model", usage=usage)
    category = msg.get("category")
    if not isinstance(category, str) or category not in _REPLY_CATEGORIES:
        raise _protocol_error("unknown failure category", usage=usage)
    if category == "backoff":
        retry_at = msg.get("retry_at")
        if not valid_model:
            raise _protocol_error("backoff reply requires model", usage=usage)
        if type(retry_at) not in (int, float) or not math.isfinite(retry_at) or retry_at <= 0:
            raise _protocol_error("backoff reply requires positive finite retry_at", usage=usage)
        assert isinstance(raw_model, str)
        raise ReviewerBackoff(raw_model, float(retry_at), usage=usage)

    raw_message = msg.get("message")
    if type(raw_message) is not str:
        raise _protocol_error("missing or invalid error message", usage=usage)
    detail = raw_message[:500]
    spec = _ERROR_SPECS.get(category)
    if spec is not None:
        mapped_cat, default_msg, started = spec
        message = default_msg if category == "context_limit" else (detail or default_msg)
        raise HostBackendError(
            message,
            usage=usage,
            diagnostics={"category": mapped_cat},
            # A refusal on a later side-turn retry may follow reported usage.
            process_started=bool(usage) or started is True,
            model=raw_model,
        )
    failure = _failure({"message": detail})
    raise HostBackendError(
        str(failure),
        usage=usage,
        diagnostics=failure.diagnostics,
        process_started=True,
        model=raw_model,
    )


def format_host_prompt(prompt: str, schema_path: Path) -> tuple[str, str]:
    try:
        schema = schema_path.resolve(strict=True)
        schema_text = json.dumps(
            json.loads(schema.read_text(encoding="utf-8")),
            separators=(",", ":"),
            ensure_ascii=False,
        )
    except (OSError, ValueError) as exc:
        raise HostBackendError("Review schema is unavailable", process_started=False) from exc
    kind = "confirmation" if schema.name == "confirmation.schema.json" else "finding"
    full_prompt = (
        f"{prompt}\n\nResponse format (JSON Schema):\n{schema_text}\n"
        "Reply with exactly one JSON object matching this schema and nothing else.\n"
    )
    return kind, full_prompt


def _abort_on_sigterm(_signum: int, _frame: FrameType | None) -> None:
    raise HostBackendError(
        "Host review aborted by signal",
        diagnostics={"category": "aborted", "stage": "waiting_reply"},
        process_started=False,
    )


class HostReviewChannel:
    def __init__(self, stdin: TextIO, stdout: TextIO) -> None:
        self._stdin = stdin
        self._stdout = stdout

    def exchange(self, request: dict[str, Any]) -> str:
        encoded = encode_request(request)
        previous_sigterm = None
        if threading.current_thread() is threading.main_thread():
            previous_sigterm = signal.signal(signal.SIGTERM, _abort_on_sigterm)
        try:
            try:
                self._stdout.write(encoded)
                self._stdout.flush()
            except OSError as exc:
                raise HostBackendError(
                    "Host closed the review channel",
                    diagnostics={"category": "host_unavailable", "stage": "writing_request"},
                    process_started=False,
                ) from exc
            try:
                raw = self._stdin.readline(MAX_LINE_BYTES + 1)
                encoded_len = len(raw.encode("utf-8"))
            except UnicodeError as exc:
                raise HostBackendError(
                    "Host review protocol error: reply is not valid UTF-8",
                    diagnostics={"category": "host_protocol", "stage": "reading_reply"},
                ) from exc
            except OSError as exc:
                raise HostBackendError(
                    "Host closed the review channel",
                    diagnostics={"category": "host_unavailable", "stage": "waiting_reply"},
                    process_started=False,
                ) from exc
            if not raw:
                raise HostBackendError(
                    "Host closed the review channel before replying",
                    diagnostics={"category": "host_unavailable", "stage": "waiting_reply"},
                    process_started=False,
                )
            if encoded_len > MAX_LINE_BYTES:
                raise HostBackendError(
                    "Host review protocol error: reply exceeded 1 MiB line limit",
                    diagnostics={"category": "host_protocol", "stage": "reading_reply"},
                )
            return raw
        finally:
            if previous_sigterm is not None:
                signal.signal(signal.SIGTERM, previous_sigterm)


class HostReviewer:
    def __init__(
        self,
        channel: HostReviewChannel,
        *,
        max_context_bytes: int,
        backoff_provider: Callable[[], dict[str, float]] | None = None,
    ) -> None:
        self._channel = channel
        self._max_context_bytes = max_context_bytes
        self._backoff_provider = backoff_provider
        self._next_id = 0

    def __call__(
        self,
        prompt: str,
        schema_path: Path,
        *,
        model: str | None = None,
        timeout: float = 60.0,
    ) -> HostReviewResponse:
        if not math.isfinite(timeout) or timeout <= 0:
            raise HostBackendError(
                "Review timeout must be positive and finite",
                diagnostics={"category": "timeout"},
                process_started=False,
            )
        if not prompt:
            raise HostBackendError(
                "Review prompt is empty",
                diagnostics={"category": "host_protocol"},
                process_started=False,
            )
        kind, full_prompt = format_host_prompt(prompt, schema_path)
        self._next_id += 1
        request_id = self._next_id
        backoff = self._backoff_provider() if self._backoff_provider is not None else {}
        request = {
            "ysk": "review_request",
            "id": request_id,
            "kind": kind,
            "prompt": full_prompt,
            "timeout_seconds": timeout,
            "max_context_bytes": self._max_context_bytes,
            "backoff": backoff,
        }
        reply_line = self._channel.exchange(request)
        return decode_reply(reply_line, request_id)
