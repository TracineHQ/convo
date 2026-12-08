"""Tests for `stats_commands` analytics family."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from convo.analytics import stats_commands
from convo.read.filters import since_iso
from tests._seed import seed_message, seed_session, seed_source_file

if TYPE_CHECKING:
    from pytest_mock import MockerFixture

    from convo.db import Database

# The package re-exports the function under the module's name.
stats_commands_module = importlib.import_module("convo.analytics.stats_commands")


def _seed_first_messages(db: Database, *, sid: str, contents: list[str]) -> None:
    """Seed a session with given message contents in order. Role=user."""
    sfid = seed_source_file(db, path=f"/data/{sid}.jsonl")
    seed_session(db, sfid, sid=sid)
    assert db.conn is not None
    for i, content in enumerate(contents):
        db.conn.execute(
            "INSERT INTO messages(id, session_id, parent_id, role, seq, content, raw_json) "
            "VALUES (?, ?, NULL, 'user', ?, ?, '{}')",
            (f"{sid}_m{i}", sid, i, content),
        )
    db.conn.commit()


def test_stats_commands_top_frequency_and_whitespace_collapse(db: Database) -> None:
    # 4 sessions; first user messages collapse: "foo bar" / "foo  bar" / "foo\tbar"
    # all become "foo bar". Plus one distinct "baz".
    _seed_first_messages(db, sid="s1", contents=["foo bar"])
    _seed_first_messages(db, sid="s2", contents=["foo  bar"])
    _seed_first_messages(db, sid="s3", contents=["foo\tbar"])
    _seed_first_messages(db, sid="s4", contents=["baz"])

    report = stats_commands(db)
    assert report.total == 4
    counts = {c.command: c.count for c in report.top_commands}
    assert counts == {"foo bar": 3, "baz": 1}
    # Order: foo bar (3) before baz (1).
    assert report.top_commands[0].command == "foo bar"


def test_stats_commands_truncates_to_80_chars(db: Database) -> None:
    long = "x" * 100
    _seed_first_messages(db, sid="sl", contents=[long])
    report = stats_commands(db)
    assert len(report.top_commands) == 1
    assert len(report.top_commands[0].command) == 80
    assert report.top_commands[0].command == "x" * 80


def test_stats_commands_uses_first_user_message_only(db: Database) -> None:
    # Session has 3 user messages; only seq=0 counts as the "command".
    _seed_first_messages(db, sid="s1", contents=["start", "middle", "end"])
    _seed_first_messages(db, sid="s2", contents=["start"])
    report = stats_commands(db)
    assert report.total == 2
    counts = {c.command: c.count for c in report.top_commands}
    assert counts == {"start": 2}


def test_stats_commands_empty_db(db: Database) -> None:
    report = stats_commands(db)
    assert report.total == 0
    assert report.top_commands == ()


def _ts(days_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _seed_windowed(db: Database, *, sid: str, rows: list[tuple[str, int, str, float]]) -> None:
    """Seed a session from (role, seq, content, days_ago) rows; it starts at the first."""
    sfid = seed_source_file(db, path=f"/data/{sid}.jsonl")
    seed_session(db, sfid, sid=sid, started_at=_ts(rows[0][3]))
    for role, seq, content, days_ago in rows:
        seed_message(
            db,
            sid,
            mid=f"{sid}_m{seq}",
            role=role,
            seq=seq,
            content=content,
            timestamp=_ts(days_ago),
        )


@pytest.mark.parametrize("narrow", [True, False], ids=["per_session_lookup", "grouped"])
def test_stats_commands_window_counts_only_sessions_whose_first_user_message_is_inside(
    db: Database, mocker: MockerFixture, *, narrow: bool
) -> None:
    # A: first user message 10 days ago, a later one inside the window.
    _seed_windowed(db, sid="a", rows=[("user", 0, "a first", 10), ("user", 1, "a later", 1)])
    # B: a system row at seq 0, then its first user message inside the window.
    _seed_windowed(db, sid="b", rows=[("system", 0, "b meta", 1), ("user", 1, "b first", 1)])
    # Both query forms must return the same rows; pin each in turn.
    mocker.patch.object(
        stats_commands_module, "_window_is_narrow", autospec=True, return_value=narrow
    )

    report = stats_commands(db, since=timedelta(days=7))

    assert report.total == 1
    assert {c.command: c.count for c in report.top_commands} == {"b first": 1}


def test_window_is_narrow_while_under_half_the_sessions_started_inside(db: Database) -> None:
    _seed_windowed(db, sid="recent", rows=[("user", 0, "x", 1)])
    for n in range(2):
        _seed_windowed(db, sid=f"old{n}", rows=[("user", 0, "x", 400)])
    assert db.conn is not None
    cutoff = since_iso(timedelta(days=7))
    assert cutoff is not None

    assert stats_commands_module._window_is_narrow(db.conn, cutoff)
    _seed_windowed(db, sid="recent2", rows=[("user", 0, "x", 2)])
    assert not stats_commands_module._window_is_narrow(db.conn, cutoff)
