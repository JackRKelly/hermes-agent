"""``hermes kanban dispatch`` applies the caps of the config the gateway dispatcher reads.

Regression for the Nov 27, 2026 fan-out: a pass from a profile whose ``config.yaml`` had no
``kanban:`` section read only that file, so the host total (12) and per-profile (9) caps the
gateway dispatcher enforces never applied and the pass spawned 78 workers past them. The CLI
now takes its whole ``kanban:`` section from the config the gateway dispatcher reads — the path
recorded in the live-caps record, else the default home's ``config.yaml``, else the invoking
profile's own file — and reports the caps applied plus what the caps held back. A dispatcher
config that exists but cannot be read never falls through to a config without caps: the pass
applies the caps the dispatcher recorded as applied, or refuses (``--ignore-caps`` overrides).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER
from hermes_cli import kanban as kanban_cli
from hermes_cli import kanban_caps as kcaps
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def home(tmp_path, monkeypatch, all_assignees_spawnable):
    """A fresh default home: HERMES_HOME points at it and the board DB exists."""
    root = tmp_path / ".hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    # The test process is the operator's shell, outside the worker fleet, even when the
    # suite itself runs inside a dispatched worker.
    for key in ("HERMES_KANBAN_DB", "HERMES_KANBAN_HOME", "HERMES_KANBAN_TASK",
                DELEGATED_CHILD_ENV_MARKER):
        monkeypatch.delenv(key, raising=False)
    kb.init_db()
    return root


@pytest.fixture
def spawns(monkeypatch):
    """Ids the real ``dispatch_once`` spawned, with worker spawning stubbed out."""
    ids: list[str] = []
    real = kbd.dispatch_once

    def patched(conn, **kwargs):
        # Reports no pid, so the reclaim phase has no worker to probe between ticks.
        kwargs.setdefault("spawn_fn", lambda task, workspace, board=None: ids.append(task.id))
        return real(conn, **kwargs)

    monkeypatch.setattr(kbd, "dispatch_once", patched)
    return ids


def _write_config(root: Path, text: str) -> None:
    (root / "config.yaml").write_text(text, encoding="utf-8")


def _ready_tasks(*specs: tuple[str, int]) -> list[str]:
    """One ready card per ``(assignee, priority)``, highest priority first in dispatch order."""
    with kbc.connect_closing() as conn:
        return [
            kb.create_task(conn, title=f"card {i}", assignee=who, priority=prio)
            for i, (who, prio) in enumerate(specs)
        ]


def _run(*argv: str) -> int:
    top = argparse.ArgumentParser(prog="hermes")
    kanban_cli.build_parser(top.add_subparsers(dest="command"))
    return kanban_cli.kanban_command(top.parse_args(["kanban", *argv]))


def test_total_cap_holds_back_the_rest(home, spawns, capsys):
    _write_config(home, "kanban:\n  max_in_progress: 2\n")
    first, second, third, fourth = _ready_tasks(
        ("builder", 100), ("builder", 90), ("builder", 80), ("builder", 70))
    assert _run("dispatch") == 0
    assert spawns == [first, second]
    out = capsys.readouterr().out
    assert f"Caps: 2 total / no per-profile cap ({home / 'config.yaml'})" in out
    assert "Held back by the host cap: 2; --ignore-caps exceeds it" in out
    assert "Deferred" not in out
    with kbc.connect_closing() as conn:
        unfinished = (kb.get_task(conn, third), kb.get_task(conn, fourth))
    assert [task.status if task is not None else None for task in unfinished] == ["ready", "ready"]


def test_per_profile_cap_defers_the_next_card(home, spawns, capsys):
    _write_config(home, "kanban:\n  max_in_progress: 10\n  max_in_progress_per_profile: 1\n")
    first, second = _ready_tasks(("builder", 100), ("builder", 90))
    assert _run("dispatch") == 0
    assert spawns == [first]
    out = capsys.readouterr().out
    assert f"Caps: 10 total / 1 per profile ({home / 'config.yaml'})" in out
    assert f"Deferred (builder at per-profile cap, 1 running): {second}" in out
    assert "Deferred by per-profile caps: 1; --ignore-caps exceeds them" in out


def test_by_profile_override_caps_one_lane_only(home, spawns, capsys):
    _write_config(home, (
        "kanban:\n"
        "  max_in_progress: 10\n"
        "  max_in_progress_per_profile: 3\n"
        "  max_in_progress_by_profile:\n"
        "    builder: 1\n"
    ))
    first, second = _ready_tasks(("builder", 100), ("builder", 90))
    helper_one, helper_two = _ready_tasks(("helper", 80), ("helper", 70))
    assert _run("dispatch") == 0
    assert spawns == [first, helper_one, helper_two]
    out = capsys.readouterr().out
    assert "Caps: 10 total / 3 per profile [builder=1] (" in out
    assert f"Deferred (builder at per-profile cap, 1 running): {second}" in out


def test_dispatch_from_another_profile_applies_the_dispatchers_caps(
    home, spawns, capsys, monkeypatch,
):
    """The Nov 27 shape: the invoking profile's config has no kanban section; the caps live
    in the config the gateway dispatcher read (recorded in the live-caps record)."""
    _write_config(home, "kanban:\n  max_in_progress: 2\n")
    other = home / "profiles" / "other"
    other.mkdir(parents=True)
    (other / "config.yaml").write_text("display:\n  skin: default\n", encoding="utf-8")
    kcaps.write_live_caps(kcaps.KanbanCaps(total=2), effective_total=2,
                          config_path=home / "config.yaml")
    first, second, _third = _ready_tasks(("builder", 100), ("builder", 90), ("builder", 80))
    monkeypatch.setenv("HERMES_HOME", str(other))
    assert _run("dispatch") == 0
    assert spawns == [first, second]
    out = capsys.readouterr().out
    assert f"Caps: 2 total / no per-profile cap ({home / 'config.yaml'})" in out


def test_without_a_record_the_default_home_config_wins_over_the_profile(
    home, spawns, capsys, monkeypatch,
):
    other = home / "profiles" / "other"
    other.mkdir(parents=True)
    (other / "config.yaml").write_text("kanban:\n  max_in_progress: 3\n", encoding="utf-8")
    _write_config(home, "kanban:\n  max_in_progress: 2\n")
    first, second, _third = _ready_tasks(("builder", 100), ("builder", 90), ("builder", 80))
    monkeypatch.setenv("HERMES_HOME", str(other))
    assert _run("dispatch") == 0
    assert spawns == [first, second]
    assert f"Caps: 2 total / no per-profile cap ({home / 'config.yaml'})" in capsys.readouterr().out


def test_unreadable_dispatcher_config_applies_the_recorded_caps(home, spawns, capsys, monkeypatch):
    """A recorded config that exists but does not parse never falls through to a config
    without caps: the pass applies the caps the dispatcher recorded as applied.

    The invoking profile's own config is readable (the Nov 27 shape — the broken file belongs
    to the dispatcher), so the pre-existing ``kanban.dispatch_profiles`` fail-closed read is
    not what keeps the card count down; the record's caps are."""
    config = home / "config.yaml"
    config.write_text("kanban: [unterminated\n", encoding="utf-8")
    kcaps.write_live_caps(kcaps.KanbanCaps(total=2, per_profile=1), effective_total=2,
                          config_path=config)
    other = home / "profiles" / "other"
    other.mkdir(parents=True)
    (other / "config.yaml").write_text("display:\n  skin: default\n", encoding="utf-8")
    first, second, third = _ready_tasks(("builder", 100), ("builder", 90), ("builder", 80))
    monkeypatch.setenv("HERMES_HOME", str(other))
    assert _run("dispatch") == 0
    assert spawns == [first]  # the record's per-profile cap 1, not the broken file
    with kbc.connect_closing() as conn:
        second_task = kb.get_task(conn, second)
        third_task = kb.get_task(conn, third)
    assert second_task is not None and second_task.status == "ready"
    assert third_task is not None and third_task.status == "ready"
    captured = capsys.readouterr()
    assert "exists but cannot be read" in captured.err
    assert f"Caps: 2 total / 1 per profile ({kcaps.live_caps_path()})" in captured.out


