"""Name what stalls the gateway loop, while it is stalled.

Managed workers wait on the owner's loop for every persistence receipt and their ``finish``; an owner
stall long enough to miss those deadlines left only ``ws response send failed`` lines behind, with
nothing naming the blocker. ``shutdown_watchdog``'s liveness probe acts on stalls of minutes and says
nothing below that. This monitor samples thread CPU and process usage once per beat, with one sleeping
thread off the loop; it only formats stacks while something is late.

- The loop stamps a beat every ``interval``; a beat later than ``threshold`` logs how late it was, then a
  ``stall evidence`` line: ``wall`` is the time since the last on-time beat and ``loop_cpu`` the loop
  thread's own CPU time over it (loop_cpu near wall: the loop was computing; near 0: it was waiting, on disk,
  a lock or a descheduled process), next to the process's page-fault, block-I/O and context-switch deltas.
- A thread off the loop sees a beat go stale and logs, once per stall while it is still going, the loop
  thread's current stack and the default executor's state, then ``other threads running``: up to
  ``_MAX_LISTED`` threads with where each is, then `` (+N more)`` for the rest. Idle pool workers and threads
  parked in a stdlib wait primitive (``_PARKED_FILES``) are not listed: they are not running.
- The same thread logs, once per episode, a default executor with queued work and no idle thread,
  with what its busy threads are running (that queue delays every ``asyncio.to_thread`` caller).
"""
from __future__ import annotations

import collections
import logging
import sys
import threading
import time
import traceback
from typing import TYPE_CHECKING, NamedTuple

from gateway import holder_lock

if TYPE_CHECKING:  # the runtime import below tolerates platforms without ``resource``
    from resource import struct_rusage

try:
    import resource
except ImportError:  # Windows lacks process rusage; still report loop CPU.
    resource = None

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_S = 1.0
DEFAULT_THRESHOLD_S = 2.0
_STACK_FRAMES = 12
# A stall still going at these ages is logged again with the loop's stack and, if the loop waits for a
# store lock, the holder's stack.
_ESCALATE_AT_S = (15.0, 60.0)
# Most entries either diagnostic line names; the other-threads line says how many more it left out.
_MAX_LISTED = 8
# Frames of the pool's own machinery (an idle worker has nothing else on its stack).
_EXECUTOR_MODULES = ('/concurrent/futures/thread.py', '\\concurrent\\futures\\thread.py', '/threading.py', '\\threading.py')
# A thread whose innermost frame is in one of these stdlib files is parked on a lock, queue, selector, socket
# or child wait, not running, and only crowds the other-threads line (live stalls listed 8 of 51-157 threads,
# nearly all parked). Decided from the frame's file and function name alone: reading source lines would do
# disk I/O on the monitor thread during a disk-bound stall. A caller blocked in a C call (``readline``,
# ``time.sleep``, ``os.read``) has its own Python frame innermost, so it stays listed.
_PARKED_FILES = ('/threading.py', '\\threading.py', '/queue.py', '\\queue.py', '/selectors.py', '\\selectors.py',
                 '/socket.py', '\\socket.py', '/subprocess.py', '\\subprocess.py')
# asyncio's child watcher thread blocks in ``os.waitpid`` inside this one function; the rest of the file is
# loop machinery that can really be running.
_PARKED_FUNCTIONS = (('/asyncio/unix_events.py', '\\asyncio\\unix_events.py'), '_do_waitpid')


class _Sample(NamedTuple):
    wall: float
    cpu: float | None
    usage: struct_rusage | None  # Native getrusage result, unavailable on Windows.


def _is_parked(frame):
    """True when the innermost raw frame is a stdlib wait primitive (see ``_PARKED_FILES``)."""
    code = frame.f_code
    if code.co_filename.endswith(_PARKED_FILES):
        return True
    files, name = _PARKED_FUNCTIONS
    return code.co_name == name and code.co_filename.endswith(files)


def _sample(now):
    try:
        cpu = time.thread_time()
    except (AttributeError, OSError):
        cpu = None
    try:
        usage = resource.getrusage(resource.RUSAGE_SELF) if resource else None
    except OSError:
        usage = None
    return _Sample(now, cpu, usage)


