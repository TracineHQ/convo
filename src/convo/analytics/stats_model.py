"""`convo stats model` — sessions-per-model histogram + null/unknown count."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from convo.read._db_access import open_ro
from convo.read.filters import interactive_sessions, since_iso, top_level_sessions, until_iso

if TYPE_CHECKING:
    from datetime import timedelta

    from convo.db import Database


@dataclass(frozen=True, slots=True)
class ModelCount:
    """One row of the model histogram."""

    model: str
    session_count: int


@dataclass(frozen=True, slots=True)
class ModelReport:
    """Aggregate session-by-model stats."""

    total: int
    null_count: int
    by_model: tuple[ModelCount, ...]


def stats_model(
    db: Database,
    *,
    since: timedelta | None = None,
    project: str | None = None,
    include_sdk: bool = False,
    include_subagents: bool = False,
) -> ModelReport:
    """Histogram of sessions per `sessions.model`. Null/empty rolled up separately.

    SDK sessions are left out unless `include_sdk`, and subagent sessions
    unless `include_subagents`.
    """
    cutoff = since_iso(since)
    ro = open_ro(db.path)
    try:
        where: list[str] = []
        params: list[object] = []
        if not include_subagents:
            where.append(top_level_sessions())
        if cutoff is not None:
            where.append("started_at IS NOT NULL AND started_at >= ? AND started_at <= ?")
            params.extend((cutoff, until_iso()))
        if project is not None:
            where.append("project_path = ?")
            params.append(project)
        sdk = interactive_sessions(ro, include_sdk=include_sdk)
        if sdk is not None:
            where.append(sdk)
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""

        base_sql = "SELECT model, COUNT(*) AS n FROM sessions"
        sql = base_sql + where_sql + " GROUP BY model ORDER BY n DESC, model"
        rows = ro.execute(sql, params).fetchall()
    finally:
        ro.close()

    null_count = 0
    by_model: list[ModelCount] = []
    total = 0
    for r in rows:
        n = int(r["n"])
        total += n
        model = r["model"]
        if model is None or str(model).strip() == "":
            null_count += n
            continue
        by_model.append(ModelCount(model=str(model), session_count=n))
    return ModelReport(
        total=total,
        null_count=null_count,
        by_model=tuple(by_model),
    )
