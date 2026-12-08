"""Service-isolated unit tests for ``Database.restore_snapshot``.

These exercise call sequencing and exact arguments (copy into an owner-only
staging file, then replace, plus partial-failure cleanup) via
``mocker.patch.object`` with ``autospec=True``. End-to-end behavior is covered
by ``tests/test_db_snapshots.py``.
"""

from __future__ import annotations

import os
import shutil
import stat
import sys
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO
from unittest.mock import MagicMock

import pytest

from tests._seed import seed_source_file

if TYPE_CHECKING:
    from pytest_mock import MockerFixture

    from convo.db import Database


def test_restore_raises_when_source_missing_before_any_modification(
    db: Database,
    tmp_path: Path,
    mocker: MockerFixture,
) -> None:
    """Missing snapshot → ValueError; no staging file, copy or replace."""
    # Track that none of the destructive primitives are called.
    copy_mock = mocker.patch.object(shutil, "copyfileobj", autospec=True)
    replace_mock = mocker.patch.object(os, "replace", autospec=True)

    seed_source_file(db, path="/keep.jsonl")
    missing = tmp_path / "does-not-exist.db"

    with pytest.raises(ValueError, match="does not exist"):
        db.restore_snapshot(missing)

    copy_mock.assert_not_called()
    replace_mock.assert_not_called()
    assert not db.path.with_name(f"{db.path.name}.restoring").exists()


def test_restore_call_sequence_copy_replace(
    db: Database,
    tmp_path: Path,
    mocker: MockerFixture,
) -> None:
    """Same-filesystem happy path: copy into staging, then os.replace, in order.

    The staging file lives next to the live DB and already exists when the
    copy writes into it; ``os.replace`` then performs the atomic swap.
    """
    seed_source_file(db, path="/a.jsonl")
    snap = db.backup_snapshot(tmp_path)
    live_path = db.path
    staging = live_path.with_name(f"{live_path.name}.restoring")
    staging_existed_at_copy: list[bool] = []

    real_copy = shutil.copyfileobj

    def spy_copy(fsrc: BinaryIO, fdst: BinaryIO) -> None:
        staging_existed_at_copy.append(staging.exists())
        real_copy(fsrc, fdst)

    def fake_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        Path(dst).write_bytes(Path(src).read_bytes())
        Path(src).unlink()

    copy_mock = mocker.patch.object(shutil, "copyfileobj", autospec=True, side_effect=spy_copy)
    replace_mock = mocker.patch.object(
        os,
        "replace",
        autospec=True,
        side_effect=fake_replace,
    )

    # Single parent recorder for ordered mock_calls inspection. It records only
    # the two mocks attached below, so spec_set names exactly those.
    parent = MagicMock(spec_set=["copy", "replace"])
    parent.attach_mock(copy_mock, "copy")
    parent.attach_mock(replace_mock, "replace")

    db.restore_snapshot(snap)

    assert staging_existed_at_copy == [True]

    # os.replace: staging → live path
    replace_call = replace_mock.call_args_list[0]
    assert Path(replace_call.args[0]) == staging
    assert Path(replace_call.args[1]) == live_path

    relevant = [name for name, _args, _kwargs in parent.mock_calls if name in {"copy", "replace"}]
    assert relevant[:2] == ["copy", "replace"], relevant


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows ignores POSIX permission bits on file reads (always 0o666); "
    "call ordering is verified universally by test_restore_call_sequence_copy_replace.",
)
@pytest.mark.usefixtures("umask_022")
def test_restore_staging_is_owner_only_at_replace(
    db: Database,
    tmp_path: Path,
    mocker: MockerFixture,
) -> None:
    """Spy ``os.replace`` to assert the staging perms are ALREADY 0o600 when
    the atomic swap happens, so the live DB is never readable by others.
    """
    seed_source_file(db, path="/a.jsonl")
    snap = db.backup_snapshot(tmp_path)
    staging = db.path.with_name(f"{db.path.name}.restoring")

    real_replace = os.replace
    observed: dict[str, int] = {}

    def spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        observed["staging_mode"] = stat.S_IMODE(Path(src).lstat().st_mode)
        observed["staging_path_matches"] = int(Path(src) == staging)
        real_replace(src, dst)

    mocker.patch.object(os, "replace", autospec=True, side_effect=spy_replace)

    db.restore_snapshot(snap)

    assert observed["staging_path_matches"] == 1
    assert observed["staging_mode"] == 0o600, f"got 0o{observed['staging_mode']:o}"