def _log_evidence(before, after):
    def delta(field):
        if before.usage is None or after.usage is None:
            return 'n/a'
        return max(0, getattr(after.usage, field) - getattr(before.usage, field))

    cpu = 'n/a' if before.cpu is None or after.cpu is None else f'{max(0, after.cpu - before.cpu):.3f}'
    logger.warning('gateway event loop stall evidence: wall=%.3f loop_cpu=%s process_majflt=%s '
                   'inblock=%s nvcsw=%s nivcsw=%s threads=%d',
                   after.wall - before.wall, cpu, delta('ru_majflt'), delta('ru_inblock'),
                   delta('ru_nvcsw'), delta('ru_nivcsw'), threading.active_count())


def executor_state(loop):
    """``(busy, threads, max_workers, queued)`` of the loop's default executor, or None before its
    first use. Reads ThreadPoolExecutor internals: a diagnostic, never a decision."""
    executor = getattr(loop, '_default_executor', None)
    if executor is None:
        return None
    try:
        threads = len(executor._threads)
        idle = executor._idle_semaphore._value
        return max(0, threads - idle), threads, executor._max_workers, executor._work_queue.qsize()
    except AttributeError:
        return None


def _stack(frame, limit=_STACK_FRAMES):
    return ''.join(traceback.format_stack(frame, limit=limit)).rstrip()


def _where(frame):
    return f'{frame.f_code.co_filename}:{frame.f_lineno} {frame.f_code.co_name}'


def _other_threads(frames, loop_thread):
    # Avoid enumerate()'s registry lock: the stalled loop could hold it.
    active = getattr(threading, '_active', {})
    monitor = threading.get_ident()
    running, more = [], 0
    for ident, frame in frames.items():
        if ident in (loop_thread, monitor) or _is_parked(frame):
            continue
        while frame is not None and frame.f_code.co_filename.endswith(_EXECUTOR_MODULES):
            frame = frame.f_back
        if frame is not None:
            thread = active.get(ident)
            if len(running) < _MAX_LISTED:
                running.append(f'{thread.name if thread else ident} at {_where(frame)}')
            else:
                more += 1  # counted, not formatted
    if not running:
        return '(none)'
    return '; '.join(running) + (f' (+{more} more)' if more else '')


def _busy_threads(loop):
    """``Counter`` of ``innermost <- submitted function`` for each default-executor thread doing work."""
    threads = getattr(getattr(loop, '_default_executor', None), '_threads', None) or ()
    frames = sys._current_frames()
    busy = collections.Counter()
    for thread in list(threads):
        frame, work = frames.get(thread.ident), []
        while frame is not None:
            if not frame.f_code.co_filename.endswith(_EXECUTOR_MODULES):
                work.append(frame)
            frame = frame.f_back
        if work:  # an idle worker has only the pool's own frames
            busy[_where(work[0]) if len(work) == 1 else f'{_where(work[0])} <- {_where(work[-1])}'] += 1
    return busy


def _describe_executor(loop):
    state = executor_state(loop)
    if state is None:
        return 'default executor: unused'
    busy, threads, workers, queued = state
    return f'default executor: busy={busy} threads={threads}/{workers} queued={queued}'


