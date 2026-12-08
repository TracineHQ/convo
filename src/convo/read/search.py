"""`convo search` — FTS5-backed search across messages, tool_calls, tool_results."""

# Several queries in this module assemble WHERE clauses by joining a fixed
# allow-list of condition fragments. All user-supplied values are bound via
# `?` placeholders. The f-string SQL trips ruff S608 on shape; suppressions
# are per-line on the affected expressions.

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING

from convo.db import STORED_POSITIONS_SCHEMA_VERSION
from convo.read._db_access import open_ro
from convo.read.filters import interactive_sessions, like_literal
from convo.read.filters import since_iso as _filters_since_iso
from convo.read.filters import until_iso as _filters_until_iso

if TYPE_CHECKING:
    from collections.abc import Iterator
    from datetime import timedelta

    from convo.db import Database


# Sentinels used by `snippet()` so the CLI finds the highlighted span through them;
# extract_indices_and_clean turns them into [ ] brackets plus char offsets. Chosen to
# be unlikely to appear in real content.
SNIPPET_PRE: str = "\x02HIT\x02"
SNIPPET_POST: str = "\x03HIT\x03"
SNIPPET_ELLIPSIS: str = "..."
_SNIPPET_TOKENS: int = 12
# FTS5 caps snippet() at 64 tokens (newer SQLite clamps silently). The FTS
# tables use the trigram tokenizer, so one token spans about one character.
SNIPPET_MAX_TOKENS: int = 64

_KIND_MESSAGE: str = "message"
_KIND_TOOL_CALL: str = "tool_call"
_KIND_TOOL_RESULT: str = "tool_result"

_ERR_INVALID_QUERY = "invalid search query: {reason}"
_ERR_EMPTY_QUERY = "search query must not be empty"
_ERR_SHORT_QUERY_TERM = (
    "search tokens must be at least 3 characters (FTS5 trigram tokenizer minimum)"
)
_MIN_TERM_LEN = 3

# A hit's `position` is read from message_positions, which intake fills at
# index time (convo.intake.positions). This replaced a ROW_NUMBER() over every
# message of each hit's session, which cost ~0.1 s per search when a hit sat in
# a 32k-message session. A message with no stored row (written outside intake)
# falls back to the counted position: 1 + the number of session messages that
# sort before it under MESSAGE_ORDER_BY (seq, timestamp, id; NULL timestamps
# first). COALESCE only evaluates the count when the stored position is NULL.
_COUNTED_POSITION = (
    "1"
    " + (SELECT COUNT(*) FROM messages b"
    " WHERE b.session_id = hm.session_id AND b.seq < hm.seq)"
    " + (SELECT COUNT(*) FROM messages b"
    " WHERE b.session_id = hm.session_id AND b.seq = hm.seq"
    " AND ((b.timestamp IS NULL AND hm.timestamp IS NOT NULL)"
    " OR b.timestamp < hm.timestamp"
    " OR (b.timestamp IS hm.timestamp AND b.id < hm.id)))"
)
_POSITION_SQL = (
    f"CASE WHEN hm.id IS NULL THEN NULL ELSE COALESCE(p.position, {_COUNTED_POSITION}) END"
)
_POSITIONS_JOIN = "LEFT JOIN message_positions p ON p.message_id = hm.id "
# Reads accept schema 4 and 5 (READ_MIN_SCHEMA_VERSION), which predate
# message_positions: there every hit takes the counted position.
_COUNTED_POSITION_SQL = f"CASE WHEN hm.id IS NULL THEN NULL ELSE {_COUNTED_POSITION} END"


