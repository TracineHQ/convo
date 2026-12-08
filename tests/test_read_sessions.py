"""Integration tests for `convo sessions`."""

from __future__ import annotations

import json
import subprocess
from typing import TYPE_CHECKING

import pytest

from convo.cli import main
from convo.db import Database
from tests._seed import ESC_PROJECT, seed_escaped_command, seed_session, seed_source_file

if TYPE_CHECKING:
    from pathlib import Path


def test_sessions_lists_items(seeded_db_path: str) -> None:
    cmd = ["uv", "run", "convo", "--db", seeded_db_path, "sessions", "--format=json"]
    out = subprocess.check_output(cmd, text=True)  # noqa: S603
    data = json.loads(out)
    items = data.get("sessions", {}).get("items") if "sessions" in data else data.get("items", [])
    assert len(items) >= 2  # seeded fixture has 3 sessions
    for s in items:
        assert "id" in s
        assert "project_path" in s
        assert "started_at" in s
        assert "ended_at" in s
        assert "message_count" in s


def test_sessions_prose_default(seeded_db_path: str) -> None:
    cmd = ["uv", "run", "convo", "--db", seeded_db_path, "sessions"]
    out = subprocess.check_output(cmd, text=True)  # noqa: S603
    # Should contain at least one session id from the seed.
    assert "sess-1" in out or "sess-2" in out or "sess-3" in out


def test_sessions_sorted_by_recency(seeded_db_path: str) -> None:
    cmd = ["uv", "run", "convo", "--db", seeded_db_path, "sessions", "--format=json"]
    out = subprocess.check_output(cmd, text=True)  # noqa: S603
    data = json.loads(out)
    items = data.get("sessions", {}).get("items") if "sessions" in data else data.get("items", [])
    started_ats = [item["started_at"] for item in items if item["started_at"]]
    assert started_ats == sorted(started_ats, reverse=True)


def test_sessions_project_filter(seeded_db_path: str) -> None:
    cmd = [
        "uv",
        "run",
        "convo",
        "--db",
        seeded_db_path,
        "sessions",
        "--project",
        "site-deploy",
        "--format=json",
    ]
    out = subprocess.check_output(cmd, text=True)  # noqa: S603
    data = json.loads(out)
    items = data.get("sessions", {}).get("items") if "sessions" in data else data.get("items", [])
    assert len(items) >= 1
    for s in items:
        assert s["project_path"] is not None
        assert "site-deploy" in s["project_path"]


# A session id is its transcript's file name, so it can carry escapes too.
_ESC_SID = "sess\x1b[2J-2"


def _seed_escaped_sessions(live: Path) -> None:
    seed_escaped_command(live)
    with Database(live) as db:
        sfid = seed_source_file(db, path="/data/two.jsonl")
        seed_session(db, sfid, sid=_ESC_SID, project_path=ESC_PROJECT)


def test_sessions_prose_shows_terminal_escapes_as_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _seed_escaped_sessions(live)

    assert main(["sessions"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    escaped_id = "sess\\x1b[2J-2"
    project = "/proj/\\x1b[8m/esc"
    assert f"\n{escaped_id.ljust(36)}  {project}  " in out
    # The project column is as wide as the escaped text, not the raw text.
    assert f"\n{'-' * 36}  {'-' * len(project)}  " in out


def test_sessions_json_keeps_terminal_escapes_raw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    _seed_escaped_sessions(live)

    assert main(["sessions", "--json"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out  # json.dumps escapes it as \u001b
    items = json.loads(out)["sessions"]["items"]
    assert {i["id"] for i in items} == {"s1", _ESC_SID}
    assert {i["project_path"] for i in items} == {ESC_PROJECT}


@pytest.mark.parametrize(
    "bad",
    [
        ["--limit", "-1"],
        ["--limit", "0"],
        ["--limit", "abc"],
        ["--since", "bogus"],
        ["--since", "999999y"],
    ],
    ids=" ".join,
)
def test_sessions_rejects_since_and_limit_like_search(
    tmp_path: Path,
    bad: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    db = str(tmp_path / "convo.db")
    errors: dict[str, tuple[object, str]] = {}
    for cmd in (["search", "kafka"], ["sessions"]):
        with pytest.raises(SystemExit) as excinfo:
            main(["--db", db, *cmd, *bad])
        last_line = capsys.readouterr().err.strip().splitlines()[-1]
        # Drop the `convo <command>: error: ` prefix argparse adds.
        errors[cmd[0]] = (excinfo.value.code, last_line.split(": error: ", 1)[1])
    assert errors["sessions"] == errors["search"]
    assert errors["sessions"][0] == 2


def test_sessions_since_takes_an_iso_date(
    seeded_db_path: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["--db", seeded_db_path, "sessions", "--since", "2000-01-01", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["sessions"]["items"]
