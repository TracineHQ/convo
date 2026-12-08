"""File-level and tree-level intake orchestrators."""

from __future__ import annotations

import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from convo.db import SOURCE_STAT_SCHEMA_VERSION
from convo.intake.entrypoint import INFERRED_SDK_ENTRYPOINT, session_entrypoint
from convo.intake.mapper import INSERT_SQL, map_record, map_subagent_meta
from convo.intake.parser import IntakeParseError, parse_file
from convo.intake.positions import assign_positions
from convo.intake.records import AssistantMessage, ToolUseBlock, UnknownRecord, UserMessage
from convo.intake.signature import compute_file_signature, stored_ino
from convo.intake.subagents import (
    ALL_SUBAGENTS_GLOB,
    read_meta,
    subagent_parent_id,
    subagent_session_id,
    subagents_glob,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from convo.db import Database
    from convo.intake.records import IntakeRecord

_ERR_DB_NOT_OPEN = "Database is not open"
_ERR_BAD_SESSION_ID = "invalid session id {session_id!r}: expected letters, digits, '.', '_', '-'"
_ERR_STORAGE = (
    "Stopped indexing at transcript {n} of {total} on a storage error for the DB at {db}: "
    "{reason}. The disk may be full, or a file-size limit reached. Transcripts indexed "
    "before it are kept; free some space and run `convo index` again."
)
# SQLite's primary result codes for a full disk (FULL) and for a read or write
# the OS refused (IOERR, which a file-size limit gives). Every later file
# would fail the same way, so indexing stops at the first one.
_STORAGE_ERROR_CODES = frozenset({sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR})
# Session ids are file stems (UUIDs in practice). The allow-list keeps them
# free of path separators and glob metacharacters.
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

_SKIP_UNCHANGED = "unchanged"
_SKIP_EMPTY = "empty"
_SKIP_DRY_RUN_NEW = "dry_run_new"
_SKIP_DRY_RUN_UNCHANGED = "dry_run_unchanged"
_SKIP_DRY_RUN_FORCE = "dry_run_force_reindex"

_INSERT_SOURCE_FILE = (
    "INSERT INTO source_files("
    "path, kind, size, mtime_ns, ctime_ns, ino, sha256, last_indexed_at, message_count"
    ") VALUES (?, 'transcript', ?, ?, ?, ?, ?, ?, 0)"
)
_LOOKUP_SOURCE = "SELECT id, sha256, size, mtime_ns, ctime_ns, ino FROM source_files WHERE path = ?"
# A dry run may read a DB from before migration 0009, which has no stored
# ctime or inode. Without them no stat check passes, so each file is hashed.
_LOOKUP_SOURCE_NO_STAT = (
    "SELECT id, sha256, size, mtime_ns, NULL AS ctime_ns, NULL AS ino "
    "FROM source_files WHERE path = ?"
)
_INSERT_SESSION = (
    "INSERT OR IGNORE INTO sessions("
    "id, source_file_id, project_path, started_at, ended_at, model, git_branch, git_commit, "
    "entrypoint"
    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
# A session another transcript created keeps its row (INSERT OR IGNORE), but
# takes this file's entrypoint when it has none or only the heuristic tag.
_FILL_ENTRYPOINT = (
    "UPDATE sessions SET entrypoint = ? WHERE id = ? AND (entrypoint IS NULL OR entrypoint = ?)"
)
_UPDATE_SOURCE_FILE = "UPDATE source_files SET last_indexed_at = ?, message_count = ? WHERE id = ?"
# A file whose content hash still matches but whose stat moved (a touch, a
# chmod, a copy that kept the bytes): record the new values so the next run
# can skip it on a stat alone.
_UPDATE_SOURCE_STAT = (
    "UPDATE source_files SET size = ?, mtime_ns = ?, ctime_ns = ?, ino = ? WHERE id = ?"
)
_SESSION_OWNER = "SELECT source_file_id FROM sessions WHERE id = ?"
# Stored in place of an mtime too close to the moment it was read. A same-size
# rewrite within the file system's timestamp granularity (2 s on FAT) would
# keep that mtime, so a stat match against it proves nothing. No real stat
# returns this value, so the next run hashes the file and records a settled
# mtime. Git does the same for "racily clean" index entries.
_UNSETTLED_MTIME = -1
_RACY_WINDOW_NS = 3_000_000_000
# WAL pages an index run lets build up before SQLite checkpoints (about 400 MB
# at the default 4 KiB page); see `_fewer_checkpoints`.
_RUN_WAL_AUTOCHECKPOINT = 100_000
# Column offsets in a mapper "messages" row (see INSERT_SQL["messages"]).
_MSG_SESSION_COL = 1
_MSG_SEQ_COL = 4


class IndexStorageError(RuntimeError):
    """Indexing stopped because the DB's storage failed (a full disk, a file-size limit)."""


def _is_storage_error(exc: sqlite3.DatabaseError) -> bool:
    code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
    return code in _STORAGE_ERROR_CODES


@dataclass(frozen=True, slots=True)
class IndexResult:
    """Outcome of indexing one source file."""

    path: Path
    source_file_id: int | None
    inserted_rows: dict[str, int] = field(default_factory=dict)
    skipped_reason: str | None = None
    error: str | None = None
    error_at_line: int | None = None
    unknown_types: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class IndexReport:
    """Aggregate outcome of indexing a tree of source files."""

    files_seen: int
    files_indexed: int
    files_skipped_unchanged: int
    files_skipped_empty: int
    files_failed: int
    rows_inserted: dict[str, int]
    unknown_record_types: dict[str, int]
    errors: list[tuple[Path, str, int | None]]
    duration_ms: int


@dataclass(frozen=True, slots=True)
class _FileSig:
    path_str: str
    size: int
    mtime_ns: int
    ctime_ns: int
    ino: int
    sha_hex: str
    session_id: str


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _session_id_from_path(path: Path) -> str:
    return subagent_session_id(path) or path.stem


@dataclass(frozen=True, slots=True)
class _Existing:
    """The `source_files` row already recorded for a path."""

    id: int
    sha256: str | None
    size: int
    mtime_ns: int
    # NULL on a row written before migration 0009 or by guard log intake.
    ctime_ns: int | None
    ino: int | None


def _lookup_existing(conn: Any, path_str: str, *, stat_columns: bool = True) -> _Existing | None:
    sql = _LOOKUP_SOURCE if stat_columns else _LOOKUP_SOURCE_NO_STAT
    row = conn.execute(sql, (path_str,)).fetchone()
    if row is None:
        return None
    return _Existing(
        id=int(row["id"]),
        sha256=row["sha256"],
        size=int(row["size"]),
        mtime_ns=int(row["mtime_ns"]),
        ctime_ns=row["ctime_ns"],
        ino=row["ino"],
    )


def _stat_matches(existing: _Existing, path: Path) -> bool:
    """True if `path`'s size, mtime, ctime and inode number equal the recorded ones.

    Claude Code only appends to a transcript, and an append changes the size.
    A rewrite at the same size moves the change time even when the mtime is
    put back afterwards, and a file replaced by a rename gets a new inode. So
    a match means the file is as it was when indexed, without reading it. Git
    compares these fields, along with owner and mode, before it trusts a
    tracked file; rsync's default quick check uses size and mtime alone. A
    row with no recorded ctime or inode never matches. On Windows `st_ctime`
    is the creation time, so there an in-place rewrite that puts the mtime
    back goes unnoticed. Inode numbers can exceed SQLite's signed 64-bit
    range (ReFS file ids on Windows run up to 128 bits), so the current one
    is folded by `stored_ino` the same way the recorded one was.
    """
    if existing.ctime_ns is None or existing.ino is None:
        return False
    stat = path.stat()
    current = (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stored_ino(stat.st_ino))
    return current == (existing.size, existing.mtime_ns, existing.ctime_ns, existing.ino)


def _settled_mtime(mtime_ns: int) -> int:
    """The mtime to record: `mtime_ns`, or `_UNSETTLED_MTIME` if it is too recent to trust."""
    if mtime_ns > time.time_ns() - _RACY_WINDOW_NS:
        return _UNSETTLED_MTIME
    return mtime_ns


def _delete_existing(conn: Any, source_file_id: int) -> None:
    conn.execute("DELETE FROM source_files WHERE id = ?", (source_file_id,))


def _is_empty_file(path: Path) -> bool:
    if path.stat().st_size == 0:
        return True
    # Fixed-size chunks, not lines: a huge first line must not be read whole.
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 16):
            if chunk.strip():
                return False
    return True


def _session_metadata(
    records: list[IntakeRecord],
) -> tuple[str | None, str | None, str | None, str | None, str | None]:
    started_at: str | None = None
    ended_at: str | None = None
    model: str | None = None
    project_path: str | None = None
    git_branch: str | None = None
    for rec in records:
        ts = getattr(rec, "timestamp", None)
        if isinstance(ts, str) and ts:
            if started_at is None:
                started_at = ts
            ended_at = ts
        raw = getattr(rec, "raw", None)
        if isinstance(raw, dict):
            cwd = raw.get("cwd")
            if project_path is None and isinstance(cwd, str) and cwd:
                project_path = cwd
            branch = raw.get("gitBranch")
            if git_branch is None and isinstance(branch, str) and branch:
                git_branch = branch
        if model is None and isinstance(rec, AssistantMessage) and rec.model:
            model = rec.model
    return (started_at, ended_at, model, project_path, git_branch)


def _position_batch(
    conn: Any,
    message_rows: list[tuple[Any, ...]],
    source_file_id: int,
) -> dict[str, tuple[int, int]]:
    """Build the `assign_positions` hand-off: {session_id: (min_new_seq, source_count)}.

    A session row records the file that created it. Rows written for a
    session another file created make it multi-source; 2 is a lower bound,
    which is all the maintainer needs to choose the renumber path.
    """
    min_seq: dict[str, int] = {}
    for row in message_rows:
        session_id, seq = row[_MSG_SESSION_COL], row[_MSG_SEQ_COL]
        if session_id not in min_seq or seq < min_seq[session_id]:
            min_seq[session_id] = seq
    batch: dict[str, tuple[int, int]] = {}
    for session_id, seq in min_seq.items():
        owner = conn.execute(_SESSION_OWNER, (session_id,)).fetchone()
        single = owner is not None and owner[0] == source_file_id
        batch[session_id] = (seq, 1 if single else 2)
    return batch


def _collect_in_file_ids(
    records: list[IntakeRecord],
) -> tuple[frozenset[str], frozenset[str]]:
    """First-pass scan: collect uuids that will become `messages` / `tool_calls` rows.

    Used by the mapper to suppress FK-violating cross-file references — see
    `map_record` docstring for the contract. Only `UserMessage` and
    `AssistantMessage` produce rows; their `uuid` (when non-empty) becomes the
    `messages.id`. `ToolUseBlock.id` (when non-empty) becomes a `tool_calls.id`.
    Empty uuids are skipped here because the mapper will synth a uuid5 at
    map-time, and a synthesized id by definition can't be referenced by a
    `parentUuid` field.
    """
    message_ids: set[str] = set()
    tool_call_ids: set[str] = set()
    for rec in records:
        if isinstance(rec, (UserMessage, AssistantMessage)) and rec.uuid:
            message_ids.add(rec.uuid)
        if isinstance(rec, AssistantMessage):
            for block in rec.blocks:
                if isinstance(block, ToolUseBlock) and block.id:
                    tool_call_ids.add(block.id)
    return frozenset(message_ids), frozenset(tool_call_ids)


def _subagent_meta_row(
    path: Path,
    session_id: str,
    timestamp: str | None,
) -> tuple[Any, ...] | None:
    """The leading `messages` row for a subagent transcript's meta file, if it has one."""
    parent = subagent_parent_id(path)
    meta = None if parent is None else read_meta(path)
    if parent is None or meta is None:
        return None
    return map_subagent_meta(
        meta,
        session_id=session_id,
        parent_session_id=parent,
        timestamp=timestamp,
    )


def _build_batches(
    records: list[IntakeRecord],
    *,
    session_id: str,
    meta_row: tuple[Any, ...] | None = None,
) -> dict[str, list[tuple[Any, ...]]]:
    batches: dict[str, list[tuple[Any, ...]]] = {
        "messages": [],
        "tool_calls": [],
        "tool_results": [],
    }
    seq_counter: dict[str, int] = {"messages": 0, "tool_calls": 0}
    if meta_row is not None:
        # Seq 0 is the meta row; the transcript's own messages follow it.
        batches["messages"].append(meta_row)
        seq_counter["messages"] = 1
    existing_message_ids, existing_tool_call_ids = _collect_in_file_ids(records)
    for rec in records:
        if not isinstance(rec, (UserMessage, AssistantMessage)):
            continue
        for table, row in map_record(
            rec,
            session_id=session_id,
            seq_counter=seq_counter,
            existing_message_ids=existing_message_ids,
            existing_tool_call_ids=existing_tool_call_ids,
        ):
            batches[table].append(row)
    return batches


def _persist(
    conn: Any,
    path: Path,
    sig: _FileSig,
    records: list[IntakeRecord],
) -> tuple[int, dict[str, int]]:
    now_iso = _now_iso()
    cur = conn.execute(
        _INSERT_SOURCE_FILE,
        (sig.path_str, sig.size, sig.mtime_ns, sig.ctime_ns, sig.ino, sig.sha_hex, now_iso),
    )
    source_file_id = int(cur.lastrowid) if cur.lastrowid is not None else 0

    started_at, ended_at, model, project_path, git_branch = _session_metadata(records)
    entrypoint = session_entrypoint(getattr(rec, "raw", None) for rec in records)
    conn.execute(
        _INSERT_SESSION,
        (
            sig.session_id,
            source_file_id,
            project_path,
            started_at,
            ended_at,
            model,
            git_branch,
            None,
            entrypoint,
        ),
    )
    if entrypoint is not None:
        conn.execute(_FILL_ENTRYPOINT, (entrypoint, sig.session_id, INFERRED_SDK_ENTRYPOINT))

    batches = _build_batches(
        records,
        session_id=sig.session_id,
        meta_row=_subagent_meta_row(path, sig.session_id, started_at),
    )
    # Count the rows written, not the rows sent: INSERT OR IGNORE skips a row
    # whose id is already stored, and executemany's rowcount leaves it out.
    inserted: dict[str, int] = {}
    for table, rows in batches.items():
        inserted[table] = conn.executemany(INSERT_SQL[table], rows).rowcount if rows else 0
    assign_positions(conn, _position_batch(conn, batches["messages"], source_file_id))

    conn.execute(_UPDATE_SOURCE_FILE, (now_iso, inserted["messages"], source_file_id))

    return source_file_id, inserted


def _count_unknown_types(records: list[IntakeRecord]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for rec in records:
        if isinstance(rec, UnknownRecord):
            counts[rec.type_] = counts.get(rec.type_, 0) + 1
    return counts


def index_file(db: Database, path: Path, *, force: bool = False) -> IndexResult:
    """Index `path` into `db`. Returns an `IndexResult` describing the outcome.

    Idempotent on repeat invocations: a second call against an unchanged file
    returns `skipped_reason="unchanged"` without writing. With `force=True`,
    the prior `source_files` row is deleted (cascading to messages, tool_calls,
    tool_results) and the file is re-indexed in a single transaction. On any
    `IntakeParseError` mid-file the transaction rolls back and the DB is
    untouched.
    """
    if db.conn is None:
        raise RuntimeError(_ERR_DB_NOT_OPEN)
    conn = db.conn

    early = _short_circuit(conn, path, force=force)
    if isinstance(early, IndexResult):
        return early
    sig, existing = early

    conn.commit()
    conn.execute("BEGIN EXCLUSIVE")
    # Defer FK checks for the duration of this file's transaction. Claude Code
    # JSONLs are not topologically sorted: a record's `parentUuid` can refer to
    # a record that appears LATER in the file. With `defer_foreign_keys = 1`,
    # FK checks fire at COMMIT time — by which point all rows are present.
    conn.execute("PRAGMA defer_foreign_keys = 1")
    try:
        if existing is not None:
            _delete_existing(conn, existing.id)
        records_or_result = _parse_or_rollback(conn, path)
        if isinstance(records_or_result, IndexResult):
            return records_or_result
        records = records_or_result
        result = _persist_or_rollback(conn, path, sig, records)
    except BaseException:
        conn.rollback()
        raise

    return result


def _short_circuit(
    conn: Any,
    path: Path,
    *,
    force: bool,
) -> IndexResult | tuple[_FileSig, _Existing | None]:
    """Return an early `IndexResult` for empty/unchanged files, else compute the signature.

    A recorded stat that matches (see `_stat_matches`) means unchanged, with
    no read. Otherwise the file is hashed: a matching hash records the new
    stat and still counts as unchanged. The stat comes before the empty
    check, which opens the file: an empty file is never recorded, so it can't
    match.
    """
    path_str = str(path)
    existing = _lookup_existing(conn, path_str)
    if existing is not None and not force and _stat_matches(existing, path):
        return IndexResult(path=path, source_file_id=existing.id, skipped_reason=_SKIP_UNCHANGED)
    if _is_empty_file(path):
        return IndexResult(path=path, source_file_id=None, skipped_reason=_SKIP_EMPTY)
    signature = compute_file_signature(path)
    sig = _FileSig(
        path_str=path_str,
        size=signature.size,
        mtime_ns=_settled_mtime(signature.mtime_ns),
        ctime_ns=signature.ctime_ns,
        ino=signature.ino,
        sha_hex=signature.sha256.hex(),
        session_id=_session_id_from_path(path),
    )
    if existing is not None and not force and existing.sha256 == sig.sha_hex:
        current = (sig.size, sig.mtime_ns, sig.ctime_ns, sig.ino)
        if current != (existing.size, existing.mtime_ns, existing.ctime_ns, existing.ino):
            conn.execute(_UPDATE_SOURCE_STAT, (*current, existing.id))
            conn.commit()
        return IndexResult(path=path, source_file_id=existing.id, skipped_reason=_SKIP_UNCHANGED)
    return sig, existing


def _parse_or_rollback(conn: Any, path: Path) -> list[IntakeRecord] | IndexResult:
    """Parse records; on any containable parse error, ROLLBACK and return an IndexResult."""
    try:
        return list(parse_file(path))
    except IntakeParseError as exc:
        conn.rollback()
        return IndexResult(
            path=path,
            source_file_id=None,
            error=exc.reason,
            error_at_line=exc.lineno,
        )
    except (UnicodeDecodeError, OSError) as exc:
        # Containment: a malformed-UTF-8 byte sequence or a read error on one
        # file must not abort the whole tree run.
        conn.rollback()
        return IndexResult(
            path=path,
            source_file_id=None,
            error=str(exc),
            error_at_line=None,
        )


def _persist_or_rollback(
    conn: Any,
    path: Path,
    sig: _FileSig,
    records: list[IntakeRecord],
) -> IndexResult:
    """Persist records; on per-file DB error, ROLLBACK and return an IndexResult."""
    try:
        source_file_id, counts = _persist(conn, path, sig, records)
        conn.commit()
    except sqlite3.DatabaseError as exc:
        # Containment: a per-file DB error (FK / UNIQUE / etc.) must not abort
        # the whole tree run. A storage error does: `index_tree` stops on it.
        conn.rollback()
        if _is_storage_error(exc):
            raise
        return IndexResult(
            path=path,
            source_file_id=None,
            error=str(exc),
            error_at_line=None,
        )
    return IndexResult(
        path=path,
        source_file_id=source_file_id,
        inserted_rows=counts,
        unknown_types=_count_unknown_types(records),
    )


def _classify_dry_run(
    conn: Any,
    path: Path,
    *,
    full: bool,
    stat_columns: bool,
) -> IndexResult:
    existing = _lookup_existing(conn, str(path), stat_columns=stat_columns)
    if existing is not None and not full and _stat_matches(existing, path):
        return IndexResult(
            path=path,
            source_file_id=existing.id,
            skipped_reason=_SKIP_DRY_RUN_UNCHANGED,
        )
    if _is_empty_file(path):
        return IndexResult(path=path, source_file_id=None, skipped_reason=_SKIP_EMPTY)
    if existing is None:
        return IndexResult(path=path, source_file_id=None, skipped_reason=_SKIP_DRY_RUN_NEW)
    if full:
        return IndexResult(
            path=path,
            source_file_id=existing.id,
            skipped_reason=_SKIP_DRY_RUN_FORCE,
        )
    if existing.sha256 == compute_file_signature(path).sha256.hex():
        return IndexResult(
            path=path,
            source_file_id=existing.id,
            skipped_reason=_SKIP_DRY_RUN_UNCHANGED,
        )
    return IndexResult(path=path, source_file_id=existing.id, skipped_reason=_SKIP_DRY_RUN_NEW)


def is_valid_session_id(session_id: str) -> bool:
    """True if `session_id` is safe to use as a transcript file stem in a glob."""
    return _SESSION_ID_RE.fullmatch(session_id) is not None


def _mtime_ns(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except FileNotFoundError:
        return None


def discover_transcripts(projects_dir: Path, *, session_id: str | None = None) -> list[Path]:
    """Return `<projects_dir>/<slug>/*.jsonl` and subagent transcripts, newest first.

    Subagent transcripts are the `agent-*.jsonl` files under
    `<slug>/<session>/subagents/` (see `convo.intake.subagents`).

    Newest-first means fresh sessions are indexed before a backlog, so a run
    that is cut short still covers recent activity. Ties sort by path. With
    `session_id`, only `<slug>/<session_id>.jsonl` and that session's subagent
    transcripts are returned. Files that vanish between the walk and the stat
    are dropped.
    """
    if session_id is None:
        patterns = ("*/*.jsonl", ALL_SUBAGENTS_GLOB)
    elif is_valid_session_id(session_id):
        patterns = (f"*/{session_id}.jsonl", subagents_glob(session_id))
    else:
        raise ValueError(_ERR_BAD_SESSION_ID.format(session_id=session_id))
    stamped: list[tuple[int, Path]] = []
    for pattern in patterns:
        for path in projects_dir.glob(pattern):
            mtime = _mtime_ns(path)
            if mtime is not None:
                stamped.append((mtime, path))
    stamped.sort(key=lambda item: (-item[0], str(item[1])))
    return [path for _, path in stamped]


@dataclass(slots=True)
class _TreeAccumulator:
    rows_inserted: dict[str, int] = field(
        default_factory=lambda: {"messages": 0, "tool_calls": 0, "tool_results": 0},
    )
    unknown_types: dict[str, int] = field(default_factory=dict)
    errors: list[tuple[Path, str, int | None]] = field(default_factory=list)
    indexed: int = 0
    skipped_unchanged: int = 0
    skipped_empty: int = 0
    failed: int = 0


_INDEXED_REASONS = frozenset({_SKIP_DRY_RUN_NEW, _SKIP_DRY_RUN_FORCE})
_UNCHANGED_REASONS = frozenset({_SKIP_UNCHANGED, _SKIP_DRY_RUN_UNCHANGED})


def _accumulate(acc: _TreeAccumulator, result: IndexResult) -> None:
    if result.error is not None:
        acc.failed += 1
        acc.errors.append((result.path, result.error, result.error_at_line))
    elif result.skipped_reason in _UNCHANGED_REASONS:
        acc.skipped_unchanged += 1
    elif result.skipped_reason == _SKIP_EMPTY:
        acc.skipped_empty += 1
    elif result.skipped_reason in _INDEXED_REASONS:
        acc.indexed += 1
    else:
        acc.indexed += 1
        for table, count in result.inserted_rows.items():
            acc.rows_inserted[table] = acc.rows_inserted.get(table, 0) + count

    for type_name, count in result.unknown_types.items():
        acc.unknown_types[type_name] = acc.unknown_types.get(type_name, 0) + count


@contextmanager
def _fewer_checkpoints(conn: Any, acc: _TreeAccumulator, *, enabled: bool) -> Iterator[None]:
    """Checkpoint only when the WAL passes `_RUN_WAL_AUTOCHECKPOINT` pages, and once at the end.

    By default SQLite checkpoints whenever the WAL passes 1000 pages (about
    4 MB), writing back every page it holds and syncing the DB file. Intake
    commits once per file, and the commits keep touching the same b-tree and
    FTS5 pages, so a large first index rewrote those pages at every
    checkpoint and its time per MB of transcript grew with the DB. During a
    run the threshold is about 400 MB of WAL instead, so a large first index
    still checkpoints, just far less often; readers keep working. A passive
    checkpoint at the end never waits on a reader, and closing the last
    connection folds in whatever it leaves. A run that stops on an error,
    such as a full disk, skips that checkpoint, so its own write can't
    replace the error the run stopped on.

    The checkpoint is the write that grows the DB file, so on a nearly full
    disk it can fail after every transcript was indexed. Like SQLite's own
    autocheckpoint, it then gives up quietly: every commit is already in the
    WAL, and a later checkpoint or the last close folds it in once the disk
    has room.
    """
    if not enabled:
        yield
        return
    previous = int(conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0])
    conn.execute(f"PRAGMA wal_autocheckpoint = {_RUN_WAL_AUTOCHECKPOINT}")
    try:
        yield
    finally:
        conn.execute(f"PRAGMA wal_autocheckpoint = {previous}")
    if acc.indexed:
        try:
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        except sqlite3.DatabaseError as exc:
            if not _is_storage_error(exc):
                raise


def index_tree(  # noqa: PLR0913
    db: Database,
    projects_dir: Path,
    *,
    full: bool = False,
    dry_run: bool = False,
    on_file: Callable[[IndexResult], None] | None = None,
    files: list[Path] | None = None,
) -> IndexReport:
    """Walk the transcripts under `projects_dir` and index each, newest first.

    The walk is `discover_transcripts`: `<slug>/*.jsonl` plus subagent transcripts.

    With `full=True`, every file is force-reindexed regardless of sha256.
    With `dry_run=True`, the tree is classified (`new` / `unchanged` /
    `force_reindex` / `empty`) without writing.

    `on_file` receives each per-file `IndexResult` immediately for progress
    reporting. `files` replaces the walk with an already-discovered list (see
    `discover_transcripts`), so a caller that needs the total up front walks
    the tree only once.

    A storage error (a full disk, a file-size limit) raises `IndexStorageError`
    instead of failing every remaining file the same way. Each file is its own
    transaction, so the files indexed before it stay indexed.
    """
    if db.conn is None:
        raise RuntimeError(_ERR_DB_NOT_OPEN)

    if files is None:
        files = discover_transcripts(projects_dir)
    acc = _TreeAccumulator()

    # A dry run neither migrates nor waits for one, so it may read an older DB.
    stat_columns = db.schema_version() >= SOURCE_STAT_SCHEMA_VERSION

    start_ns = time.monotonic_ns()
    with _fewer_checkpoints(db.conn, acc, enabled=not dry_run):
        for n, path in enumerate(files, start=1):
            if dry_run:
                result = _classify_dry_run(db.conn, path, full=full, stat_columns=stat_columns)
            else:
                try:
                    result = index_file(db, path, force=full)
                except sqlite3.DatabaseError as exc:
                    if not _is_storage_error(exc):
                        raise
                    raise IndexStorageError(
                        _ERR_STORAGE.format(n=n, total=len(files), db=db.path, reason=exc),
                    ) from exc
            _accumulate(acc, result)
            if on_file is not None:
                on_file(result)

    duration_ms = (time.monotonic_ns() - start_ns) // 1_000_000

    return IndexReport(
        files_seen=len(files),
        files_indexed=acc.indexed,
        files_skipped_unchanged=acc.skipped_unchanged,
        files_skipped_empty=acc.skipped_empty,
        files_failed=acc.failed,
        rows_inserted=acc.rows_inserted,
        unknown_record_types=acc.unknown_types,
        errors=acc.errors,
        duration_ms=int(duration_ms),
    )
