"""Tests for snapshots: backup_snapshot, restore."""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import stat
import sys
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from convo import db as _db_module
from convo.db import Database
from tests._seed import seed_source_file

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from typing import BinaryIO


_NAME_RE = re.compile(r"^convo-\d{8}-\d{6}-\d{6}\.db$")


def test_backup_snapshot_writes_timestamped_file_and_creates_dir(
    db: Database,
    tmp_path: Path,
) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    target = tmp_path / "snaps"
    assert not target.exists()
    written = db.backup_snapshot(target)
    assert written.parent == target
    assert _NAME_RE.match(written.name), written.name
    assert target.is_dir()
    assert written.exists()


def test_backup_snapshot_honors_env_var(
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    env_dir = tmp_path / "envsnap"
    monkeypatch.setenv("CONVO_BACKUP_DIR", str(env_dir))
    written = db.backup_snapshot()
    assert written.parent == env_dir
    assert written.exists()


def test_backup_snapshot_defaults_to_sibling_of_db(
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    monkeypatch.delenv("CONVO_BACKUP_DIR", raising=False)
    written = db.backup_snapshot()
    assert written.parent == tmp_path / _db_module.SNAPSHOT_DIR_NAME
    assert written.exists()


def test_restore_snapshot_happy_path(db: Database, tmp_path: Path) -> None:
    seed_source_file(db, path="/a.jsonl")
    snap = db.backup_snapshot(tmp_path)
    seed_source_file(db, path="/b.jsonl")

    db.restore_snapshot(snap)

    assert db.conn is not None
    rows = db.conn.execute("SELECT path FROM source_files").fetchall()
    assert [r[0] for r in rows] == ["/a.jsonl"]


def test_restore_missing_source_raises(db: Database, tmp_path: Path) -> None:
    seed_source_file(db, path="/keep.jsonl")
    assert db.conn is not None
    before = db.conn.execute("SELECT count(*) FROM source_files").fetchone()[0]

    with pytest.raises(ValueError, match="does not exist"):
        db.restore_snapshot(tmp_path / "missing.db")

    after = db.conn.execute("SELECT count(*) FROM source_files").fetchone()[0]
    assert after == before


def test_restore_garbage_file_raises(db: Database, tmp_path: Path) -> None:
    seed_source_file(db, path="/keep.jsonl")
    bogus = tmp_path / "garbage.db"
    bogus.write_bytes(b"not a database")

    assert db.conn is not None
    before = db.conn.execute("SELECT count(*) FROM source_files").fetchone()[0]

    with pytest.raises(ValueError, match="not a usable convo DB"):
        db.restore_snapshot(bogus)

    after = db.conn.execute("SELECT count(*) FROM source_files").fetchone()[0]
    assert after == before


def test_restore_future_version_raises(db: Database, tmp_path: Path) -> None:
    seed_source_file(db, path="/keep.jsonl")
    # Build a snapshot with elevated user_version
    snap = db.backup_snapshot(tmp_path)
    raw = sqlite3.connect(snap)
    raw.executescript("PRAGMA user_version = 99;")
    raw.close()

    assert db.conn is not None
    before = db.conn.execute("SELECT count(*) FROM source_files").fetchone()[0]

    with pytest.raises(ValueError, match="newer schema"):
        db.restore_snapshot(snap)

    after = db.conn.execute("SELECT count(*) FROM source_files").fetchone()[0]
    assert after == before


def test_restore_preserves_snapshot_file(db: Database, tmp_path: Path) -> None:
    seed_source_file(db, path="/a.jsonl")
    snap = db.backup_snapshot(tmp_path)
    snap_size_before = snap.stat().st_size

    db.restore_snapshot(snap)

    assert snap.exists(), "restore must not consume the snapshot file"
    assert snap.stat().st_size == snap_size_before


def test_restore_unlinks_sidecars_before_replace(
    db: Database,
    tmp_path: Path,
) -> None:
    seed_source_file(db, path="/keep.jsonl")
    snap = db.backup_snapshot(tmp_path)

    wal_path = tmp_path / "convo.db-wal"
    shm_path = tmp_path / "convo.db-shm"

    observed: dict[str, bool] = {}

    real_replace = os.replace

    def spy_replace(src, dst):
        observed["wal_existed_at_replace"] = wal_path.exists()
        observed["shm_existed_at_replace"] = shm_path.exists()
        real_replace(src, dst)

    with patch.object(os, "replace", autospec=True, side_effect=spy_replace):
        db.restore_snapshot(snap)

    assert observed["wal_existed_at_replace"] is False
    assert observed["shm_existed_at_replace"] is False


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX permissions not enforced on Windows",
)
def test_backup_snapshot_is_owner_only(db: Database, tmp_path: Path) -> None:
    """Snapshot files must be 0o600 — they may contain prompt/response text."""

    seed_source_file(db, path="/seed/a.jsonl")
    snap = db.backup_snapshot(tmp_path)
    mode = stat.S_IMODE(snap.stat().st_mode)
    assert mode == 0o600, f"expected 0o600, got 0o{mode:o}"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX permissions not enforced on Windows",
)
def test_live_db_and_sidecars_are_owner_only(tmp_path: Path) -> None:
    """Live DB and WAL/SHM sidecars must be 0o600. Prompts/responses live there too."""

    db_path = tmp_path / "convo.db"
    with Database(db_path) as db:
        # Force WAL sidecars by writing.
        seed_source_file(db, path="/seed/a.jsonl")
        assert db.conn is not None
        db.conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        for path in (
            db_path,
            db_path.with_name(db_path.name + "-wal"),
            db_path.with_name(db_path.name + "-shm"),
        ):
            if not path.exists():
                continue
            mode = stat.S_IMODE(path.stat().st_mode)
            assert mode == 0o600, f"{path.name}: expected 0o600, got 0o{mode:o}"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX permissions not enforced on Windows",
)
def test_restore_leaves_db_owner_only(db: Database, tmp_path: Path) -> None:
    """Restored live DB must be 0o600, not the staging file's umask."""

    seed_source_file(db, path="/seed/a.jsonl")
    snap = db.backup_snapshot(tmp_path)
    db.restore_snapshot(snap)
    mode = stat.S_IMODE(db.path.stat().st_mode)
    assert mode == 0o600, f"expected 0o600, got 0o{mode:o}"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX permissions not enforced on Windows",
)
@pytest.mark.usefixtures("umask_022")
def test_backup_snapshot_creates_its_dirs_owner_only(db: Database, tmp_path: Path) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    db.backup_snapshot(tmp_path / "snaps" / "convo")
    assert stat.S_IMODE((tmp_path / "snaps").stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / "snaps" / "convo").stat().st_mode) == 0o700


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX permissions not enforced on Windows",
)
@pytest.mark.usefixtures("umask_022")
def test_restore_staging_is_owner_only_while_it_is_written(
    db: Database,
    tmp_path: Path,
) -> None:
    seed_source_file(db, path="/a.jsonl")
    snap = db.backup_snapshot(tmp_path)
    staging = db.path.with_name(f"{db.path.name}.restoring")
    real_copy = shutil.copyfileobj
    modes: list[int] = []

    def spy_copy(fsrc: BinaryIO, fdst: BinaryIO) -> None:
        modes.append(stat.S_IMODE(staging.lstat().st_mode))
        real_copy(fsrc, fdst)
        modes.append(stat.S_IMODE(staging.lstat().st_mode))

    with patch.object(shutil, "copyfileobj", autospec=True, side_effect=spy_copy):
        db.restore_snapshot(snap)

    assert modes == [0o600, 0o600]
    assert stat.S_IMODE(db.path.stat().st_mode) == 0o600


