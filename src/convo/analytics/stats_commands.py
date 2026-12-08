"""`convo stats commands` — frequency of "first user message" across sessions.

A "command" is the first user message of a session (lowest seq among
`messages WHERE role='user'` per session). Groups are formed after normalizing
whitespace and truncating to 80 chars so near-duplicates collapse.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from convo.analytics._constants import FIRST_USER_SEQ
from convo.read._db_access import open_ro
from convo.read.filters import interactive_sessions, since_iso, top_level_sessions, until_iso

if TYPE_CHECKING:
    import sqlite3
    from datetime import timedelta

    from convo.db import Database


_TOP_LIMIT: int = 20
_TRUNC_LEN: int = 80
_WS_RE = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class CommandFreq:
    """One row of the commands histogram."""

    command: str
    count: int


@dataclass(frozen=True, slots=True)
class CommandsReport:
    """Aggregate "first user message" frequency over a (since, project) window."""

    total: int
    top_commands: tuple[CommandFreq, ...]


def stats_commands(
    db: Database,
    *,
    since: timedelta | None = None,
    project: str | None = None,
    include_sdk: bool = False,
    include_subagents: bool = False,
) -> CommandsReport:
    """Return the top-N first-user-message commands.

    SDK sessions are left out unless `include_sdk`. A subagent session's first
    user message is the prompt its parent handed it, not a command, so those
    sessions are left out unless `include_subagents`.
    """
    ro = open_ro(db.path)
    try:
        rows = _first_messages(
            ro,
            since=since,
            project=project,
            include_sdk=include_sdk,
            include_subagents=include_subagents,
        )
    finally:
        ro.close()

    counts: dict[str, int] = {}
    for r in rows:
        raw = r["content"]
        normalized = _normalize(raw if raw is not None else "")
        counts[normalized] = counts.get(normalized, 0) + 1

    items = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    top = tuple(CommandFreq(command=k, count=v) for k, v in items[:_TOP_LIMIT])
    total = sum(counts.values())
    return CommandsReport(total=total, top_commands=top)


def _first_messages(
    conn: sqlite3.Connection,
    *,
    since: timedelta | None,
    project: str | None,
    include_sdk: bool,
    include_subagents: bool,
) -> list[sqlite3.Row]:
    cutoff = since_iso(since)
    where: list[str] = ["m.role = 'user'"]
    params: list[object] = []
    if not include_subagents:
        where.append(top_level_sessions("s.id"))
    if cutoff is not None:
        where.append("m.timestamp IS NOT NULL AND m.timestamp >= ? AND m.timestamp <= ?")
        params.extend((cutoff, until_iso()))
    if project is not None:
        where.append("s.project_path = ?")
        params.append(project)
    sdk = interactive_sessions(conn, "s.id", include_sdk=include_sdk)
    if sdk is not None:
        where.append(sdk)

    # WHERE clause is built from a fixed allow-list above; binds are parameterized.
    where_sql = " AND ".join(where)
    if cutoff is not None and _window_is_narrow(conn, cutoff):
        # Window-bounded: see FIRST_USER_SEQ.
        windowed_sql = (
            "SELECT m.content AS content "
            "FROM messages m "
            "JOIN sessions s ON s.id = m.session_id "
            "WHERE " + where_sql + " AND m.seq = " + FIRST_USER_SEQ
        )
        return conn.execute(windowed_sql, params).fetchall()
    # All time, or a window that holds most of it: for each session, find the
    # MIN(seq) among that session's user messages, then JOIN back to fetch
    # the content. Both forms return the same rows.
    base_sql = (
        "SELECT m.content AS content "
        "FROM messages m "
        "JOIN sessions s ON s.id = m.session_id "
        "JOIN ("
        "    SELECT session_id, MIN(seq) AS min_seq "
        "    FROM messages "
        "    WHERE role = 'user' "
        "    GROUP BY session_id"
        ") first ON first.session_id = m.session_id AND first.min_seq = m.seq "
        "WHERE "
    )
    sql = base_sql + where_sql
    return conn.execute(sql, params).fetchall()


def _window_is_narrow(conn: sqlite3.Connection, cutoff: str) -> bool:
    """True if fewer than half the sessions started at or after `cutoff`.

    The per-session lookup (FIRST_USER_SEQ) costs about twice as much per
    message as grouping the whole history, so it wins only while the window
    holds less than about half of it. Session start times stand in for where
    the messages fall; a wrong guess costs time, never rows.
    """
    row = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(started_at >= ?), 0) FROM sessions", (cutoff,)
    ).fetchone()
    total, inside = int(row[0]), int(row[1])
    return inside * 2 < total


def _normalize(content: str) -> str:
    """Collapse whitespace, strip, truncate to 80 chars."""
    collapsed = _WS_RE.sub(" ", content).strip()
    if len(collapsed) > _TRUNC_LEN:
        return collapsed[:_TRUNC_LEN]
    return collapsed
