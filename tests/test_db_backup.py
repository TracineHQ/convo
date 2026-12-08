"""Tests for Database.backup() — explicit-dest VACUUM INTO."""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import stat
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from convo.db import Database
from tests._seed import seed_source_file

if TYPE_CHECKING:
    from pathlib import Path

_POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX modes and unprivileged symlinks",
)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def test_backup_writes_queryable_v1_db(db: Database, tmp_path: Path) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    dest = tmp_path / "snap.db"
    db.backup(dest)

    assert dest.exists()

    with Database(dest) as restored:
        assert restored.conn is not None
        assert restored.conn.execute("PRAGMA user_version").fetchone()[0] == 7
        rows = restored.conn.execute(
            "SELECT path FROM source_files",
        ).fetchall()
        assert [r[0] for r in rows] == ["/seed/a.jsonl"]


def test_backup_refuses_overwrite(db: Database, tmp_path: Path) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    dest = tmp_path / "snap.db"
    db.backup(dest)
    with pytest.raises(FileExistsError, match=re.escape(str(dest))):
        db.backup(dest)


def test_backup_creates_parent_dirs(db: Database, tmp_path: Path) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    dest = tmp_path / "nested" / "deep" / "snap.db"
    assert not dest.parent.exists()
    db.backup(dest)
    assert dest.exists()
    assert dest.parent.is_dir()


def test_backup_refuses_empty_db(db: Database, tmp_path: Path) -> None:
    dest = tmp_path / "snap.db"
    with pytest.raises(RuntimeError, match="empty convo DB"):
        db.backup(dest)
    assert not dest.exists()


def test_backup_removes_a_partial_snapshot_when_the_copy_fails(
    db: Database,
    tmp_path: Path,
) -> None:
    # A half-written snapshot sorts newest, so `restore --latest` would pick it.
    seed_source_file(db, path="/seed/a.jsonl")
    assert db.conn is not None
    steps = {"n": 0, "stop_at": 0}

    def tick() -> int:
        steps["n"] += 1
        return 1 if steps["stop_at"] and steps["n"] >= steps["stop_at"] else 0

    db.conn.set_progress_handler(tick, 1)
    full = tmp_path / "full.db"
    db.backup(full)
    full.unlink()

    steps["stop_at"], steps["n"] = steps["n"] // 2, 0
    dest = tmp_path / "snap.db"
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        db.backup(dest)
    db.conn.set_progress_handler(None, 0)
    assert not dest.exists()


def test_backup_refuses_when_the_destination_lacks_space(
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    dest = tmp_path / "snap.db"
    seen: list[Path] = []

    def no_space(path: Path) -> SimpleNamespace:
        seen.append(path)
        return SimpleNamespace(total=1, used=1, free=0)

    monkeypatch.setattr(shutil, "disk_usage", no_space)
    with pytest.raises(RuntimeError, match="Not enough free space"):
        db.backup(dest)
    assert seen == [tmp_path]
    assert not dest.exists()


@_POSIX_ONLY
@pytest.mark.usefixtures("umask_022")
def test_vacuum_into_keeps_the_mode_of_an_empty_file_created_first(tmp_path: Path) -> None:
    # `backup` relies on this: VACUUM INTO fills an existing empty file and
    # neither recreates it nor widens its mode.
    src = sqlite3.connect(tmp_path / "src.db")
    src.execute("CREATE TABLE t(x)")
    src.executemany("INSERT INTO t VALUES (?)", [("row",)] * 100)
    src.commit()
    dest = tmp_path / "snap.db"
    os.close(os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))

    src.execute("VACUUM INTO ?", (str(dest),))
    src.close()

    assert _mode(dest) == 0o600
    out = sqlite3.connect(dest)
    try:
        assert out.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert out.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 100
    finally:
        out.close()


@_POSIX_ONLY
@pytest.mark.usefixtures("umask_022")
def test_backup_snapshot_is_owner_only_while_it_is_written(db: Database, tmp_path: Path) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    assert db.conn is not None
    dest = tmp_path / "snap.db"
    seen: dict[str, set[int]] = {}

    def observe() -> int:
        for path in tmp_path.glob("snap.db*"):
            seen.setdefault(path.name, set()).add(_mode(path))
        return 0

    db.conn.set_progress_handler(observe, 1)
    try:
        db.backup(dest)
    finally:
        db.conn.set_progress_handler(None, 0)

    assert seen["snap.db"] == {0o600}
    # VACUUM INTO's journal takes the snapshot's mode.
    assert all(modes == {0o600} for modes in seen.values()), seen
    assert _mode(dest) == 0o600
    with Database(dest) as copy:
        assert copy.conn is not None
        assert copy.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


@_POSIX_ONLY
@pytest.mark.usefixtures("umask_022")
def test_backup_creates_missing_dirs_owner_only(db: Database, tmp_path: Path) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    dest = tmp_path / "nested" / "deep" / "snap.db"
    db.backup(dest)
    assert _mode(tmp_path / "nested") == 0o700
    assert _mode(tmp_path / "nested" / "deep") == 0o700
    assert _mode(dest) == 0o600


def test_backup_leaves_an_existing_destination_untouched(db: Database, tmp_path: Path) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    dest = tmp_path / "snap.db"
    dest.write_bytes(b"not mine")
    with pytest.raises(FileExistsError) as exc_info:
        db.backup(dest)
    assert str(exc_info.value) == f"Backup destination already exists: {dest}"
    assert dest.read_bytes() == b"not mine"


@_POSIX_ONLY
@pytest.mark.parametrize("target_exists", [False, True])
def test_backup_refuses_a_symlink_at_the_destination(
    db: Database,
    tmp_path: Path,
    *,
    target_exists: bool,
) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    target = tmp_path / "elsewhere.db"
    if target_exists:
        target.write_bytes(b"")
    dest = tmp_path / "snap.db"
    dest.symlink_to(target)

    with pytest.raises(FileExistsError) as exc_info:
        db.backup(dest)

    assert str(exc_info.value) == f"Backup destination already exists: {dest}"
    assert dest.is_symlink()
    if target_exists:
        assert target.read_bytes() == b""
    else:
        assert not target.exists()
