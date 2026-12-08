"""Integration tests for `convo tools`."""

from __future__ import annotations

import json
import subprocess
from typing import TYPE_CHECKING

from convo.cli import main
from tests._seed import ESC_TOOL, seed_escaped_command

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def test_tools_lists_distinct(seeded_db_path: str) -> None:
    cmd = ["uv", "run", "convo", "--db", seeded_db_path, "tools", "--format=json"]
    out = subprocess.check_output(cmd, text=True)  # noqa: S603
    data = json.loads(out)
    items = data.get("tools", {}).get("items") if "tools" in data else data.get("items", [])
    assert len(items) >= 2  # seeded fixture has Bash, Read, Edit
    for t in items:
        assert "name" in t
        assert "calls" in t
        assert "last_seen" in t


def test_tools_prose_default(seeded_db_path: str) -> None:
    cmd = ["uv", "run", "convo", "--db", seeded_db_path, "tools"]
    out = subprocess.check_output(cmd, text=True)  # noqa: S603
    # Should contain at least one tool from the seed (Bash/Read/Edit).
    assert "Bash" in out or "Read" in out or "Edit" in out


def test_tools_sorted_by_recency(seeded_db_path: str) -> None:
    cmd = ["uv", "run", "convo", "--db", seeded_db_path, "tools", "--format=json"]
    out = subprocess.check_output(cmd, text=True)  # noqa: S603
    data = json.loads(out)
    items = data.get("tools", {}).get("items") if "tools" in data else data.get("items", [])
    last_seens = [item["last_seen"] for item in items if item["last_seen"]]
    assert last_seens == sorted(last_seens, reverse=True)


def test_tools_prose_shows_terminal_escapes_as_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    seed_escaped_command(live)

    assert main(["tools"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    escaped = "Bash\\x1b[2J"
    assert f"\n{escaped}  " in out
    # The tool column is as wide as the escaped text, not the raw text.
    assert f"\n{'-' * len(escaped)}  " in out


def test_tools_json_keeps_terminal_escapes_raw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    live = tmp_path / "convo.db"
    monkeypatch.setenv("CONVO_DB", str(live))
    seed_escaped_command(live)

    assert main(["tools", "--json"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out  # json.dumps escapes it as \u001b
    (item,) = json.loads(out)["tools"]["items"]
    assert item["name"] == ESC_TOOL
