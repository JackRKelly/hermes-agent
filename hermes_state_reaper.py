"""Closes abandoned ``SessionDB`` handles on one daemon thread, never inside the garbage collector.

``SessionDB.__del__`` runs on whatever thread the collector happens to interrupt. ``close()`` takes
plain locks (``_PathReadBudget._lock``, the writer lock, semaphores), joins the token writer for up
to 10 s and runs a checkpoint, so a collection that fired while that same thread held one of those
locks made it wait for itself forever, and every thread that needed the lock after it hung too.
``__del__`` therefore only calls ``abandon`` (a ``SimpleQueue.put``, documented as safe in a
finalizer: no lock, no I/O); the thread started here does the close.
"""
from __future__ import annotations

import logging
import os
import queue
import sys
import threading
from typing import Any

# caplog tests pin the "hermes_state" logger name.
logger = logging.getLogger("hermes_state")

_abandoned: "queue.SimpleQueue[Any]" = queue.SimpleQueue()
_start_lock = threading.Lock()
_thread: "threading.Thread | None" = None


def _reset_in_child() -> None:
    """A fork copies only the forking thread: the reaper is gone, ``_start_lock`` may have been
    held by another thread at that instant, and the queue holds the parent's handles, whose
    sqlite connections the child must never close."""
    global _abandoned, _start_lock, _thread
    _abandoned = queue.SimpleQueue()
    _start_lock = threading.Lock()
    _thread = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_in_child)


def ensure_reaper() -> None:
    """Start the reaper thread once. Called from ``SessionDB.__init__``, never from ``__del__``
    (starting a thread takes locks)."""
    global _thread
    if _thread is not None and _thread.is_alive():  # a forked child inherits a dead handle
        return
    with _start_lock:
        if _thread is not None and _thread.is_alive():
            return
        # health: allow HX012 -- process-wide reaper, reads no profile state
        _thread = threading.Thread(target=_reap_forever, name="session-db-reaper", daemon=True)
        _thread.start()


def abandon(db: Any) -> None:
    """Hand an unclosed handle to the reaper. Safe from ``__del__``: never raises, takes no lock.
    The queue reference resurrects *db* once; Python runs ``__del__`` at most once per object."""
    if sys.is_finalizing():  # the daemon thread is already frozen: nothing would close it
        return
    try:
        _abandoned.put(db)
    except Exception:  # health: allow BLE001 S110 -- module teardown: stay silent, __del__ must not raise
        pass


def _reap_forever() -> None:
    while True:
        db = _abandoned.get()
        try:
            db.close()
        except BaseException as exc:  # a failed close must not end the thread, nor spam shutdown
            if not sys.is_finalizing():
                logger.debug("Abandoned SessionDB close failed: %r", exc, exc_info=True)
        finally:
            del db
