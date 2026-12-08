"""JSONL line and file parser for Claude Code session records.

Yields one record per JSONL line. Assistant turns may contain mixed content
blocks (text / thinking / tool_use) gathered under `.blocks` in source order;
splitting those into schema rows is the mapper's job. User records carry
`tool_result` blocks and text content the same way.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from convo.intake.records import (
    AssistantMessage,
    IntakeRecord,
    MessageBlock,
    OtherRecord,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UnknownRecord,
    UserMessage,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_BOM = "﻿"
_ERR_INVALID_JSON = "Invalid JSON on line {lineno}: {reason}"
_ERR_NOT_OBJECT = "Line {lineno} is valid JSON but not an object"
_ERR_LINE_TOO_LONG = "Line {lineno} is longer than {limit} bytes"
# Longest line `parse_file` reads, newline included. Parsing and mapping a
# line costs many times its size in memory, so a longer one is reported like
# a malformed line instead of read whole.
MAX_LINE_BYTES = 64 * 1024 * 1024


class IntakeParseError(ValueError):
    """Raised when a JSONL line cannot be parsed as a record.

    Carries the offending line content (empty for a line over
    `MAX_LINE_BYTES`) and (where known) its 1-based line number so callers
    can decide whether to skip the line or abort the file.
    """

    def __init__(self, line: str, lineno: int, reason: str) -> None:
        super().__init__(reason)
        self.line = line
        self.lineno = lineno
        self.reason = reason


def _id_str(value: Any) -> str:
    """A record or block id, or "" (missing) when it is not a string.

    `str()` would turn every null id into the same "None", so those records
    would share one row id and all but the first be dropped as duplicates.
    An empty id makes the mapper derive one from the session and position.
    """
    return value if isinstance(value, str) else ""


def _parse_block(block: dict[str, Any]) -> MessageBlock | None:
    """Build a typed message block from a raw dict; return None on unknown type."""
    btype = block.get("type")
    if btype == "text":
        return TextBlock(text=str(block.get("text", "")), raw=block)
    if btype == "thinking":
        return ThinkingBlock(thinking=str(block.get("thinking", "")), raw=block)
    if btype == "tool_use":
        raw_input = block.get("input")
        input_obj: dict[str, Any] = raw_input if isinstance(raw_input, dict) else {}
        return ToolUseBlock(
            id=_id_str(block.get("id")),
            name=str(block.get("name", "")),
            input=input_obj,
            raw=block,
        )
    if btype == "tool_result":
        content = block.get("content", "")
        if not isinstance(content, str) and not isinstance(content, list):
            content = str(content)
        is_error_raw = block.get("is_error")
        is_error = bool(is_error_raw) if is_error_raw is not None else None
        return ToolResultBlock(
            tool_use_id=_id_str(block.get("tool_use_id")),
            content=content,
            is_error=is_error,
            raw=block,
        )
    return None


def _parse_blocks(content: Any) -> tuple[tuple[MessageBlock, ...], str | None]:
    """Normalize a message.content payload into typed blocks plus optional text.

    Returns (blocks, text_content). `text_content` is set when content is a
    plain string (user records carry natural-language input that way).
    """
    if isinstance(content, str):
        return ((), content)
    if isinstance(content, list):
        blocks: list[MessageBlock] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            parsed = _parse_block(item)
            if parsed is not None:
                blocks.append(parsed)
        return (tuple(blocks), None)
    return ((), None)


def _parse_user(raw: dict[str, Any]) -> UserMessage:
    message = raw.get("message")
    content: Any = message.get("content") if isinstance(message, dict) else None
    blocks, text_content = _parse_blocks(content)
    parent = raw.get("parentUuid")
    return UserMessage(
        uuid=_id_str(raw.get("uuid")),
        parent_uuid=str(parent) if parent is not None else None,
        session_id=str(raw.get("sessionId", "")),
        timestamp=str(raw.get("timestamp", "")),
        blocks=blocks,
        text_content=text_content,
        raw=raw,
    )


def _parse_assistant(raw: dict[str, Any]) -> AssistantMessage:
    message = raw.get("message") if isinstance(raw.get("message"), dict) else {}
    assert isinstance(message, dict)
    content: Any = message.get("content")
    blocks, _ = _parse_blocks(content)
    parent = raw.get("parentUuid")
    model = message.get("model")
    return AssistantMessage(
        uuid=_id_str(raw.get("uuid")),
        parent_uuid=str(parent) if parent is not None else None,
        session_id=str(raw.get("sessionId", "")),
        timestamp=str(raw.get("timestamp", "")),
        model=str(model) if model is not None else None,
        blocks=blocks,
        raw=raw,
    )


_DISPATCH: dict[str, object] = {
    "user": _parse_user,
    "assistant": _parse_assistant,
}

# Known types the mapper drops. Only the first set's timestamps count toward
# the session's start and end.
_TIMED_OTHER_TYPES = frozenset({"attachment", "queue-operation", "system"})
_UNTIMED_OTHER_TYPES = frozenset({"last-prompt", "file-history-snapshot"})


def parse_line(raw: str, lineno: int = 0) -> IntakeRecord:
    """Parse a single JSONL line into an `IntakeRecord`.

    Raises `IntakeParseError` on invalid JSON or non-object payloads. Unknown
    top-level `type` values are returned as `UnknownRecord` so the orchestrator
    can count and continue.
    """
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise IntakeParseError(
            line=raw,
            lineno=lineno,
            reason=_ERR_INVALID_JSON.format(lineno=lineno, reason=exc.msg),
        ) from exc
    if not isinstance(obj, dict):
        raise IntakeParseError(
            line=raw,
            lineno=lineno,
            reason=_ERR_NOT_OBJECT.format(lineno=lineno),
        )
    rec_type = obj.get("type")
    if isinstance(rec_type, str):
        handler = _DISPATCH.get(rec_type)
        if handler is not None:
            fn: Any = handler
            result: IntakeRecord = fn(obj)
            return result
        if rec_type in _TIMED_OTHER_TYPES:
            return OtherRecord(type_=rec_type, timestamp=str(obj.get("timestamp", "")), raw=obj)
        if rec_type in _UNTIMED_OTHER_TYPES:
            return OtherRecord(type_=rec_type, timestamp=None, raw=obj)
        return UnknownRecord(type_=rec_type, raw=obj)
    return UnknownRecord(type_=str(rec_type), raw=obj)


def parse_file(path: Path) -> Iterator[IntakeRecord]:
    """Yield `IntakeRecord` for each non-blank line in `path`.

    Reads the file lazily in binary mode, decodes UTF-8, strips a leading BOM
    on the first line, skips blank lines, and tolerates trailing newlines. On
    a malformed line, or one longer than `MAX_LINE_BYTES` (which is never
    read past that limit), raises `IntakeParseError` with the 1-based line
    number; the caller decides whether to skip or abort.

    Decode policy: strict UTF-8. A malformed byte sequence raises
    `UnicodeDecodeError` (no `errors="replace"`) — fail fast on a corrupt
    file rather than silently rewriting bytes. The orchestrator catches this
    at `index_file` and converts it into a per-file `IndexResult.error` so
    one bad file doesn't abort the whole tree run.
    """
    with path.open("rb") as fh:
        lineno = 0
        while raw_bytes := fh.readline(MAX_LINE_BYTES + 1):
            lineno += 1
            if len(raw_bytes) > MAX_LINE_BYTES:
                raise IntakeParseError(
                    line="",
                    lineno=lineno,
                    reason=_ERR_LINE_TOO_LONG.format(lineno=lineno, limit=MAX_LINE_BYTES),
                )
            text = raw_bytes.decode("utf-8")
            if lineno == 1 and text.startswith(_BOM):
                text = text[len(_BOM) :]
            stripped = text.strip()
            if not stripped:
                continue
            yield parse_line(stripped, lineno=lineno)
