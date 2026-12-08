"""Integration tests for `convo stats <family>` CLI command."""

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
    ESC_TOOL,
    seed_escaped_command,
    seed_guard_decision,
    seed_message,
    seed_source_file,
)

if TYPE_CHECKING:
    from pathlib import Path


def _populate(path: Path) -> None:
    """Populate a small DB usable across all five families."""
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
        # Set source_files.message_count for files family
        db.conn.execute("UPDATE source_files SET message_count = 1 WHERE id = ?", (sfid,))
        db.conn.commit()


def test_stats_tools_prose(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)

    rc = main(["stats", "tools"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "total" in out
    assert "Bash" in out
    assert "top by frequency" in out
    assert "error rates" in out
    # Dropped: intake records no tool durations, so the section was always "(none)".
    assert "median duration" not in out


def test_stats_help_does_not_advertise_tool_durations(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        main(["stats", "--help"])
    out = capsys.readouterr().out
    assert "tools     call frequency / error rate" in out
    assert "median duration" not in out


def test_stats_tools_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)

    rc = main(["stats", "tools", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == 2  # v2 envelope
    body = payload["stats"]
    assert body["family"] == "tools"
    assert body["total"] == 1
    assert isinstance(body["top_by_frequency"], list)
    assert body["top_by_frequency"][0]["name"] == "Bash"


def test_stats_commands_prose(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)
    rc = main(["stats", "commands"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "total" in out
    assert "run the build" in out


def test_stats_sessions_prose(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)
    rc = main(["stats", "sessions"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "total" in out
    assert "median_duration" in out
    assert "hour-of-day" in out


def test_stats_files_prose(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)
    rc = main(["stats", "files"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "total" in out
    assert "/data/x.jsonl" in out


def test_stats_model_prose(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)
    rc = main(["stats", "model"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "total" in out
    assert "opus-4" in out


def test_stats_model_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _populate(live)
    rc = main(["stats", "model", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    body = payload["stats"]
    assert body["family"] == "model"
    assert body["total"] == 1
    assert body["null_count"] == 0
    assert body["by_model"][0]["model"] == "opus-4"


def test_stats_unknown_family_exits_2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    with pytest.raises(SystemExit) as exc_info:
        main(["stats", "foobar"])
    assert exc_info.value.code == 2


def test_stats_help_lists_all_families(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["stats", "--help"])
    out = capsys.readouterr().out
    for family in ("tools", "commands", "sessions", "files", "model", "hooks"):
        assert family in out


def test_stats_empty_db_no_crash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    # Bootstrap empty DB
    with Database(live):
        pass
    for family in ("tools", "commands", "sessions", "files", "model", "hooks"):
        capsys.readouterr()  # drain
        rc = main(["stats", family])
        assert rc == 0
        out = capsys.readouterr().out
        assert "(no data)" in out


def test_stats_empty_db_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    with Database(live):
        pass
    rc = main(["stats", "tools", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == 2  # v2 envelope
    assert payload["stats"]["family"] == "tools"
    assert payload["stats"]["total"] == 0


def test_stats_resolves_project_fuzzy(seeded_db_path: str) -> None:

    out = subprocess.check_output(  # noqa: S603
        [  # noqa: S607
            "uv",
            "run",
            "convo",
            "--db",
            seeded_db_path,
            "stats",
            "sessions",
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
    assert "stats" in data


def test_stats_commands_prose_shows_terminal_escapes_as_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    seed_escaped_command(live)

    assert main(["stats", "commands"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "\x07" not in out
    assert "build \\x1b]0;pwned\\x07\\x1b[2J now" in out


def test_stats_commands_json_keeps_terminal_escapes_raw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    seed_escaped_command(live)

    assert main(["stats", "commands", "--json"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out  # json.dumps escapes it as \u001b
    body = json.loads(out)["stats"]
    assert body["top_commands"] == [{"command": ESC_COMMAND, "count": 1}]


@pytest.mark.parametrize(
    ("family", "escaped"),
    [
        ("tools", "Bash\\x1b[2J"),
        ("files", "/data/esc\\x1b[2J.jsonl"),
        ("model", "opus\\x1b]0;pwned\\x07"),
    ],
)
def test_stats_prose_shows_terminal_escapes_in_names_as_text(
    family: str,
    escaped: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    seed_escaped_command(live)

    assert main(["stats", family]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "\x07" not in out
    assert f"\n  {escaped}  " in out
    # The name column is as wide as the escaped text, not the raw text.
    assert f"\n  {'-' * len(escaped)}  " in out


@pytest.mark.parametrize(
    ("family", "key", "field", "raw"),
    [
        ("tools", "top_by_frequency", "name", ESC_TOOL),
        ("tools", "error_rates", "name", ESC_TOOL),
        ("files", "top_files", "path", ESC_FILE),
        ("model", "by_model", "model", ESC_MODEL),
    ],
)
def test_stats_json_keeps_terminal_escapes_in_names_raw(
    family: str,
    key: str,
    field: str,
    raw: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    seed_escaped_command(live)

    assert main(["stats", family, "--json"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out  # json.dumps escapes it as \u001b
    (row,) = json.loads(out)["stats"][key]
    assert row[field] == raw


_ESC_HOOK = "guard\x1b[2J.bash"


def test_stats_hooks_prose_shows_terminal_escapes_as_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    with Database(live) as db:
        seed_guard_decision(db, seed_source_file(db, path="/data/guard.jsonl"), hook_id=_ESC_HOOK)

    assert main(["stats", "hooks"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    escaped = "guard\\x1b[2J.bash"
    assert f"\n  {escaped}  " in out
    assert f"\n  {'-' * len(escaped)}  " in out

    assert main(["stats", "hooks", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["stats"]["top_by_hook"][0]["hook_id"] == _ESC_HOOK
