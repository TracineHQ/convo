"""Service-isolated unit tests for ``Database.backup``.

These exercise call sequencing and exact arguments via ``mocker.patch.object``
with ``autospec=True``. End-to-end behavior is covered by
``tests/test_db_backup.py``.
"""

from __future__ import annotations

import sqlite3 as _sql
import stat
import sys
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, call

import pytest

from convo.db import Database

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_mock import MockerFixture


def _make_db_with_fake_conn(
    mocker: MockerFixture,
    *,
    count: int,
    db_path: Path,
) -> tuple[Database, MagicMock]:
    """Build a ``Database`` with an autospec'd ``sqlite3.Connection``.

    The fake ``execute(...).fetchone()`` returns ``(count,)`` for the
    ``SELECT COUNT(*) FROM source_files`` probe; subsequent execute calls
    (``VACUUM INTO ?``) are recorded but do nothing.
    """
    fake_conn = mocker.create_autospec(_sql.Connection, spec_set=True, instance=True)
    fake_cursor = mocker.create_autospec(_sql.Cursor, spec_set=True, instance=True)
    fake_cursor.fetchone.return_value = (count,)
    fake_conn.execute.return_value = fake_cursor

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
    """Success path: VACUUM INTO is called with the dest path bound as a param."""
    db, fake_conn = _make_db_with_fake_conn(
        mocker,
        count=1,
        db_path=tmp_path / "convo.db",
    )
    dest = tmp_path / "snap.db"

    db.backup(dest)

    # VACUUM INTO must have been issued with the dest path as a bound param.
    vacuum_calls = [c for c in fake_conn.execute.call_args_list if "VACUUM INTO" in c.args[0]]
    assert len(vacuum_calls) == 1
    sql, params = vacuum_calls[0].args
    assert sql == "VACUUM INTO ?"
    assert params == (str(dest),)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions not enforced on Windows")
@pytest.mark.usefixtures("umask_022")
def test_backup_creates_the_destination_owner_only_before_vacuum_into(
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    """VACUUM INTO writes into an empty file that is already 0o600.

    Left to VACUUM INTO, the file would be created at the process umask and
    sit readable by others while the snapshot is written.
    """
    db, fake_conn = _make_db_with_fake_conn(
        mocker,
        count=1,
        db_path=tmp_path / "convo.db",
    )
    dest = tmp_path / "snap.db"
    seen: list[tuple[int, int]] = []
    count_cursor: MagicMock = fake_conn.execute.return_value

    def record(sql: str, *_params: object) -> MagicMock:
        if "VACUUM INTO" in sql:
            info = dest.lstat()
            seen.append((stat.S_IMODE(info.st_mode), info.st_size))
        return count_cursor

    fake_conn.execute.side_effect = record

    db.backup(dest)

    assert seen == [(0o600, 0)]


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
