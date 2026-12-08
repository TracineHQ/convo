"""Integration tests for `convo summary` CLI command."""

from __future__ import annotations

import json
import subprocess
from typing import TYPE_CHECKING

import pytest

from convo.cli import main
from convo.db import Database
from tests._seed import seed_message, seed_source_file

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


_ESC_COMMAND = "build \x1b]0;pwned\x07\x1b[2J now"


def _populate_with_escapes(path: Path) -> None:
    with Database(path) as db:
        sfid = seed_source_file(db, path="/data/esc.jsonl")
        assert db.conn is not None
        db.conn.execute(
            "INSERT INTO sessions(id, source_file_id, project_path) VALUES ('s1', ?, '/proj/X')",
            (sfid,),
        )
        db.conn.commit()
        seed_message(db, "s1", mid="m1", content=_ESC_COMMAND)


def test_summary_prose_shows_terminal_escapes_as_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate_with_escapes(live)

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
    _populate_with_escapes(live)

    assert main(["summary", "--json"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out  # json.dumps escapes it as \u001b
    commands = json.loads(out)["summary"]["commands"]
    assert commands["top_commands"] == [{"command": _ESC_COMMAND, "count": 1}]
