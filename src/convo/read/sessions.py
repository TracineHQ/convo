"""`convo sessions` — list sessions with optional project/time filters."""

from __future__ import annotations

from dataclasses import dataclass

from convo.read._db_access import open_ro
from convo.read.filters import (
    has_entrypoint,
    interactive_sessions,
    top_level_sessions,
    until_iso,
)


@dataclass(frozen=True, slots=True)
class SessionRow:
    id: str
    project_path: str | None
    started_at: str | None
    ended_at: str | None
    message_count: int
    entrypoint: str | None = None
    """How the session was started (`cli`, `sdk-cli`, `sdk-py`, ...); None if unknown."""


def list_sessions(  # noqa: PLR0913 -- keyword-only filters
    db_path: str,
    *,
    project: str | None = None,
    since_iso: str | None = None,
    limit: int = 50,
    include_sdk: bool = False,
    include_subagents: bool = False,
) -> list[SessionRow]:
    """List sessions, optionally filtered by project + time, with msg counts.

    SDK sessions are left out unless `include_sdk`, and subagent sessions
    unless `include_subagents`.
    """
    conditions: list[str] = []
    params: list[object] = []

    if not include_subagents:
        conditions.append(top_level_sessions("s.id"))

    if project is not None:
        conditions.append("s.project_path = ?")
        params.append(project)

    until = until_iso()
    if since_iso is not None:
        conditions.append("s.started_at >= ? AND s.started_at <= ?")
        params.extend((since_iso, until))

    # Sessions dated more than five minutes ahead (written while a clock ran
    # fast) list after the rest, the same order `inspect --latest` picks from.
    params.extend((until, limit))

    ro = open_ro(db_path)
    try:
        sdk = interactive_sessions(ro, "s.id", include_sdk=include_sdk)
        if sdk is not None:
            conditions.append(sdk)
        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        entrypoint = "s.entrypoint" if has_entrypoint(ro) else "NULL"
        rows = ro.execute(
            f"SELECT s.id, s.project_path, s.started_at, s.ended_at, "  # noqa: S608
            f"       {entrypoint} AS entrypoint, "
            f"       (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id) AS msg_count "
            f"FROM sessions s "
            f"{where} "
            f"ORDER BY (s.started_at IS NULL OR s.started_at > ?), s.started_at DESC LIMIT ?",
            params,
        ).fetchall()
    finally:
        ro.close()

    return [
        SessionRow(
            id=str(r["id"]),
            project_path=None if r["project_path"] is None else str(r["project_path"]),
            started_at=None if r["started_at"] is None else str(r["started_at"]),
            ended_at=None if r["ended_at"] is None else str(r["ended_at"]),
            message_count=int(r["msg_count"]),
            entrypoint=None if r["entrypoint"] is None else str(r["entrypoint"]),
        )
        for r in rows
    ]
