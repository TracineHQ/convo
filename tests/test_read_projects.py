"""Integration tests for `convo projects`."""

from __future__ import annotations

import json
import subprocess
from typing import TYPE_CHECKING

from convo.cli import main
from tests._seed import ESC_PROJECT, seed_escaped_command

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def test_projects_lists_distinct(seeded_db_path: str) -> None:
    out = subprocess.check_output(  # noqa: S603
        ["uv", "run", "convo", "--db", seeded_db_path, "projects", "--format=json"],  # noqa: S607
        text=True,
    )
    data = json.loads(out)
    items = data.get("projects", {}).get("items") if "projects" in data else data.get("items", [])
    assert len(items) >= 2  # seeded fixture has 4 projects
    for p in items:
        assert "path" in p
        assert "sessions" in p
        assert "last_seen" in p


def test_projects_prose_default(seeded_db_path: str) -> None:
    out = subprocess.check_output(  # noqa: S603
        ["uv", "run", "convo", "--db", seeded_db_path, "projects"],  # noqa: S607
        text=True,
    )
    # Should contain at least one project from the seed (4 projects exist).
    assert "site-deploy" in out or "convo" in out or "api-client" in out


def test_projects_sorted_by_recency(seeded_db_path: str) -> None:
    out = subprocess.check_output(  # noqa: S603
        ["uv", "run", "convo", "--db", seeded_db_path, "projects", "--format=json"],  # noqa: S607
        text=True,
    )
    data = json.loads(out)
    items = data.get("projects", {}).get("items") if "projects" in data else data.get("items", [])
    last_seens = [item["last_seen"] for item in items if item["last_seen"]]
    assert last_seens == sorted(last_seens, reverse=True)


def test_projects_prose_shows_terminal_escapes_as_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    seed_escaped_command(live)

    assert main(["projects"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    escaped = "/proj/\\x1b[8m/esc"
    assert f"\n{escaped}  " in out
    # The project column is as wide as the escaped text, not the raw text.
    assert f"\n{'-' * len(escaped)}  " in out


def test_projects_json_keeps_terminal_escapes_raw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    seed_escaped_command(live)

    assert main(["projects", "--json"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out  # json.dumps escapes it as \u001b
    (item,) = json.loads(out)["projects"]["items"]
    assert item["path"] == ESC_PROJECT