def _plant_symlink_to_file(staging: Path, tmp_path: Path) -> Path:
    target = tmp_path / "elsewhere.db"
    target.write_bytes(b"not mine")
    staging.symlink_to(target)
    return target


def _plant_dangling_symlink(staging: Path, tmp_path: Path) -> Path:
    target = tmp_path / "missing.db"
    staging.symlink_to(target)
    return target


def _plant_directory(staging: Path, tmp_path: Path) -> Path:
    staging.mkdir()
    return tmp_path / "unused"


@pytest.mark.parametrize(
    "plant",
    [
        pytest.param(
            _plant_symlink_to_file,
            id="symlink",
            marks=pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges"),
        ),
        pytest.param(
            _plant_dangling_symlink,
            id="dangling-symlink",
            marks=pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges"),
        ),
        pytest.param(_plant_directory, id="directory"),
    ],
)
def test_restore_refuses_a_staging_path_that_is_not_a_regular_file(
    db: Database,
    tmp_path: Path,
    plant: Callable[[Path, Path], Path],
) -> None:
    seed_source_file(db, path="/keep.jsonl")
    snap = db.backup_snapshot(tmp_path / "snaps")
    seed_source_file(db, path="/later.jsonl")
    staging = db.path.with_name(f"{db.path.name}.restoring")
    target = plant(staging, tmp_path)
    target_bytes = target.read_bytes() if target.exists() else None

    with pytest.raises(FileExistsError, match="not a regular file"):
        db.restore_snapshot(snap)

    # Nothing was followed, removed or replaced, and the live DB is still open.
    assert staging.is_symlink() or staging.is_dir()
    assert (target.read_bytes() if target.exists() else None) == target_bytes
    assert not db.path.is_symlink()
    assert db.conn is not None
    rows = db.conn.execute("SELECT path FROM source_files ORDER BY path").fetchall()
    assert [r[0] for r in rows] == ["/keep.jsonl", "/later.jsonl"]


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX permissions not enforced on Windows",
)
@pytest.mark.usefixtures("umask_022")
def test_restore_replaces_a_staging_file_a_killed_restore_left(
    db: Database,
    tmp_path: Path,
) -> None:
    seed_source_file(db, path="/a.jsonl")
    snap = db.backup_snapshot(tmp_path)
    staging = db.path.with_name(f"{db.path.name}.restoring")
    staging.write_bytes(b"half a database")
    staging.chmod(0o644)

    db.restore_snapshot(snap)

    assert not staging.exists()
    assert stat.S_IMODE(db.path.stat().st_mode) == 0o600
    assert db.conn is not None
    rows = db.conn.execute("SELECT path FROM source_files").fetchall()
    assert [r[0] for r in rows] == ["/a.jsonl"]


