"""Tests for `convo search` CLI command."""

from __future__ import annotations

import io
import json
import sys
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from convo.cli import main
from convo.db import Database
from tests._seed import seed_full_chain

if TYPE_CHECKING:
    from pathlib import Path


def _ts(offset: timedelta) -> str:
    return (datetime.now(UTC) - offset).strftime("%Y-%m-%dT%H:%M:%SZ")


def _populate(path: Path) -> None:
    """Seed two projects with discoverable terms across messages and tool calls."""
    with Database(path) as db:
        assert db.conn is not None
        ts_now = _ts(timedelta(seconds=0))
        ts_2d = _ts(timedelta(days=2))
        ts_30d = _ts(timedelta(days=30))

        db.conn.execute(
            "INSERT INTO source_files(id, path, size, mtime_ns, last_indexed_at) "
            "VALUES (1, '/data/foo.jsonl', 0, 0, ?)",
            (ts_now,),
        )
        db.conn.execute(
            "INSERT INTO source_files(id, path, size, mtime_ns, last_indexed_at) "
            "VALUES (2, '/data/bar.jsonl', 0, 0, ?)",
            (ts_now,),
        )
        db.conn.execute(
            "INSERT INTO sessions(id, source_file_id, project_path) VALUES ('s1', 1, '/work/foo')",
        )
        db.conn.execute(
            "INSERT INTO sessions(id, source_file_id, project_path) VALUES ('s2', 2, '/work/bar')",
        )
        msgs = [
            ("m1", "s1", 0, ts_now, "kafka pipeline notes ingestion"),
            ("m2", "s1", 1, ts_2d, "kafka cluster planning summary"),
            ("m3", "s2", 0, ts_30d, "kafka legacy archive notes"),
            ("m4", "s2", 1, ts_now, "python analytics workflow"),
        ]
        for mid, sid, seq, ts, content in msgs:
            db.conn.execute(
                "INSERT INTO messages(id, session_id, role, seq, timestamp, content, "
                "raw_json) VALUES (?, ?, 'user', ?, ?, ?, '{}')",
                (mid, sid, seq, ts, content),
            )
        db.conn.execute(
            "INSERT INTO tool_calls(id, message_id, session_id, seq, name, input_json, "
            "started_at) VALUES ('tc1', 'm1', 's1', 0, 'Bash', "
            '\'{"command": "echo kafka started"}\', ?)',
            (ts_now,),
        )
        db.conn.execute(
            "INSERT INTO tool_results(tool_call_id, message_id, output_text) "
            "VALUES ('tc1', 'm1', 'kafka consumer ready')",
        )
        db.conn.commit()


def test_search_prose_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)

    rc = main(["search", "kafka"])
    assert rc == 0
    out = capsys.readouterr().out
    # Prose lines look like: "[kind] <ts> | <excerpt> | <session_id>"
    assert "kafka" in out.lower()
    assert "s1" in out  # at least one session id appears


