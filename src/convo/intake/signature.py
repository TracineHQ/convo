"""File signature primitives for idempotent intake."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from pathlib import Path

_CHUNK_SIZE = 8 * 1024

# SQLite stores integers as signed 64-bit values.
_SQLITE_INT_MAX = 2**63 - 1


def stored_ino(st_ino: int) -> int:
    """Return `st_ino` folded into SQLite's integer range.

    Some file systems report inode numbers of 2**63 or more, and on Windows
    Python returns file ids of up to 128 bits (ReFS). Binding one of those to
    an INTEGER column raises OverflowError. Every recorded inode and every
    inode compared against one goes through this function.
    """
    return st_ino if st_ino <= _SQLITE_INT_MAX else st_ino % _SQLITE_INT_MAX


class FileSignature(NamedTuple):
    """A file's content hash and the stat fields read right after hashing it."""

    sha256: bytes
    size: int
    mtime_ns: int
    ctime_ns: int
    ino: int


def compute_file_signature(path: Path) -> FileSignature:
    """Return the sha256, size, mtime, ctime and inode number of `path`.

    The hash is computed by streaming the file in 8 KiB chunks so multi-MB
    JSONL transcripts do not need to fit in memory. The inode number is
    folded by `stored_ino` so it fits a SQLite INTEGER.
    """
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    stat = path.stat()
    return FileSignature(
        sha256=digest.digest(),
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        ctime_ns=stat.st_ctime_ns,
        ino=stored_ino(stat.st_ino),
    )
