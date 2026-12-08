"""Tests for structured-prose renderer.

NOTE: these tests rely on SearchHit having ``role`` and ``tool_origin`` fields
(added in Task 8). Until Task 8 lands, these tests fail with TypeError.
"""

from __future__ import annotations

from convo.read.prose import (
    SearchRenderConfig,
    TimelineEvent,
    escape_control_chars,
    render_search_hits,
    render_timeline,
)
from convo.read.search import SearchHit


def _hit(**overrides: object) -> SearchHit:
    base: dict[str, object] = {
        "kind": "message",
        "id": "msg-001",
        "session_id": "7e0ac728-6883-4ad0-912f-1e1a7f4e62ff",
        "timestamp": "2026-05-12T14:23:45.123Z",
        "excerpt": "...we need to fix the [kafka] consumer group offset issue.",
        "project": "/Users/dev/develop/web-billing-service",
        "role": "assistant",
        "tool_origin": None,
    }
    base.update(overrides)
    return SearchHit(**base)  # type: ignore[arg-type]


def test_render_single_message_hit() -> None:
    hits = [_hit()]
    out = render_search_hits(
        query="kafka",
        hits=hits,
        total=1,
        config=SearchRenderConfig(),
    )
    assert "--- hit 1 of 1 ---" in out
    assert "session: 7e0ac728" in out
    assert "when:    2026-05-12 14:23:45Z" in out
    assert "kind:    message (assistant)" in out
    assert "content:" in out


def test_render_tool_call_uses_command_label() -> None:
    hits = [
        _hit(
            kind="tool_call",
            role=None,
            tool_origin="Bash",
            excerpt="kubectl logs -f deployment/[kafka]-consumer",
        )
    ]
    out = render_search_hits(
        query="kafka",
        hits=hits,
        total=1,
        config=SearchRenderConfig(),
    )
    assert "command:" in out
    assert "kind:    tool_call (Bash)" in out


def test_render_tool_result_uses_output_label() -> None:
    hits = [
        _hit(
            kind="tool_result",
            role=None,
            tool_origin="Read",
            excerpt="const KAFKA_TOPIC = '[kafka]_job_dlq';",
        )
    ]
    out = render_search_hits(
        query="kafka",
        hits=hits,
        total=1,
        config=SearchRenderConfig(),
    )
    assert "output:" in out
    assert "kind:    tool_result (from Read)" in out


def test_render_zero_hits_includes_suggestions() -> None:
    out = render_search_hits(
        query="nonexistent",
        hits=[],
        total=0,
        config=SearchRenderConfig(),
        suggestions=[("widen_since", "widen --since from 7d to 30d")],
    )
    assert "0 hits" in out
    assert "widen --since from 7d to 30d" in out


def test_render_footer_includes_next_step_template() -> None:
    out = render_search_hits(
        query="kafka",
        hits=[_hit()],
        total=1,
        config=SearchRenderConfig(),
    )
    assert "convo inspect <session>" in out


def test_render_fields_projection() -> None:
    hits = [
        _hit(),
        _hit(
            session_id="ac6a97b8-1234-5678-9abc-def012345678",
            kind="tool_call",
            role=None,
            tool_origin="Bash",
        ),
    ]
    out = render_search_hits(
        query="kafka",
        hits=hits,
        total=2,
        config=SearchRenderConfig(fields=["session", "kind"]),
    )
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert any("7e0ac728" in ln and "message" in ln for ln in lines)
    assert any("ac6a97b8" in ln and "tool_call" in ln for ln in lines)
    # No section dividers in projection mode
    assert "--- hit" not in out


def test_escape_control_chars_shows_c0_del_and_c1_as_escapes() -> None:
    raw = "a\x1b[2Jb\x00c\x07d\x7fe\x9bf\rg"
    assert escape_control_chars(raw) == "a\\x1b[2Jb\\x00c\\x07d\\x7fe\\x9bf\\x0dg"


def test_escape_control_chars_keeps_tab_newline_and_printable_text() -> None:
    text = "col1\tcol2\nnext line, café → 日本"
    assert escape_control_chars(text) == text


def test_render_escapes_terminal_sequences_and_keeps_the_match_brackets() -> None:
    excerpt = "...the [kafka] \x1b]0;pwned\x07 title\x1b[2J..."
    out = render_search_hits(
        query="kafka",
        hits=[_hit(excerpt=excerpt, project="/work/\x1b[31mred")],
        total=1,
        config=SearchRenderConfig(),
    )
    assert "\x1b" not in out
    assert "\x07" not in out
    assert "content: ...the [kafka] \\x1b]0;pwned\\x07 title\\x1b[2J..." in out
    assert "project: \\x1b[31mred" in out


def test_render_fields_projection_escapes_terminal_sequences() -> None:
    out = render_search_hits(
        query="kafka",
        hits=[_hit(excerpt="[kafka]\x1b[2J")],
        total=1,
        config=SearchRenderConfig(fields=["session", "excerpt"]),
    )
    assert out == "7e0ac728\t[kafka]\\x1b[2J"


def test_render_timeline_escapes_terminal_sequences() -> None:
    out = render_timeline(
        session_id="7e0ac728-6883-4ad0-912f-1e1a7f4e62ff",
        project="/work/foo",
        duration_seconds=60,
        message_count=1,
        tool_call_count=1,
        events=[TimelineEvent(offset_seconds=0, role="user", tool="\x9b2J", preview="hi\x1b[2J")],
    )
    assert "\x1b" not in out
    assert "\x9b" not in out
    assert "hi\\x1b[2J" in out
    assert "\\x9b2J" in out
