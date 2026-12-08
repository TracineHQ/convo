"""File signature primitives for idempotent intake."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from pathlib import Path

_CHUNK_SIZE = 8 * 1024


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
    JSONL transcripts do not need to fit in memory.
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
        ino=stat.st_ino,
    )
