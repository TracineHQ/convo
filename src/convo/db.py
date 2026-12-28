"""SQLite-backed storage primitives for convo."""

from __future__ import annotations

import contextlib
import errno
import os
import re
import shutil
import sqlite3 as _sql
import stat
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Self

from convo.lock import BACKUP_OWNER_LOCK_NAME, BackupOwnerLock, InitLock, lock_is_free
from convo.read.snapshots import list_snapshots

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import TracebackType

DEFAULT_DB_PATH: Path = Path.home() / ".claude" / "convo.db"
SNAPSHOT_DIR_NAME: str = "convo-backups"
SCHEMA_VERSION: int = 9
# Oldest schema the read commands can query. Migrations past it are left to
# writers and `convo migrate`, so a read never sits through an index build or
# backfill: 0005 only adds indexes and narrows triggers, 0006 stores message
# positions, which search counts at query time on an older DB, 0007 adds
# `sessions.entrypoint`, without which reads count SDK sessions too, 0008
# only adds an index, and 0009 adds stat columns only intake reads.
READ_MIN_SCHEMA_VERSION: int = 4
# First schema with the `message_positions` table (migration 0006).
STORED_POSITIONS_SCHEMA_VERSION: int = 6
# First schema with `sessions.entrypoint` (migration 0007).
ENTRYPOINT_SCHEMA_VERSION: int = 7
# First schema with `source_files.ctime_ns` and `source_files.ino` (migration 0009).
SOURCE_STAT_SCHEMA_VERSION: int = 9
_MIN_SQLITE: tuple[int, int, int] = (3, 37, 0)
_MIGRATION_RE = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")

