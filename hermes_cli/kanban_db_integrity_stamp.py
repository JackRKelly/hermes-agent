"""Cross-process memo of a clean ``PRAGMA integrity_check`` of a Kanban DB.

``_INITIALIZED_PATHS`` remembers a clean check only inside one process, and
every dispatched worker is a new process, so each one re-ran a full check of a
large board while holding the init lock. A small JSON stamp next to the
database (``<db name>.integrity.json``) shares the result for
``STAMP_MAX_AGE_SECONDS``.

The stamp binds to the file's device + inode + size, never its mtime (every
WAL checkpoint changes mtime, so it would never match). A replaced file has a
new inode; a truncated one is smaller than stamped; both fall back to the full
check. Trade-off: damage that appears right after a clean check can go unseen
at worker start for up to an hour (SQLite still raises on reading a bad page).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import time
from pathlib import Path
from typing import TypedDict

_log = logging.getLogger(__name__)

STAMP_MAX_AGE_SECONDS = 3600.0


class _Stamp(TypedDict):
    """On-disk stamp shape; the writer and the reader share these keys."""

    dev: int
    ino: int
    size: int
    checked_at: float


def stamp_path(db_path: Path) -> Path:
    """Stamp file next to ``db_path``."""
    return db_path.with_name(db_path.name + ".integrity.json")


def stamp_is_fresh(db_path: Path, *, now: float | None = None) -> bool:
    """True iff a readable stamp matches this exact file and is under an hour old.

    Any problem (missing, unreadable, malformed, other inode, shrunk file,
    too old, from the future) returns False so the caller runs the full check.
    """
    try:
        st = db_path.stat()
        data: _Stamp = json.loads(stamp_path(db_path).read_text(encoding="utf-8"))
        checked_at = float(data["checked_at"])
        stamped_dev, stamped_ino, stamped_size = int(data["dev"]), int(data["ino"]), int(data["size"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    current = time.time() if now is None else now
    age = current - checked_at
    return (
        stamped_dev == st.st_dev
        and stamped_ino == st.st_ino
        and st.st_size >= stamped_size
        and 0 <= age < STAMP_MAX_AGE_SECONDS
    )


def write_stamp(db_path: Path) -> None:
    """Record a clean check of ``db_path`` (temp file + ``os.replace``).

    Best effort: a read-only directory or any other failure is logged at debug
    and never fails a connect; the next worker just runs the full check.
    """
    target = stamp_path(db_path)
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        st = db_path.stat()
        payload = _Stamp(dev=st.st_dev, ino=st.st_ino, size=st.st_size, checked_at=time.time())
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, target)
    except (OSError, ValueError) as exc:
        _log.debug("could not write kanban integrity stamp %s: %s", target, exc)
        with contextlib.suppress(OSError):
            tmp.unlink()


def drop_stamp(db_path: Path) -> None:
    """Remove the stamp (a failed check must never leave a trusted one behind)."""
    try:
        stamp_path(db_path).unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        _log.debug("could not remove kanban integrity stamp for %s: %s", db_path, exc)
