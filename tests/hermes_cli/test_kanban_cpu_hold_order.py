"""In a CPU hold the one ordinary start goes to the top card in board order, ready or review.

Regression: the review reservation used to zero the CPU start for every ready card while any
startable review waited, even when the review started on another machine.
"""
import pytest

from hermes_cli import kanban_remote_commands as remote
from hermes_cli.kanban_cpu_guard import CpuPolicy, CpuTick
from tests.hermes_cli.test_kanban_urgent_lane import _card, _running, _tick

pytest_plugins = ["tests.hermes_cli.test_kanban_urgent_lane"]


@pytest.fixture
def busy(kanban_home):
    from hermes_cli import kanban_db_connect as kbc
    with kbc.connect_closing() as conn:
        _running(conn, 7, "busy")  # below min_running: one start per pass, not zero
        yield conn


def _tick_cpu(min_running=8):
    return CpuTick(CpuPolicy(20, 28, 5, min_running), 24.76)


def _remote(monkeypatch, free: bool):
    cfg = dict(enabled=free, profiles=["builder"], prepare="helper", github_token_env="TEST_REMOTE_TOKEN",
               machines=[dict(name="mac", host="h", user="u", max_running=1)])
    monkeypatch.setattr(remote, "_config", lambda: cfg)
    monkeypatch.setenv("HERMES_PROFILE", "builder")


@pytest.mark.parametrize("min_running", [8, 10, 15])
@pytest.mark.parametrize("review", [False, True])
@pytest.mark.parametrize("place", [False, True])
def test_top_ready_card_gets_the_start(busy, spawn_fn, spawns, monkeypatch, place, review, min_running):
    _remote(monkeypatch, place)
    top = _card(busy, "top", "engineering", priority=9999)
    if review:
        _card(busy, "review", "reviewer", priority=9050, status="review")
    builder = _card(busy, "builder", "builder")
    _tick(busy, spawn_fn, cpu_tick=_tick_cpu(min_running))
    assert top in spawns
    assert (builder in spawns) is place  # the free remote place still takes a builder card
    assert len(spawns) == 1 + place  # the review waits for the next pass


def test_review_that_outranks_the_ready_card_gets_the_start(busy, spawn_fn, spawns, monkeypatch):
    _remote(monkeypatch, False)
    _card(busy, "ready", "engineering", priority=9050)
    review = _card(busy, "review", "reviewer", priority=9100, status="review")
    _tick(busy, spawn_fn, cpu_tick=_tick_cpu())
    assert spawns == [review]


def test_refused_top_card_leaves_the_start_to_the_next(busy, spawn_fn, spawns, monkeypatch):
    _remote(monkeypatch, False)
    _running(busy, 3, "engineering")  # engineering is at its profile limit of 3
    _card(busy, "refused", "engineering", priority=9999)
    next_card = _card(busy, "next", "reviewer", priority=5)
    result = _tick(busy, spawn_fn, cpu_tick=_tick_cpu(10))
    assert spawns == [next_card]
    assert result.skipped_per_profile_capped


def test_two_boards_share_one_start(busy, spawn_fn, spawns, monkeypatch):
    _remote(monkeypatch, False)
    top = _card(busy, "top", "engineering", priority=9999)
    _card(busy, "other", "reviewer", priority=5)
    cpu = _tick_cpu()
    _tick(busy, spawn_fn, cpu_tick=cpu, board="one")
    _tick(busy, spawn_fn, cpu_tick=cpu, board="two")
    assert spawns == [top]