@dataclass(frozen=True, slots=True)
class SearchHit:
    """One result row from `search()`."""

    kind: str
    id: str
    session_id: str
    timestamp: str | None
    excerpt: str
    project: str | None
    role: str | None = None
    """For ``kind == "message"`` hits: the role (user/assistant/system).
    None for tool_call and tool_result hits."""

    tool_origin: str | None = None
    """For tool_call hits: the tool name. For tool_result hits: the name of
    the tool whose result this is. None for message hits."""

    position: int | None = None
    """1-indexed message number in the session, as ``convo inspect`` numbers it
    (``--from-message/--to-message``). For tool_call and tool_result hits, the
    message that made the call (inspect lists the call there; it does not show
    tool output). Message hits always have one. A tool_call or tool_result hit
    gets None when the call's message is stored under another session: when
    two transcripts share message ids (a resumed or copied session), each shared
    message stays in the session indexed first, while a call with its own id is
    stored under the transcript that made it."""


def build_fts_query(raw: str) -> str:
    """Convert a user query into a safe FTS5 MATCH expression.

    Default semantics (v2):
      - Whitespace-separated tokens are AND'd together.
      - Quoted strings are literal phrases.
      - The literal token ``OR`` (any case) between two terms is a
        disjunction. The character ``|`` is treated the same.
      - ``-token`` excludes (FTS5 NOT).
      - ``+token`` is accepted as a no-op (legacy syntax).

    The returned expression is meant to be placed verbatim after ``MATCH ?``.
    All embedded double-quotes inside phrases are escaped by doubling.
    """
    text = raw.strip()
    if not text:
        msg = _ERR_EMPTY_QUERY
        raise ValueError(msg)

    tokens = _tokenize_query(text)

    parts: list[str] = []
    for kind, value in tokens:
        if kind == "OR":
            parts.append("OR")
            continue
        if kind == "NOT":
            if len(value) < _MIN_TERM_LEN:
                msg = _ERR_SHORT_QUERY_TERM
                raise ValueError(msg)
            parts.append(f"NOT {_phrase(value)}")
            continue
        # PHRASE
        if len(value) < _MIN_TERM_LEN:
            msg = _ERR_SHORT_QUERY_TERM
            raise ValueError(msg)
        parts.append(_phrase(value))

    return " ".join(parts)


def _tokenize_query(text: str) -> list[tuple[str, str]]:
    """Lex the query into ``(kind, value)`` pairs.

    Kinds: ``PHRASE`` (raw text or quoted), ``OR``, ``NOT``.
    Hand-rolled lexer (no shlex) so quote escaping is fully under our control.
    """
    out: list[tuple[str, str]] = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
            continue
        if c == '"':
            # Quoted phrase; read until next unescaped quote.
            j = i + 1
            while j < n and text[j] != '"':
                j += 1
            value = text[i + 1 : j]
            out.append(("PHRASE", value))
            i = j + 1
            continue
        if c == "|":
            out.append(("OR", "|"))
            i += 1
            continue
        # Read until whitespace.
        j = i
        while j < n and not text[j].isspace():
            j += 1
        raw = text[i:j]
        i = j

        if raw.upper() == "OR":
            out.append(("OR", raw))
            continue
        if raw.startswith("-") and len(raw) > 1:
            out.append(("NOT", raw[1:]))
            continue
        if raw.startswith("+") and len(raw) > 1:
            out.append(("PHRASE", raw[1:]))
            continue
        out.append(("PHRASE", raw))

    return out


def _phrase(s: str) -> str:
    """Wrap a value as an FTS5 quoted phrase, escaping inner quotes."""
    escaped = s.replace('"', '""')
    return f'"{escaped}"'


@dataclass(frozen=True, slots=True)
class _Filters:
    """Bundle of WHERE-clause inputs threaded through the SQL builders."""

    fts_match: str
    since_iso: str | None
    until_iso: str
    """Upper bound paired with `since_iso`; unused when `since_iso` is None."""
    project: str | None
    tool: str | None
    session: str | None
    tool_exact: bool
    snippet_tokens: int
    sdk_clause: str | None = None
    """`interactive_sessions` fragment over `s.id`, or None to keep SDK sessions."""


def _sdk_clause(conn: sqlite3.Connection, *, session: str | None, include_sdk: bool) -> str | None:
    """SDK sessions drop out unless `include_sdk`, or `session` names one explicitly."""
    if session is not None:
        return None
    return interactive_sessions(conn, "s.id", include_sdk=include_sdk)


