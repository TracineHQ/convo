"""Tests for `convo.intake.orchestrator.index_tree`."""

from __future__ import annotations

import json
import os
import pathlib
import sqlite3
import sys
import time
from typing import TYPE_CHECKING, Any, override

import pytest

from convo.db import SOURCE_STAT_SCHEMA_VERSION, Database
from convo.intake import orchestrator
from convo.intake.orchestrator import IndexReport, IndexResult, index_tree
from convo.intake.signature import compute_file_signature
from tests._seed import build_db_at_version

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from pytest_mock import MockerFixture


def _user_record(uuid: str, sid: str, text: str) -> dict[str, object]:
    return {
        "type": "user",
        "uuid": uuid,
        "parentUuid": None,
        "sessionId": sid,
        "timestamp": "2026-04-29T00:00:00Z",
        "cwd": "/tmp/proj",
        "gitBranch": "main",
        "message": {"content": text},
    }


def _assistant_record(uuid: str, sid: str) -> dict[str, object]:
    return {
        "type": "assistant",
        "uuid": uuid,
        "parentUuid": None,
        "sessionId": sid,
        "timestamp": "2026-04-29T00:01:00Z",
        "cwd": "/tmp/proj",
        "gitBranch": "main",
        "requestId": "req_1",
        "message": {
            "id": f"msg_{uuid}",
            "model": "claude-haiku-4-5",
            "content": [
                {"type": "text", "text": "ok"},
                {
                    "type": "tool_use",
                    "id": f"toolu_{uuid}",
                    "name": "Bash",
                    "input": {"command": "ls"},
                },
            ],
        },
    }


def _write_jsonl(path: Path, records: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(r, sort_keys=True) for r in records) + "\n",
        encoding="utf-8",
    )


@pytest.fixture
def projects_dir(tmp_path: Path) -> Path:
    root = tmp_path / "projects"
    sids = [
        "11111111-1111-1111-1111-111111111111",
        "22222222-2222-2222-2222-222222222222",
        "33333333-3333-3333-3333-333333333333",
    ]
    _write_jsonl(
        root / "alpha" / f"{sids[0]}.jsonl",
        [_user_record("u1", sids[0], "hi"), _assistant_record("a1", sids[0])],
    )
    _write_jsonl(
        root / "beta" / f"{sids[1]}.jsonl",
        [_user_record("u2", sids[1], "hello")],
    )
    _write_jsonl(
        root / "gamma" / f"{sids[2]}.jsonl",
        [_assistant_record("a2", sids[2])],
    )
    return root


def test_index_tree_indexes_all_files(db: Database, projects_dir: Path) -> None:
    report = index_tree(db, projects_dir)
    assert isinstance(report, IndexReport)
    assert report.files_seen == 3
    assert report.files_indexed == 3
    assert report.files_failed == 0
    assert report.rows_inserted["messages"] == 4
    assert report.rows_inserted["tool_calls"] == 2

    assert db.conn is not None
    assert db.conn.execute("SELECT COUNT(*) FROM source_files").fetchone()[0] == 3
    assert db.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 4


def test_index_tree_dry_run_writes_nothing(db: Database, projects_dir: Path) -> None:
    report = index_tree(db, projects_dir, dry_run=True)
    assert report.files_seen == 3
    assert report.files_indexed == 3
    assert db.conn is not None
    assert db.conn.execute("SELECT COUNT(*) FROM source_files").fetchone()[0] == 0
    assert db.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0


def test_index_tree_dry_run_after_index_classifies_unchanged(
    db: Database,
    projects_dir: Path,
) -> None:
    index_tree(db, projects_dir)
    report = index_tree(db, projects_dir, dry_run=True)
    assert report.files_indexed == 0
    assert report.files_skipped_unchanged == 3


def test_index_tree_full_reindexes(db: Database, projects_dir: Path) -> None:
    index_tree(db, projects_dir)
    second = index_tree(db, projects_dir, full=True)
    assert second.files_indexed == 3
    assert second.files_skipped_unchanged == 0
    assert db.conn is not None
    assert db.conn.execute("SELECT COUNT(*) FROM source_files").fetchone()[0] == 3
    assert db.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 4


