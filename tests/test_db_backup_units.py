"""Service-isolated unit tests for ``Database.backup``.

These exercise call sequencing and exact arguments via ``mocker.patch.object``
with ``autospec=True``. End-to-end behavior is covered by
``tests/test_db_backup.py``.
"""

from __future__ import annotations

import sqlite3 as _sql
import stat
import sys
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, call

import pytest

from convo.db import Database

if TYPE_CHECKING:
    from pytest_mock import MockerFixture


def _make_db_with_fake_conn(
    mocker: MockerFixture,
    *,
    count: int,
    db_path: Path,
) -> tuple[Database, MagicMock]:
    """Build a ``Database`` with an autospec'd ``sqlite3.Connection``.

    The fake ``execute(...).fetchone()`` returns ``(count,)`` for the
    ``SELECT COUNT(*) FROM source_files`` probe; a ``VACUUM INTO ?`` call
    writes a placeholder file at the bound path, as SQLite would.
    """
    fake_conn = mocker.create_autospec(_sql.Connection, spec_set=True, instance=True)
    fake_cursor = mocker.create_autospec(_sql.Cursor, spec_set=True, instance=True)
    fake_cursor.fetchone.return_value = (count,)

    def execute(sql: str, *params: tuple[str, ...]) -> MagicMock:
        if sql.startswith("VACUUM INTO"):
            Path(params[0][0]).write_bytes(b"snapshot")
        return fake_cursor

    fake_conn.execute.return_value = fake_cursor
    fake_conn.execute.side_effect = execute

    # An open DB has a file on disk; backup sizes it for the free-space check.
    db_path.touch()
    db = Database(db_path)
    db.conn = fake_conn
    return db, fake_conn


def test_backup_rejects_empty_db_with_actionable_message(
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    """Empty DB raises with the actionable ``CONVO_DB`` / intake hint."""
    db, fake_conn = _make_db_with_fake_conn(
        mocker,
        count=0,
        db_path=tmp_path / "convo.db",
    )
    dest = tmp_path / "snap.db"

    with pytest.raises(RuntimeError) as exc_info:
        db.backup(dest)

    msg = str(exc_info.value)
    assert "empty convo DB" in msg
    assert "no indexed rows" in msg
    assert "CONVO_DB" in msg
    assert "intake" in msg
    # Only the COUNT(*) probe should have run; no VACUUM INTO attempted.
    assert fake_conn.execute.call_count == 1
    sql = fake_conn.execute.call_args.args[0]
    assert "COUNT(*) FROM source_files" in sql


def test_backup_short_circuits_when_destination_exists(
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    """When something is already at the destination, no VACUUM INTO is attempted."""
    db, fake_conn = _make_db_with_fake_conn(
        mocker,
        count=1,
        db_path=tmp_path / "convo.db",
    )
    dest = tmp_path / "already-there.db"
    dest.write_bytes(b"")

    with pytest.raises(FileExistsError, match="Backup destination already exists"):
        db.backup(dest)

    # Only the COUNT(*) probe ran. No "VACUUM INTO" execute was issued.
    sql_calls = [c.args[0] for c in fake_conn.execute.call_args_list]
    assert any("COUNT(*)" in s for s in sql_calls)
    assert not any("VACUUM INTO" in s for s in sql_calls)
    assert dest.exists()


def test_backup_invokes_vacuum_into_with_dest_path_param(
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    """Success path: VACUUM INTO gets a fresh absolute path in a temp dir beside dest."""
    db, fake_conn = _make_db_with_fake_conn(
        mocker,
        count=1,
        db_path=tmp_path / "convo.db",
    )
    dest = tmp_path / "snap.db"

    db.backup(dest)

    # VACUUM INTO is issued once, with the temp file bound as a param.
    vacuum_calls = [c for c in fake_conn.execute.call_args_list if "VACUUM INTO" in c.args[0]]
    assert len(vacuum_calls) == 1
    sql, params = vacuum_calls[0].args
    assert sql == "VACUUM INTO ?"
    target = Path(params[0])
    assert target.is_absolute()
    assert target.parent.parent == tmp_path
    assert target.parent.name.startswith(".convo-backup-")
    # The finished file is linked to dest and the temp dir is gone.
    assert dest.read_bytes() == b"snapshot"
    assert not target.parent.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions not enforced on Windows")
@pytest.mark.usefixtures("umask_022")
def test_backup_writes_into_a_fresh_path_in_an_owner_only_dir(
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    """VACUUM INTO creates its own file, at the umask, inside a 0o700 temp dir.

    Nothing exists at its target beforehand (some SQLite builds refuse an
    existing file, even an empty one) and dest does not exist yet.
    """
    db, fake_conn = _make_db_with_fake_conn(
        mocker,
        count=1,
        db_path=tmp_path / "convo.db",
    )
    dest = tmp_path / "snap.db"
    seen: list[tuple[bool, int, bool]] = []
    write = fake_conn.execute.side_effect

    def record(sql: str, *params: tuple[str, ...]) -> MagicMock:
        if sql.startswith("VACUUM INTO"):
            target = Path(params[0][0])
            dir_mode = stat.S_IMODE(target.parent.stat().st_mode)
            seen.append((target.exists(), dir_mode, dest.exists()))
        result: MagicMock = write(sql, *params)
        return result

    fake_conn.execute.side_effect = record

    db.backup(dest)

    assert seen == [(False, 0o700, False)]
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600


def test_backup_raises_not_open_when_conn_is_none(tmp_path: Path) -> None:
    """No connection → fail-fast RuntimeError before any filesystem work."""
    db = Database(tmp_path / "convo.db")
    db.conn = None
    with pytest.raises(RuntimeError, match="not open"):
        db.backup(tmp_path / "snap.db")


def test_backup_count_query_uses_fetchone_once(
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    """The empty-DB guard reads exactly one row from the COUNT cursor."""
    db, fake_conn = _make_db_with_fake_conn(
        mocker,
        count=5,
        db_path=tmp_path / "convo.db",
    )
    dest = tmp_path / "snap.db"

    db.backup(dest)

    # The cursor returned by execute() is the same fake for every call here,
    # so fetchone is invoked once for the COUNT probe.
    fake_cursor = fake_conn.execute.return_value
    assert fake_cursor.fetchone.call_args_list == [call()]
