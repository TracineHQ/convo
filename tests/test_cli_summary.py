"""Integration tests for `convo summary` CLI command."""

from __future__ import annotations

import json
import subprocess
from typing import TYPE_CHECKING

import pytest

from convo.cli import main
from convo.db import Database
from tests._seed import (
    ESC_COMMAND,
    ESC_FILE,
    ESC_MODEL,
    ESC_PROJECT,
    ESC_TOOL,
    seed_escaped_command,
    seed_message,
    seed_session,
    seed_source_file,
)

if TYPE_CHECKING:
    from pathlib import Path


def _populate(path: Path) -> None:
    """Populate a small DB hitting all five families."""
    with Database(path) as db:
        sfid = seed_source_file(db, path="/data/x.jsonl")
        assert db.conn is not None
        db.conn.execute(
            "INSERT INTO sessions(id, source_file_id, project_path, started_at, "
            "ended_at, model) VALUES (?, ?, ?, ?, ?, ?)",
            ("s1", sfid, "/proj/X", "2026-04-29T03:00:00Z", "2026-04-29T03:00:30Z", "opus-4"),
        )
        db.conn.commit()
        seed_message(db, "s1", mid="m1", content="run the build")
        db.conn.execute(
            "INSERT INTO tool_calls(id, message_id, session_id, seq, name, "
            "input_json, started_at, duration_ms) "
            "VALUES ('tc1', 'm1', 's1', 0, 'Bash', '{}', '2026-04-29T03:00:00Z', 100)",
        )
        db.conn.execute(
            "INSERT INTO tool_results(tool_call_id, is_error, output_text) VALUES ('tc1', 0, 'ok')",
        )
        db.conn.execute("UPDATE source_files SET message_count = 1 WHERE id = ?", (sfid,))
        db.conn.commit()


def test_summary_prose_mentions_all_families(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)

    rc = main(["summary"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "convo summary" in out
    assert "tools" in out
    assert "commands" in out
    assert "sessions" in out
    assert "files" in out
    assert "model" in out
    # data shows up
    assert "Bash" in out
    assert "run the build" in out
    assert "/data/x.jsonl" in out
    assert "opus-4" in out


def test_summary_json_envelope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)

    rc = main(["summary", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == 2  # v2 envelope
    body = payload["summary"]
    for key in ("since", "project", "tools", "commands", "sessions", "files", "model"):
        assert key in body
    assert body["tools"]["total"] == 1
    assert body["commands"]["total"] == 1
    assert body["sessions"]["total"] == 1
    assert body["files"]["total"] == 1
    assert body["model"]["total"] == 1


def test_summary_with_since_and_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)

    rc = main(["summary", "--since", "30d", "--project", "/proj/X", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    body = payload["summary"]
    assert body["project"] == "/proj/X"
    assert body["since"] is not None


def test_summary_empty_db_no_crash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    with Database(live):
        pass

    rc = main(["summary"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "convo summary" in out
    assert "(no data)" in out


def test_summary_help_lists_all_flags(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["summary", "--help"])
    out = capsys.readouterr().out
    for flag in ("--since", "--project", "--json"):
        assert flag in out


def test_summary_resolves_project_fuzzy(seeded_db_path: str) -> None:

    out = subprocess.check_output(  # noqa: S603
        [  # noqa: S607
            "uv",
            "run",
            "convo",
            "--db",
            seeded_db_path,
            "summary",
            "--project",
            "site-deploy",
            "--since",
            "30d",
            "--json",
        ],
        text=True,
    )
    data = json.loads(out)
    assert data["schema_version"] == 2
    assert "summary" in data


def test_summary_ambiguous_project_returns_error(seeded_db_path: str) -> None:

    proc = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "uv",
            "run",
            "convo",
            "--db",
            seeded_db_path,
            "summary",
            "--project",
            "develop",
            "--since",
            "30d",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "ambiguous" in (proc.stdout + proc.stderr).lower()


def test_summary_prose_shows_terminal_escapes_as_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    seed_escaped_command(live)

    assert main(["summary"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "\x07" not in out
    assert "build \\x1b]0;pwned\\x07\\x1b[2J now" in out


def test_summary_json_keeps_terminal_escapes_raw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    seed_escaped_command(live)

    assert main(["summary", "--json"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out  # json.dumps escapes it as \u001b
    commands = json.loads(out)["summary"]["commands"]
    assert commands["top_commands"] == [{"command": ESC_COMMAND, "count": 1}]


def test_summary_prose_shows_terminal_escapes_in_project_and_names_as_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    seed_escaped_command(live)

    assert main(["summary", "--project", "esc"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "\x07" not in out
    assert "project=/proj/\\x1b[8m/esc," in out
    # Tool, file and model columns are as wide as the escaped text.
    for escaped in ("Bash\\x1b[2J", "/data/esc\\x1b[2J.jsonl", "opus\\x1b]0;pwned\\x07"):
        assert f"\n  {escaped}  " in out
        assert f"\n  {'-' * len(escaped)}  " in out


def test_summary_json_keeps_terminal_escapes_in_project_and_names_raw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    seed_escaped_command(live)

    assert main(["summary", "--project", "esc", "--json"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out  # json.dumps escapes it as \u001b
    body = json.loads(out)["summary"]
    assert body["project"] == ESC_PROJECT
    assert body["tools"]["top_by_frequency"][0]["name"] == ESC_TOOL
    assert body["files"]["top_files"][0]["path"] == ESC_FILE
    assert body["model"]["by_model"][0]["model"] == ESC_MODEL


_ESC_OTHER = "/other/\x1b[8m/esc"


def _seed_second_esc_project(live: Path) -> None:
    """Add a session in a second project whose basename is also `esc`."""
    with Database(live) as db:
        sfid = seed_source_file(db, path="/data/other.jsonl")
        seed_session(db, sfid, sid="s2", project_path=_ESC_OTHER)


def test_ambiguous_project_error_shows_terminal_escapes_as_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    seed_escaped_command(live)
    _seed_second_esc_project(live)

    assert main(["summary", "--project", "esc"]) == 1
    err = capsys.readouterr().err
    assert "\x1b" not in err
    assert "is ambiguous; candidates: " in err
    assert "/proj/\\x1b[8m/esc" in err
    assert "/other/\\x1b[8m/esc" in err


def test_ambiguous_project_error_json_keeps_terminal_escapes_raw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    seed_escaped_command(live)
    _seed_second_esc_project(live)

    assert main(["summary", "--project", "esc", "--json"]) == 1
    out = capsys.readouterr().out
    assert "\x1b" not in out  # json.dumps escapes it as \u001b
    message = json.loads(out)["error"]["message"]
    assert ESC_PROJECT in message
    assert _ESC_OTHER in message