@pytest.mark.parametrize(
    "via_symlink",
    [
        pytest.param(False, id="staging-path"),
        pytest.param(
            True,
            id="symlink-to-staging",
            marks=pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges"),
        ),
    ],
)
def test_restore_refuses_the_staging_file_as_its_source(
    db: Database,
    tmp_path: Path,
    *,
    via_symlink: bool,
) -> None:
    seed_source_file(db, path="/keep.jsonl")
    snap = db.backup_snapshot(tmp_path / "snaps")
    seed_source_file(db, path="/later.jsonl")
    staging = db.path.with_name(f"{db.path.name}.restoring")
    shutil.copyfile(snap, staging)
    staging_bytes = staging.read_bytes()
    src = staging
    if via_symlink:
        src = tmp_path / "pointer.db"
        src.symlink_to(staging)

    with pytest.raises(ValueError, match="copy it elsewhere first"):
        db.restore_snapshot(src)

    assert staging.read_bytes() == staging_bytes
    assert db.conn is not None
    rows = db.conn.execute("SELECT path FROM source_files ORDER BY path").fetchall()
    assert [r[0] for r in rows] == ["/keep.jsonl", "/later.jsonl"]


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows won't unlink a file another open handle shares",
)
def test_restore_from_a_hard_link_to_the_staging_file_keeps_its_data(
    db: Database,
    tmp_path: Path,
) -> None:
    # A hard link to the staging file is another path, so the staging check lets
    # it through; restore must still copy the snapshot it holds.
    seed_source_file(db, path="/a.jsonl")
    snap = db.backup_snapshot(tmp_path / "snaps")
    seed_source_file(db, path="/b.jsonl")
    staging = db.path.with_name(f"{db.path.name}.restoring")
    shutil.copyfile(snap, staging)
    src = tmp_path / "same-inode.db"
    os.link(staging, src)

    db.restore_snapshot(src)

    assert src.read_bytes() == snap.read_bytes()
    assert not staging.exists()
    assert db.conn is not None
    rows = db.conn.execute("SELECT path FROM source_files").fetchall()
    assert [r[0] for r in rows] == ["/a.jsonl"]


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows paths compare case-insensitively, so the staging check refuses the alias",
)
def test_restore_from_a_case_alias_of_the_staging_file_keeps_its_data(
    db: Database,
    tmp_path: Path,
) -> None:
    # On a case-insensitive POSIX filesystem (macOS) the upper-case name opens the staging
    # file but doesn't match the staging check. Restore opens the source before
    # it clears the old staging file, so the snapshot is still what gets copied.
    seed_source_file(db, path="/a.jsonl")
    snap = db.backup_snapshot(tmp_path / "snaps")
    seed_source_file(db, path="/b.jsonl")
    staging = db.path.with_name(f"{db.path.name}.restoring")
    shutil.copyfile(snap, staging)
    alias = staging.with_name(staging.name.upper())
    if not alias.exists():
        pytest.skip("case-sensitive filesystem")

    db.restore_snapshot(alias)

    assert not staging.exists()
    assert db.conn is not None
    assert db.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    rows = db.conn.execute("SELECT path FROM source_files").fetchall()
    assert [r[0] for r in rows] == ["/a.jsonl"]


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows won't unlink a file another open handle shares",
)
def test_restore_from_an_alias_that_goes_with_the_staging_file_keeps_its_data(
    db: Database,
    tmp_path: Path,
) -> None:
    # The case-alias test above needs a case-insensitive filesystem, which Linux CI
    # lacks. Here a hard link plays the alias, and clearing the old staging file
    # removes the link too, as it would remove a case alias. Restore must already
    # hold the source open by then, or it has nothing left to copy.
    seed_source_file(db, path="/a.jsonl")
    snap = db.backup_snapshot(tmp_path / "snaps")
    seed_source_file(db, path="/b.jsonl")
    staging = db.path.with_name(f"{db.path.name}.restoring")
    shutil.copyfile(snap, staging)
    alias = tmp_path / "alias.db"
    os.link(staging, alias)
    real_remove = _db_module._remove_stale_staging

    def remove_with_alias(path: Path) -> None:
        real_remove(path)
        alias.unlink()

    with patch.object(
        _db_module,
        "_remove_stale_staging",
        autospec=True,
        side_effect=remove_with_alias,
    ) as remove:
        db.restore_snapshot(alias)

    remove.assert_called_once_with(staging)
    assert not staging.exists()
    assert not alias.exists()
    assert db.conn is not None
    assert db.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    rows = db.conn.execute("SELECT path FROM source_files").fetchall()
    assert [r[0] for r in rows] == ["/a.jsonl"]
