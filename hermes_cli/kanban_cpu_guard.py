"""Nonblocking host CPU samples and one routine allowance per gateway sweep."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass


@dataclass(frozen=True)
class CpuPolicy:
    """Idle percentages and the running count below which progress wins."""

    hold_below_idle_pct: float
    ease_below_idle_pct: float
    window_minutes: int
    min_running: int

    def valid(self) -> bool:
        hold, ease = self.hold_below_idle_pct, self.ease_below_idle_pct
        return (type(hold) in (float, int) and type(ease) in (float, int) and 0 <= hold < ease <= 100
                and type(self.window_minutes) is int and self.window_minutes >= 1
                and type(self.min_running) is int and self.min_running >= 0)


@dataclass
class CpuTick:
    """Only created under pressure. Boards run serially and spend the same slot."""

    policy: CpuPolicy
    idle: float
    spent: bool = False
    running: int = 0
    held: int = 0
    remote: int = 0

    def allowance(self, running: int) -> int:
        """Never let a busy non-Hermes process strand an almost idle board."""
        self.running = running
        return int(not self.spent and (running < self.policy.min_running or self.idle >= self.policy.hold_below_idle_pct))


class CpuGuard:
    """Owned by the gateway dispatcher, not by individual board connections."""

    def __init__(self):
        self.history: deque[tuple[float, float, float]] = deque()
        self.warned = False
        self.since: float | None = None

    def _idle(self, now: float, window: int) -> float | None:
        try:
            import psutil
            times = psutil.cpu_times()
            # Linux includes guest counters in user/nice already.
            total = sum(times) - getattr(times, 'guest', 0) - getattr(times, 'guest_nice', 0)
            idle = times.idle
        except Exception:  # health: allow BLE001 -- platform counter failures must not stop dispatch
            return None
        samples = self.history
        if samples and now - samples[-1][0] > window:
            samples.clear()  # No recent baseline after a long pause or read outage.
        samples.append((now, total, idle))
        # Keep the last sample at or before the cutoff (ticks need not be evenly spaced).
        while len(samples) > 1 and now - samples[1][0] >= window:
            samples.popleft()
        start, base, base_idle = samples[0]
        if now - start < 60 or total <= base or not 0 <= idle - base_idle <= total - base:
            return None
        return 100 * (idle - base_idle) / (total - base)

    def begin(self, raw, now: float, logger) -> CpuTick | None:
        """Read the current policy every sweep; malformed edits disable rather than stall."""
        try:
            policy = CpuPolicy(**raw) if raw is not None else None
        except TypeError:
            policy = None
        invalid = raw is not None and (policy is None or not policy.valid())
        if invalid and not self.warned:
            logger.warning('kanban dispatcher: invalid kanban.cpu_guard; CPU guard disabled')
        self.warned = invalid
        if invalid or policy is None:
            self.history.clear()
            return None
        idle = self._idle(now, policy.window_minutes * 60)
        return CpuTick(policy, idle) if idle is not None and idle < policy.ease_below_idle_pct else None

    def finish(self, tick: CpuTick | None, now: float, logger) -> None:
        """Report once across boards; a quiet queue alone does not mean pressure lifted."""
        if tick is None:
            if self.since is not None:
                logger.info('kanban dispatcher: CPU hold ended after %.0fs', now - self.since)
                self.since = None
        elif tick.held or tick.remote:
            if self.since is None:
                self.since = now
            logger.info('kanban dispatcher: CPU idle=%.2f%% hold<%g%% ease<%g%% running=%d held=%d remote=%d',
                        tick.idle, tick.policy.hold_below_idle_pct, tick.policy.ease_below_idle_pct,
                        tick.running, tick.held, tick.remote)
