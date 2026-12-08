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


_PAST = "11111111-0000-4000-8000-000000000000"
_SOON = "22222222-0000-4000-8000-000000000000"
_FAR = "33333333-0000-4000-8000-000000000000"


@pytest.fixture
def future_dated(projects: Path, capsys: pytest.CaptureFixture[str]) -> Path:
    """One session an hour ago, one dated three days ahead and one at the end of 9999."""
    now = datetime.now(UTC)
    _write_session(projects, _PAST, [now - timedelta(hours=1), now - timedelta(minutes=59)])
    _write_session(projects, _SOON, [now + timedelta(days=3), now + timedelta(days=3, minutes=1)])
    end_of_time = datetime(9999, 12, 31, 23, 59, 58, tzinfo=UTC)
    _write_session(projects, _FAR, [end_of_time, end_of_time + timedelta(seconds=1)])
    _index(projects, capsys)
    return projects


@pytest.mark.usefixtures("future_dated")
def test_inspect_latest_skips_future_dated_sessions(capsys: pytest.CaptureFixture[str]) -> None:
    assert _json(capsys, "inspect", "--latest")["inspect"]["session"]["id"] == _PAST
    # Still reachable by id.
    assert _json(capsys, "inspect", "33333333")["inspect"]["session"]["id"] == _FAR


@pytest.mark.usefixtures("future_dated")
def test_since_windows_end_now(capsys: pytest.CaptureFixture[str]) -> None:
    listed = _json(capsys, "sessions", "--since", "1d")["sessions"]["items"]
    assert [s["id"] for s in listed] == [_PAST]

    stats_total = _json(capsys, "stats", "sessions", "--since", "1d")["stats"]["total"]
    diff_count = _json(capsys, "diff", "--since", "1d")["diff"]["current"]["sessions_count"]
    assert stats_total == diff_count == 1

    hits = _json(capsys, "search", "kafka", "--since", "1d")["search"]["hits"]
    assert {h["session_id"] for h in hits} == {_PAST}

    model = _json(capsys, "stats", "model", "--since", "1d")["stats"]
    assert model["total"] == 1


@pytest.mark.usefixtures("future_dated")
def test_plain_sessions_list_puts_future_dated_sessions_last(
    capsys: pytest.CaptureFixture[str],
) -> None:
    listed = _json(capsys, "sessions")["sessions"]["items"]
    assert [s["id"] for s in listed] == [_PAST, _FAR, _SOON]
    # The first row is the session `inspect --latest` opens.
    assert _json(capsys, "inspect", "--latest")["inspect"]["session"]["id"] == listed[0]["id"]


def test_since_window_allows_the_same_skew_in_diff(
    projects: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    now = datetime.now(UTC)
    _write_session(projects, _PAST, [now - timedelta(hours=1), now - timedelta(minutes=59)])
    ahead = now + timedelta(minutes=2)
    _write_session(projects, _SOON, [ahead, ahead + timedelta(seconds=30)])
    _index(projects, capsys)

    stats_total = _json(capsys, "stats", "sessions", "--since", "1d")["stats"]["total"]
    diff_count = _json(capsys, "diff", "--since", "1d")["diff"]["current"]["sessions_count"]
    assert stats_total == diff_count == 2


def test_inspect_latest_falls_back_to_a_future_dated_session(
    projects: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    soon = datetime.now(UTC) + timedelta(days=3)
    _write_session(projects, _SOON, [soon, soon + timedelta(minutes=1)])
    _index(projects, capsys)
    assert _json(capsys, "inspect", "--latest")["inspect"]["session"]["id"] == _SOON