def search(  # noqa: PLR0913
    db: Database,
    query: str,
    *,
    since: timedelta | None = None,
    project: str | None = None,
    tool: str | None = None,
    session: str | None = None,
    tool_exact: bool = False,
    excerpt_chars: int = SNIPPET_MAX_TOKENS,
    limit: int = 10,
    include_sdk: bool = False,
) -> Iterator[SearchHit]:
    """Search across messages / tool_calls / tool_results FTS tables.

    Opens a read-only connection on the same DB path as ``db`` (via SQLite's
    ``mode=ro`` URI). The caller's ``Database`` need not be opened — only its
    ``path`` is used. The function materializes results internally because each
    branch uses ``LIMIT`` and the union is small. Hits in SDK sessions are left
    out unless ``include_sdk`` or ``session`` is given.
    """
    fts_match = build_fts_query(query)
    ro = open_ro(db.path)
    try:
        filters = _Filters(
            fts_match=fts_match,
            since_iso=_filters_since_iso(since),
            until_iso=_filters_until_iso(),
            project=project,
            tool=tool,
            session=session,
            tool_exact=tool_exact,
            snippet_tokens=max(1, min(SNIPPET_MAX_TOKENS, excerpt_chars)),
            sdk_clause=_sdk_clause(ro, session=session, include_sdk=include_sdk),
        )
        try:
            rows = _run_search(
                ro,
                filters,
                limit=limit,
                stored_positions=_has_stored_positions(ro),
            )
        except sqlite3.OperationalError as exc:
            raise ValueError(_ERR_INVALID_QUERY.format(reason=exc)) from exc
    finally:
        ro.close()
    yield from rows


def count_matches(  # noqa: PLR0913
    db: Database,
    query: str,
    *,
    since: timedelta | None = None,
    project: str | None = None,
    tool: str | None = None,
    session: str | None = None,
    tool_exact: bool = False,
    include_sdk: bool = False,
) -> int:
    """Count every hit ``search()`` would return with the same filters and no limit."""
    fts_match = build_fts_query(query)
    ro = open_ro(db.path)
    try:
        filters = _Filters(
            fts_match=fts_match,
            since_iso=_filters_since_iso(since),
            until_iso=_filters_until_iso(),
            project=project,
            tool=tool,
            session=session,
            tool_exact=tool_exact,
            snippet_tokens=1,
            sdk_clause=_sdk_clause(ro, session=session, include_sdk=include_sdk),
        )
        parts = _branches(filters, count_only=True)
        sql = "SELECT " + " + ".join(f"({branch})" for branch, _ in parts)
        params = [p for _, branch_params in parts for p in branch_params]
        try:
            row = ro.execute(sql, params).fetchone()
        except sqlite3.OperationalError as exc:
            raise ValueError(_ERR_INVALID_QUERY.format(reason=exc)) from exc
    finally:
        ro.close()
    return int(row[0])


def _branches(filters: _Filters, *, count_only: bool = False) -> list[tuple[str, list[object]]]:
    parts: list[tuple[str, list[object]]] = []
    if filters.tool is None:
        parts.append(_message_branch(filters, count_only=count_only))
    parts.append(_tool_call_branch(filters, count_only=count_only))
    parts.append(_tool_result_branch(filters, count_only=count_only))
    return parts


def _has_stored_positions(conn: sqlite3.Connection) -> bool:
    """True if the DB's schema has `message_positions` (migration 0006)."""
    version: int = conn.execute("PRAGMA user_version").fetchone()[0]
    return version >= STORED_POSITIONS_SCHEMA_VERSION


