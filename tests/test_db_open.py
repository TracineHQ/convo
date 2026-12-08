"""Tests for Database.open(), close(), and context manager behavior."""

from __future__ import annotations

import functools
import json
import os
import sqlite3
import subprocess
import sys
import threading
from typing import TYPE_CHECKING

import pytest

from convo import db as _db_module
from convo.db import SCHEMA_VERSION, Database
from tests.perf._synth import write_transcript

if TYPE_CHECKING:
    from pathlib import Path

_BOOM = "boom"
_UNUSABLE = "not a usable SQLite file"


def test_open_raises_when_sqlite_too_old(
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 30, 0))
    monkeypatch.setattr(sqlite3, "sqlite_version", "3.30.0")
    monkeypatch.setattr(_db_module, "_sql", sqlite3)

    with pytest.raises(RuntimeError) as excinfo:
        Database(db_path).open()
    msg = str(excinfo.value)
    assert "3.37" in msg
    assert "3.30" in msg


def test_open_creates_parent_dir(tmp_path: Path) -> None:
    nested = tmp_path / "nested" / "deeper" / "x.db"
    assert not nested.parent.exists()
    db = Database(nested)
    db.open()
    try:
        assert nested.parent.exists()
    finally:
        db.close()


def test_open_applies_pragmas_and_row_factory(db_path: Path) -> None:
    db = Database(db_path)
    db.open()
    try:
        assert db.conn is not None
        assert db.conn.row_factory is sqlite3.Row
        assert db.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert db.conn.execute("PRAGMA synchronous").fetchone()[0] == 1
        assert db.conn.execute("PRAGMA temp_store").fetchone()[0] == 2
        assert db.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert db.conn.execute("PRAGMA mmap_size").fetchone()[0] == 268435456
        assert db.conn.execute("PRAGMA cache_size").fetchone()[0] == -64000
    finally:
        db.close()


def test_close_idempotent_without_open(db_path: Path) -> None:
    db = Database(db_path)
    db.close()
    assert db.conn is None


def test_close_idempotent_after_open(db_path: Path) -> None:
    db = Database(db_path)
    db.open()
    db.close()
    db.close()
    assert db.conn is None


def _raise_boom() -> None:
    raise ValueError(_BOOM)


def test_context_manager_closes_on_exception(db_path: Path) -> None:
    db = Database(db_path)
    with pytest.raises(ValueError, match=_BOOM), db:
        _raise_boom()
    assert db.conn is None


def test_context_manager_normal_exit(db_path: Path) -> None:
    db = Database(db_path)
    with db as opened:
        assert opened is db
        assert db.conn is not None
    assert db.conn is None


# --- a brand-new DB opened by two processes at once ---------------------------