def test_unreadable_home_config_falls_back_to_the_recorded_caps(home, spawns, capsys, monkeypatch, tmp_path):
    """The default-home branch fails closed the same way when the recorded file itself is gone."""
    kcaps.write_live_caps(kcaps.KanbanCaps(total=1), effective_total=1,
                          config_path=tmp_path / "moved-away" / "config.yaml")
    (home / "config.yaml").write_text("kanban: [unterminated\n", encoding="utf-8")
    other = home / "profiles" / "other"
    other.mkdir(parents=True)
    (other / "config.yaml").write_text("display:\n  skin: default\n", encoding="utf-8")
    first, _second = _ready_tasks(("builder", 100), ("builder", 90))
    monkeypatch.setenv("HERMES_HOME", str(other))
    assert _run("dispatch") == 0
    assert spawns == [first]
    captured = capsys.readouterr()
    assert "exists but cannot be read" in captured.err
    assert "Held back by the host cap: 1" in captured.out


def test_unreadable_config_without_a_record_refuses_until_ignore_caps(home, spawns, capsys, monkeypatch):
    """No record and an unreadable dispatcher config: refuse instead of running uncapped;
    ``--ignore-caps`` is the explicit way past."""
    config = home / "config.yaml"
    config.write_text("kanban: [unterminated\n", encoding="utf-8")
    other = home / "profiles" / "other"
    other.mkdir(parents=True)
    (other / "config.yaml").write_text("display:\n  skin: default\n", encoding="utf-8")
    first, second = _ready_tasks(("builder", 100), ("builder", 90))
    monkeypatch.setenv("HERMES_HOME", str(other))
    assert _run("dispatch") == 2
    assert spawns == []
    err = capsys.readouterr().err
    assert "exists but cannot be read" in err and str(config) in err
    assert _run("dispatch", "--ignore-caps") == 0
    assert spawns == [first, second]


