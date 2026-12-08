"""Transcripts whose timestamps a wrong clock wrote: stepped back mid-session or in the future."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest

from convo.cli import main

if TYPE_CHECKING:
    from pathlib import Path


def _iso(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts.microsecond // 1000:03d}Z"


def _write_session(projects: Path, sid: str, stamps: list[datetime]) -> None:
    lines = []
    for k, ts in enumerate(stamps):
        role = "user" if k % 2 == 0 else "assistant"
        message: dict[str, Any] = (
            {"role": "user", "content": f"kafka turn {k}"}
            if role == "user"
            else {"role": "assistant", "content": [{"type": "text", "text": f"kafka reply {k}"}]}
        )
        record = {
            "type": role,
            "uuid": f"{sid}-{k}",
            "parentUuid": None,
            "sessionId": sid,
            "timestamp": _iso(ts),
            "cwd": "/work/proj",
            "message": message,
        }
        lines.append(json.dumps(record))
    path = projects / "-work-proj" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.fixture
def projects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CONVO_DB", str(tmp_path / "convo.db"))
    root = tmp_path / "projects"
    root.mkdir()
    return root


def _index(projects: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["index", "--projects-dir", str(projects), "--json"]) == 0
    capsys.readouterr()


def _json(capsys: pytest.CaptureFixture[str], *argv: str) -> dict[str, Any]:
    assert main([*argv, "--json"]) == 0
    payload: dict[str, Any] = json.loads(capsys.readouterr().out)
    return payload


def test_clock_stepped_back_mid_session_gives_no_negative_duration(
    projects: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    start = datetime.now(UTC) - timedelta(hours=2)
    # The clock steps back about an hour after the first record.
    stepped_back = [start, start - timedelta(minutes=58), start - timedelta(minutes=57)]
    _write_session(projects, "aaaa0000-0000-4000-8000-000000000000", stepped_back)
    _index(projects, capsys)

    stats = _json(capsys, "stats", "sessions")["stats"]
    assert stats["sessions_with_duration"] == 1
    assert stats["median_duration_s"] == 0

    summary = _json(capsys, "summary")["summary"]["sessions"]
    assert summary["median_duration_s"] == 0

    current = _json(capsys, "diff", "--since", "1d")["diff"]["current"]
    assert current["sessions_count"] == 1
    assert current["sessions_median_seconds"] == 0

    inspect = _json(capsys, "inspect", "aaaa0000")["inspect"]
    assert inspect["session"]["ended_at"] < inspect["session"]["started_at"]
