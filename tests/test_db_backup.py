"""Tests for Database.backup() — explicit-dest VACUUM INTO."""

from __future__ import annotations

import errno
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from convo import lock as convo_lock
from convo.db import Database, _link_unsupported
from convo.lock import BACKUP_OWNER_LOCK_NAME, BackupOwnerLock
from tests._seed import seed_source_file

if TYPE_CHECKING:
    from pytest_mock import MockerFixture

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
    assert not os.path.lexists(dest)
    assert _leftovers(tmp_path) == []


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


def _leftovers(directory: Path) -> list[str]:
    """Names convo's backup temp dirs use; none may survive a backup."""
    return sorted(p.name for p in directory.iterdir() if p.name.startswith(".convo-backup-"))


@_POSIX_ONLY
@pytest.mark.usefixtures("umask_022")
def test_backup_writes_in_a_private_temp_dir_and_links_a_0600_snapshot(
    db: Database,
    tmp_path: Path,
) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    assert db.conn is not None
    dest = tmp_path / "snap.db"
    seen_dirs: set[int] = set()
    dest_seen_during_write: list[bool] = []

    def observe() -> int:
        for path in tmp_path.glob(".convo-backup-*"):
            seen_dirs.add(_mode(path))
        dest_seen_during_write.append(os.path.lexists(dest))
        return 0

    db.conn.set_progress_handler(observe, 1)
    try:
        db.backup(dest)
    finally:
        db.conn.set_progress_handler(None, 0)

    assert seen_dirs == {0o700}
    assert not any(dest_seen_during_write)
    assert _mode(dest) == 0o600
    assert _leftovers(tmp_path) == []
    with Database(dest) as copy:
        assert copy.conn is not None
        assert copy.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        rows = copy.conn.execute("SELECT path FROM source_files").fetchall()
        assert [r[0] for r in rows] == ["/seed/a.jsonl"]


def test_backup_never_vacuums_into_a_path_that_exists(
    db: Database,
    tmp_path: Path,
    mocker: MockerFixture,
) -> None:
    # Apple's system SQLite refuses VACUUM INTO an existing file, even an empty
    # one, and macOS CI runs only on main. Other SQLite builds accept an empty
    # file, so on every platform this checks the target the real connection gets.
    seed_source_file(db, path="/seed/a.jsonl")
    real = db.conn
    assert real is not None
    targets: list[tuple[Path, bool]] = []

    def execute(sql: str, parameters: tuple[str, ...] = ()) -> sqlite3.Cursor:
        if sql.startswith("VACUUM INTO"):
            target = Path(parameters[0])
            targets.append((target, os.path.lexists(target)))
        return real.execute(sql, parameters)

    wrapper = mocker.create_autospec(sqlite3.Connection, spec_set=True, instance=True)
    wrapper.execute.side_effect = execute
    db.conn = wrapper
    try:
        snap = db.backup_snapshot(tmp_path / "snaps")
    finally:
        db.conn = real

    assert len(targets) == 1, targets
    target, existed = targets[0]
    assert not existed, f"VACUUM INTO ran on a path that already existed: {target}"
    with Database(snap) as copy:
        assert copy.conn is not None
        assert copy.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        rows = copy.conn.execute("SELECT path FROM source_files").fetchall()
        assert [r[0] for r in rows] == ["/seed/a.jsonl"]


@_POSIX_ONLY
@pytest.mark.usefixtures("umask_022")
def test_backup_creates_missing_dirs_owner_only(db: Database, tmp_path: Path) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    dest = tmp_path / "nested" / "deep" / "snap.db"
    db.backup(dest)
    assert _mode(tmp_path / "nested") == 0o700
    assert _mode(tmp_path / "nested" / "deep") == 0o700
    assert _mode(dest) == 0o600


@pytest.mark.parametrize("content", [b"", b"not mine"], ids=["empty", "non-empty"])
def test_backup_leaves_an_existing_destination_untouched(
    db: Database,
    tmp_path: Path,
    content: bytes,
) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    dest = tmp_path / "snap.db"
    dest.write_bytes(content)
    before = dest.stat()
    with pytest.raises(FileExistsError) as exc_info:
        db.backup(dest)
    assert str(exc_info.value) == f"Backup destination already exists: {dest}"
    assert dest.read_bytes() == content
    after = dest.stat()
    assert (after.st_ino, after.st_mode, after.st_mtime_ns) == (
        before.st_ino,
        before.st_mode,
        before.st_mtime_ns,
    )
    assert _leftovers(tmp_path) == []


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
    assert _leftovers(tmp_path) == []