_ERR_SQLITE_TOO_OLD = (
    "convo requires SQLite >= 3.37.0 (for STRICT tables); this interpreter bundles {found}"
)
_ERR_DB_FROM_FUTURE = (
    "DB at {path} is at user_version {found}, "
    "but this convo only knows up to version {known}; refusing to downgrade"
)
_ERR_MIGRATION_REQUIRED = (
    "DB at {path} is at schema version {found}; this needs version {needed} or newer. "
    "Run: convo migrate (add --backup to snapshot it first)"
)
_ERR_MIGRATION_GAP = "Non-contiguous migration versions discovered: {versions}"
_ERR_MIGRATION_DUP = "Duplicate migration version {version} ({first}, {second})"
_ERR_MIGRATION_FK = (
    "Migration {filename} left {count} foreign key violation(s), first in {table}; "
    "rolled back, DB unchanged"
)
_ERR_NOT_OPEN = "Database is not open"
_ERR_DB_UNREADABLE = "DB at {path} is not a usable SQLite file: {reason}"
_ERR_DB_BUSY = "DB at {path} is locked by another process; try again when it finishes: {reason}"
_ERR_DB_NO_WRITE = (
    "Can't write to the DB at {path} or to its directory, where SQLite keeps "
    "its -wal and -shm files; check their permissions: {reason}"
)
_ERR_DB_CANT_OPEN = (
    "Can't open the DB at {path}; check that its directory exists and is accessible: {reason}"
)
_ERR_INIT_LOCK = "Can't take {lock} to create the schema of a new DB at {path}: {reason}"
# Open failures that say nothing about the file's contents, by SQLite's
# primary result code. Anything else (such as NOTADB or CORRUPT) is reported
# as an unusable file.
_OPEN_ERRORS_BY_CODE: dict[int, str] = {
    _sql.SQLITE_BUSY: _ERR_DB_BUSY,
    _sql.SQLITE_LOCKED: _ERR_DB_BUSY,
    _sql.SQLITE_READONLY: _ERR_DB_NO_WRITE,
    _sql.SQLITE_PERM: _ERR_DB_NO_WRITE,
    _sql.SQLITE_CANTOPEN: _ERR_DB_CANT_OPEN,
}
_ERR_BACKUP_DEST_EXISTS = "Backup destination already exists: {dest}"
_ERR_BACKUP_EMPTY_DB = (
    "Refusing to back up an empty convo DB at {path} (no indexed rows). "
    "Point CONVO_DB / --db at a populated convo database, "
    "or run intake first."
)
_ERR_BACKUP_NO_SPACE = (
    "Not enough free space for a snapshot in {dir}: it needs up to {needed:.1f} MiB "
    "(the DB plus its WAL) and {free:.1f} MiB is free"
)
_BYTES_PER_MIB = 1024 * 1024
# The last time a snapshot name (`%Y%m%d-%H%M%S-%f`) can hold.
_LAST_SNAPSHOT_TIME = datetime.max.replace(tzinfo=UTC)
_ERR_RESTORE_SRC_MISSING = "Snapshot source does not exist: {src}"
_ERR_RESTORE_BAD_DB = "Snapshot source is not a usable convo DB: {src} ({reason})"
_ERR_RESTORE_FROM_FUTURE = (
    "Snapshot at {src} is from a newer schema version "
    "(snapshot {snapshot_v} > current {current_v}); refusing to restore"
)
_ERR_RESTORE_STAGING_NOT_FILE = (
    "Restore staging path {path} exists and is not a regular file; refusing to restore"
)
_ERR_RESTORE_FROM_STAGING = (
    "Cannot restore from the restore staging file {staging}; copy it elsewhere first"
)
# `os.link` errors that mean the filesystem can't hard-link, so `backup` moves
# the snapshot into place instead.
_LINK_UNSUPPORTED_ERRNOS = frozenset(
    {
        errno.EPERM,  # Linux link(2) on e.g. vfat; FUSE from Linux 6.15
        errno.ENOSYS,  # FUSE before Linux 6.15, e.g. sshfs without hard link support
        errno.ENOTSUP,  # macOS msdos and exfat volumes
        errno.EOPNOTSUPP,  # ENOTSUP's other spelling (the same value on Linux)
        errno.EXDEV,  # a different mount, which some union filesystems report
    }
)
# Windows `winerror` codes from CreateHardLink, which Python maps to EINVAL.
_LINK_UNSUPPORTED_WINERRORS = frozenset(
    {
        1,  # ERROR_INVALID_FUNCTION: FAT volumes
        50,  # ERROR_NOT_SUPPORTED: older ReFS volumes
    }
)
# Exclusive, owner-only creation that never follows a symlink at the path.
_PRIVATE_CREATE_FLAGS: int = (
    os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
)
# `backup` writes each snapshot in a temp dir named by `tempfile.mkdtemp`: this
# prefix and eight characters from the pattern's set. A backup holds the dir's
# `BackupOwnerLock` while it runs, so a dir whose lock is free was left by a
# backup that was killed.
_BACKUP_TMP_PREFIX = ".convo-backup-"
_BACKUP_TMP_NAME_RE = re.compile(r"\.convo-backup-[a-z0-9_]{8}")
_BACKUP_TMP_FILE = "snapshot.db"
# A leftover dir without a snapshot in it, or without an owner lock (an older
# convo made it), is removed only once nothing in it has changed for this long:
# a backup may be just starting in it.
_STALE_BACKUP_DIR_SECONDS = 3600


class MigrationRequiredError(RuntimeError):
    """The DB's schema is older than the operation needs; `convo migrate` fixes it."""


@dataclass(frozen=True, slots=True)
class AppliedMigration:
    """One migration script applied by `Database.apply_migrations`."""

    version: int
    filename: str
    duration_ms: int


def resolve_snapshot_dir(explicit: Path | str | None, db_path: Path) -> Path:
    """Resolve snapshot dir.

    Precedence: explicit arg > $CONVO_BACKUP_DIR > sibling of resolved DB
    (`<db>.parent / convo-backups`).
    """
    if explicit is not None:
        return Path(explicit).expanduser()
    env = os.environ.get("CONVO_BACKUP_DIR")
    if env:
        return Path(env).expanduser()
    return db_path.parent / SNAPSHOT_DIR_NAME