def test_open_waits_while_another_opener_gives_a_new_db_its_schema(
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A read command or `backup` takes no writer lock. On a DB that didn't
    # exist yet, it used to build the schema at the same time as `convo index`,
    # and whichever was second failed with "table source_files already exists".
    # Here the first opener stops just before applying the migrations.
    real_discover = _db_module._discover_migrations
    paused = threading.Event()
    resume = threading.Event()

    def discover_pausing_the_first_opener(pkg_root: Path | None = None):
        found = real_discover(pkg_root)
        if threading.current_thread().name == "first" and not paused.is_set():
            paused.set()
            resume.wait(timeout=30)
        return found

    monkeypatch.setattr(_db_module, "_discover_migrations", discover_pausing_the_first_opener)
    errors: list[BaseException] = []
    versions: dict[str, int] = {}

    def open_db() -> None:
        try:
            with Database(db_path, migrate=False) as db:
                versions[threading.current_thread().name] = db.schema_version()
        except BaseException as exc:  # noqa: BLE001 - reported by the assertions below
            errors.append(exc)

    first = threading.Thread(target=open_db, name="first")
    second = threading.Thread(target=open_db, name="second")
    first.start()
    assert paused.wait(timeout=30)
    second.start()
    second.join(timeout=1.0)
    second_waited = second.is_alive()
    resume.set()
    first.join(timeout=30)
    second.join(timeout=30)

    assert errors == []
    assert versions == {"first": SCHEMA_VERSION, "second": SCHEMA_VERSION}
    assert second_waited


def test_a_reader_and_index_started_together_on_a_missing_db_both_succeed(
    tmp_path: Path,
) -> None:
    projects = tmp_path / "projects"
    session_ids = [f"5e551011-0000-4000-8000-00000000010{n}" for n in range(3)]
    for sid in session_ids:
        write_transcript(projects / "-synthetic" / f"{sid}.jsonl", sid, start=0, count=8)
    env = {**os.environ, "HOME": str(tmp_path), "CLAUDE_PROJECTS_DIR": str(projects)}
    # Without the init lock most runs failed; a few rounds make a miss unlikely.
    for trial in range(4):
        cmd = [sys.executable, "-m", "convo", "--db", str(tmp_path / f"t{trial}" / "convo.db")]
        procs = [
            subprocess.Popen(  # noqa: S603 - sys.executable + literal args, no shell
                [*cmd, *args],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            for args in (["index", "--json"], ["sessions", "--json"])
        ]
        (index_out, index_err), (reader_out, reader_err) = (
            p.communicate(timeout=120) for p in procs
        )
        assert procs[0].returncode == 0, index_out + index_err
        assert procs[1].returncode == 0, reader_out + reader_err
        assert json.loads(index_out)["index"]["files_indexed"] == len(session_ids)


_POSIX_NOT_ROOT = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="POSIX file modes, which root ignores",
)


def _unopenable_init_lock(db_path: Path) -> Path:
    """Leave a mode 000 `<db>.init.lock` beside `db_path`, as another user's would be."""
    lock = db_path.with_name(db_path.name + ".init.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_bytes(b"")
    lock.chmod(0)
    return lock


@_POSIX_NOT_ROOT
def test_openers_refuse_a_new_db_whose_init_lock_cant_be_taken(tmp_path: Path) -> None:
    # Two openers that both skipped the lock both built the schema, and the
    # slower one failed with "table source_files already exists".
    db_path = tmp_path / "db" / "convo.db"
    lock = _unopenable_init_lock(db_path)
    cmd = [sys.executable, "-m", "convo", "--db", str(db_path), "sessions"]
    try:
        procs = [
            subprocess.Popen(  # noqa: S603 - sys.executable + literal args, no shell
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env={**os.environ, "HOME": str(tmp_path)},
            )
            for _ in range(2)
        ]
        results = [p.communicate(timeout=120) for p in procs]
        refused_db_left = db_path.exists()
    finally:
        lock.chmod(0o600)
    for proc, (out, err) in zip(procs, results, strict=True):
        assert proc.returncode == 1, out + err
        assert f"Can't take {lock} to create the schema of a new DB" in err
        assert "already exists" not in err
        assert "File exists" not in err
    # A refused open creates nothing, so the next opener builds the DB whole.
    assert not refused_db_left
    with Database(db_path, migrate=False) as db:
        assert db.schema_version() == SCHEMA_VERSION


@_POSIX_NOT_ROOT
def test_a_db_with_its_schema_opens_when_its_init_lock_cant_be_taken(db_path: Path) -> None:
    Database(db_path).open().close()
    lock = db_path.with_name(db_path.name + ".init.lock")
    lock.unlink()
    _unopenable_init_lock(db_path)
    try:
        with Database(db_path, migrate=False) as db:
            assert db.schema_version() == SCHEMA_VERSION
    finally:
        lock.chmod(0o600)


@_POSIX_NOT_ROOT
def test_a_db_file_without_a_schema_is_refused_when_its_init_lock_cant_be_taken(
    db_path: Path,
) -> None:
    # A file with no schema yet (a crash after pre-create) is still a new DB:
    # building its schema without the lock would race other openers.
    db_path.touch(mode=0o600)
    lock = _unopenable_init_lock(db_path)
    try:
        with pytest.raises(RuntimeError, match="to create the schema of a new DB"):
            Database(db_path, migrate=False).open()
    finally:
        lock.chmod(0o600)
    with Database(db_path, migrate=False) as db:
        assert db.schema_version() == SCHEMA_VERSION


# --- open errors name the actual problem --------------------------------------


def test_open_says_a_locked_db_is_locked(
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Database(db_path).open().close()
    holder = sqlite3.connect(db_path)
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    holder.execute("UPDATE source_files SET message_count = message_count")
    # Fail fast instead of after sqlite3's default 5 s busy wait.
    monkeypatch.setattr(sqlite3, "connect", functools.partial(sqlite3.connect, timeout=0.1))
    try:
        with pytest.raises(RuntimeError, match="is locked by another process") as excinfo:
            Database(db_path, migrate=False).open()
    finally:
        holder.rollback()
        holder.close()
    assert _UNUSABLE not in str(excinfo.value)


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="POSIX directory modes, which root ignores",
)
def test_open_says_a_read_only_directory_is_a_permission_problem(tmp_path: Path) -> None:
    db_dir = tmp_path / "db"
    db_path = db_dir / "convo.db"
    Database(db_path).open().close()
    db_dir.chmod(0o555)
    try:
        with pytest.raises(RuntimeError, match="Can't write to the DB") as excinfo:
            Database(db_path, migrate=False).open()
    finally:
        db_dir.chmod(0o700)
    assert _UNUSABLE not in str(excinfo.value)
    with Database(db_path, migrate=False) as db:
        assert db.schema_version() == SCHEMA_VERSION


def test_open_still_calls_a_non_sqlite_file_unusable(db_path: Path) -> None:
    db_path.write_bytes(b"not a database, just text " * 40)
    with pytest.raises(RuntimeError, match=_UNUSABLE):
        Database(db_path, migrate=False).open()