def test_backup_refuses_a_destination_that_appears_while_it_writes(
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The hard link fails with EEXIST rather than replacing what showed up.
    seed_source_file(db, path="/seed/a.jsonl")
    dest = tmp_path / "snap.db"
    real_link = os.link

    def plant_then_link(src: Path, dst: Path) -> None:
        dst.write_bytes(b"planted")
        real_link(src, dst)

    monkeypatch.setattr(os, "link", plant_then_link)
    with pytest.raises(FileExistsError) as exc_info:
        db.backup(dest)

    assert str(exc_info.value) == f"Backup destination already exists: {dest}"
    assert dest.read_bytes() == b"planted"
    assert _leftovers(tmp_path) == []


_UNSUPPORTED = [errno.EPERM, errno.ENOSYS, errno.ENOTSUP, errno.EXDEV]


def _windows_link_error(winerror: int | None) -> OSError:
    # Python reports these CreateHardLink failures as EINVAL with `winerror`
    # set. Setting the attribute after construction works on every platform;
    # only the Windows type stubs declare it.
    exc = OSError(errno.EINVAL, "link failed")
    if winerror is not None:
        exc.winerror = winerror  # type: ignore[attr-defined,unused-ignore]
    return exc


@pytest.mark.parametrize("code", _UNSUPPORTED, ids=errno.errorcode.get)
def test_backup_moves_the_snapshot_into_place_without_hard_links(
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    dest = tmp_path / "snap.db"

    def no_hard_links(src: Path, dst: Path) -> None:
        raise OSError(code, os.strerror(code), str(src), None, str(dst))

    monkeypatch.setattr(os, "link", no_hard_links)
    db.backup(dest)

    assert not dest.is_symlink()
    if sys.platform != "win32":
        assert _mode(dest) == 0o600
    assert _leftovers(tmp_path) == []
    with Database(dest) as copy:
        assert copy.conn is not None
        assert copy.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


@pytest.mark.parametrize(
    ("winerror", "unsupported"),
    [(1, True), (50, True), (5, False), (None, False)],
    ids=["invalid-function", "not-supported", "access-denied", "no-winerror"],
)
def test_link_unsupported_reads_the_windows_error_code(
    winerror: int | None,
    unsupported: bool,  # noqa: FBT001 - pytest parameter
) -> None:
    assert _link_unsupported(_windows_link_error(winerror)) is unsupported


@pytest.mark.parametrize("winerror", [1, 50], ids=["invalid-function", "not-supported"])
def test_backup_moves_the_snapshot_into_place_on_windows_without_hard_links(
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    winerror: int,
) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    dest = tmp_path / "snap.db"

    def no_hard_links(_src: Path, _dst: Path) -> None:
        raise _windows_link_error(winerror)

    monkeypatch.setattr(os, "link", no_hard_links)
    db.backup(dest)

    assert _leftovers(tmp_path) == []
    with Database(dest) as copy:
        assert copy.conn is not None
        assert copy.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_backup_without_hard_links_refuses_a_destination_the_rename_finds(
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # On Windows the rename itself refuses a destination that appeared after the
    # check; that refusal gets the usual message.
    seed_source_file(db, path="/seed/a.jsonl")
    dest = tmp_path / "snap.db"

    def no_hard_links(_src: Path, _dst: Path) -> None:
        raise OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP))

    def rename_finds_dest(self: Path, target: Path) -> Path:
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(self), None, str(target))

    monkeypatch.setattr(os, "link", no_hard_links)
    monkeypatch.setattr(Path, "rename", rename_finds_dest)
    with pytest.raises(FileExistsError) as exc_info:
        db.backup(dest)

    assert str(exc_info.value) == f"Backup destination already exists: {dest}"
    assert not os.path.lexists(dest)
    assert _leftovers(tmp_path) == []


def test_backup_without_hard_links_still_refuses_a_destination_that_appeared(
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    dest = tmp_path / "snap.db"

    def plant_then_fail(_src: Path, dst: Path) -> None:
        dst.write_bytes(b"planted")
        raise OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP))

    monkeypatch.setattr(os, "link", plant_then_fail)
    with pytest.raises(FileExistsError) as exc_info:
        db.backup(dest)

    assert str(exc_info.value) == f"Backup destination already exists: {dest}"
    assert dest.read_bytes() == b"planted"
    assert _leftovers(tmp_path) == []


def test_backup_raises_other_link_errors_and_cleans_up(
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    dest = tmp_path / "snap.db"

    def denied(_src: Path, _dst: Path) -> None:
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))

    monkeypatch.setattr(os, "link", denied)
    with pytest.raises(PermissionError):
        db.backup(dest)

    assert not os.path.lexists(dest)
    assert _leftovers(tmp_path) == []


# --- temp dirs that killed backups left behind ---------------------------------

# Runs a backup that stops once its snapshot is written, before it is linked
# into place, so the test can kill it there.
_STALLED_BACKUP = """\
import sys
import time

from convo import db as convo_db
from convo.db import Database


def stall(_tmp_file, _dest):
    print("snapshot written", flush=True)
    time.sleep(120)


convo_db._link_into_place = stall
with Database(sys.argv[1], migrate=False) as db:
    db.backup(sys.argv[2])
"""


