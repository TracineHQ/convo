"""Shared filter parsing helpers for read-side commands."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from convo.db import ENTRYPOINT_SCHEMA_VERSION
from convo.intake.entrypoint import SDK_ENTRYPOINT_PREFIX
from convo.intake.subagents import SUBAGENT_SESSION_LIKE

if TYPE_CHECKING:
    import sqlite3

_SPAN_RE = re.compile(r"^(?P<n>[1-9][0-9]*)(?P<unit>[dhmswy])$")
# Each unit converts the integer to a number of days; we then build a
# `timedelta(days=...)` and bound the total against `_MAX_DAYS`. Using days
# uniformly keeps the overflow check trivial regardless of unit.
_UNIT_TO_DAYS: dict[str, float] = {
    "d": 1.0,
    "h": 1.0 / 24.0,
    "m": 1.0 / (24.0 * 60.0),
    "s": 1.0 / (24.0 * 60.0 * 60.0),
    "w": 7.0,
    # `y` is approximated as 365 days. Documented; leap years not corrected.
    "y": 365.0,
}

# Cap to 100 years per unit. `datetime.now(UTC) - timedelta(days=N)` overflows
# Python's `datetime.MINYEAR` for very large N; this bound is well within range
# and large enough that no realistic `--since` query bumps into it.
_MAX_DAYS: int = 36500

_ERR_INVALID_SPAN = (
    "invalid --since span: {value!r} (expected shorthand like 7d/24h/90m/30s/2w/1y "
    "or ISO date/datetime like 2026-04-01 or 2026-04-01T12:00:00Z)"
)
_ERR_OUT_OF_RANGE = "--since out of range; max is 36500 days"


def parse_span(s: str) -> timedelta:
    """Parse a span string into a timedelta.

    Accepted forms:
      - Shorthand: ``7d``, ``24h``, ``90m``, ``30s``, ``2w``, ``1y``
      - ISO date: ``2026-04-01``
      - ISO datetime: ``2026-04-01T12:00:00Z`` or ``2026-04-01T12:00:00+00:00``

    Returns the timedelta from the parsed instant until "now" (UTC). For ISO
    dates in the future, the returned span is negative; callers may interpret
    that as a zero-width window.
    """
    match = _SPAN_RE.match(s)
    if match is not None:
        n = int(match.group("n"))
        unit = match.group("unit")
        days = n * _UNIT_TO_DAYS[unit]
        if days > _MAX_DAYS:
            raise ValueError(_ERR_OUT_OF_RANGE)
        return timedelta(days=days)

    # Try ISO. Python 3.12+ fromisoformat accepts the trailing Z.
    try:
        parsed = datetime.fromisoformat(s.strip())
    except ValueError as exc:
        raise ValueError(_ERR_INVALID_SPAN.format(value=s)) from exc

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return datetime.now(UTC) - parsed


def since_iso(since: timedelta | None) -> str | None:
    """Format `since` as an ISO timestamp suitable for WHERE clauses.

    Stored timestamps are ISO-8601 with `Z` suffix and carry fractional seconds
    (e.g. ``2024-04-30T14:23:45.123Z``). SQLite compares TEXT lexicographically;
    ASCII ``.`` (0x2E) is less than ``Z`` (0x5A), so a cutoff formatted without
    a fractional component (``...:45Z``) sorts AFTER any same-second timestamp
    that does carry one (``...:45.123Z``), silently excluding rows on the
    cutoff second from ``--since`` windows. We therefore include a ``.``
    followed by microseconds in the cutoff so lexicographic ordering matches
    real-world stored values.
    """
    if since is None:
        return None
    cutoff = datetime.now(UTC) - since
    return cutoff.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# How far past now a --since window reaches, for a transcript written on a
# clock slightly ahead of this one.
FUTURE_SKEW = timedelta(minutes=5)


def until_iso() -> str:
    """The upper bound that goes with `since_iso`: now, plus a little clock skew.

    A --since window ends five minutes past now. Without this bound a row
    dated later, such as a transcript written while the clock ran fast, falls
    inside every window.
    Same format as `since_iso`, so the TEXT comparison holds.
    """
    return (datetime.now(UTC) + FUTURE_SKEW).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# Sessions whose entrypoint marks a programmatic run (see convo.intake.entrypoint).
# These fragments are spliced into callers' WHERE clauses, so they can't take
# bind parameters; the only interpolated values are module constants.
_SDK_LIKE = f"entrypoint LIKE '{SDK_ENTRYPOINT_PREFIX}%'"
_SDK_ROOT_IDS = "SELECT id FROM sessions WHERE " + _SDK_LIKE  # noqa: S608
# A subagent session (`<agent>.<parent>`, see convo.intake.subagents) belongs
# to its parent: it is SDK when the parent is, whatever its own lines say.
_SDK_SESSION_IDS = (
    f"{_SDK_ROOT_IDS} UNION SELECT id FROM sessions "  # noqa: S608
    f"WHERE id LIKE '{SUBAGENT_SESSION_LIKE}' "
    f"AND substr(id, instr(id, '.') + 1) IN ({_SDK_ROOT_IDS})"
)
_SDK_FILE_IDS = f"SELECT source_file_id FROM sessions WHERE id IN ({_SDK_SESSION_IDS})"  # noqa: S608


def has_entrypoint(conn: sqlite3.Connection) -> bool:
    """True if the DB's schema has `sessions.entrypoint` (migration 0007)."""
    version: int = conn.execute("PRAGMA user_version").fetchone()[0]
    return version >= ENTRYPOINT_SCHEMA_VERSION