def resolve_db_path(explicit: Path | str | None = None) -> Path:
    """Resolve DB path with precedence: explicit arg > $CONVO_DB > DEFAULT_DB_PATH.

    Relative paths are made absolute against the current directory: read
    commands open the DB through a `file:` URI, which needs an absolute path.
    """
    if explicit is not None:
        return Path(explicit).expanduser().absolute()
    env = os.environ.get("CONVO_DB")
    if env:
        return Path(env).expanduser().absolute()
    return DEFAULT_DB_PATH


def _discover_migrations(
    pkg_root: Path | None = None,
) -> list[tuple[int, str, str]]:
    """Return [(version, filename, sql_text)] sorted by version, contiguous from 1."""
    if pkg_root is None:
        entries = list(files("convo.migrations").iterdir())
    else:
        entries = list(pkg_root.iterdir())
    found: dict[int, tuple[str, str]] = {}
    for entry in entries:
        match = _MIGRATION_RE.match(entry.name)
        if match is None:
            continue
        version = int(match.group(1))
        if version in found:
            raise RuntimeError(
                _ERR_MIGRATION_DUP.format(
                    version=version,
                    first=found[version][0],
                    second=entry.name,
                ),
            )
        found[version] = (entry.name, entry.read_text(encoding="utf-8"))
    versions = sorted(found)
    if versions != list(range(1, len(versions) + 1)):
        raise RuntimeError(_ERR_MIGRATION_GAP.format(versions=versions))
    return [(v, found[v][0], found[v][1]) for v in versions]


def _create_private_file(path: Path) -> int:
    """Create `path` empty and owner-only (0o600) and return a write-only fd.

    The mode applies at creation, so the file is never readable by others
    while it is filled. O_EXCL fails with FileExistsError if anything is
    already at `path`, a symlink included (dangling or not), so a planted
    path is never followed or truncated.
    """
    return os.open(path, _PRIVATE_CREATE_FLAGS, 0o600)


def _link_unsupported(exc: OSError) -> bool:
    """True if `exc` from `os.link` means the filesystem has no hard links."""
    if getattr(exc, "winerror", None) in _LINK_UNSUPPORTED_WINERRORS:
        return True
    return exc.errno in _LINK_UNSUPPORTED_ERRNOS


def _link_into_place(tmp_file: Path, dest: Path) -> None:
    """Give the finished snapshot `tmp_file` its final name `dest`.

    A hard link never replaces anything: if any path, a symlink included, is
    already at `dest`, it fails and that path is left alone. Where the
    filesystem has no hard links the file is renamed instead, after checking
    that `dest` is still free. The rename never writes through a symlink, and
    on Windows it also refuses a `dest` that appeared after the check.
    """
    try:
        os.link(tmp_file, dest)
    except FileExistsError:
        raise FileExistsError(_ERR_BACKUP_DEST_EXISTS.format(dest=dest)) from None
    except OSError as exc:
        if not _link_unsupported(exc):
            raise
        if os.path.lexists(dest):
            raise FileExistsError(_ERR_BACKUP_DEST_EXISTS.format(dest=dest)) from None
        try:
            tmp_file.rename(dest)
        except FileExistsError:
            raise FileExistsError(_ERR_BACKUP_DEST_EXISTS.format(dest=dest)) from None


def _remove_stale_staging(staging: Path) -> None:
    """Remove a regular file a killed restore left at `staging`; refuse anything else.

    A symlink, directory or other special file there is not convo's, so
    restore stops without following or deleting it.
    """
    try:
        mode = staging.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISREG(mode):
        raise FileExistsError(_ERR_RESTORE_STAGING_NOT_FILE.format(path=staging))
    staging.unlink()