def test_invalid_caps_fall_back_like_the_gateway_boot(home, spawns, capsys):
    """A half-valid set (per-profile above total) must not drop every cap: the gateway boots
    on the plain integer values, so this pass does too when no dispatcher is running."""
    _write_config(home, "kanban:\n  max_in_progress: 1\n  max_in_progress_per_profile: 5\n")
    first, _second = _ready_tasks(("builder", 100), ("builder", 90))
    assert _run("dispatch") == 0
    assert spawns == [first]
    captured = capsys.readouterr()
    assert "is above max_in_progress=1" in captured.err
    assert f"Caps: 1 total / 5 per profile ({home / 'config.yaml'})" in captured.out


def test_invalid_live_edit_keeps_the_running_dispatchers_caps(home, spawns, capsys):
    """A live edit past the 1..32 guard is ignored by the running dispatcher
    (``CapsReloader.poll`` keeps its applied caps); the pass must not run under values the
    gateway refused, so it applies the live record's caps instead of the boot fallback."""
    config = home / "config.yaml"
    config.write_text("kanban:\n  max_in_progress: 40\n", encoding="utf-8")
    kcaps.write_live_caps(kcaps.KanbanCaps(total=8, per_profile=2), effective_total=8,
                          config_path=config)
    _ready_tasks(("builder", 100), ("builder", 90), ("builder", 80))
    assert _run("dispatch") == 0
    assert len(spawns) == 2  # the live record's per-profile 2, not 40 from the invalid edit
    captured = capsys.readouterr()
    assert "fail validation" in captured.err
    assert "the running dispatcher keeps 8/2" in captured.err
    assert f"Caps: 8 total / 2 per profile ({kcaps.live_caps_path()})" in captured.out


def test_a_max_hold_is_attributed_to_max_spawn_not_the_cap(home, spawns, capsys):
    """``held_cap`` counts rows the tick's budget held: with ``--max`` binding, the line names
    ``--max`` and does not recommend ``--ignore-caps``, which would not lift it."""
    _write_config(home, "kanban:\n  max_in_progress: 30\n")
    first, _second, _third = _ready_tasks(("builder", 100), ("builder", 90), ("builder", 80))
    assert _run("dispatch", "--max", "1") == 0
    assert spawns == [first]
    out = capsys.readouterr().out
    assert "Held back by --max/kanban.max_spawn: 2; raise it to spawn them" in out
    assert "--ignore-caps exceeds" not in out
    assert _run("dispatch", "--max", "1", "--ignore-caps") == 0
    assert spawns == [first]
    out = capsys.readouterr().out
    assert "Held back by --max/kanban.max_spawn: 2; raise it to spawn them" in out
    assert "--ignore-caps exceeds" not in out


def test_ignore_caps_spawns_past_them(home, spawns, capsys):
    _write_config(home, "kanban:\n  max_in_progress: 1\n  max_in_progress_per_profile: 1\n")
    first, second, third = _ready_tasks(
        ("builder", 100), ("builder", 90), ("helper", 80))
    assert _run("dispatch") == 0
    assert spawns == [first]
    capsys.readouterr()
    assert _run("dispatch", "--ignore-caps") == 0
    assert spawns == [first, second, third]
    captured = capsys.readouterr()
    assert "--ignore-caps" in captured.err
    assert (f"Caps: 1 total / 1 per profile ({home / 'config.yaml'}) (ignored this pass)"
            in captured.out)