def test_index_tree_reports_corrupt_file(db: Database, projects_dir: Path) -> None:
    bad = projects_dir / "delta" / "44444444-4444-4444-4444-444444444444.jsonl"
    bad.parent.mkdir(parents=True)
    bad.write_text(
        json.dumps(_user_record("u1", "44444444-4444-4444-4444-444444444444", "ok"))
        + "\n"
        + '{"type":\n',
        encoding="utf-8",
    )

    report = index_tree(db, projects_dir)
    assert report.files_seen == 4
    assert report.files_indexed == 3
    assert report.files_failed == 1
    assert len(report.errors) == 1
    err_path, err_msg, err_line = report.errors[0]
    assert err_path == bad
    assert "Invalid JSON" in err_msg
    assert err_line == 2

    assert db.conn is not None
    assert db.conn.execute("SELECT COUNT(*) FROM source_files").fetchone()[0] == 3


def test_index_tree_on_file_callback(db: Database, projects_dir: Path) -> None:
    seen: list[IndexResult] = []
    index_tree(db, projects_dir, on_file=seen.append)
    assert len(seen) == 3
    assert all(r.error is None for r in seen)


def test_index_tree_empty_dir(db: Database, tmp_path: Path) -> None:
    empty = tmp_path / "empty-projects"
    empty.mkdir()
    report = index_tree(db, empty)
    assert report.files_seen == 0
    assert report.files_indexed == 0
    assert report.files_failed == 0
    assert report.duration_ms >= 0


def test_index_tree_counts_unknown_record_types(db: Database, tmp_path: Path) -> None:
    root = tmp_path / "projects"
    sid = "55555555-5555-5555-5555-555555555555"
    path = root / "epsilon" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True)
    records = [
        _user_record("u1", sid, "hi"),
        {"type": "alien", "sessionId": sid},
        {"type": "alien", "sessionId": sid},
        {"type": "future-thing", "sessionId": sid},
    ]
    path.write_text(
        "\n".join(json.dumps(r, sort_keys=True) for r in records) + "\n",
        encoding="utf-8",
    )
    report = index_tree(db, root)
    assert report.unknown_record_types == {"alien": 2, "future-thing": 1}


def test_index_tree_skips_empty_files(db: Database, tmp_path: Path) -> None:
    root = tmp_path / "projects"
    empty = root / "alpha" / "66666666-6666-6666-6666-666666666666.jsonl"
    empty.parent.mkdir(parents=True)
    empty.write_bytes(b"")
    sid = "77777777-7777-7777-7777-777777777777"
    _write_jsonl(root / "beta" / f"{sid}.jsonl", [_user_record("u1", sid, "hi")])

    report = index_tree(db, root)
    assert report.files_seen == 2
    assert report.files_skipped_empty == 1
    assert report.files_indexed == 1


# An mtime well in the past, so the recorded stat is trusted (see
# `orchestrator._settled_mtime`).
_SETTLED_NS = 1_700_000_000_000_000_000


def _set_mtime(path: Path, mtime_ns: int = _SETTLED_NS) -> None:
    os.utime(path, ns=(mtime_ns, mtime_ns))


def _transcripts(root: Path) -> list[Path]:
    return sorted(root.rglob("*.jsonl"))


def _stored_stat(db: Database, path: Path) -> tuple[int, int]:
    assert db.conn is not None
    row = db.conn.execute(
        "SELECT size, mtime_ns FROM source_files WHERE path = ?", (str(path),)
    ).fetchone()
    return (int(row[0]), int(row[1]))


def test_unchanged_tree_is_skipped_without_reading_files(
    db: Database, projects_dir: Path, mocker: MockerFixture
) -> None:
    for path in _transcripts(projects_dir):
        _set_mtime(path)
    index_tree(db, projects_dir)
    hashed = mocker.patch.object(
        orchestrator,
        "compute_file_signature",
        autospec=True,
        side_effect=AssertionError("hashed a file whose size and mtime did not change"),
    )

    report = index_tree(db, projects_dir)
    dry = index_tree(db, projects_dir, dry_run=True)

    assert (report.files_indexed, report.files_skipped_unchanged) == (0, 3)
    assert (dry.files_indexed, dry.files_skipped_unchanged) == (0, 3)
    hashed.assert_not_called()