def test_restore_unlinks_staging_when_replace_fails(
    db: Database,
    tmp_path: Path,
    mocker: MockerFixture,
) -> None:
    """If ``os.replace`` raises, the ``.restoring`` staging file is cleaned up.

    The atomic-replace contract is: nothing about ``self.path`` changes
    until ``os.replace`` succeeds. When it raises, the only side effect
    visible on disk is the staging file, and that must be unlinked.
    """
    seed_source_file(db, path="/keep.jsonl")
    snap = db.backup_snapshot(tmp_path)

    live_path = db.path
    staging = live_path.with_name(f"{live_path.name}.restoring")

    mocker.patch.object(
        os,
        "replace",
        autospec=True,
        side_effect=OSError("EXDEV simulated cross-device link"),
    )

    with pytest.raises(OSError, match="EXDEV"):
        db.restore_snapshot(snap)

    # Staging must have been cleaned up.
    assert not staging.exists(), "staging file leaked after failed restore"
    # Live DB file still exists at its original path (no swap occurred).
    assert live_path.exists()


def test_restore_cleans_up_staging_when_the_copy_fails(
    db: Database,
    tmp_path: Path,
    mocker: MockerFixture,
) -> None:
    """Failure while copying into staging (before replace) must still unlink
    the staging file via the ``except BaseException`` cleanup arm.
    """
    seed_source_file(db, path="/keep.jsonl")
    snap = db.backup_snapshot(tmp_path)

    live_path = db.path
    staging = live_path.with_name(f"{live_path.name}.restoring")
    _copy_err = "simulated copy failure"

    def half_copy(fsrc: BinaryIO, fdst: BinaryIO) -> None:
        fdst.write(fsrc.read(100))
        raise OSError(_copy_err)

    mocker.patch.object(shutil, "copyfileobj", autospec=True, side_effect=half_copy)

    with pytest.raises(OSError, match=_copy_err):
        db.restore_snapshot(snap)

    assert not staging.exists(), "staging file leaked after failed copy"


def test_restore_cross_filesystem_propagates_replace_error(
    db: Database,
    tmp_path: Path,
    mocker: MockerFixture,
) -> None:
    """``restore_snapshot`` does not pre-detect cross-filesystem moves; it
    relies on ``os.replace`` (atomic, same-FS only) raising ``OSError`` with
    ``errno=EXDEV``. Verify that error propagates and staging is cleaned.

    SECURITY.md documents same-filesystem-only behavior; this is the
    detection mechanism.
    """
    seed_source_file(db, path="/keep.jsonl")
    snap = db.backup_snapshot(tmp_path)
    staging = db.path.with_name(f"{db.path.name}.restoring")

    exdev = OSError("[Errno 18] Invalid cross-device link")
    exdev.errno = 18  # EXDEV
    mocker.patch.object(os, "replace", autospec=True, side_effect=exdev)

    with pytest.raises(OSError, match="cross-device") as exc_info:
        db.restore_snapshot(snap)

    assert exc_info.value.errno == 18
    assert not staging.exists()


def test_restore_does_not_consume_snapshot_file(
    db: Database,
    tmp_path: Path,
    mocker: MockerFixture,
) -> None:
    """The snapshot source must be COPIED, never moved, and left as it was."""
    copy_mock = mocker.patch.object(
        shutil,
        "copyfileobj",
        autospec=True,
        wraps=shutil.copyfileobj,
    )

    seed_source_file(db, path="/a.jsonl")
    snap = db.backup_snapshot(tmp_path)
    snap_bytes = snap.read_bytes()

    db.restore_snapshot(snap)

    copy_mock.assert_called_once()
    assert snap.read_bytes() == snap_bytes
