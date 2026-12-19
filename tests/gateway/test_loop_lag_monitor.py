"""The gateway names what stalls its loop and what fills its default executor, while it happens.

Live incident (Nov 13-14): owner-wide stalls failed every worker's persistence receipt at once and left
no line saying what the loop or its executor was doing.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import logging
import re
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

from tests.waiting import async_wait_until, wait_until


def _blocking_section_on_the_loop(release):
    # Named so the captured loop stack is recognisable.
    release.wait(30)


def _messages(caplog, needle):
    return [r.getMessage() for r in caplog.records if needle in r.getMessage()]


def test_a_blocked_loop_is_reported_with_its_stack_and_its_lateness(caplog):
    from gateway.loop_lag_monitor import start_loop_lag_monitor
    caplog.set_level(logging.WARNING, logger='gateway.loop_lag_monitor')
    release = threading.Event()

    async def main():
        loop = asyncio.get_running_loop()
        monitor = start_loop_lag_monitor(loop, interval=0.1, threshold=0.5)
        try:
            beat = monitor.beat
            await async_wait_until(lambda: monitor.beat != beat, timeout=10, what='a first beat')
            # Released once the off-loop half has reported the stall (10 s backstop).
            threading.Thread(target=lambda: (wait_until(lambda: _messages(caplog, 'blocked for'), timeout=10),
                                              release.set()), daemon=True).start()
            _blocking_section_on_the_loop(release)
            await async_wait_until(lambda: _messages(caplog, 'event loop stalled'), timeout=10,
                                   what='the first beat after the stall')
        finally:
            monitor.stop()
    asyncio.run(main())
    blocked = _messages(caplog, 'blocked for')
    assert len(blocked) == 1, blocked  # once per stall, not once per check
    assert '_blocking_section_on_the_loop' in blocked[0]


def test_a_closed_loop_is_not_reported_as_stalled_and_ends_the_monitor(caplog):
    from gateway.loop_lag_monitor import start_loop_lag_monitor
    caplog.set_level(logging.WARNING, logger='gateway.loop_lag_monitor')

    async def main():
        return start_loop_lag_monitor(asyncio.get_running_loop(), interval=0.1, threshold=0.5)
    monitor = asyncio.run(main())  # never stopped: the loop just closes under it
    monitor.check(time.monotonic() + 60)
    assert not _messages(caplog, 'blocked for')
    wait_until(lambda: not monitor._thread.is_alive(), timeout=10, what='the monitor thread to exit')


def test_a_saturated_default_executor_is_reported_with_what_its_threads_run(caplog):
    from gateway.loop_lag_monitor import LoopLagMonitor, executor_state
    caplog.set_level(logging.WARNING, logger='gateway.loop_lag_monitor')
    release = threading.Event()

    def _held_executor_call():
        release.wait(30)

    async def main():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=2))
        calls = [asyncio.ensure_future(asyncio.to_thread(_held_executor_call)) for _ in range(5)]
        try:
            await async_wait_until(lambda: (executor_state(loop) or (0, 0, 0, 0))[3] == 3, timeout=10,
                                   what='two busy threads and three queued calls')
            monitor = LoopLagMonitor(loop, threshold=1.0)
            now = time.monotonic()
            for offset in (0.0, 0.5, 1.5, 2.5):
                monitor.beat = now + offset  # the loop itself is live here: only the pool is full
                monitor.check(now + offset)
                if offset == 0.5:
                    assert not _messages(caplog, 'saturated')  # not yet past the threshold
        finally:
            release.set()
            await asyncio.gather(*calls)
    asyncio.run(main())
    saturated = _messages(caplog, 'saturated')
    assert len(saturated) == 1, saturated  # once per episode
    assert saturated[0].startswith('gateway default executor saturated for 1.5s: busy=2 threads=2/2 queued=3; running: ')
    assert '2x' in saturated[0] and '_held_executor_call' in saturated[0]


def test_stall_evidence_uses_last_on_time_beat(monkeypatch, caplog):
    from gateway import loop_lag_monitor as lag

    def usage(n):
        return SimpleNamespace(ru_majflt=n, ru_inblock=2*n, ru_nvcsw=3*n, ru_nivcsw=4*n)

    monitor = lag.LoopLagMonitor(SimpleNamespace(call_later=Mock()))
    monkeypatch.setattr(monitor._thread, 'start', Mock())
    clock = Mock(monotonic=Mock(side_effect=[10, 11, 16, 20]), thread_time=Mock(side_effect=[1, 2, 2.125, 3]))
    stats = Mock(getrusage=Mock(side_effect=[usage(1), usage(10), usage(12), usage(13)]))
    monkeypatch.setattr(lag, 'time', clock)
    monkeypatch.setattr(lag, 'resource', stats, raising=False)
    monkeypatch.setattr(lag, 'threading', SimpleNamespace(get_ident=lambda: 1, active_count=lambda: 7))
    monitor.start()
    monitor._tick(11)
    assert not _messages(caplog, 'gateway event loop')
    monitor._tick(12)
    monitor._tick(17)
    assert _messages(caplog, 'gateway event loop') == [
        'gateway event loop stalled 4.0s (default executor: unused)',
        'gateway event loop stall evidence: wall=5.000 loop_cpu=0.125 process_majflt=2 inblock=4 nvcsw=6 nivcsw=8 threads=7',
        'gateway event loop stalled 3.0s (default executor: unused)',
        'gateway event loop stall evidence: wall=9.000 loop_cpu=1.000 process_majflt=3 inblock=6 nvcsw=9 nivcsw=12 threads=7',
    ]
    assert clock.thread_time.call_count == stats.getrusage.call_count == 4


def test_blocked_snapshot_filters_idle_workers_and_limits_helpers(monkeypatch, caplog):
    from gateway import loop_lag_monitor as lag

    def frame(path, caller=None):
        code = SimpleNamespace(co_filename=path, co_name='work')
        return SimpleNamespace(f_code=code, f_lineno=42, f_back=caller)

    monitor = lag.LoopLagMonitor(SimpleNamespace(is_closed=lambda: False, is_running=lambda: True))
    monitor.loop_thread = 1
    frames = {1: frame('loop.py'), 2: frame('monitor.py'),
              3: frame('/concurrent/futures/thread.py', frame('/lib/threading.py'))}
    frames.update({i: frame('helper.py', frame('/lib/threading.py')) for i in range(4, 14)})
    threads = {i: SimpleNamespace(name=f'worker-{i}') for i in frames}
    monkeypatch.setattr(lag, 'threading', SimpleNamespace(get_ident=lambda: 2, _active=threads))
    monkeypatch.setattr(lag, 'sys', SimpleNamespace(_current_frames=lambda: frames))
    monkeypatch.setattr(lag, '_stack', lambda f: f.f_code.co_filename)
    monitor.check(monitor.beat + 4)
    monitor.check(monitor.beat + 5)
    helpers = '; '.join(f'worker-{i} at helper.py:42 work' for i in range(4, 12))
    assert _messages(caplog, 'gateway event loop') == [
        'gateway event loop blocked for 3.0s so far (default executor: unused); loop thread at:\nloop.py',
        f'gateway event loop blocked: other threads running: {helpers} (+2 more)',
    ]


def _frame(path, name='work', caller=None):
    code = SimpleNamespace(co_filename=path, co_name=name)
    return SimpleNamespace(f_code=code, f_lineno=7, f_back=caller)


def _others(lag, monkeypatch, frames):
    """``_other_threads`` over synthetic frames; thread 1 is the loop and thread 2 the monitor."""
    threads = {i: SimpleNamespace(name=f't{i}') for i in frames}
    monkeypatch.setattr(lag, 'threading', SimpleNamespace(get_ident=lambda: 2, _active=threads))
    return lag._other_threads(frames, 1)


def test_parked_threads_are_skipped_and_busy_ones_listed(monkeypatch):
    from gateway import loop_lag_monitor as lag
    parked = ['/py/threading.py', '/py/queue.py', '/py/selectors.py', '/py/socket.py', '/py/subprocess.py',
              'C:\\py\\threading.py', 'C:\\py\\queue.py']
    frames = {1: _frame('loop.py'), 2: _frame('monitor.py'),
              3: _frame('/py/asyncio/unix_events.py', '_do_waitpid'),
              4: _frame('C:\\py\\asyncio\\unix_events.py', '_do_waitpid'),
              5: _frame('/app/mcp_tool_config.py', '_pump'),  # blocked in a C read: its own frame is innermost
              6: _frame('/py/asyncio/unix_events.py', '_run_once')}  # same file, not the waitpid function
    frames.update({10 + i: _frame(path, 'wait', _frame('caller.py')) for i, path in enumerate(parked)})
    assert _others(lag, monkeypatch, frames) == (
        't5 at /app/mcp_tool_config.py:7 _pump; t6 at /py/asyncio/unix_events.py:7 _run_once')


def test_a_fully_parked_set_is_none(monkeypatch):
    from gateway import loop_lag_monitor as lag
    frames = {1: _frame('loop.py'), 2: _frame('monitor.py'), 3: _frame('/py/queue.py', 'get'),
              4: _frame('/py/selectors.py', 'select')}
    assert _others(lag, monkeypatch, frames) == '(none)'


def test_more_eligible_threads_than_the_cap_are_counted_not_listed(monkeypatch):
    from gateway import loop_lag_monitor as lag
    extra = 5
    frames = {1: _frame('loop.py'), 2: _frame('monitor.py')}
    frames.update({10 + i: _frame('busy.py') for i in range(lag._MAX_LISTED + extra)})
    frames[99] = _frame('/py/threading.py', 'wait')  # parked threads never count towards N
    line = _others(lag, monkeypatch, frames)
    assert line.endswith(f' (+{extra} more)')
    assert len(line.removesuffix(f' (+{extra} more)').split('; ')) == lag._MAX_LISTED
    exact = {k: v for k, v in frames.items() if k < 10 + lag._MAX_LISTED or k == 99}
    assert '(+' not in _others(lag, monkeypatch, exact)


def test_missing_cpu_and_rusage_report_n_a(monkeypatch, caplog):
    from gateway import loop_lag_monitor as lag
    monkeypatch.setattr(lag, 'resource', None)
    monkeypatch.setattr(lag, 'time', SimpleNamespace(monotonic=time.monotonic, thread_time=Mock(side_effect=OSError)))
    before = lag._sample(1.0)
    monkeypatch.setattr(lag, 'time', SimpleNamespace(thread_time=Mock(side_effect=AttributeError)))
    after = lag._sample(6.0)
    assert (before.cpu, before.usage, after.cpu, after.usage) == (None, None, None, None)
    lag._log_evidence(before, after)
    assert _messages(caplog, 'stall evidence') == [
        f'gateway event loop stall evidence: wall=5.000 loop_cpu=n/a process_majflt=n/a inblock=n/a nvcsw=n/a '
        f'nivcsw=n/a threads={threading.active_count()}']


def test_evidence_counters_never_go_negative(caplog):
    from gateway import loop_lag_monitor as lag
    big = SimpleNamespace(ru_majflt=9, ru_inblock=9, ru_nvcsw=9, ru_nivcsw=9)
    small = SimpleNamespace(ru_majflt=1, ru_inblock=1, ru_nvcsw=1, ru_nivcsw=1)
    lag._log_evidence(lag._Sample(1.0, 5.0, big), lag._Sample(4.0, 2.0, small))
    assert _messages(caplog, 'stall evidence') == [
        f'gateway event loop stall evidence: wall=3.000 loop_cpu=0.000 process_majflt=0 inblock=0 nvcsw=0 '
        f'nivcsw=0 threads={threading.active_count()}']


def test_a_tick_before_start_has_a_baseline(caplog):
    from gateway import loop_lag_monitor as lag
    monitor = lag.LoopLagMonitor(SimpleNamespace(call_later=Mock()))
    monitor._tick(monitor.beat - 100)  # late: reads the baseline set in __init__
    assert _messages(caplog, 'stall evidence')


# Copied from the assistant repo's skills/scheduled-job-operations/scripts/loop_stall_report.py (lines 30-32);
# that script lives in another repo and is not importable here. Keep in step if either side changes.
_STALLED = re.compile(r"gateway event loop stalled (\d+(?:\.\d+)?)s \(default executor: busy=(\d+) threads=(\d+)/(\d+) queued=(\d+)\)")
_BLOCKED = re.compile(r"gateway event loop blocked for (\d+(?:\.\d+)?)s so far .*loop thread at:")
_SATURATED = re.compile(r"gateway default executor saturated for (\d+(?:\.\d+)?)s: busy=(\d+) threads=(\d+)/(\d+) queued=(\d+); running: (.*)")


def test_stall_lines_keep_matching_the_report_parser_and_the_saturated_line_has_no_suffix(caplog):
    from gateway.loop_lag_monitor import LoopLagMonitor
    caplog.set_level(logging.WARNING, logger='gateway.loop_lag_monitor')
    release = threading.Event()

    def _held():
        release.wait(30)

    async def main():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=2))
        calls = [asyncio.ensure_future(asyncio.to_thread(_held)) for _ in range(12)]
        monitor = LoopLagMonitor(loop, threshold=1.0)  # never started: no timer or thread races the driver
        try:
            await async_wait_until(lambda: (executor_state(loop) or (0, 0, 0, 0))[3] == 10, timeout=10,
                                   what='a full pool')
            now = time.monotonic()
            monitor._tick(now - 10)  # 10 s late: the stalled line
            for offset in (0.0, 2.0):
                monitor.beat = now + offset
                monitor.check(now + offset)  # saturated for 2 s on the second check
            monitor.beat = now - 10
            monitor.check(now + 10)  # a stale beat: the blocked line
        finally:
            monitor.stop()
            release.set()
            await asyncio.gather(*calls)
    from gateway.loop_lag_monitor import executor_state
    asyncio.run(main())
    assert _STALLED.search(_messages(caplog, 'event loop stalled')[0])
    assert _BLOCKED.search(_messages(caplog, 'blocked for')[0])
    saturated = _messages(caplog, 'saturated')[0]
    assert _SATURATED.search(saturated)
    assert '_held' in saturated and '(+' not in saturated  # 1 entry (cap 8) and never a suffix
    assert not [m for m in _messages(caplog, 'other threads running') if _BLOCKED.search(m)]
