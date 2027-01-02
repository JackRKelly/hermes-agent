"""Pressure gates for routine work, including fast-lane spillover."""
import logging
from collections import namedtuple
from unittest.mock import Mock

import psutil
import pytest

from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_health as health
from hermes_cli import kanban_urgent_lane as urgent
from hermes_cli.kanban_cpu_guard import CpuGuard, CpuPolicy, CpuTick
from hermes_cli.kanban_db_dispatch_caps import parse_fast_lane
from hermes_cli.kanban_ops import _held_back_report
from tests.hermes_cli.test_kanban_support_lane import SUPPORT, CAPTAIN
from tests.hermes_cli.test_kanban_urgent_lane import _card, _mark, _running, _tick

pytest_plugins = ["tests.hermes_cli.test_kanban_urgent_lane"]
Times = namedtuple("Times", "user idle")
POLICY = CpuPolicy(15, 20, 5, 8)
LOG = logging.getLogger(__name__)


@pytest.mark.parametrize("idle,running,limit", [
    (20, 8, None), (19.99, 8, 1), (15, 8, 1), (14.99, 8, 0), (14.99, 7, 1), (0, 7, 1),
])
def test_idle_edges(monkeypatch, idle, running, limit):
    guard = CpuGuard()
    monkeypatch.setattr(psutil, "cpu_times", Mock(side_effect=[Times(0, 0), Times(100 - idle, idle)]))
    assert guard.begin(vars(POLICY), 0, LOG) is None
    tick = guard.begin(vars(POLICY), 60, LOG)
    assert (tick.allowance(running) if tick else None) == limit


@pytest.mark.parametrize("second", [
    pytest.param(Times(80, 20), id="total-backwards"),
    pytest.param(Times(190, 19), id="idle-backwards"),
    pytest.param(Times(90, 20), id="equal-totals"),
])
def test_invalid_counter_delta_never_limits(monkeypatch, second):
    guard = CpuGuard()
    monkeypatch.setattr(psutil, "cpu_times", Mock(side_effect=[Times(90, 20), second]))
    assert guard.begin(vars(POLICY), 0, LOG) is None
    assert guard.begin(vars(POLICY), 60, LOG) is None


def test_gap_beyond_window_requires_a_fresh_minute(monkeypatch):
    guard = CpuGuard()
    readings = [Times(0, 0), Times(100, 0), Times(153, 6), Times(154, 6)]
    monkeypatch.setattr(psutil, "cpu_times", Mock(side_effect=readings))
    for now in (0, 301, 360):
        assert guard.begin(vars(POLICY), now, LOG) is None
    tick = guard.begin(vars(POLICY), 361, LOG)
    assert tick is not None and tick.idle == 10


def test_window_and_fail_open(monkeypatch, caplog):
    guard = CpuGuard()
    read = Mock(side_effect=[Times(0, 0), Times(0, 100), OSError(), Times(90, 110)])
    monkeypatch.setattr(psutil, "cpu_times", read)
    for raw in [None, {}, "bad", dict(vars(POLICY), window_minutes=False)]:
        assert guard.begin(raw, 0, LOG) is None
    assert caplog.text.count("invalid kanban.cpu_guard") == 1
    read.assert_not_called()
    for now in (0, 59, 100):
        assert guard.begin(vars(POLICY), now, LOG) is None
    tick = guard.begin(vars(POLICY), 359, LOG)
    assert tick is not None and tick.idle == 10


@pytest.fixture
def db(kanban_home):
    from hermes_cli import kanban_db_connect as kbc
    with kbc.connect_closing() as conn:
        yield conn


@pytest.mark.parametrize("spill", [False, True])
def test_urgent_and_support_pass_cpu_hold(db, spawn_fn, spawns, monkeypatch, spill):
    _running(db, 8, "busy")
    answer = _card(db, "answer", CAPTAIN)
    marked = _card(db, "marked")
    _mark(db, marked)
    _card(db, "ordinary")
    _card(db, "review", status="review")
    if spill:
        monkeypatch.setattr(urgent.Lane, "admits", lambda *args: False)
    lane = parse_fast_lane({"support": SUPPORT, "urgent": {}})
    result = _tick(db, spawn_fn, cpu_tick=CpuTick(POLICY, 10), fast_lane=lane)
    assert spawns == [answer, marked]
    assert bool(result.fast_lane_spawned) is not spill
    assert result.held_limit == "cpu" and result.held_cap == 2
    assert health.describe_suppression([result]) == "cpu_pressure=2"
    lines, counts = _held_back_report(result)
    assert "CPU pressure" in lines[0] and counts["cpu"] == 2


@pytest.mark.parametrize("pressure,idle,starts,cause", [
    ("critical", 16, 0, "memory"), ("elevated", 10, 0, "cpu"), ("ok", 15, 1, "cpu"),
])
def test_tighter_guard_and_cpu_start_by_priority(db, spawn_fn, spawns, monkeypatch, pressure, idle, starts, cause):
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda: pressure)
    monkeypatch.setattr(kbd, "count_running_tasks_other_boards", lambda board: 8)
    routine = _card(db, "routine", priority=10)
    _card(db, "review", status="review")
    result = _tick(db, spawn_fn, cpu_tick=CpuTick(POLICY, idle))
    assert result.held_limit == cause
    # The CPU start goes by priority: the priority 10 card beats the review at 0 (no review reservation).
    assert spawns == [routine][:starts]


@pytest.mark.real_memory_guard
@pytest.mark.platforms("macos")
@pytest.mark.parametrize("level,expected", [(1, "ok"), (2, "elevated"), (4, "critical"), (0, "unknown"), (None, "unknown")])
def test_kernel_pressure_no_derived_cap(monkeypatch, level, expected):
    from hermes_platform.host import facts
    monkeypatch.setattr(facts, "memory_pressure_level", lambda: level)
    assert kbd._memory_pressure_level() == expected
    assert kbd.resolve_max_in_progress(None) is None


@pytest.mark.real_memory_guard
@pytest.mark.platforms("linux")
def test_linux_still_uses_ledger(monkeypatch):
    from gateway import lifecycle_ledger
    monkeypatch.setattr(lifecycle_ledger, "sample_memory", lambda: {"mem_total_kib": 1048576, "mem_available_kib": 1})
    assert kbd._memory_pressure_level() == "critical"
    assert kbd.resolve_max_in_progress(None) == 2