def _make_leftover(
    parent: Path,
    *,
    owner_lock: bool = True,
    snapshot: bool = True,
    age_seconds: float = 0.0,
) -> Path:
    """Make a backup temp dir as a killed backup leaves it, `age_seconds` old."""
    path = Path(tempfile.mkdtemp(prefix=".convo-backup-", dir=parent))
    if owner_lock:
        (path / BACKUP_OWNER_LOCK_NAME).write_bytes(b"")
    if snapshot:
        (path / "snapshot.db").write_bytes(b"partial copy")
    if age_seconds:
        stamp = time.time() - age_seconds
        for child in path.iterdir():
            os.utime(child, (stamp, stamp))
        os.utime(path, (stamp, stamp))
    return path


@_POSIX_ONLY
def test_backup_removes_the_temp_dir_of_a_backup_that_was_killed(
    db: Database,
    db_path: Path,
    tmp_path: Path,
) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    script = tmp_path / "stalled_backup.py"
    script.write_text(_STALLED_BACKUP, encoding="utf-8")
    proc = subprocess.Popen(  # noqa: S603 - sys.executable + a script this test wrote
        [sys.executable, str(script), str(db_path), str(tmp_path / "killed.db")],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline() == "snapshot written\n"
    finally:
        proc.kill()
        proc.communicate(timeout=30)
    assert len(_leftovers(tmp_path)) == 1

    db.backup(tmp_path / "next.db")

    assert _leftovers(tmp_path) == []
    assert not (tmp_path / "killed.db").exists()
    assert (tmp_path / "next.db").exists()


def test_backup_keeps_the_temp_dir_of_a_backup_still_running(
    db: Database,
    tmp_path: Path,
) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    running = _make_leftover(tmp_path)
    owner = BackupOwnerLock(running)
    assert owner.acquire(blocking=False)
    try:
        db.backup(tmp_path / "snap.db")
    finally:
        owner.release()
    assert _leftovers(tmp_path) == [running.name]


def test_backup_removes_a_temp_dir_without_an_owner_lock_only_once_it_is_old(
    db: Database,
    tmp_path: Path,
) -> None:
    # An older convo took no owner lock, so only age says its backup is gone.
    seed_source_file(db, path="/seed/a.jsonl")
    old = _make_leftover(tmp_path, owner_lock=False, age_seconds=2 * 3600)
    recent = _make_leftover(tmp_path, owner_lock=False, age_seconds=60)
    db.backup(tmp_path / "snap.db")
    assert not old.exists()
    assert _leftovers(tmp_path) == [recent.name]


def test_backup_keeps_a_recent_temp_dir_with_no_snapshot_in_it(
    db: Database,
    tmp_path: Path,
) -> None:
    # Its backup may be starting: it has made the lock file but not locked it yet.
    seed_source_file(db, path="/seed/a.jsonl")
    starting = _make_leftover(tmp_path, snapshot=False)
    db.backup(tmp_path / "snap.db")
    assert _leftovers(tmp_path) == [starting.name]


@_POSIX_ONLY
def test_backup_removes_only_real_dirs_with_its_exact_temp_name(
    db: Database,
    tmp_path: Path,
) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    target = _make_leftover(elsewhere)
    (tmp_path / ".convo-backup-abcd1234").symlink_to(target)
    for name in (".convo-backup-mine", ".convo-backup-ABCDEFGH", ".convo-backup-abcd12345"):
        lookalike = _make_leftover(tmp_path)
        lookalike.rename(tmp_path / name)
    (tmp_path / ".convo-backup-file0000").write_bytes(b"not a dir")

    db.backup(tmp_path / "snap.db")

    assert _leftovers(tmp_path) == [
        ".convo-backup-ABCDEFGH",
        ".convo-backup-abcd1234",
        ".convo-backup-abcd12345",
        ".convo-backup-file0000",
        ".convo-backup-mine",
    ]
    assert (target / "snapshot.db").exists()


@_POSIX_ONLY
def test_backup_keeps_temp_dirs_owned_by_another_user(
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_source_file(db, path="/seed/a.jsonl")
    theirs = _make_leftover(tmp_path)
    someone_else = os.getuid() + 1
    monkeypatch.setattr(os, "getuid", lambda: someone_else)
    db.backup(tmp_path / "snap.db")
    assert _leftovers(tmp_path) == [theirs.name]


def test_backup_runs_where_the_filesystem_refuses_flock(
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Some NFS and FUSE mounts answer flock with ENOTSUP. The DB is already
    # open, so every lock this backup tries is in the destination directory.
    seed_source_file(db, path="/seed/a.jsonl")
    dest_dir = tmp_path / "mount"
    dest_dir.mkdir()
    other = _make_leftover(dest_dir)

    def refuse_flock(_fd: int) -> bool:
        raise OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP))

    monkeypatch.setattr(convo_lock, "_try_lock", refuse_flock)
    db.backup(dest_dir / "snap.db")

    assert (dest_dir / "snap.db").exists()
    # Its lock can't be tested there, so another backup's dir may be in use.
    assert _leftovers(dest_dir) == [other.name]
