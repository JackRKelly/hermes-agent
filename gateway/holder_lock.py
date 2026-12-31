"""A non-reentrant lock that knows who holds it, and never parks the event loop for good.

``SessionStore._lock`` is taken by worker threads across state.db writes and by code that runs on
the gateway loop. A loop thread waiting for it with no limit froze the whole gateway for ~108 s (the
watchdog then ended the process), and the stack dump could not say who held it. This lock:

- records ``(holder thread id, acquired-at)`` in ONE tuple, so a reader on another thread sees a
  consistent pair (the liveness watchdog compares it across checks to tell "the same acquisition held
  for minutes" from "many short ones");
- bounds the ``with`` form to ``LOOP_WAIT_LIMIT_S`` when the calling thread runs an event loop: it
  logs the holder's stack and raises ``LoopLockTimeout`` (a ``TimeoutError``), so a caller that
  cannot be moved off the loop fails fast and can retry, instead of freezing every other task;
- lists the threads currently waiting, so a stall report can name the lock the loop waits for.

Off-loop callers keep waiting without a limit (a worker blocked on a slow writer is normal), and
``acquire(blocking, timeout)`` is the raw ``threading.Lock`` contract.
"""
from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
import traceback
import weakref
from types import FrameType
from typing import Callable, Iterable, NamedTuple, Optional

logger = logging.getLogger(__name__)

# Longest an event-loop thread waits in ``with lock``. Long enough that a healthy writer finishing a
# state.db write never trips it, short enough that the loop's other tasks and the 30 s liveness probe
# never notice.
LOOP_WAIT_LIMIT_S = 5.0
_STACK_FRAMES = 12


class LockOwner(NamedTuple):
    """One acquisition: who took the lock and when (``time.monotonic`` of the lock's clock)."""

    thread_id: int
    acquired_at: float


class LoopLockTimeout(TimeoutError):
    """An event-loop thread waited ``LOOP_WAIT_LIMIT_S`` for a ``HolderLock``. Retry later."""


# Locks to inspect from the watchdog thread; weak so a dropped store does not pin its lock.
_tracked: "weakref.WeakSet[HolderLock]" = weakref.WeakSet()
# Thread id -> the lock it is blocked on. Written only on the contended path.
_waiting: dict[int, "HolderLock"] = {}


class HolderLock:
    """Non-reentrant mutex with a recorded holder (see the module docstring)."""

    __slots__ = ("_lock", "_owner", "_clock", "name", "__weakref__")

    def __init__(self, name: str = "lock", *, clock: Callable[[], float] = time.monotonic) -> None:
        self._lock = threading.Lock()
        self._owner: Optional[LockOwner] = None
        self._clock = clock
        self.name = name
        _tracked.add(self)

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        """``threading.Lock.acquire``: no loop limit here, only in ``with``."""
        if self._lock.acquire(False):
            self._owner = LockOwner(threading.get_ident(), self._clock())
            return True
        if not blocking:
            return False
        ident = threading.get_ident()
        _waiting[ident] = self  # only the contended path pays for this
        try:
            got = self._lock.acquire(True, timeout)
        finally:
            _waiting.pop(ident, None)
        if got:
            self._owner = LockOwner(ident, self._clock())
        return got

    def release(self) -> None:
        self._owner = None  # before the release: the next holder may set its own at once
        self._lock.release()

    def locked(self) -> bool:
        return self._lock.locked()

    def owner(self) -> Optional[LockOwner]:
        """The current acquisition, or None. A single attribute read: safe from any thread."""
        return self._owner

    def __enter__(self) -> "HolderLock":
        if self._lock.acquire(False):  # uncontended: no loop check, no waiting record
            self._owner = LockOwner(threading.get_ident(), self._clock())
            return self
        if _on_event_loop():
            if not self.acquire(True, LOOP_WAIT_LIMIT_S):
                raise self._loop_timeout()
        else:
            self.acquire()
        return self

    def __exit__(self, *exc_info) -> None:
        self.release()

    def _loop_timeout(self) -> LoopLockTimeout:
        message = f"event loop waited {LOOP_WAIT_LIMIT_S:.0f}s for {self.name}; {describe_holder(self)}"
        logger.error("%s", message)
        return LoopLockTimeout(message)

    def __repr__(self) -> str:
        return f"<HolderLock {self.name} owner={self._owner}>"


def _on_event_loop() -> bool:
    """True when the calling thread is running an asyncio loop (a sync call from a coroutine)."""
    return asyncio._get_running_loop() is not None


def tracked_locks() -> list[HolderLock]:
    """Every live ``HolderLock`` (a snapshot; safe from the watchdog thread)."""
    return list(_tracked)


def lock_waited_on(thread_id: Optional[int]) -> Optional[HolderLock]:
    """The lock *thread_id* is blocked on right now, if it is blocked on a ``HolderLock``."""
    return _waiting.get(thread_id) if thread_id is not None else None


def _thread_name(thread_id: int) -> str:
    # ``threading.enumerate`` takes a registry lock a stuck thread could hold: read the dict.
    thread = getattr(threading, "_active", {}).get(thread_id)
    return thread.name if thread is not None else f"thread-{thread_id}"


def format_stack(frame: Optional[FrameType], limit: int = _STACK_FRAMES) -> str:
    """The innermost *limit* frames of *frame*, oldest first."""
    if frame is None:
        return "(no frame: the thread ended)"
    return "".join(traceback.format_stack(frame, limit=limit)).rstrip()


def describe_holder(lock: HolderLock, frames: Optional[dict[int, FrameType]] = None, *,
                    now: Optional[float] = None, limit: int = _STACK_FRAMES) -> str:
    """Who holds *lock*, for how long, and where that thread is now. Never raises."""
    try:
        owner = lock.owner()
        if owner is None:
            return f"{lock.name} is not held"
        frames = frames if frames is not None else sys._current_frames()
        held = (lock._clock() if now is None else now) - owner.acquired_at
        return (f"{lock.name} held by {_thread_name(owner.thread_id)} (id {owner.thread_id}) for "
                f"{held:.1f}s; holder stack:\n{format_stack(frames.get(owner.thread_id), limit)}")
    except Exception as exc:  # health: allow BLE001 -- a diagnostic never takes down its caller
        return f"{lock.name}: holder unknown ({exc!r})"


def stuck_owner(locks: Iterable[HolderLock], *, limit_s: float,
                clock: Callable[[], float] = time.monotonic) -> Optional[tuple[HolderLock, LockOwner, float]]:
    """The first lock whose CURRENT acquisition has lasted *limit_s* or more, as ``(lock, owner,
    held_s)``. Each acquisition stamps its own ``acquired_at``, so many short holds never qualify."""
    for lock in locks:
        owner = lock.owner()
        if owner is not None and (held := clock() - owner.acquired_at) >= limit_s:
            return lock, owner, held
    return None
