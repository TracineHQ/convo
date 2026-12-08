"""`--since` windows in `summary`, `diff` and `stats` read the window, not the history.

The first-message lookup behind the commands family grouped every message in
the DB before the window applied, and tool calls were filtered on an
unindexed `started_at`, so a one-week window over a long history cost about
as much as all time. These tests count SQLite VM steps, which do not depend
on machine speed, and check that history outside the window barely moves the
count.
"""

from __future__ import annotations

import importlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from convo.analytics.diff import DiffReport, compute_diff
from convo.analytics.stats_commands import stats_commands
from convo.analytics.stats_tools import stats_tools
from convo.analytics.summary import gather_summary
from convo.read._db_access import open_ro

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable
    from pathlib import Path

    from convo.db import Database

_READERS = ("diff", "stats_commands", "stats_files", "stats_model", "stats_sessions", "stats_tools")
_STEPS_PER_CALL = 100
_WEEK = timedelta(days=7)
# Each history batch is 10 sessions of 400 messages and 200 tool calls.
_OLD_SESSIONS = 10
_OLD_MESSAGES = 400
# Doubling the history outside the window used to about double the count. It
# may still grow a little: the SDK-session filter lists every session.
_MAX_GROWTH = 1.25


class _StepCounter:
    """SQLite progress handler: counts calls, never interrupts."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> int:
        self.calls += 1
        return 0


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch) -> _StepCounter:
    counter = _StepCounter()

    def counted_open_ro(path: Path | str) -> sqlite3.Connection:
        conn = open_ro(path)
        conn.set_progress_handler(counter, _STEPS_PER_CALL)
        return conn

    for name in _READERS:
        monkeypatch.setattr(
            importlib.import_module(f"convo.analytics.{name}"), "open_ro", counted_open_ro
        )
    return counter


def _iso(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _seed(db: Database, *, prefix: str, sessions: int, messages: int, start: datetime) -> None:
    """Sessions alternating user and assistant messages; each assistant one makes a tool call."""
    assert db.conn is not None
    conn = db.conn
    for i in range(sessions):
        sid = f"{prefix}-{i:04d}"
        stamps = [_iso(start + timedelta(minutes=i, seconds=n)) for n in range(messages)]
        cur = conn.execute(
            "INSERT INTO source_files(path, size, mtime_ns, last_indexed_at) VALUES (?, 1, 1, ?)",
            (f"/data/{sid}.jsonl", stamps[0]),
        )
        conn.execute(
            "INSERT INTO sessions(id, source_file_id, project_path, started_at, ended_at, model, "
            "entrypoint) VALUES (?, ?, '/work/app', ?, ?, 'claude-test', 'cli')",
            (sid, cur.lastrowid, stamps[0], stamps[-1]),
        )
        conn.executemany(
            "INSERT INTO messages(id, session_id, role, seq, timestamp, content, raw_json) "
            "VALUES (?, ?, ?, ?, ?, ?, '{}')",
            [
                (
                    f"{sid}-m{n}",
                    sid,
                    "user" if n % 2 == 0 else "assistant",
                    n,
                    stamps[n],
                    f"step {n}",
                )
                for n in range(messages)
            ],
        )
        calls = [n for n in range(messages) if n % 2 == 1]
        conn.executemany(
            "INSERT INTO tool_calls(id, message_id, session_id, seq, name, input_json, started_at) "
            "VALUES (?, ?, ?, ?, ?, '{}', ?)",
            [
                (f"{sid}-t{n}", f"{sid}-m{n}", sid, n, ("Bash", "Read")[n % 4 // 2], stamps[n])
                for n in calls
            ],
        )
        conn.executemany(
            "INSERT INTO tool_results(tool_call_id, message_id, is_error) VALUES (?, ?, ?)",
            [(f"{sid}-t{n}", f"{sid}-m{n}", int(n % 10 == 1)) for n in calls],
        )
    conn.commit()


def _without_bounds(report: DiffReport) -> tuple[object, ...]:
    """The diff minus its window bounds, which move with the clock between runs."""
    return (
        report.deltas,
        replace(report.current, lower="", upper=""),
        replace(report.previous, lower="", upper=""),
    )


_REPORTS: dict[str, Callable[[Database], object]] = {
    "summary": lambda db: gather_summary(db, since=_WEEK),
    "diff": lambda db: _without_bounds(compute_diff(db, span=_WEEK)),
    "stats tools": lambda db: stats_tools(db, since=_WEEK),
    "stats commands": lambda db: stats_commands(db, since=_WEEK),
}


@pytest.mark.parametrize("report", sorted(_REPORTS))
def test_window_cost_does_not_follow_history(
    db: Database, steps: _StepCounter, report: str
) -> None:
    now = datetime.now(UTC)
    run = _REPORTS[report]
    _seed(db, prefix="recent", sessions=3, messages=40, start=now - timedelta(days=1))
    _seed(
        db,
        prefix="old-a",
        sessions=_OLD_SESSIONS,
        messages=_OLD_MESSAGES,
        start=now - timedelta(days=400),
    )
    first = run(db)
    before = steps.calls

    _seed(
        db,
        prefix="old-b",
        sessions=_OLD_SESSIONS,
        messages=_OLD_MESSAGES,
        start=now - timedelta(days=500),
    )
    steps.calls = 0
    second = run(db)

    assert second == first
    assert steps.calls <= before * _MAX_GROWTH, (
        f"{report} --since 7d took {steps.calls} x {_STEPS_PER_CALL} VM steps after doubling the "
        f"history outside the window, {before} x {_STEPS_PER_CALL} before"
    )