class LoopLagMonitor:
    """Start on the loop thread (``start`` records it); ``stop`` ends both halves."""

    def __init__(self, loop, *, interval=DEFAULT_INTERVAL_S, threshold=DEFAULT_THRESHOLD_S):
        self.loop, self.interval, self.threshold = loop, interval, threshold
        self.loop_thread = None
        self.beat = time.monotonic()
        self._last_on_time = _sample(self.beat)  # a tick before ``start`` still has a baseline
        self._reported_beat = None
        self._escalated = 0  # how many of _ESCALATE_AT_S the current stall has logged
        self._saturated_since = None
        self._saturation_reported = False
        self._stopped = threading.Event()
        self._timer = None
        self._thread = threading.Thread(  # health: allow HX012 -- process-wide probe; reads only the loop and thread frames
            target=self._watch, name='gateway-loop-lag-monitor', daemon=True)

    def start(self):
        self.loop_thread = threading.get_ident()
        self.beat = time.monotonic()
        self._last_on_time = _sample(self.beat)
        self._timer = self.loop.call_later(self.interval, self._tick, self.beat + self.interval)
        self._thread.start()
        return self

    def stop(self):
        self._stopped.set()
        if self._timer is not None:
            self._timer.cancel()

    def _tick(self, expected):
        now = time.monotonic()
        self.beat = now
        sample = _sample(now)
        if now - expected > self.threshold:
            logger.warning('gateway event loop stalled %.1fs (%s)', now - expected, _describe_executor(self.loop))
            _log_evidence(self._last_on_time, sample)
        else:
            # Consecutive late ticks share one baseline, independent of the watchdog beat.
            self._last_on_time = sample
        if not self._stopped.is_set():
            self._timer = self.loop.call_later(self.interval, self._tick, now + self.interval)

    def _watch(self):
        while not self._stopped.wait(self.interval):
            self.check(time.monotonic())

    def check(self, now):
        """One observation off the loop; public so a test can drive it deterministically."""
        if self.loop.is_closed():
            self._stopped.set()
            return
        if not self.loop.is_running():  # a loop that is not running is not stalled
            return
        beat = self.beat
        late = now - beat - self.interval
        if late > self.threshold and self._reported_beat != beat:
            self._reported_beat = beat
            frames = sys._current_frames()
            frame = frames.get(self.loop_thread) if self.loop_thread is not None else None
            others = _other_threads(frames, self.loop_thread)
            del frames  # The snapshot includes this frame; don't retain every thread's stack.
            logger.warning('gateway event loop blocked for %.1fs so far (%s); loop thread at:\n%s',
                           late, _describe_executor(self.loop),
                           _stack(frame) if frame is not None else '(loop thread not found)')
            logger.warning('gateway event loop blocked: other threads running: %s', others)
            self._escalated = 0
        self._escalate(late, beat)
        self._check_executor(now)

    def _escalate(self, late, beat):
        """Repeat a stall that is still going at 15 s and 60 s, once each: the stack the loop is in now
        and, when it waits for a ``HolderLock``, who holds it. The first report fires at ~2 s, when a
        short pause is indistinguishable from a stuck lock; by these points it is not."""
        passed = sum(late >= at for at in _ESCALATE_AT_S)
        if self._reported_beat != beat or passed <= self._escalated:
            return
        self._escalated = passed
        frames = sys._current_frames()
        frame = frames.get(self.loop_thread) if self.loop_thread is not None else None
        waited = holder_lock.lock_waited_on(self.loop_thread)
        holder = holder_lock.describe_holder(waited, frames) if waited is not None else 'no store lock'
        logger.warning('gateway event loop still blocked after %.1fs (%s); loop thread at:\n%s\nloop waits for: %s',
                       late, _describe_executor(self.loop),
                       _stack(frame) if frame is not None else '(loop thread not found)', holder)
        del frames

    def _check_executor(self, now):
        state = executor_state(self.loop)
        saturated = state is not None and state[3] > 0 and state[0] >= state[2]
        if not saturated:
            self._saturated_since, self._saturation_reported = None, False
            return
        if self._saturated_since is None:
            self._saturated_since = now
        if self._saturation_reported or now - self._saturated_since < self.threshold:
            return
        self._saturation_reported = True
        busy, threads, workers, queued = state
        running = '; '.join(f'{count}x {where}' for where, count in _busy_threads(self.loop).most_common(_MAX_LISTED))
        logger.warning('gateway default executor saturated for %.1fs: busy=%d threads=%d/%d queued=%d; running: %s',
                       now - self._saturated_since, busy, threads, workers, queued, running or '(unknown)')


def start_loop_lag_monitor(loop, **kwargs):
    """Arm the monitor from a coroutine on ``loop``; returns it (``stop()`` disarms)."""
    return LoopLagMonitor(loop, **kwargs).start()
