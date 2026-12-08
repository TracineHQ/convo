"""`convo inspect` — render a single session: header + message timeline."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from convo.intake.subagents import SUBAGENT_SESSION_LIKE
from convo.read._db_access import open_ro
from convo.read.filters import has_entrypoint, until_iso
from convo.read.prose import TimelineEvent

if TYPE_CHECKING:
    import sqlite3

    from convo.db import Database


_ERR_NO_MATCH = "no session matches {prefix}"
_ERR_AMBIGUOUS = "session id {prefix} is ambiguous; candidates: {candidates}"
_ERR_NO_SESSIONS = "no sessions in DB"
_ERR_RANGE_ORDER = "--from-message ({lo}) is greater than --to-message ({hi})"
_ERR_RANGE_BEYOND_END = "--from-message {lo} is beyond the last message (session has {total})"
_MORE_MARKER = "... (and more)"

_RESOLVE_LIMIT: int = 5
_DEFAULT_MESSAGE_CAP: int = 50
# Stay under SQLite's bound-parameter limit (999 on older builds).
_TOOL_CALL_ID_CHUNK: int = 500

# Base SQL fragments — kept as plain string constants so S608 does not fire on
# the dynamic callers that append a LIMIT clause or IN-list placeholders.
# Message order within a session. `position` (1-indexed) in inspect and
# search is the row number under exactly this ordering; `id` breaks
# (seq, timestamp) ties so the order is deterministic.
MESSAGE_ORDER_BY = "seq, timestamp, id"
_MSG_SELECT = (
    "SELECT id, role, timestamp, content, seq"
    " FROM messages WHERE session_id = ?"
    " ORDER BY seq, timestamp, id"
)
_TC_SELECT_BASE = (
    "SELECT id, message_id, name, input_json, started_at, seq FROM tool_calls WHERE message_id IN ("
)


@dataclass(frozen=True, slots=True)
class ToolCallView:
    """A single tool call attached to its parent message."""

    id: str
    name: str
    input_json: str
    started_at: str | None


@dataclass(frozen=True, slots=True)
class MessageView:
    """One turn in a session (user / assistant / system).

    `content` is the full message text; the CLI applies any truncation.
    `tool_calls` are inline children, ordered by `tool_calls.seq`.
    """

    id: str
    role: str
    timestamp: str | None
    content: str
    tool_calls: tuple[ToolCallView, ...]


@dataclass(frozen=True, slots=True)
class SessionView:
    """Full session view: header metadata + ordered message timeline.

    ``truncated`` is True when the message list was capped at ``_DEFAULT_MESSAGE_CAP``.
    ``total_messages`` is the total count in the session (may be > len(messages)).
    ``first_index`` is the 1-indexed position of ``messages[0]`` in the session
    (> 1 when ``--from-message`` skipped earlier messages). ``window_end`` is the
    1-indexed inclusive end of the selected range, before the message cap.
    """

    id: str
    started_at: str | None
    ended_at: str | None
    project_path: str | None
    model: str | None
    git_branch: str | None
    messages: tuple[MessageView, ...]
    truncated: bool = False
    total_messages: int = 0
    first_index: int = 1
    window_end: int = 0
    entrypoint: str | None = None
    """How the session was started (`cli`, `sdk-cli`, `sdk-py`, ...); None if unknown."""


def message_window(
    total: int,
    from_message: int | None,
    to_message: int | None,
) -> tuple[int, int]:
    """Resolve a 1-indexed inclusive message range to a ``[lo, hi)`` slice.

    ``to_message`` past the end is clamped to ``total``. Raises ``ValueError``
    when ``from_message > to_message`` or ``from_message`` is past the last
    message. Values below 1 are rejected by the CLI parser before this runs.
    """
    if from_message is not None and to_message is not None and from_message > to_message:
        raise ValueError(_ERR_RANGE_ORDER.format(lo=from_message, hi=to_message))
    lo = 0 if from_message is None else from_message - 1
    hi = total if to_message is None else min(to_message, total)
    if from_message is not None and from_message > total:
        raise ValueError(_ERR_RANGE_BEYOND_END.format(lo=from_message, total=total))
    return lo, hi


def resolve_session_id(db: Database, prefix: str) -> str:
    """Resolve `prefix` to an exact session id.

    - Exact match as typed wins immediately.
    - Then a whole id that differs only in ASCII case, if exactly one does.
    - Otherwise treat `prefix` as a starts-with prefix, ignoring ASCII case.
    - Zero matches → `RuntimeError("no session matches <prefix>")`.
    - One match → that id.
    - More than one → `RuntimeError("...ambiguous...candidates: a, b, c")`.
    """
    # Session ids keep the case of the transcript's file name. Claude Code's
    # are lowercase UUIDs, but `search --session` matches any case, so inspect
    # must open the same sessions.
    needle = prefix.lower()
    ro = open_ro(db.path)
    try:
        # Exact match short-circuit.
        row = ro.execute("SELECT id FROM sessions WHERE id = ?", (prefix,)).fetchone()
        if row is not None:
            return str(row[0])

        # SQLite's lower() folds ASCII letters only, which covers session ids
        # in practice. Two ids that differ only in case are both candidates.
        rows = ro.execute(
            "SELECT id FROM sessions WHERE lower(id) = ? LIMIT ?",
            (needle, _RESOLVE_LIMIT + 1),
        ).fetchall()
        if not rows:
            # GLOB avoids LIKE's `_`/`%` wildcard meaning; only `*` and `?` are
            # special, neither of which can appear in a hex UUID prefix.
            rows = ro.execute(
                "SELECT id FROM sessions WHERE lower(id) GLOB ? || '*' LIMIT ?",
                (needle, _RESOLVE_LIMIT + 1),
            ).fetchall()
    finally:
        ro.close()

    if not rows:
        raise RuntimeError(_ERR_NO_MATCH.format(prefix=prefix))
    if len(rows) == 1:
        return str(rows[0][0])

    shown = [str(r[0]) for r in rows[:_RESOLVE_LIMIT]]
    if len(rows) > _RESOLVE_LIMIT:
        shown.append(_MORE_MARKER)
    candidates = ", ".join(shown)
    raise RuntimeError(_ERR_AMBIGUOUS.format(prefix=prefix, candidates=candidates))


def resolve_latest_session(db: Database) -> str:
    """Return the most recent session id by `started_at DESC`.

    Sessions dated in the future (past `until_iso`, written while a clock ran
    fast) and sessions with no start time come after every other session, so
    a bad date cannot stay "latest" forever. Subagent sessions are skipped:
    the latest session is the one a person started, not one of its helpers.
    Raises ``RuntimeError("no sessions in DB")`` when the table has no other
    session.
    """
    ro = open_ro(db.path)
    try:
        # The first ORDER BY term is 0 for a start time up to until_iso() (now
        # plus five minutes) and 1 for a later or NULL one. started_at DESC
        # then picks the newest in the
        # group, and sorts NULLs after the future-dated rows.
        row = ro.execute(
            "SELECT id FROM sessions WHERE id NOT LIKE ? "
            "ORDER BY (started_at IS NULL OR started_at > ?), started_at DESC LIMIT 1",
            (SUBAGENT_SESSION_LIKE, until_iso()),
        ).fetchone()
    finally:
        ro.close()
    if row is None:
        raise RuntimeError(_ERR_NO_SESSIONS)
    return str(row[0])


def inspect_session(
    db: Database,
    session_id: str,
    *,
    full: bool = False,
    from_message: int | None = None,
    to_message: int | None = None,
) -> SessionView:
    """Build a `SessionView` for `session_id` (which must be an exact id).

    Read-only: opens a fresh `mode=ro` URI connection to `db.path` so it can run
    while a writer holds the main DB. Does not mutate or rely on `db.conn`.

    ``from_message`` / ``to_message`` select a 1-indexed inclusive range (see
    ``message_window``). With ``full=False`` (default), the selected messages
    are capped at ``_DEFAULT_MESSAGE_CAP``. With ``full=True``, all are returned.
    """
    ro = open_ro(db.path)
    try:
        header = _fetch_header(ro, session_id)
        messages, total_messages, truncated, (lo, hi) = _fetch_messages(
            ro,
            session_id,
            full=full,
            from_message=from_message,
            to_message=to_message,
        )
    finally:
        ro.close()

    return SessionView(
        id=session_id,
        started_at=header["started_at"],
        ended_at=header["ended_at"],
        project_path=header["project_path"],
        model=header["model"],
        git_branch=header["git_branch"],
        messages=messages,
        truncated=truncated,
        total_messages=total_messages,
        first_index=lo + 1,
        window_end=hi,
        entrypoint=header["entrypoint"],
    )


def _header_sql(conn: sqlite3.Connection) -> str:
    """Session header SELECT; `entrypoint` reads as NULL before migration 0007."""
    entrypoint = "entrypoint" if has_entrypoint(conn) else "NULL AS entrypoint"
    return (
        "SELECT project_path, started_at, ended_at, model, git_branch, "  # noqa: S608
        f"{entrypoint} FROM sessions WHERE id = ?"
    )


def _fetch_header(conn: sqlite3.Connection, session_id: str) -> dict[str, str | None]:
    row = conn.execute(_header_sql(conn), (session_id,)).fetchone()
    if row is None:
        # Resolver should have caught this; treat as a clean modeled error.
        raise RuntimeError(_ERR_NO_MATCH.format(prefix=session_id))
    keys = ("started_at", "ended_at", "project_path", "model", "git_branch", "entrypoint")
    return {key: None if row[key] is None else str(row[key]) for key in keys}


def _fetch_messages(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    full: bool = False,
    from_message: int | None = None,
    to_message: int | None = None,
) -> tuple[tuple[MessageView, ...], int, bool, tuple[int, int]]:
    """Return ``(messages, total_count, truncated, (lo, hi))``.

    Fetches the ``[lo, hi)`` window from ``message_window``; when ``full=False``
    the window is capped at ``_DEFAULT_MESSAGE_CAP`` and ``truncated`` reports
    whether the cap bit. ``total_count`` is always the real count in the session.
    """
    total_count: int = conn.execute(
        "SELECT COUNT(*) FROM messages WHERE session_id = ?",
        (session_id,),
    ).fetchone()[0]

    lo, hi = message_window(total_count, from_message, to_message)
    count = hi - lo
    truncated = not full and count > _DEFAULT_MESSAGE_CAP
    if truncated:
        count = _DEFAULT_MESSAGE_CAP
    msg_rows = conn.execute(
        _MSG_SELECT + " LIMIT ? OFFSET ?",
        (session_id, count, lo),
    ).fetchall()

    if not msg_rows:
        return (), total_count, truncated, (lo, hi)

    # Only fetch tool_calls for the messages we actually loaded.
    loaded_ids = [str(m["id"]) for m in msg_rows]
    tc_rows: list[sqlite3.Row] = []
    for start in range(0, len(loaded_ids), _TOOL_CALL_ID_CHUNK):
        chunk = loaded_ids[start : start + _TOOL_CALL_ID_CHUNK]
        _ph = ",".join("?" * len(chunk))
        _tc_q = _TC_SELECT_BASE + _ph + ") ORDER BY message_id, seq"
        tc_rows.extend(conn.execute(_tc_q, chunk).fetchall())

    by_message: dict[str, list[ToolCallView]] = {}
    for tc in tc_rows:
        view = ToolCallView(
            id=str(tc["id"]),
            name=str(tc["name"]),
            input_json=str(tc["input_json"]),
            started_at=None if tc["started_at"] is None else str(tc["started_at"]),
        )
        by_message.setdefault(str(tc["message_id"]), []).append(view)

    out: list[MessageView] = []
    for m in msg_rows:
        mid = str(m["id"])
        out.append(
            MessageView(
                id=mid,
                role=str(m["role"]),
                timestamp=None if m["timestamp"] is None else str(m["timestamp"]),
                content="" if m["content"] is None else str(m["content"]),
                tool_calls=tuple(by_message.get(mid, ())),
            ),
        )
    return tuple(out), total_count, truncated, (lo, hi)


# ---------------------------------------------------------------------------
# build_timeline
# ---------------------------------------------------------------------------

_PREVIEW_LEN = 80


def _parse_ts(raw: object) -> datetime | None:
    """Parse an ISO-8601 timestamp string; return None on failure."""
    if raw is None:
        return None
    s = str(raw)
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _ts_offset(raw: object, first_ts: datetime | None) -> int:
    """Return seconds since *first_ts*, or 0 if either timestamp is missing."""
    if first_ts is None:
        return 0
    ts = _parse_ts(raw)
    if ts is None:
        return 0
    return max(0, int((ts - first_ts).total_seconds()))


def _group_by_message(
    raw_events: list[TimelineEvent],
) -> list[list[TimelineEvent]]:
    """Group flat event list into per-message groups (tool_calls follow their parent)."""
    grouped: list[list[TimelineEvent]] = []
    current: list[TimelineEvent] = []
    for ev in raw_events:
        if ev.role == "tool_call":
            current.append(ev)
        else:
            if current:
                grouped.append(current)
            current = [ev]
    if current:
        grouped.append(current)
    return grouped


def _build_events(
    msg_rows: list[object],
    tc_rows: list[object],
    first_ts: datetime | None,
    max_chars: int,
) -> list[TimelineEvent]:
    """Convert DB rows to a flat ordered list of TimelineEvent.

    Message and tool-call input previews are clipped to ``max_chars`` (0 = no
    limit). Newlines are kept; ``render_timeline`` flattens them for prose.
    """
    by_message: dict[str, list[tuple[object, str, str]]] = {}
    for tc in tc_rows:
        row = tc  # sqlite3.Row
        mid = str(row["message_id"])  # type: ignore[index]
        by_message.setdefault(mid, []).append(
            (row["started_at"], str(row["name"]), str(row["input_json"]))  # type: ignore[index]
        )

    events: list[TimelineEvent] = []
    for position, m in enumerate(msg_rows, start=1):
        row_m = m  # sqlite3.Row
        mid = str(row_m["id"])  # type: ignore[index]
        content = "" if row_m["content"] is None else str(row_m["content"])  # type: ignore[index]
        clipped = 0 < max_chars < len(content)
        events.append(
            TimelineEvent(
                offset_seconds=_ts_offset(row_m["timestamp"], first_ts),  # type: ignore[index]
                role=str(row_m["role"]),  # type: ignore[index]
                tool=None,
                preview=content[:max_chars] if clipped else content,
                truncated=clipped,
                position=position,
            )
        )
        for tc_ts, tc_name, tc_input in by_message.get(mid, []):
            tc_clipped = 0 < max_chars < len(tc_input)
            fallback_ts = row_m["timestamp"]  # type: ignore[index]
            events.append(
                TimelineEvent(
                    offset_seconds=_ts_offset(
                        tc_ts if tc_ts is not None else fallback_ts, first_ts
                    ),
                    role="tool_call",
                    tool=tc_name,
                    preview=tc_input[:max_chars] if tc_clipped else tc_input,
                    truncated=tc_clipped,
                    position=position,
                )
            )
    return events


def build_timeline(
    db: Database,
    session_id: str,
    *,
    from_message: int | None = None,
    to_message: int | None = None,
    max_chars: int = _PREVIEW_LEN,
) -> tuple[list[TimelineEvent], dict[str, Any]]:
    """Return ``(events, meta)`` for ``convo inspect --timeline``.

    ``meta`` keys: ``project``, ``started_at``, ``ended_at``, ``model``,
    ``git_branch``, ``entrypoint``, ``duration_seconds``, ``message_count``,
    ``tool_call_count``.
    ``max_chars`` clips message and tool-call previews (0 = no limit).
    """
    ro = open_ro(db.path)
    try:
        header_row = ro.execute(_header_sql(ro), (session_id,)).fetchone()
        if header_row is None:
            raise RuntimeError(_ERR_NO_MATCH.format(prefix=session_id))

        project: str | None = (
            None if header_row["project_path"] is None else str(header_row["project_path"])
        )

        msg_rows = ro.execute(_MSG_SELECT, (session_id,)).fetchall()

        tc_rows = ro.execute(
            "SELECT message_id, name, input_json, started_at, seq "
            "FROM tool_calls WHERE session_id = ? "
            "ORDER BY message_id, seq",
            (session_id,),
        ).fetchall()
    finally:
        ro.close()

    message_count = len(msg_rows)
    tool_call_count = len(tc_rows)

    first_ts: datetime | None = None
    if msg_rows:
        first_ts = _parse_ts(msg_rows[0]["timestamp"])
    if first_ts is None:
        first_ts = _parse_ts(header_row["started_at"])

    events = _build_events(msg_rows, tc_rows, first_ts, max_chars)

    if from_message is not None or to_message is not None:
        grouped = _group_by_message(events)
        lo, hi = message_window(len(grouped), from_message, to_message)
        events = [ev for group in grouped[lo:hi] for ev in group]

    last_ts: datetime | None = None
    if msg_rows:
        last_ts = _parse_ts(msg_rows[-1]["timestamp"])
    duration_seconds = 0
    if first_ts is not None and last_ts is not None and last_ts > first_ts:
        duration_seconds = int((last_ts - first_ts).total_seconds())

    meta: dict[str, Any] = {
        "project": project,
        **{
            key: None if header_row[key] is None else str(header_row[key])
            for key in ("started_at", "ended_at", "model", "git_branch", "entrypoint")
        },
        "duration_seconds": duration_seconds,
        "message_count": message_count,
        "tool_call_count": tool_call_count,
    }
    return events, meta
