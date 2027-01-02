"""Embedded kanban dispatcher: settings resolution and per-tick board work.

``GatewayKanbanWatchersMixin._kanban_dispatcher_watcher`` owns the loop,
the singleton lock and the health telemetry; everything that only needs the
``kanban_db`` module and the resolved settings lives here.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field, fields
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, Callable, Optional

from gateway.kanban_watchers_common import _board_slugs, _positive_int_setting, logger
from hermes_cli.kanban_caps import CapsReloader, KanbanCaps, parse_caps, write_live_caps
from hermes_cli.kanban_cpu_guard import CpuGuard, CpuTick

if TYPE_CHECKING:
    from hermes_cli.kanban_db_dispatch_caps import FastLaneSettings
    from hermes_cli.kanban_disk_guard import DiskGuardSettings


def _kbc():
    from hermes_cli import kanban_db_connect
    return kanban_db_connect


def _kbd():
    from hermes_cli import kanban_db_dispatch
    return kanban_db_dispatch

_CORRUPT_DB_MARKERS = ("file is not a database", "database disk image is malformed")
# _DispatcherSettings fields that are loop state, not ``dispatch_once`` kwargs.
_NOT_DISPATCH_KWARGS = frozenset({"interval", "configured_caps"})


@dataclass
class _DispatcherSettings:
    """``kanban.*`` dispatch settings, read at boot. The three concurrency caps
    (``max_in_progress``, ``max_in_progress_per_profile``, ``max_in_progress_by_profile``) are
    re-read before every tick (:meth:`_KanbanDispatcher.refresh_caps`); the rest need a restart."""

    interval: float
    max_spawn: Any
    max_in_progress: Optional[int]
    failure_limit: int
    stale_timeout_seconds: int
    reconcile_orphans: bool
    default_assignee: Optional[str]
    max_in_progress_per_profile: Optional[int]
    max_in_progress_by_profile: dict[str, int] = field(default_factory=dict)
    fast_lane: Optional[FastLaneSettings] = None  # None = no fast lane
    disk_guard: Optional[DiskGuardSettings] = None  # None = kanban.disk_guard.enabled is false
    # The caps as configured (total unset = memory-derived default): the hot-reload baseline.
    configured_caps: KanbanCaps = field(default_factory=KanbanCaps)


def _boot_caps(kanban_cfg: dict) -> KanbanCaps:
    """Caps at boot. A file that fails the live-change rules (say ``max_in_progress: 40``) still
    boots on the old lenient parse, with a warning, so an upgrade never changes a running fleet's
    concurrency; per-lane overrides apply only when the whole set validates."""
    caps, errors = parse_caps(kanban_cfg)
    if caps is not None:
        return caps
    logger.warning("kanban dispatcher: caps in config.yaml fail validation (%s); booting with the "
                   "plain integer values and no per-lane overrides", "; ".join(errors))
    return KanbanCaps(total=_positive_int_setting(kanban_cfg, "max_in_progress"),
                      per_profile=_positive_int_setting(kanban_cfg, "max_in_progress_per_profile"))


def _resolve_dispatcher_settings(kanban_cfg: dict, kb: Any) -> _DispatcherSettings:
    """Parse and log the dispatcher settings in their established order."""
    try:
        interval = float(kanban_cfg.get("dispatch_interval_seconds", 60) or 60)
    except (ValueError, TypeError):
        logger.warning("kanban dispatcher: invalid dispatch_interval_seconds=%r, using default 60",
                       kanban_cfg.get("dispatch_interval_seconds"))
        interval = 60.0
    interval = max(interval, 1.0)  # sanity floor — tighter than this is a footgun

    max_spawn = kanban_cfg.get("max_spawn")
    if max_spawn is not None:
        logger.info("kanban dispatcher: max_spawn=%s", max_spawn)

    # Cap simultaneously running tasks so slow workers don't pile up and time
    # out. Explicit config wins; otherwise a memory-derived default (unbounded
    # fan-out swap-thrashes small hosts), or None where total memory can't be read.
    caps = _boot_caps(kanban_cfg)
    logger.info("kanban dispatcher: caps %s (total/per-profile; edits apply live on the next tick)", caps.label())
    max_in_progress = caps.total
    effective_max_in_progress = _kbd().resolve_max_in_progress(max_in_progress)
    if max_in_progress is None and effective_max_in_progress is not None:
        logger.info(
            "kanban dispatcher: kanban.max_in_progress unset; using "
            "memory-derived default max_in_progress=%d "
            "(set kanban.max_in_progress in config.yaml to override)",
            effective_max_in_progress,
        )

    raw_failure_limit = kanban_cfg.get("failure_limit", kb.DEFAULT_FAILURE_LIMIT)
    try:
        failure_limit = int(raw_failure_limit)
    except (TypeError, ValueError):
        logger.warning("kanban dispatcher: invalid kanban.failure_limit=%r; using default %d",
                       raw_failure_limit, kb.DEFAULT_FAILURE_LIMIT)
        failure_limit = kb.DEFAULT_FAILURE_LIMIT
    if failure_limit < 1:
        logger.warning("kanban dispatcher: kanban.failure_limit=%r is below 1; using default %d",
                       raw_failure_limit, kb.DEFAULT_FAILURE_LIMIT)
        failure_limit = kb.DEFAULT_FAILURE_LIMIT

    # 0 disables stale detection.
    raw_stale = kanban_cfg.get("dispatch_stale_timeout_seconds", 0)
    try:
        stale_timeout_seconds = int(raw_stale or 0)
    except (TypeError, ValueError):
        logger.warning("kanban dispatcher: invalid kanban.dispatch_stale_timeout_seconds=%r; "
                       "disabling stale detection", raw_stale)
        stale_timeout_seconds = 0

    # Fallback profile for tasks created without an assignee (e.g. via the
    # dashboard). Empty (the schema default) keeps skipping them.
    # When set, the dispatcher applies it to unassigned ready tasks instead of skipping them indefinitely
    # (#27145). Empty string (the schema default) means "no fallback, keep skipping" — backward-compatible
    # with existing installs.
    default_assignee = (kanban_cfg.get("default_assignee") or "").strip() or None
    if default_assignee:
        logger.info("kanban dispatcher: default_assignee=%r (unassigned ready tasks "
                    "will route to this profile)", default_assignee)

    # Cards made by these creators (e.g. email reply drafts) spawn past the caps.
    from hermes_cli.kanban_db_dispatch_caps import parse_fast_lane
    fast_lane = parse_fast_lane(kanban_cfg.get("fast_lane"))
    if fast_lane is not None:
        logger.info("kanban dispatcher: fast_lane created_by=%s max_running=%d approved_sends=%d urgent=%d support=%d",
                    list(fast_lane.created_by), fast_lane.max_running, fast_lane.approved_sends, fast_lane.urgent,
                    fast_lane.support.max_running if fast_lane.support else 0)

    # Holds spawns while the disk is nearly full; on unless kanban.disk_guard.enabled is false.
    from hermes_cli.kanban_disk_guard import parse_disk_guard
    disk_guard = parse_disk_guard(kanban_cfg.get("disk_guard"))
    if disk_guard is not None:
        logger.info("kanban dispatcher: disk_guard heavy<%sGB all<%sGB margin=%sGB",
                    disk_guard.heavy_min_free_gb, disk_guard.all_min_free_gb, disk_guard.resume_margin_gb)

    return _DispatcherSettings(
        interval=interval,
        max_spawn=max_spawn,
        max_in_progress=effective_max_in_progress,
        failure_limit=failure_limit,
        stale_timeout_seconds=stale_timeout_seconds,
        # Requeue 'running' cards with broken claim bookkeeping (zombie-card
        # reconciliation); false keeps orphans frozen for manual forensics.
        reconcile_orphans=bool(kanban_cfg.get("reconcile_orphans", True)),
        default_assignee=default_assignee,
        # Per-profile concurrency cap: no single profile's local model / API
        # quota / browser pool gets overwhelmed by a fan-out.
        max_in_progress_per_profile=caps.per_profile,
        max_in_progress_by_profile=dict(caps.by_profile),
        fast_lane=fast_lane,
        disk_guard=disk_guard,
        configured_caps=caps,
    )


class _KanbanDispatcher:
    """Per-tick board work for the embedded dispatcher (runs in worker threads).

    Boards are enumerated every tick so a board created mid-run is picked up
    without a restart. Corrupt-looking board DBs are quarantined per
    fingerprint and retried after ``CORRUPT_BOARD_RETRY_AFTER_SECONDS``:
    transient WAL/open races can look like "malformed" for one tick.
    """

    CORRUPT_BOARD_RETRY_AFTER_SECONDS = 300

    def __init__(self, kb: Any, settings: _DispatcherSettings, *,
                 boot_kanban_cfg: Optional[dict] = None, config_path: Optional[Path] = None,
                 runner_stopping: Optional[Callable[[], bool]] = None) -> None:
        self.kb = kb
        self.settings = settings
        self.disabled_corrupt_boards: dict[str, tuple[tuple[str, int | None, int | None], float]] = {}
        # Live caps: the baseline is the boot config, so an unchanged file never logs or re-applies.
        self.caps_reloader = CapsReloader(settings.configured_caps, boot_kanban_cfg or {})
        self.cpu_guard = CpuGuard()
        self.cpu_config = (boot_kanban_cfg or {}).get("cpu_guard")
        self.cpu_tick: CpuTick | None = None
        # The config.yaml this dispatcher reads, recorded so `hermes kanban caps set` can refuse
        # to edit a different profile's file (a write the dispatcher would never see).
        self.config_path = config_path
        # Reads the runner live: True once a restart or stop is requested. A draining gateway admits
        # no worker, so no card may be claimed from then on (``stopping``); None = never stops.
        self._runner_stopping = runner_stopping
        self._stop_logged = False
        self._stop_log_lock = threading.Lock()

    def stopping(self) -> bool:
        """True once the gateway is restarting or stopping; logs that once per dispatcher.

        Callable from any tick thread: it is the ``claims_stopped`` every dispatch lane reads
        before a claim, and the check before each board and each auto-decompose card.
        """
        if self._runner_stopping is None or not self._runner_stopping():
            return False
        with self._stop_log_lock:
            first, self._stop_logged = not self._stop_logged, True
        if first:
            logger.info("kanban dispatcher: gateway restarting or stopping; claiming no more cards")
        return True

    def record_live_caps(self) -> None:
        write_live_caps(self.settings.configured_caps, effective_total=self.settings.max_in_progress,
                        config_path=self.config_path)

    def refresh_caps(self, kanban_cfg: Optional[dict]) -> bool:
        """Apply cap edits from *kanban_cfg* (the live ``kanban`` section) before a tick.

        Returns True when the caps changed. Only future spawns see the new values: running workers
        are never reclaimed, so lowering a cap just holds new spawns until the count drops below it.
        """
        self.cpu_config = (kanban_cfg or {}).get("cpu_guard")
        caps = self.caps_reloader.poll(kanban_cfg)
        if caps is None:
            return False
        self.settings.configured_caps = caps
        self.settings.max_in_progress = _kbd().resolve_max_in_progress(caps.total)
        self.settings.max_in_progress_per_profile = caps.per_profile
        self.settings.max_in_progress_by_profile = dict(caps.by_profile)
        self.record_live_caps()
        return True

    def _board_slugs(self) -> list:
        return _board_slugs(self.kb)

    def board_db_fingerprint(self, slug: str) -> tuple[str, int | None, int | None]:
        from hermes_cli import kanban_db as _kb
        with _kb.pin_first_board_resolution():
            path = self.kb.kanban_db_path(slug)
        try:
            resolved = str(path.expanduser().resolve())
        except Exception:
            resolved = str(path)
        try:
            stat = path.stat()
        except OSError:
            return (resolved, None, None)
        return (resolved, stat.st_mtime_ns, stat.st_size)

    def is_corrupt_board_db_error(self, exc: Exception) -> bool:
        if isinstance(exc, _kbc().KanbanDbCorruptError):
            return True
        return isinstance(exc, sqlite3.DatabaseError) and any(m in str(exc).lower() for m in _CORRUPT_DB_MARKERS)

    def _quarantine_lifted(self, slug: str, fingerprint: tuple) -> bool:
        """Return False while *slug* stays quarantined; lift (and log) otherwise."""
        disabled_entry = self.disabled_corrupt_boards.get(slug)
        if disabled_entry is None:
            return True
        disabled_fingerprint, disabled_at = disabled_entry
        age = time.monotonic() - disabled_at
        if disabled_fingerprint == fingerprint and age < self.CORRUPT_BOARD_RETRY_AFTER_SECONDS:
            return False
        if disabled_fingerprint == fingerprint:
            logger.info("kanban dispatcher: board %s database fingerprint unchanged "
                        "after %.0fs quarantine; retrying dispatch", slug, age)
        else:
            logger.info("kanban dispatcher: board %s database changed; retrying dispatch", slug)
        self.disabled_corrupt_boards.pop(slug, None)
        return True

    def tick_once_for_board(self, slug: str) -> Optional[object]:
        """Run one dispatch_once for a specific board.

        The per-board DB is opened explicitly so boards never share a
        connection or claim across each other.
        """
        conn = None
        fingerprint = self.board_db_fingerprint(slug)
        if not self._quarantine_lifted(slug, fingerprint):
            return None
        # fields(), not asdict(): asdict() would turn the nested fast_lane settings into a dict.
        kwargs = {f.name: getattr(self.settings, f.name) for f in fields(self.settings)
                  if f.name not in _NOT_DISPATCH_KWARGS}
        try:
            # No explicit init_db(): connect() runs the migration once per
            # process (see the matching note in the notifier collector).
            # Pin-first: the tick is machine flow — on a box whose env pins
            # HERMES_KANBAN_DB every enumerated slug must resolve to the pinned
            # file, or the dispatcher reads per-slug DBs nobody writes.
            from hermes_cli import kanban_db as _kb
            if self._runner_stopping is not None:
                kwargs["claims_stopped"] = self.stopping
            with _kb.pin_first_board_resolution():
                conn = _kbc().connect(board=slug)
                return _kbd().dispatch_once(conn, board=slug, cpu_tick=self.cpu_tick, **kwargs)
        except Exception as exc:
            if self.is_corrupt_board_db_error(exc):
                self.disabled_corrupt_boards[slug] = (fingerprint, time.monotonic())
                logger.error(
                    "kanban dispatcher: board %s database %s is not a valid "
                    "SQLite database; pausing dispatch for this board until "
                    "the file changes, the gateway restarts, or the "
                    "quarantine timer expires. Move or restore the file, "
                    "then run `hermes kanban init` if you need a fresh board.",
                    slug, fingerprint[0],
                )
                return None
            logger.exception("kanban dispatcher: tick failed on board %s", slug)
            return None
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()

    def tick_once(self) -> list[tuple[str, Optional[object]]]:
        """Run one dispatch_once per board. Returns (slug, result) pairs."""
        results: list[tuple[str, Optional[object]]] = []
        now = monotonic()
        self.cpu_tick = self.cpu_guard.begin(self.cpu_config, now, logger)
        for slug in self._board_slugs():
            if self.stopping():
                break
            results.append((slug, self.tick_once_for_board(slug)))
        self.cpu_guard.finish(self.cpu_tick, now, logger)
        self.cpu_tick = None
        return results

    def ready_nonempty(self) -> bool:
        """Is there a ready+assigned+unclaimed task on ANY board the dispatcher would spawn for?

        Control-plane lanes (e.g. ``orion-cc``) are pulled by terminals via
        ``claim_task`` and never spawnable — a queue full of those is
        "correctly idle", not "stuck". The review column is probed only when
        review dispatch is on (same gate as the dispatcher): a task waiting
        for a human reviewer is idle, not stuck.
        """
        kbd = _kbd()
        _review_probe = kbd.review_dispatch_enabled()
        from hermes_cli import kanban_db as _kb
        with _kb.pin_first_board_resolution():
            for slug in self._board_slugs():
                conn = None
                try:
                    conn = _kbc().connect(board=slug)
                    if kbd.has_spawnable_ready(conn) or (_review_probe and kbd.has_spawnable_review(conn)):
                        return True
                except Exception:
                    continue
                finally:
                    if conn is not None:
                        with contextlib.suppress(Exception):
                            conn.close()
        return False

    def auto_decompose_tick(self, auto_decompose_per_tick: int) -> int:
        """Auto-decompose up to N triage tasks across all boards into ready workgraphs.

        Runs before dispatch fans out; the per-tick cap keeps a bulk triage
        load from burst-spending the aux LLM. Returns the number decomposed.
        """
        try:
            from hermes_cli import kanban_decompose as _decomp
        except Exception as exc:  # pragma: no cover
            logger.warning("kanban auto-decompose: import failed (%s); skipping", exc)
            return 0
        attempted = 0
        successes = 0
        from hermes_cli import kanban_db as _kb
        from hermes_cli import kanban_pause as _pause
        with _default_profile_secret_scope(), _kb.pin_first_board_resolution():
            for slug in self._board_slugs():
                if attempted >= auto_decompose_per_tick or self.stopping():
                    break
                # Pin the board via env for the call: the decomposer connects
                # with no board kwarg (same pattern as the dashboard specify endpoint).
                prev_env = os.environ.get("HERMES_KANBAN_BOARD")
                try:
                    os.environ["HERMES_KANBAN_BOARD"] = slug
                    try:
                        # Decomposing creates and launches cards: held with the board. Read in here, so a board that
                        # cannot be read costs only itself this step, never the other boards their tick.
                        triage_ids = [] if _pause.paused(slug) else _decomp.list_triage_ids()
                    except Exception as exc:
                        logger.debug("kanban auto-decompose: cannot read board %s (%s)", slug, exc)
                        triage_ids = []
                    for tid in triage_ids:
                        if attempted >= auto_decompose_per_tick or self.stopping():
                            break
                        attempted += 1
                        successes += self._decompose_one(_decomp, slug, tid)
                finally:
                    if prev_env is None:
                        os.environ.pop("HERMES_KANBAN_BOARD", None)
                    else:
                        os.environ["HERMES_KANBAN_BOARD"] = prev_env
        return successes

    @staticmethod
    def _decompose_one(_decomp: Any, slug: str, tid: str) -> int:
        """Decompose one triage task; returns 1 on success, 0 otherwise."""
        try:
            outcome = _decomp.decompose_task(tid, author="auto-decomposer")
        except Exception:
            logger.exception("kanban auto-decompose: decompose_task crashed on %s", tid)
            return 0
        if not outcome.ok:
            # Common no-op reasons (no aux client) must not spam logs every tick.
            logger.debug("kanban auto-decompose [%s]: %s skipped: %s", slug, tid, outcome.reason)
            return 0
        if outcome.fanout and outcome.child_ids:
            logger.info("kanban auto-decompose [%s]: %s → %d children", slug, tid, len(outcome.child_ids))
        else:
            logger.info("kanban auto-decompose [%s]: %s → single task (no fanout)", slug, tid)
        return 1


@contextlib.contextmanager
def _default_profile_secret_scope():
    """Install the gateway launch profile's secret scope while multiplexing is on.

    The tick runs via ``_to_thread_process_service`` in a fresh context, so no
    per-turn scope exists and ``get_secret`` fails closed. The decomposer's aux
    LLM reads ``auxiliary.*`` from ``get_hermes_home()``, so its credentials come
    from that same home. No-op for single-profile gateways.
    """
    from agent.secret_scope import is_multiplex_active, reset_secret_scope, set_secret_scope
    from hermes_constants import get_hermes_home
    from tui_gateway.launch_profile_policy import owner_secret_scope

    if not is_multiplex_active():
        yield
        return
    token = set_secret_scope(owner_secret_scope(Path(get_hermes_home())), profile_home=str(get_hermes_home()))
    try:
        yield
    finally:
        reset_secret_scope(token)


def _log_spawn_results(results: Optional[list]) -> bool:
    """Log per-board spawn summaries; returns whether any board spawned."""
    any_spawned = False
    for slug, res in (results or []):
        if res is not None and getattr(res, "spawned", None):
            any_spawned = True
            # Quiet by default: an idle gateway stays silent.
            logger.info(
                "kanban dispatcher [%s]: spawned=%d reclaimed=%d "
                "crashed=%d timed_out=%d promoted=%d auto_blocked=%d fast_lane=%d",
                slug, len(res.spawned), res.reclaimed,
                len(res.crashed) if hasattr(res.crashed, "__len__") else 0,
                len(res.timed_out) if hasattr(res.timed_out, "__len__") else 0,
                res.promoted,
                len(res.auto_blocked) if hasattr(res.auto_blocked, "__len__") else 0,
                len(getattr(res, "fast_lane_spawned", None) or ()),
            )
    return any_spawned