def test_search_json_envelope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)

    rc = main(["search", "kafka", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)

    # v2: envelope shape updated — filters gained session/tool_exact, hits gained indices
    assert payload["schema_version"] == 2  # v2 envelope
    assert "search" in payload
    block = payload["search"]
    assert block["query"] == "kafka"
    filters = block["filters"]
    assert filters["since"] is None
    assert filters["project"] is None
    assert filters["tool"] is None
    assert filters["limit"] == 10  # v2: default changed from 50 to 10
    assert isinstance(block["hits"], list)
    assert block["hits"], "expected at least one hit for 'kafka'"
    for hit in block["hits"]:
        required = {"kind", "id", "session_id", "timestamp", "excerpt", "indices"}
        assert required.issubset(hit.keys())
        assert isinstance(hit["indices"], list)
        # Snippet markers should be stripped from JSON output.
        assert "\x02HIT\x02" not in hit["excerpt"]
        assert "\x03HIT\x03" not in hit["excerpt"]


def test_search_limit_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)

    rc = main(["search", "kafka", "--limit", "1", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["search"]["hits"]) == 1
    assert payload["search"]["filters"]["limit"] == 1


def test_search_project_filter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)

    rc = main(["search", "kafka", "--project", "/work/foo", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    hits = payload["search"]["hits"]
    assert hits
    assert all(h["project"] == "/work/foo" for h in hits)


def test_search_empty_project_resolves_like_other_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Regression: `--project ''` filtered search to a project named '' and found nothing."""
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)

    envelopes = {}
    for cmd in (["search", "kafka"], ["sessions"], ["summary"]):
        assert main([*cmd, "--project", "", "--json"]) == 1
        envelopes[cmd[0]] = json.loads(capsys.readouterr().out)
    assert envelopes["search"] == envelopes["sessions"] == envelopes["summary"]
    assert "--project '' is ambiguous" in envelopes["search"]["error"]["message"]


def test_search_tool_filter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)

    rc = main(["search", "kafka", "--tool", "Bash", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    hits = payload["search"]["hits"]
    assert hits
    for h in hits:
        assert h["kind"] in {"tool_call", "tool_result"}


def test_search_since_filter_envelope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)

    rc = main(["search", "kafka", "--since", "1d", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    # v2: _span_to_str now emits human-readable spans ("1d") matching _WIDEN_TABLE
    assert payload["search"]["filters"]["since"] == "1d"


def test_search_empty_query_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)

    rc = main(["search", ""])
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert captured.err.startswith("convo:")


def test_search_empty_query_json_stdout_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With --json, modeled errors emit a JSON error envelope on stdout."""
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)

    rc = main(["search", "", "--json"])
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["schema_version"] == 2  # v2 envelope
    assert "error" in payload
    assert isinstance(payload["error"]["message"], str)
    assert payload["error"]["message"]


def test_search_invalid_since_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)

    # parse_span rejects "7days" — argparse turns that into a non-zero exit (2).
    with pytest.raises(SystemExit):
        main(["search", "kafka", "--since", "7days"])
    err = capsys.readouterr().err
    assert "invalid --since span" in err or "argument --since" in err


def test_search_help_lists_flags(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["search", "--help"])
    out = capsys.readouterr().out
    assert "--since" in out
    assert "--project" in out
    assert "--tool" in out
    assert "--limit" in out
    assert "--json" in out


def test_search_help_examples_use_format_json(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["search", "--help"])
    examples = capsys.readouterr().out.split("Examples:")[1]
    assert "--format json" in examples
    assert "--json" not in examples