def test_touched_file_is_hashed_once_and_its_stat_recorded(
    db: Database, projects_dir: Path, mocker: MockerFixture
) -> None:
    paths = _transcripts(projects_dir)
    for path in paths:
        _set_mtime(path)
    index_tree(db, projects_dir)
    touched = paths[0]
    _set_mtime(touched, _SETTLED_NS + 1_000_000_000)
    hashed = mocker.spy(orchestrator, "compute_file_signature")

    report = index_tree(db, projects_dir)

    assert (report.files_indexed, report.files_skipped_unchanged) == (0, 3)
    assert [call.args[0] for call in hashed.call_args_list] == [touched]
    assert _stored_stat(db, touched) == (touched.stat().st_size, _SETTLED_NS + 1_000_000_000)
    hashed.reset_mock()
    index_tree(db, projects_dir)
    hashed.assert_not_called()


def test_append_that_keeps_the_mtime_is_still_indexed(db: Database, projects_dir: Path) -> None:
    for path in _transcripts(projects_dir):
        _set_mtime(path)
    index_tree(db, projects_dir)
    sid = "22222222-2222-2222-2222-222222222222"
    grown = projects_dir / "beta" / f"{sid}.jsonl"
    with grown.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(_user_record("u9", sid, "appended"), sort_keys=True) + "\n")
    _set_mtime(grown)

    report = index_tree(db, projects_dir)

    assert (report.files_indexed, report.files_skipped_unchanged) == (1, 2)
    assert db.conn is not None
    assert db.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 5


def _rewrite_in_place(path: Path, data: bytes) -> None:
    with path.open("r+b") as fh:
        fh.write(data)


def _rewrite_by_rename(path: Path, data: bytes) -> None:
    # What `sed -i` and most editors do: write a new file, rename it over the old.
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def _put_mtime_back(path: Path, before: os.stat_result) -> None:
    """Restore the old mtime, as `touch -r` would, once the change time has moved.

    Some file systems stamp ctime from a coarse clock, so a rewrite right
    after an index can share the old ctime; a real edit made later would not.
    """
    for _ in range(200):
        _set_mtime(path, before.st_mtime_ns)
        now = path.stat()
        if (now.st_ctime_ns, now.st_ino) != (before.st_ctime_ns, before.st_ino):
            return
        time.sleep(0.005)
    pytest.fail("the rewrite never moved the file's change time or inode")


@pytest.mark.parametrize(
    "rewrite",
    [
        pytest.param(
            _rewrite_in_place,
            id="in_place",
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="st_ctime is the creation time on Windows"
            ),
        ),
        pytest.param(_rewrite_by_rename, id="renamed_over"),
    ],
)
def test_same_size_rewrite_with_the_mtime_put_back_is_reindexed(
    db: Database, tmp_path: Path, rewrite: Callable[[Path, bytes], None]
) -> None:
    # Someone masks a secret at the same length and keeps the timestamp.
    sid = "55555555-5555-5555-5555-555555555555"
    root = tmp_path / "projects"
    path = root / "alpha" / f"{sid}.jsonl"
    _write_jsonl(path, [_user_record("u1", sid, "the secret is ALPHA")])
    _set_mtime(path)
    index_tree(db, root)
    before = path.stat()

    rewrite(path, path.read_bytes().replace(b"ALPHA", b"BRAVO"))
    _put_mtime_back(path, before)
    after = path.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    report = index_tree(db, root)

    assert (report.files_indexed, report.files_skipped_unchanged) == (1, 0)
    assert db.conn is not None
    stored = [row[0] for row in db.conn.execute("SELECT content FROM messages")]
    assert stored == ["the secret is BRAVO"]