def _run_search(
    conn: sqlite3.Connection,
    filters: _Filters,
    *,
    limit: int,
    stored_positions: bool = True,
) -> list[SearchHit]:
    parts = _branches(filters)

    union_sql = "\nUNION ALL\n".join(sql for sql, _ in parts)
    params: list[object] = []
    for _, p in parts:
        params.extend(p)
    position_sql = _POSITION_SQL if stored_positions else _COUNTED_POSITION_SQL
    positions_join = _POSITIONS_JOIN if stored_positions else ""
    # MATERIALIZED: the FTS union runs once; `position` is then computed only for
    # the returned hits (see `_POSITION_SQL`), never for whole sessions.
    full_sql = (
        f"WITH hits AS MATERIALIZED (SELECT * FROM ({union_sql}) "  # noqa: S608
        "ORDER BY (timestamp IS NULL), timestamp DESC LIMIT ?) "
        f"SELECT hits.*, {position_sql} AS position FROM hits "
        "LEFT JOIN messages hm ON hm.id = hits.msg_id AND hm.session_id = hits.session_id "
        f"{positions_join}"
        "ORDER BY (hits.timestamp IS NULL), hits.timestamp DESC"
    )
    params.append(int(limit))

    return [
        SearchHit(
            kind=str(row["kind"]),
            id=str(row["id"]),
            session_id=str(row["session_id"]),
            timestamp=None if row["timestamp"] is None else str(row["timestamp"]),
            excerpt=str(row["excerpt"]),
            project=None if row["project"] is None else str(row["project"]),
            role=None if row["role"] is None else str(row["role"]),
            tool_origin=None if row["tool_origin"] is None else str(row["tool_origin"]),
            position=None if row["position"] is None else int(row["position"]),
        )
        for row in conn.execute(full_sql, params)
    ]


_COUNT_SELECT = "SELECT COUNT(*)"


def _snippet(table: str, col: int, tokens: int) -> str:
    return (
        f"snippet({table}, {col}, "
        f"'{SNIPPET_PRE}', '{SNIPPET_POST}', '{SNIPPET_ELLIPSIS}', {tokens})"
    )


def _message_branch(filters: _Filters, *, count_only: bool = False) -> tuple[str, list[object]]:
    where: list[str] = ["messages_fts MATCH ?"]
    params: list[object] = [filters.fts_match]
    if filters.since_iso is not None:
        where.append("m.timestamp IS NOT NULL AND m.timestamp >= ? AND m.timestamp <= ?")
        params.extend((filters.since_iso, filters.until_iso))
    if filters.project is not None:
        where.append("s.project_path = ?")
        params.append(filters.project)
    if filters.session is not None:
        where.append("s.id LIKE ? ESCAPE '\\'")
        params.append(like_literal(filters.session) + "%")
    if filters.sdk_clause is not None:
        where.append(filters.sdk_clause)
    snip = _snippet("messages_fts", 0, filters.snippet_tokens)
    select_clause = (
        f"SELECT '{_KIND_MESSAGE}' AS kind, m.id AS id, m.session_id AS session_id, "
        f"m.timestamp AS timestamp, {snip} AS excerpt, "
        f"s.project_path AS project, m.role AS role, NULL AS tool_origin, "
        f"m.id AS msg_id"
    )
    if count_only:
        select_clause = _COUNT_SELECT
    sql = (
        f"{select_clause} "
        f"FROM messages_fts "
        f"JOIN messages m ON m.rowid = messages_fts.rowid "
        f"JOIN sessions s ON s.id = m.session_id "
        f"WHERE {' AND '.join(where)}"
    )
    return sql, params


def _tool_call_branch(filters: _Filters, *, count_only: bool = False) -> tuple[str, list[object]]:
    where: list[str] = ["tool_calls_fts MATCH ?"]
    params: list[object] = [filters.fts_match]
    if filters.since_iso is not None:
        where.append("tc.started_at IS NOT NULL AND tc.started_at >= ? AND tc.started_at <= ?")
        params.extend((filters.since_iso, filters.until_iso))
    if filters.project is not None:
        where.append("s.project_path = ?")
        params.append(filters.project)
    if filters.session is not None:
        where.append("s.id LIKE ? ESCAPE '\\'")
        params.append(like_literal(filters.session) + "%")
    if filters.tool is not None:
        if filters.tool_exact:
            where.append("tc.name = ?")
            params.append(filters.tool)
        else:
            where.append("tc.name LIKE ? ESCAPE '\\'")
            params.append(like_literal(filters.tool) + "%")
    if filters.sdk_clause is not None:
        where.append(filters.sdk_clause)
    snip = _snippet("tool_calls_fts", 1, filters.snippet_tokens)
    select_clause = (
        f"SELECT '{_KIND_TOOL_CALL}' AS kind, tc.id AS id, tc.session_id AS session_id, "
        f"tc.started_at AS timestamp, {snip} AS excerpt, "
        f"s.project_path AS project, NULL AS role, tc.name AS tool_origin, "
        f"tc.message_id AS msg_id"
    )
    if count_only:
        select_clause = _COUNT_SELECT
    sql = (
        f"{select_clause} "
        f"FROM tool_calls_fts "
        f"JOIN tool_calls tc ON tc.rowid = tool_calls_fts.rowid "
        f"JOIN sessions s ON s.id = tc.session_id "
        f"WHERE {' AND '.join(where)}"
    )
    return sql, params


