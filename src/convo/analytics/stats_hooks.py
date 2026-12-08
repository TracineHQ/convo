"""`convo stats hooks` — guard decision frequency by hook and decision."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

from convo.read._db_access import open_ro
from convo.read.filters import interactive_sessions, since_iso, until_iso

if TYPE_CHECKING:
    from datetime import timedelta

    from convo.db import Database


_TOP_HOOK_LIMIT: int = 20


@dataclass(frozen=True, slots=True)
class HookFreq:
    """One row of hook decision counts."""

    hook_id: str
    count: int


@dataclass(frozen=True, slots=True)
class DecisionFreq:
    """Count of one decision verb across all hooks."""

    decision: str
    count: int


@dataclass(frozen=True, slots=True)
class HooksReport:
    """Aggregate guard decision statistics over a (since, project) window."""

    total: int
    top_by_hook: tuple[HookFreq, ...]
    by_decision: tuple[DecisionFreq, ...]


def stats_hooks(
    db: Database,
    *,
    since: timedelta | None = None,
    project: str | None = None,
    include_sdk: bool = False,
) -> HooksReport:
    """Compute guard decision aggregates over the indexed log.

    Decisions logged in SDK sessions are left out unless `include_sdk`.
    """
    db_path = db.path
    where_parts: list[str] = []
    params: list[object] = []
    if since is not None:
        where_parts.append("timestamp >= ? AND timestamp <= ?")
        params.extend((since_iso(since), until_iso()))
    if project is not None:
        where_parts.append("cwd = ?")
        params.append(project)

    # WHERE clause is composed from a fixed allow-list of fragments
    # (`timestamp >= ? AND timestamp <= ?`, `cwd = ?`, the SDK filter); all user-supplied values
    # are bound via `?` placeholders. Same pattern used by other stats_*.py modules.
    with contextlib.closing(open_ro(db_path)) as conn:
        sdk = interactive_sessions(conn, "session_id", include_sdk=include_sdk)
        if sdk is not None:
            where_parts.append(sdk)
        where = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        total = conn.execute(
            f"SELECT COUNT(*) FROM guard_decisions {where}",  # noqa: S608
            params,
        ).fetchone()[0]

        hooks = conn.execute(
            f"SELECT hook_id, COUNT(*) AS count FROM guard_decisions {where} "  # noqa: S608
            f"GROUP BY hook_id ORDER BY count DESC, hook_id LIMIT ?",
            (*params, _TOP_HOOK_LIMIT),
        ).fetchall()
        decisions = conn.execute(
            f"SELECT decision, COUNT(*) AS count FROM guard_decisions {where} "  # noqa: S608
            f"GROUP BY decision ORDER BY count DESC, decision",
            params,
        ).fetchall()

    return HooksReport(
        total=int(total),
        top_by_hook=tuple(HookFreq(hook_id=r["hook_id"], count=int(r["count"])) for r in hooks),
        by_decision=tuple(
            DecisionFreq(decision=r["decision"], count=int(r["count"])) for r in decisions
        ),
    )