def test_rows_without_a_stored_ctime_are_hashed_once_then_skipped_on_stat(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    # A DB indexed before migration 0009 has no ctime or inode for any file.
    sid = "66666666-0000-0000-0000-666666666666"
    root = tmp_path / "projects"
    path = root / "alpha" / f"{sid}.jsonl"
    _write_jsonl(path, [_user_record("u1", sid, "hi")])
    _set_mtime(path)
    db_path = tmp_path / "old.db"
    raw = build_db_at_version(db_path, SOURCE_STAT_SCHEMA_VERSION - 1)
    signature = compute_file_signature(path)
    raw.execute(
        "INSERT INTO source_files(path, size, mtime_ns, sha256, last_indexed_at) "
        "VALUES (?, ?, ?, ?, '2026-01-01T00:00:00Z')",
        (str(path), signature.size, signature.mtime_ns, signature.sha256.hex()),
    )
    raw.commit()
    raw.close()
    hashed = mocker.spy(orchestrator, "compute_file_signature")

    # A dry run does not migrate, so it reads the old columns only.
    with Database(db_path, migrate=False) as old:
        dry = index_tree(old, root, dry_run=True)
        assert old.schema_version() == SOURCE_STAT_SCHEMA_VERSION - 1
    assert (dry.files_indexed, dry.files_skipped_unchanged, hashed.call_count) == (0, 1, 1)

    with Database(db_path) as migrated:
        first = index_tree(migrated, root)
        second = index_tree(migrated, root)

    assert (first.files_indexed, first.files_skipped_unchanged) == (0, 1)
    assert (second.files_indexed, second.files_skipped_unchanged) == (0, 1)
    assert hashed.call_count == 2


def test_fresh_mtime_falls_back_to_the_hash(
    db: Database, tmp_path: Path, mocker: MockerFixture
) -> None:
    # A file indexed right after a write could be rewritten at the same size
    # within the same mtime tick, so its stat is not trusted until it settles.
    sid = "88888888-8888-8888-8888-888888888888"
    path = tmp_path / "projects" / "alpha" / f"{sid}.jsonl"
    _write_jsonl(path, [_user_record("u1", sid, "hi")])
    root = tmp_path / "projects"
    index_tree(db, root)
    assert _stored_stat(db, path) == (path.stat().st_size, orchestrator._UNSETTLED_MTIME)
    hashed = mocker.spy(orchestrator, "compute_file_signature")

    assert index_tree(db, root).files_skipped_unchanged == 1
    assert hashed.call_count == 1

    _set_mtime(path)
    assert index_tree(db, root).files_skipped_unchanged == 1
    assert hashed.call_count == 2
    assert _stored_stat(db, path) == (path.stat().st_size, _SETTLED_NS)
    index_tree(db, root)
    assert hashed.call_count == 2


class _StatWithInode:
    """A stat result that reports `ino` as its inode number."""

    def __init__(self, real: os.stat_result, ino: int) -> None:
        self._real = real
        self.st_ino = ino

    def __getattr__(self, name: str) -> object:
        return getattr(self._real, name)


@pytest.mark.parametrize(
    "ino",
    [
        # A file id CPython reported for a directory on a Windows ReFS Dev Drive.
        pytest.param(887_860_239_011_714_428_829_696, id="refs_file_id"),
        pytest.param(2**64 + 5, id="past_64_bits"),
    ],
)
def test_inode_past_the_sqlite_integer_range_is_indexed_then_skipped_on_stat(
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    ino: int,
) -> None:
    # SQLite integers are signed 64-bit; binding a larger inode raised
    # OverflowError and aborted the whole index run.
    sid = "99999999-9999-9999-9999-999999999999"
    root = tmp_path / "projects"
    path = root / "alpha" / f"{sid}.jsonl"
    _write_jsonl(path, [_user_record("u1", sid, "hi")])
    _set_mtime(path)
    real_stat = pathlib.Path.stat

    def stat_with_inode(self: pathlib.Path, *args: Any, **kwargs: Any) -> object:
        st = real_stat(self, *args, **kwargs)
        return _StatWithInode(st, ino) if self == path else st

    monkeypatch.setattr(pathlib.Path, "stat", stat_with_inode)

    first = index_tree(db, root)
    hashed = mocker.spy(orchestrator, "compute_file_signature")
    second = index_tree(db, root)

    assert (first.files_indexed, first.files_failed) == (1, 0)
    assert (second.files_indexed, second.files_skipped_unchanged) == (0, 1)
    hashed.assert_not_called()


def test_small_index_run_checkpoints_only_at_the_end(db: Database, tmp_path: Path) -> None:
    # In WAL mode only a checkpoint writes the main DB file, so its size
    # stands still between commits unless SQLite checkpoints mid-run. A tiny
    # autocheckpoint threshold stands in for a large first index, which passed
    # the default 1000 pages every few files.
    root = tmp_path / "projects"
    for n in range(8):
        sid = f"{n:08d}-4444-4444-4444-444444444444"
        _write_jsonl(
            root / "alpha" / f"{sid}.jsonl",
            [_user_record(f"u{n}-{i}", sid, f"message {i} " * 40) for i in range(40)],
        )
    assert db.conn is not None
    db.conn.execute("PRAGMA wal_autocheckpoint = 10")
    db_file = db.path
    sizes: list[int] = []

    report = index_tree(db, root, on_file=lambda _result: sizes.append(db_file.stat().st_size))

    assert report.files_indexed == 8
    assert len(set(sizes)) == 1, f"the DB file changed mid-run: {sizes}"
    assert db_file.stat().st_size > sizes[0]
    assert db.conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 10


class _RecordingConn:
    """Stands in for the connection so a test can see which pragmas a run sends."""

    def __init__(self) -> None:
        self.sql: list[str] = []

    def execute(self, sql: str) -> _RecordingConn:
        self.sql.append(sql)
        return self

    def fetchone(self) -> tuple[int]:
        return (1000,)


def test_a_finished_run_checkpoints_once_at_the_end() -> None:
    conn = _RecordingConn()
    acc = orchestrator._TreeAccumulator(indexed=1)
    with orchestrator._fewer_checkpoints(conn, acc, enabled=True):
        pass
    assert conn.sql[-2:] == ["PRAGMA wal_autocheckpoint = 1000", "PRAGMA wal_checkpoint(PASSIVE)"]


class _FullDiskConn(_RecordingConn):
    """A connection whose checkpoint fails the way a full disk makes it fail."""

    @override
    def execute(self, sql: str) -> _RecordingConn:
        if "wal_checkpoint(" in sql:
            exc = sqlite3.OperationalError("database or disk is full")
            exc.sqlite_errorcode = sqlite3.SQLITE_FULL
            raise exc
        return super().execute(sql)


def test_a_finished_run_shrugs_off_an_end_checkpoint_the_disk_has_no_room_for() -> None:
    conn = _FullDiskConn()
    acc = orchestrator._TreeAccumulator(indexed=1)
    with orchestrator._fewer_checkpoints(conn, acc, enabled=True):
        pass
    assert conn.sql[-1] == "PRAGMA wal_autocheckpoint = 1000"


class _CorruptConn(_RecordingConn):
    """A connection whose checkpoint fails on something other than storage."""

    @override
    def execute(self, sql: str) -> _RecordingConn:
        if "wal_checkpoint(" in sql:
            exc = sqlite3.DatabaseError("database disk image is malformed")
            exc.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
            raise exc
        return super().execute(sql)


def test_an_end_checkpoint_error_that_is_not_storage_still_raises() -> None:
    conn = _CorruptConn()
    acc = orchestrator._TreeAccumulator(indexed=1)
    with (
        pytest.raises(sqlite3.DatabaseError, match="malformed"),
        orchestrator._fewer_checkpoints(conn, acc, enabled=True),
    ):
        pass


def test_a_run_that_stops_on_an_error_skips_the_end_checkpoint() -> None:
    # On a full disk the checkpoint's own write would fail too, and its error
    # would replace the one the run stopped on.
    conn = _RecordingConn()
    acc = orchestrator._TreeAccumulator(indexed=1)
    stopped = orchestrator.IndexStorageError("disk full")
    with (
        pytest.raises(orchestrator.IndexStorageError, match="disk full"),
        orchestrator._fewer_checkpoints(conn, acc, enabled=True),
    ):
        raise stopped
    assert conn.sql[-1] == "PRAGMA wal_autocheckpoint = 1000"
    assert not [sql for sql in conn.sql if "wal_checkpoint(" in sql]


def test_index_tree_raises_when_db_not_open(tmp_path: Path) -> None:
    db = Database(tmp_path / "x.db")
    with pytest.raises(RuntimeError, match="not open"):
        index_tree(db, tmp_path)