def _tool_result_branch(filters: _Filters, *, count_only: bool = False) -> tuple[str, list[object]]:
    where: list[str] = ["tool_results_fts MATCH ?"]
    params: list[object] = [filters.fts_match]
    if filters.since_iso is not None:
        where.append("m.timestamp IS NOT NULL AND m.timestamp >= ? AND m.timestamp <= ?")
        params.extend((filters.since_iso, filters.until_iso))
    if filters.project is not None:
        where.append("s.project_path = ?")
        params.append(filters.project)
    if filters.session is not None:
        where.append("s.id LIKE ? ESCAPE '\\'")
        params.append(like_literal(filters.session) + "%")
    if filters.tool is not None:
        if filters.tool_exact:
            where.append("tc.name = ?")
            params.append(filters.tool)
        else:
            where.append("tc.name LIKE ? ESCAPE '\\'")
            params.append(like_literal(filters.tool) + "%")
    if filters.sdk_clause is not None:
        where.append(filters.sdk_clause)
    snip = _snippet("tool_results_fts", 0, filters.snippet_tokens)
    select_clause = (
        f"SELECT '{_KIND_TOOL_RESULT}' AS kind, tr.tool_call_id AS id, "
        f"tc.session_id AS session_id, m.timestamp AS timestamp, "
        f"{snip} AS excerpt, s.project_path AS project, NULL AS role, tc.name AS tool_origin, "
        f"tc.message_id AS msg_id"
    )
    if count_only:
        select_clause = _COUNT_SELECT
    sql = (
        f"{select_clause} "
        f"FROM tool_results_fts "
        f"JOIN tool_results tr ON tr.rowid = tool_results_fts.rowid "
        f"JOIN tool_calls tc ON tc.id = tr.tool_call_id "
        f"JOIN sessions s ON s.id = tc.session_id "
        f"LEFT JOIN messages m ON m.id = tr.message_id "
        f"WHERE {' AND '.join(where)}"
    )
    return sql, params


def extract_indices_and_clean(raw: str) -> tuple[str, list[list[int]]]:
    """Strip SNIPPET_PRE/SNIPPET_POST sentinels and emit char-offset indices.

    Returns the cleaned string (with ``[match]`` brackets in place of the
    sentinels) and a list of ``[start, end]`` pairs pointing at the match
    content inside the cleaned string.
    """
    parts: list[str] = []
    indices: list[list[int]] = []
    out_pos = 0
    i = 0
    n = len(raw)
    while i < n:
        if raw.startswith(SNIPPET_PRE, i):
            i += len(SNIPPET_PRE)
            parts.append("[")
            out_pos += 1
            start = out_pos
            end_marker = raw.find(SNIPPET_POST, i)
            if end_marker == -1:
                # Unterminated; treat the rest as match content
                content = raw[i:]
                i = n
            else:
                content = raw[i:end_marker]
                i = end_marker + len(SNIPPET_POST)
            parts.append(content)
            out_pos += len(content)
            end = out_pos
            parts.append("]")
            out_pos += 1
            indices.append([start, end])
        else:
            parts.append(raw[i])
            i += 1
            out_pos += 1
    return "".join(parts), indices