def _next_snapshot_time(target_dir: Path) -> datetime:
    """The time to name the next snapshot in `target_dir` after.

    Snapshots are ordered by the time in their names, and `restore --latest`
    takes the first. Named from the clock alone, a snapshot written while the
    clock ran fast stays first until real time passes it, and `restore
    --latest` restores it over every later one. So when the clock is behind
    the newest name, the new snapshot is named just after that name instead.
    A name at the last time the format holds has no later one, so the clock
    names it then.
    """
    now = datetime.now(UTC)
    newest = max((s.timestamp_utc for s in list_snapshots(target_dir)), default=None)
    if newest is not None and now <= newest < _LAST_SNAPSHOT_TIME:
        return newest + timedelta(microseconds=1)
    return now


def _make_private_dirs(path: Path) -> None:
    """Create `path` and its missing parents owner-only (0o700).

    `Path.mkdir(parents=True)` gives missing parents the default mode; here
    every directory created is 0o700. Existing directories are left alone.
    """
    missing: list[Path] = []
    current = path
    while not current.exists() and current != current.parent:
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)


def _chmod_sidecars(db_path: Path) -> None:
    """Tighten WAL/SHM sidecars to 0o600 if present."""
    for suffix in ("-wal", "-shm"):
        sidecar = db_path.with_name(db_path.name + suffix)
        if sidecar.exists():
            sidecar.chmod(0o600)


def _open_error(path: Path, exc: _sql.DatabaseError) -> str:
    """Describe why opening the DB at `path` failed, by SQLite's primary result code."""
    code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
    return _OPEN_ERRORS_BY_CODE.get(code, _ERR_DB_UNREADABLE).format(path=path, reason=exc)


def _untouched_for(directory: Path, seconds: float) -> bool:
    """True if neither `directory` nor anything directly in it changed in `seconds`."""
    try:
        newest = directory.lstat().st_mtime
        with os.scandir(directory) as entries:
            for entry in entries:
                newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
    except OSError:
        return False
    return time.time() - newest > seconds


def _backup_dir_is_stale(directory: Path) -> bool:
    """True if no running backup owns `directory`, a backup temp dir."""
    try:
        if not lock_is_free(directory / BACKUP_OWNER_LOCK_NAME):
            return False  # a running backup holds it
    except FileNotFoundError:
        return _untouched_for(directory, _STALE_BACKUP_DIR_SECONDS)
    except OSError:
        return False  # a symlink, or a file this user can't open
    # Its owner is gone. One that got as far as writing a snapshot left it here.
    return os.path.lexists(directory / _BACKUP_TMP_FILE) or _untouched_for(
        directory, _STALE_BACKUP_DIR_SECONDS
    )


def _remove_stale_backup_dirs(parent: Path) -> None:
    """Remove the temp dirs that killed backups left in `parent`.

    Only a real directory (never a symlink) named like the ones `backup` makes
    and, on macOS and Linux, owned by this user is removed, and only once no
    backup owns it. Windows has no `os.getuid`, so the owner isn't checked there.
    """
    getuid = getattr(os, "getuid", None)
    try:
        with os.scandir(parent) as entries:
            candidates = [e for e in entries if _BACKUP_TMP_NAME_RE.fullmatch(e.name)]
    except OSError:
        return
    for entry in candidates:
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISDIR(info.st_mode) or (getuid is not None and info.st_uid != getuid()):
            continue
        directory = Path(entry.path)
        if _backup_dir_is_stale(directory):
            shutil.rmtree(directory, ignore_errors=True)