def test_search_json_is_a_plain_alias(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--json` is the flag every JSON-capable command takes, so search keeps it."""
    with pytest.raises(SystemExit):
        main(["search", "--help"])
    assert "deprecated" not in capsys.readouterr().out.lower()
    db = str(tmp_path / "convo.db")
    assert main(["--db", db, "search", "kafka", "--json"]) == 0
    via_json = capsys.readouterr()
    assert main(["--db", db, "search", "kafka", "--format", "json"]) == 0
    assert via_json.out == capsys.readouterr().out
    assert via_json.err == ""


def test_search_since_accepts_an_iso_date(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The help says --since takes an ISO date; check it parses."""
    monkeypatch.setenv("CONVO_DB", str(tmp_path / "convo.db"))
    assert main(["search", "anything", "--since", "2026-04-01", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["search"]["hits"] == []


def test_top_level_help_lists_search(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--help"])
    out = capsys.readouterr().out
    assert "search" in out


def test_search_no_hits_json_envelope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)

    rc = main(["search", "nonexistentterm", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["search"]["hits"] == []


def test_search_no_hits_prose(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)

    rc = main(["search", "nonexistentterm"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "0 hits" in out  # v2: prose output reworded from "(no hits)" to "0 hits."


_NEEDLE_CONTENT = "lorem ipsum " * 300 + "zebracorn" + " dolor sit" * 300


def _populate_long(path: Path) -> None:
    with Database(path) as db:
        assert db.conn is not None
        ts_now = _ts(timedelta(seconds=0))
        db.conn.execute(
            "INSERT INTO source_files(id, path, size, mtime_ns, last_indexed_at) "
            "VALUES (1, '/data/long', 0, 0, ?)",
            (ts_now,),
        )
        db.conn.execute("INSERT INTO sessions(id, source_file_id) VALUES ('long-1', 1)")
        db.conn.execute(
            "INSERT INTO messages(id, session_id, role, seq, timestamp, content, raw_json) "
            "VALUES ('ml', 'long-1', 'user', 0, ?, ?, '{}')",
            (ts_now, _NEEDLE_CONTENT),
        )
        db.conn.commit()


def _excerpt_body(excerpt: str) -> str:
    """Excerpt text without the `[match]` brackets and `...` ellipses."""
    return excerpt.replace("[", "").replace("]", "").removeprefix("...").removesuffix("...")


@pytest.mark.parametrize(
    ("argv", "width"),
    [
        ([], 64),  # default: the FTS5 snippet() maximum
        (["--excerpt-chars", "40"], 40),
        # FTS5 caps snippet() at 64 tokens; wider requests get the cap.
        (["--excerpt-chars", "65"], 64),
        (["--excerpt-chars", "2000"], 64),
    ],
)
def test_search_excerpt_chars_width(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    width: int,
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate_long(live)
    assert main(["search", "zebracorn", "--json", *argv]) == 0
    (hit,) = json.loads(capsys.readouterr().out)["search"]["hits"]
    body = _excerpt_body(hit["excerpt"])
    assert "[zebracorn]" in hit["excerpt"]
    assert body in _NEEDLE_CONTENT
    # One trigram token spans about one character; snippet() adds up to 2.
    assert width - 2 <= len(body) <= width + 2


def test_search_excerpt_chars_negative_rejected(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["search", "foo", "--excerpt-chars", "-1"])
    assert excinfo.value.code == 2
    assert "--excerpt-chars must be 0 or a positive integer" in capsys.readouterr().err


def test_search_limit_negative_rejected(capsys: pytest.CaptureFixture[str]) -> None:
    """`--limit -5` exits 2 with a clear argparse error.

    Regression: a negative limit used to be silently accepted (the SQL LIMIT
    clause ignored it and returned the full set), inconsistent with `--limit 0`
    which returned no hits. Both are now rejected at parse time.
    """
    with pytest.raises(SystemExit) as excinfo:
        main(["search", "foo", "--limit", "-5"])
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "--limit must be a positive integer" in err


def test_search_limit_zero_rejected(capsys: pytest.CaptureFixture[str]) -> None:
    """`--limit 0` exits 2: zero is a nonsense limit, treat the same as negatives."""
    with pytest.raises(SystemExit) as excinfo:
        main(["search", "foo", "--limit", "0"])
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "--limit must be a positive integer" in err


# `_populate` holds five "kafka" matches: m1, m2, m3 (messages), plus the
# tool_call tc1 and its tool_result, both in s1 (/work/foo).


@pytest.mark.parametrize(
    ("extra", "expected_total"),
    [
        ([], 5),
        (["--tool", "Bash"], 2),
        (["--project", "foo"], 4),
        (["--session", "s2"], 1),
    ],
)
def test_search_json_total_counts_all_matches(
    extra: list[str],
    expected_total: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Regression: `total` used to equal the returned page size."""
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)

    rc = main(["search", "kafka", "--limit", "1", "--format", "json", *extra])
    assert rc == 0
    body = json.loads(capsys.readouterr().out)["search"]
    assert body["total"] == expected_total
    assert len(body["hits"]) == 1


def test_search_prose_reports_total_and_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)

    assert main(["search", "kafka", "--limit", "2"]) == 0
    out = capsys.readouterr().out
    assert "convo search 'kafka' -- 5 hits, showing 2 (raise --limit for more)" in out
    assert "--- hit 1 of 5 ---" in out
    assert "--- hit 3 of 5 ---" not in out
    assert "2 hits across 1 session, 1 project." in out


def test_search_prose_singular_counts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Regression: one match printed "1 hits" and "1 sessions"."""
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)

    assert main(["search", "legacy"]) == 0
    out = capsys.readouterr().out
    assert "convo search 'legacy' -- 1 hit\n" in out
    assert "showing" not in out
    assert "1 hit across 1 session, 1 project." in out


@pytest.mark.parametrize("value", ["bogus", "session,bogus", "", ","])
def test_search_fields_rejects_unknown_names(
    value: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression: unknown --fields names were accepted and printed empty columns."""
    with pytest.raises(SystemExit) as excinfo:
        main(["search", "kafka", "--fields", value])
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "unknown --fields name" in err
    assert "valid: session,ts,when,project,kind,excerpt" in err


def test_search_fields_accepts_spaces_after_commas(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)

    assert main(["search", "legacy", "--fields", "session, kind"]) == 0
    assert capsys.readouterr().out.strip() == "s2\tmessage"


# ---------------------------------------------------------------------------
# _span_to_str unit tests — regression guard for the 7d/"1w" mismatch
# ---------------------------------------------------------------------------

from convo.cli import _span_to_str  # noqa: E402


def test_span_to_str_seven_days_returns_7d() -> None:
    """Regression: 7d used to round-trip through _span_to_str as '1w'."""
    assert _span_to_str(timedelta(days=7)) == "7d"


def test_span_to_str_one_day() -> None:
    assert _span_to_str(timedelta(days=1)) == "1d"


def test_span_to_str_thirty_days() -> None:
    assert _span_to_str(timedelta(days=30)) == "30d"


def test_span_to_str_one_year() -> None:
    assert _span_to_str(timedelta(days=365)) == "1y"


_ESCAPES = "\x1b]0;pwned\x07\x1b[2J"


def _populate_with_escapes(path: Path) -> None:
    with Database(path) as db:
        assert db.conn is not None
        db.conn.execute(
            "INSERT INTO source_files(id, path, size, mtime_ns, last_indexed_at) "
            "VALUES (1, '/data/esc.jsonl', 0, 0, ?)",
            (_ts(timedelta(0)),),
        )
        db.conn.execute(
            "INSERT INTO sessions(id, source_file_id, project_path) VALUES ('s1', 1, '/work/esc')",
        )
        db.conn.execute(
            "INSERT INTO messages(id, session_id, role, seq, timestamp, content, raw_json) "
            "VALUES ('m1', 's1', 'user', 0, ?, ?, '{}')",
            (_ts(timedelta(0)), f"kafka {_ESCAPES} done"),
        )
        db.conn.commit()


def test_search_prose_shows_terminal_escapes_as_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate_with_escapes(live)

    assert main(["search", "kafka"]) == 0
    out = capsys.readouterr().out

    assert "\x1b" not in out
    assert "\x07" not in out
    assert "[kafka] \\x1b]0;pwned\\x07\\x1b[2J done" in out


def test_search_json_keeps_terminal_escapes_raw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate_with_escapes(live)

    assert main(["search", "kafka", "--format", "json"]) == 0
    out = capsys.readouterr().out

    assert "\x1b" not in out  # json.dumps escapes it as \u001b
    (hit,) = json.loads(out)["search"]["hits"]
    assert hit["excerpt"] == f"[kafka] {_ESCAPES} done"
    assert hit["indices"] == [[1, 6]]


def test_search_prose_escapes_what_a_latin_1_stdout_cannot_encode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Before Python 3.15 stdout uses the locale's encoding; under a Latin-1
    # locale, CJK text in a hit made the command fail with exit 1.
    live = tmp_path / "convo.db"
    with Database(live) as db:
        seed_full_chain(db, message_content="zqlocale café 日本語 done")
    raw = io.BytesIO()
    latin_1 = io.TextIOWrapper(raw, encoding="latin-1", errors="strict", newline="\n")
    monkeypatch.setattr(sys, "stdout", latin_1)

    assert main(["--db", str(live), "search", "zqlocale"]) == 0
    latin_1.flush()
    out = raw.getvalue()
    assert "café".encode("latin-1") in out
    assert b"\\u65e5\\u672c\\u8a9e done" in out