def interactive_sessions(
    conn: sqlite3.Connection,
    session_col: str = "id",
    *,
    include_sdk: bool = False,
) -> str | None:
    """Return a WHERE fragment that drops SDK sessions, or None to keep every row.

    `session_col` names the column holding a session id in the caller's query
    (`id` on `sessions`, `s.id`, `tc.session_id`, ...); it must be a fixed
    identifier, never user input. A session counts as SDK when its entrypoint
    starts with `sdk-`, and a subagent session counts as SDK when its parent
    does; NULL (unknown) and `cli` are kept. On a DB older than migration 0007
    there is no entrypoint to filter on, so every row is kept.
    """
    if include_sdk or not has_entrypoint(conn):
        return None
    return f"{session_col} NOT IN ({_SDK_SESSION_IDS})"


def interactive_files(
    conn: sqlite3.Connection,
    file_col: str = "id",
    *,
    include_sdk: bool = False,
) -> str | None:
    """Like `interactive_sessions`, keyed on a `source_files.id` column.

    Drops the transcripts that created an SDK session, its subagents' included.
    """
    if include_sdk or not has_entrypoint(conn):
        return None
    return f"{file_col} NOT IN ({_SDK_FILE_IDS})"


def top_level_sessions(column: str = "id") -> str:
    """SQL condition keeping top-level sessions, given the `sessions.id` column to test.

    Subagent sessions (see `convo.intake.subagents`) have a dot in their id.
    Commands that count sessions apply this unless asked to include subagents.
    """
    return f"{column} NOT LIKE '{SUBAGENT_SESSION_LIKE}'"


def like_literal(value: str) -> str:
    r"""Escape `value` for a LIKE pattern written with `ESCAPE '\'`.

    LIKE reads `%` and `_` in a pattern as wildcards, so a value holding them
    would match other text: `--project _` would match every project.
    """
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class ProjectResolveError(ValueError):
    """Raised when --project cannot be resolved unambiguously."""


def resolve_project_path(
    conn: sqlite3.Connection,
    value: str,
    *,
    include_subagents: bool = False,
) -> str:
    """Resolve a --project value to an exact project_path.

    Tries in order:
      1. Exact match on sessions.project_path
      2. Basename match (last path component)
      3. Substring match anywhere in path

    Trailing path separators are ignored, so ``/x/eval-kit/`` names
    /x/eval-kit.

    Only top-level sessions name projects unless `include_subagents`: a
    subagent can run in its own worktree, and that path would otherwise make
    a substring like `repo` ambiguous.

    Raises :class:`ProjectResolveError` if ambiguous (multiple matches)
    or if no candidates exist.
    """
    scope = "" if include_subagents else " AND " + top_level_sessions()

    # Shell tab completion appends a separator. Left on, `/x/eval-kit/` misses
    # the exact and basename matches and the substring match picks
    # /x/eval-kit/python. A bare root ("/", "C:\") is kept for the exact match:
    # stripped, "/" would be empty.
    name = value.rstrip("/\\") or value

    # 1. Exact match, as typed or without the trailing separator
    exact_sql = "SELECT DISTINCT project_path FROM sessions WHERE project_path = ?"
    for exact in dict.fromkeys((value, name)):
        row = conn.execute(exact_sql + scope, (exact,)).fetchone()
        if row is not None:
            return str(row[0])

    # 2. Basename match: last path component equals value. An exact basename
    # beats substring matches, so `eval-kit` picks /x/eval-kit over
    # /x/eval-kit/python. substr() is 1-indexed: the last len(value) + 1
    # characters start at length(path) - length(value).
    basename_sql = (
        "SELECT DISTINCT project_path FROM sessions "
        "WHERE project_path IS NOT NULL "
        "AND substr(project_path, length(project_path) - length(?)) "
        "= ('/' || ?)"
    )
    candidates_basename = [str(r[0]) for r in conn.execute(basename_sql + scope, (name, name))]
    if len(candidates_basename) == 1:
        return candidates_basename[0]
    if len(candidates_basename) > 1:
        candidates_str = ", ".join(candidates_basename)
        msg = f"--project {value!r} is ambiguous; candidates: {candidates_str}"
        raise ProjectResolveError(msg)

    # 3. Substring match anywhere, with `%` and `_` in the value taken literally
    substring_sql = (
        "SELECT DISTINCT project_path FROM sessions WHERE project_path LIKE ? ESCAPE '\\'"
    )
    candidates_substring = [
        str(r[0]) for r in conn.execute(substring_sql + scope, (f"%{like_literal(name)}%",))
    ]
    if len(candidates_substring) == 1:
        return candidates_substring[0]
    if len(candidates_substring) > 1:
        candidates_str = ", ".join(candidates_substring)
        msg = f"--project {value!r} is ambiguous; candidates: {candidates_str}"
        raise ProjectResolveError(msg)

    msg = (
        f"--project {value!r} matched no known project. Run `convo projects` to list valid values."
    )
    raise ProjectResolveError(msg)