def test_dry_run_reports_caps_and_holds_without_spawning(home, spawns, capsys):
    _write_config(home, "kanban:\n  max_in_progress: 2\n  max_in_progress_per_profile: 1\n")
    _ready_tasks(("builder", 100), ("builder", 90), ("helper", 80))
    assert _run("dispatch", "--dry-run") == 0
    assert spawns == []
    out = capsys.readouterr().out
    assert f"Caps: 2 total / 1 per profile ({home / 'config.yaml'})" in out
    assert "Deferred by per-profile caps: 1; --ignore-caps exceeds them" in out


def test_json_carries_caps_and_held_back_counts(home, spawns, capsys):
    _write_config(home, "kanban:\n  max_in_progress: 2\n")
    first, second, _third = _ready_tasks(("builder", 100), ("builder", 90), ("builder", 80))
    assert _run("dispatch", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["caps"] == {
        "total": 2, "per_profile": None, "by_profile": {},
        "effective_total": 2, "source": str(home / "config.yaml"),
    }
    assert payload["held_back"] == {"cap": 1, "per_profile_cap": 0, "max_spawn": 0, "memory": 0}
    assert payload["caps_ignored"] is False
    assert [s["task_id"] for s in payload["spawned"]] == [first, second]


def test_json_held_back_attributes_a_max_hold(home, spawns, capsys):
    _write_config(home, "kanban:\n  max_in_progress: 30\n")
    _ready_tasks(("builder", 100), ("builder", 90), ("builder", 80))
    assert _run("dispatch", "--max", "1", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["held_back"] == {"cap": 0, "per_profile_cap": 0, "max_spawn": 2, "memory": 0}


def test_json_marks_ignored_caps(home, spawns, capsys):
    _write_config(home, "kanban:\n  max_in_progress: 1\n")
    _ready_tasks(("builder", 100), ("builder", 90))
    assert _run("dispatch", "--json", "--ignore-caps") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["caps_ignored"] is True
    assert payload["caps"]["total"] == 1  # what the dispatcher's config says
    assert len(payload["spawned"]) == 2  # what this pass did
    assert payload["held_back"] == {"cap": 0, "per_profile_cap": 0, "max_spawn": 0, "memory": 0}


def _pressure_sample(level: str) -> dict:
    """A 1 GiB system sample whose ``classify_pressure`` level is ``level``."""
    total = 1024 * 1024  # KiB per GiB
    if level == "critical":  # < 64 MiB available
        return {"mem_available_kib": 32 * 1024, "mem_total_kib": total}
    if level == "elevated":  # < 128 MiB available
        return {"mem_available_kib": 100 * 1024, "mem_total_kib": total}
    return {"mem_available_kib": total // 2, "mem_total_kib": total}


def test_critical_pressure_counts_the_hold_as_memory(home, spawns, capsys, monkeypatch):
    """The critical-pressure stop holds every ready card; the line and --json attribute that
    hold to memory instead of reporting zeros."""
    monkeypatch.setattr(kbd, "_system_memory_sample", lambda: _pressure_sample("critical"))
    _write_config(home, "kanban:\n  max_in_progress: 10\n")
    _ready_tasks(("builder", 100), ("builder", 90), ("builder", 80))
    assert _run("dispatch", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["memory_pressure"] == "critical" and payload["spawned"] == []
    assert payload["held_back"] == {"cap": 0, "per_profile_cap": 0, "max_spawn": 0, "memory": 3}
    assert _run("dispatch") == 0
    out = capsys.readouterr().out
    assert "Held back by memory pressure: 3; deferred to a later tick" in out
    assert "--ignore-caps exceeds" not in out


def test_host_room_one_under_elevated_pressure_names_memory(home, spawns, capsys, monkeypatch):
    """Host room 1 with ELEVATED pressure: memory's one-worker ceiling is the binding limit,
    so the line must not point at --ignore-caps, which buys the same single card."""
    monkeypatch.setattr(kbd, "_system_memory_sample", lambda: _pressure_sample("elevated"))
    _write_config(home, "kanban:\n  max_in_progress: 2\n")
    with kbc.connect_closing() as conn:
        kb.claim_task(conn, kb.create_task(conn, title="running", assignee="builder"))
    first, second, _third = _ready_tasks(("builder", 100), ("builder", 90), ("builder", 80))
    assert _run("dispatch") == 0
    assert spawns == [first]
    out = capsys.readouterr().out
    assert "Held back by memory pressure: 2; deferred to a later tick" in out
    assert "Held back by the host cap" not in out
    # --ignore-caps on the same board buys the same one card (memory binds at 1), not two more.
    assert _run("dispatch", "--ignore-caps") == 0
    assert spawns == [first, second]


def test_dispatcher_config_expands_env_refs_like_the_gateway(home, spawns, capsys, monkeypatch):
    """``${VAR}`` in the dispatcher's config expands the way the gateway's load_config does; the
    raw read treated it as an invalid cap and ran the pass uncapped."""
    monkeypatch.setenv("KANBAN_TEST_TOTAL", "2")
    _write_config(home, 'kanban:\n  max_in_progress: "${KANBAN_TEST_TOTAL}"\n')
    first, second, _third = _ready_tasks(("builder", 100), ("builder", 90), ("builder", 80))
    assert _run("dispatch") == 0
    assert spawns == [first, second]
    captured = capsys.readouterr()
    assert f"Caps: 2 total / no per-profile cap ({home / 'config.yaml'})" in captured.out
    assert "fail validation" not in captured.err


def test_dispatcher_config_includes_the_managed_overlay(home, spawns, capsys, monkeypatch, tmp_path):
    """The dispatcher's file is read with the managed overlay the gateway applies: a managed
    ``max_in_progress`` wins over the user file instead of being ignored."""
    _write_config(home, "kanban:\n  max_in_progress: 4\n")
    managed = tmp_path / "etc-hermes"
    managed.mkdir()
    (managed / "config.yaml").write_text("kanban:\n  max_in_progress: 1\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    first, _second, _third = _ready_tasks(("builder", 100), ("builder", 90), ("builder", 80))
    assert _run("dispatch") == 0
    assert spawns == [first]
    assert f"Caps: 1 total / no per-profile cap ({home / 'config.yaml'})" in capsys.readouterr().out


def test_full_cap_under_critical_pressure_names_memory(home, spawns, capsys, monkeypatch):
    """A full cap plus CRITICAL pressure: ``--ignore-caps`` would spawn nothing either (memory
    stops the pass), so the hold must name memory, not the cap the operator could otherwise lift."""
    monkeypatch.setattr(kbd, "_system_memory_sample", lambda: _pressure_sample("critical"))
    _write_config(home, "kanban:\n  max_in_progress: 1\n")
    with kbc.connect_closing() as conn:
        kb.claim_task(conn, kb.create_task(conn, title="running", assignee="builder"))
    _first, _second = _ready_tasks(("builder", 100), ("builder", 90))
    assert _run("dispatch", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["memory_pressure"] == "critical" and payload["spawned"] == []
    assert payload["held_back"] == {"cap": 0, "per_profile_cap": 0, "max_spawn": 0, "memory": 2}
    assert _run("dispatch") == 0
    out = capsys.readouterr().out
    assert "Held back by memory pressure: 2; deferred to a later tick" in out
    assert "--ignore-caps exceeds" not in out
    assert "Held back by the host cap" not in out
    # Same board with --ignore-caps: memory still stops the pass, so nothing spawns.
    assert _run("dispatch", "--ignore-caps") == 0
    assert spawns == []


def test_max_room_one_under_elevated_pressure_names_memory(home, spawns, capsys, monkeypatch):
    """``--max`` leaving room for exactly one under ELEVATED pressure: memory's ceiling of one
    is the binding limit (raising ``--max`` buys the same single worker), so the tie must name
    memory and recommend no flag."""
    monkeypatch.setattr(kbd, "_system_memory_sample", lambda: _pressure_sample("elevated"))
    _write_config(home, "kanban:\n  max_in_progress: 30\n")
    with kbc.connect_closing() as conn:
        kb.claim_task(conn, kb.create_task(conn, title="running", assignee="builder"))
    first, _second, _third = _ready_tasks(("builder", 100), ("builder", 90), ("builder", 80))
    assert _run("dispatch", "--max", "2") == 0
    assert spawns == [first]
    out = capsys.readouterr().out
    assert "Held back by memory pressure: 2; deferred to a later tick" in out
    assert "--max/kanban.max_spawn" not in out