class Database:
    """Owned SQLite connection with migration + backup helpers."""

    path: Path
    conn: _sql.Connection | None

    def __init__(self, path: Path | str | None = None, *, migrate: bool = True) -> None:
        """Bind to `path` (see `resolve_db_path`); nothing is opened yet.

        `migrate=False` is for readers and the hook: `open()` then leaves
        pending migrations alone (a brand-new, empty DB is still initialized,
        since there is nothing to migrate) and callers check the version with
        `require_schema` or `pending_migrations`.
        """
        self.path = resolve_db_path(path)
        self.conn = None
        self._migrate_on_open = migrate

    def open(self) -> Self:
        """Open the connection, apply pragmas, run pending migrations (see `__init__`)."""
        if _sql.sqlite_version_info < _MIN_SQLITE:
            raise RuntimeError(
                _ERR_SQLITE_TOO_OLD.format(found=_sql.sqlite_version),
            )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Read commands and `backup` take no writer lock, so one can open a DB
        # that doesn't exist yet at the same moment as `convo index`. Creating
        # and initializing it is serialized across processes; the lock is held
        # for milliseconds, never across a later migration.
        init_lock = InitLock(self.path)
        lock_error: OSError | None = None
        try:
            init_lock.acquire(blocking=True)
        except OSError as exc:
            # The lock file can't be opened (another user's file, mode 000) or
            # the filesystem refuses flock. A DB that already has its schema
            # still opens; `_connect_and_init` won't build a new one's.
            lock_error = exc
        try:
            self._connect_and_init(init_lock.path, lock_error)
        finally:
            init_lock.release()
        if self._migrate_on_open:
            self.migrate()
        else:
            self._refuse_future_version(self.schema_version())
        return self

    def _connect_and_init(self, lock_path: Path, lock_error: OSError | None) -> None:
        """Connect, apply pragmas, and give a brand-new DB its schema.

        `lock_error` is why the init lock at `lock_path` couldn't be taken, or
        None if it is held. Without it a brand-new DB is refused, not built.
        """
        if not self.path.exists():
            # Refuse before creating anything: openers that can't take the lock
            # would race each other to create the file, and leave it behind.
            if lock_error is not None:
                raise RuntimeError(
                    _ERR_INIT_LOCK.format(lock=lock_path, path=self.path, reason=lock_error),
                )
            # Pre-create with 0o600 to avoid the TOCTOU window where sqlite
            # would otherwise create the file at the process umask (often 0o644)
            # before we could chmod it. Atomic perms-on-create.
            # Windows: mode arg silently ignored; file inherits parent ACL.
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            os.close(fd)
        self.conn = _sql.connect(self.path)
        try:
            self.conn.executescript(
                "PRAGMA journal_mode = WAL;"
                "PRAGMA foreign_keys = ON;"
                "PRAGMA synchronous = NORMAL;"
                "PRAGMA temp_store = MEMORY;"
                "PRAGMA busy_timeout = 5000;"
                "PRAGMA mmap_size = 268435456;"
                "PRAGMA cache_size = -64000;",
            )
        except _sql.DatabaseError as exc:
            self.close()
            raise RuntimeError(_open_error(self.path, exc)) from exc
        # WAL mode creates -wal / -shm sidecars at process umask; tighten them
        # to 0o600 since they hold uncommitted prompt/response data.
        _chmod_sidecars(self.path)
        self.conn.row_factory = _sql.Row
        if self.schema_version() == 0:
            if lock_error is not None:
                self.close()
                raise RuntimeError(
                    _ERR_INIT_LOCK.format(lock=lock_path, path=self.path, reason=lock_error),
                )
            self.migrate()

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def schema_version(self) -> int:
        """Return the DB's `PRAGMA user_version` (the last applied migration)."""
        if self.conn is None:
            raise RuntimeError(_ERR_NOT_OPEN)
        version: int = self.conn.execute("PRAGMA user_version").fetchone()[0]
        return version

    def pending_migrations(self) -> list[tuple[int, str]]:
        """Return `(version, filename)` for each migration not yet applied."""
        current = self.schema_version()
        return [(v, name) for v, name, _ in _discover_migrations() if v > current]

    def require_schema(self, minimum: int) -> None:
        """Raise `MigrationRequiredError` if the DB is older than `minimum`."""
        current = self.schema_version()
        if current < minimum:
            raise MigrationRequiredError(
                _ERR_MIGRATION_REQUIRED.format(path=self.path, found=current, needed=minimum),
            )

    def _refuse_future_version(self, current: int) -> None:
        if current > SCHEMA_VERSION:
            raise RuntimeError(
                _ERR_DB_FROM_FUTURE.format(
                    path=self.path,
                    found=current,
                    known=SCHEMA_VERSION,
                ),
            )

    def _check_foreign_keys(self, filename: str) -> None:
        assert self.conn is not None
        violations = self.conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise RuntimeError(
                _ERR_MIGRATION_FK.format(
                    filename=filename,
                    count=len(violations),
                    table=violations[0][0],
                ),
            )

    def apply_migrations(
        self,
        on_start: Callable[[int, str], None] | None = None,
    ) -> list[AppliedMigration]:
        """Apply each pending migration in its own exclusive transaction.

        `on_start(version, filename)` is called before each script runs, so a
        caller can report progress on slow ones.
        """
        current = self.schema_version()
        self._refuse_future_version(current)
        assert self.conn is not None
        applied: list[AppliedMigration] = []
        for version, filename, sql in _discover_migrations():
            if version <= current:
                continue
            if on_start is not None:
                on_start(version, filename)
            started = time.monotonic()
            applied_at = datetime.now(UTC).isoformat()
            # SQLite ignores PRAGMA foreign_keys inside a transaction, so it has to
            # go off before BEGIN: a table rebuild (DROP TABLE) would otherwise
            # cascade-delete child rows.
            self.conn.executescript("PRAGMA foreign_keys = OFF;")
            try:
                self.conn.executescript("BEGIN EXCLUSIVE;\n" + sql)
                self.conn.execute(
                    "INSERT INTO schema_migrations(version, filename, applied_at) VALUES (?, ?, ?)",
                    (int(version), filename, applied_at),
                )
                self.conn.execute(f"PRAGMA user_version = {int(version)}")
                self._check_foreign_keys(filename)
                self.conn.execute("COMMIT")
            except BaseException:
                if self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
                raise
            finally:
                self.conn.executescript("PRAGMA foreign_keys = ON;")
            duration_ms = int((time.monotonic() - started) * 1000)
            applied.append(AppliedMigration(version, filename, duration_ms))
        return applied

    def migrate(self) -> int:
        """Apply pending migrations and return the resulting schema version."""
        self.apply_migrations()
        return self.schema_version()

    def backup(self, dest: Path | str) -> None:
        """Write a snapshot of the DB to `dest`, which must not exist yet.

        The snapshot is written in a private (0o700) temp dir beside `dest`,
        made 0o600, then hard-linked into place (moved, where the filesystem
        has no hard links). A file or symlink already at `dest` is refused
        with FileExistsError and left alone.
        """
        if self.conn is None:
            raise RuntimeError(_ERR_NOT_OPEN)
        if self.conn.execute("SELECT COUNT(*) FROM source_files").fetchone()[0] == 0:
            raise RuntimeError(_ERR_BACKUP_EMPTY_DB.format(path=self.path))
        dest_path = Path(dest).expanduser()
        if os.path.lexists(dest_path):
            raise FileExistsError(_ERR_BACKUP_DEST_EXISTS.format(dest=dest_path))
        _make_private_dirs(dest_path.parent)
        # A backup that was killed left its temp dir, a full or partial copy
        # of the DB, behind.
        _remove_stale_backup_dirs(dest_path.parent)
        self._check_snapshot_space(dest_path.parent)
        # VACUUM INTO creates its file at the process umask (often 0o644) and
        # follows a symlink at its target, and some SQLite builds (Apple's)
        # refuse to write into a file that already exists, even an empty one.
        # So it writes a fresh file in a private temp dir, and `dest` never
        # holds a partial snapshot (it would sort newest and be what `restore
        # --latest` picks). Only the temp dir is cleaned up, never `dest`.
        tmp_dir = Path(tempfile.mkdtemp(prefix=_BACKUP_TMP_PREFIX, dir=dest_path.parent))
        owner = BackupOwnerLock(tmp_dir)
        try:
            # On a filesystem that refuses flock (some NFS and FUSE mounts) the
            # backup runs unlocked. The sweep can't test the lock there either,
            # so it never removes this dir while the backup runs.
            with contextlib.suppress(OSError):
                owner.acquire(blocking=True)
            tmp_file = tmp_dir / _BACKUP_TMP_FILE
            # Absolute, so the name is never read as a `file:` URI.
            self.conn.execute("VACUUM INTO ?", (str(tmp_file.absolute()),))
            tmp_file.chmod(0o600)
            _link_into_place(tmp_file, dest_path)
        finally:
            owner.release()
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _check_snapshot_space(self, target_dir: Path) -> None:
        """Refuse up front if `target_dir` can't hold a copy of the DB and its WAL."""
        wal = Path(str(self.path) + "-wal")
        needed = self.path.stat().st_size + (wal.stat().st_size if wal.exists() else 0)
        free = shutil.disk_usage(target_dir).free
        if free < needed:
            raise RuntimeError(
                _ERR_BACKUP_NO_SPACE.format(
                    dir=target_dir,
                    needed=needed / _BYTES_PER_MIB,
                    free=free / _BYTES_PER_MIB,
                ),
            )

    def backup_snapshot(self, snapshot_dir: Path | str | None = None) -> Path:
        target_dir = resolve_snapshot_dir(snapshot_dir, self.path)
        _make_private_dirs(target_dir)
        timestamp = _next_snapshot_time(target_dir).strftime("%Y%m%d-%H%M%S-%f")
        dest = target_dir / f"convo-{timestamp}.db"
        self.backup(dest)
        return dest

    def restore_snapshot(self, src: Path | str) -> None:
        src_path = Path(src).expanduser()
        if not src_path.exists():
            raise ValueError(_ERR_RESTORE_SRC_MISSING.format(src=src_path))
        staging = self.path.with_name(f"{self.path.name}.restoring")
        # Restore clears a leftover staging file before writing a new one, so
        # restoring from that file would empty the live DB. Its directory is
        # resolved but not the name itself, so a symlink planted there is left
        # to `_remove_stale_staging` to refuse.
        if src_path.resolve() == staging.parent.resolve() / staging.name:
            raise ValueError(_ERR_RESTORE_FROM_STAGING.format(staging=staging))
        try:
            probe = _sql.connect(str(src_path))
            try:
                snapshot_v = probe.execute("PRAGMA user_version").fetchone()[0]
                probe.execute("SELECT version FROM schema_migrations LIMIT 1").fetchall()
            finally:
                probe.close()
        except _sql.DatabaseError as exc:
            raise ValueError(
                _ERR_RESTORE_BAD_DB.format(src=src_path, reason=exc),
            ) from exc
        if snapshot_v > SCHEMA_VERSION:
            raise ValueError(
                _ERR_RESTORE_FROM_FUTURE.format(
                    src=src_path,
                    snapshot_v=snapshot_v,
                    current_v=SCHEMA_VERSION,
                ),
            )
        # Copy snapshot to a sibling tempfile of the live DB, then atomic-replace.
        # Same-FS guarantees the os.replace is atomic and the user's snapshot file
        # is preserved (never moved). Staging file is unlinked on partial failure
        # so a crashed restore never leaves orphan `.restoring` files behind.
        # It is created owner-only and written through its own fd, before the
        # live DB is touched, so a refusal leaves everything as it was. The
        # snapshot is opened first and copied from that handle, so clearing a
        # leftover staging file can't take the data being restored with it.
        with src_path.open("rb") as snapshot:
            _remove_stale_staging(staging)
            out = os.fdopen(_create_private_file(staging), "wb")
            try:
                self.close()
                for suffix in ("-wal", "-shm"):
                    Path(str(self.path) + suffix).unlink(missing_ok=True)
                with out:
                    shutil.copyfileobj(snapshot, out)
                os.replace(staging, self.path)  # noqa: PTH105 - atomic-replace; tests patch os.replace
            except BaseException:
                out.close()
                staging.unlink(missing_ok=True)
                raise
        self.open()
        _chmod_sidecars(self.path)

    def __enter__(self) -> Self:
        return self.open()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
