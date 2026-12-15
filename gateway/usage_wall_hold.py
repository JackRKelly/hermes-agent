"""Hold chat messages that hit a provider USAGE WALL and answer them when a login frees up.

A usage wall ("You've hit your 5-hour limit, resets 3:10pm") is not a transient throttle: every
retry fails until the window lifts or the credential pool rotates to a login with allowance left.
Before this module each message sent during an outage got the raw failure copy back, and the user
had to resend every one. Now the chat is told ONCE, the messages are held in order, and a replay
loop re-runs them as ordinary turns once a retry succeeds (or gives up after ``GIVE_UP_SECONDS``).

Scope: human chat turns on the gateway only. Kanban card runs and cron never reach this path (they
requeue on exit 75). Held messages live in memory: a gateway restart during an outage drops them
(persisting them would mean a second durable queue next to the session authority's FIFO).

The runner talks to this module through three seams only: :func:`on_turn_failed` (a finished
failed turn), :func:`intercept` (a new message while a hold is open) and :func:`turn_ended`.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import wraps
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger("gateway.run")

# The wall sentence the provider sends; the transient "exceed your account's rate limit" throttle
# never contains it, so a throttle alone is never held.
_WALL_RE = re.compile(r"you['’]ve hit your [^.\n]{1,60}? limit", re.IGNORECASE)
_WALL_REASONS = frozenset({"rate_limit", "upstream_rate_limit"})
# "resets 3:10pm (America/Chicago)": a clock time with an optional IANA zone, which
# ``parse_reset_at`` (dates, epochs, Retry-After) does not read.
_CLOCK_RE = re.compile(
    r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)(?:\s*\(([A-Za-z_]+(?:/[A-Za-z_+\-0-9]+)*)\))?",
    re.IGNORECASE,
)

RETRY_INTERVAL_SECONDS = 300
# The pool may rotate to another login before the parsed reset; the reset itself gets a margin so
# the provider's own clock has surely passed it.
RESET_MARGIN_SECONDS = 30
GIVE_UP_SECONDS = 24 * 3600
# A replayed turn is a full agent turn; this only stops a wedged one from pinning the loop forever.
REPLAY_TURN_TIMEOUT_SECONDS = 3600
_ADAPTER_IDLE_WAIT_SECONDS = 60

# Chat name per provider label: people say "Claude", the catalog label is "Anthropic".
_CHAT_NAMES = {"Anthropic": "Claude"}
_ZONE_ABBREVIATIONS = {
    "CST": "CT", "CDT": "CT", "EST": "ET", "EDT": "ET", "MST": "MT", "MDT": "MT", "PST": "PT", "PDT": "PT",
}


def is_usage_wall(result: Any) -> bool:
    """True when a finished turn ended on a provider usage wall (not a transient throttle)."""
    if not isinstance(result, dict) or result.get("failure_reason") not in _WALL_REASONS:
        return False
    return bool(_WALL_RE.search(f"{result.get('error') or ''}\n{result.get('final_response') or ''}"))


def _clock_epoch(text: str, now: float, tz: Any) -> Optional[float]:
    """Next occurrence of a "resets 3:10pm (Zone)" clock time, in the zone the provider named."""
    m = _CLOCK_RE.search(text)
    if not m:
        return None
    zone = tz
    if m.group(4):
        try:
            from zoneinfo import ZoneInfo
            zone = ZoneInfo(m.group(4))
        except (KeyError, ValueError):  # unknown zone name (ZoneInfoNotFoundError is a KeyError): use the session's
            zone = tz
    hour = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "pm" else 0)
    if hour > 23 or int(m.group(2) or 0) > 59:
        return None
    local_now = datetime.fromtimestamp(now, zone)
    target = local_now.replace(hour=hour, minute=int(m.group(2) or 0), second=0, microsecond=0)
    if target <= local_now:
        target += timedelta(days=1)
    return target.timestamp()


def reset_epoch(result: dict, now: float, tz: Any = None) -> Optional[float]:
    """Epoch the wall lifts: the loop's own stamp, else ``parse_reset_at`` on the provider text,
    else a bare clock time; ``None`` when the text names none."""
    stamped = result.get("failure_resets_at")
    if isinstance(stamped, (int, float)) and stamped > now:
        return float(stamped)
    from hermes_cli.kanban_db_provider_breaker import parse_reset_at

    text = f"{result.get('error') or ''}\n{result.get('final_response') or ''}"
    parsed = parse_reset_at(text, int(now))
    if parsed is not None and parsed > now:
        return float(parsed)
    return _clock_epoch(text, now, tz)


def _chat_name(provider: Any) -> str:
    from agent.turn_failure_copy import provider_label_for

    label = provider_label_for(provider)
    return _CHAT_NAMES.get(label, label)


def held_reply(provider: Any, resets_at: Optional[float], now: float, tz: Any = None) -> str:
    """The one line the chat gets for the first wall of an outage."""
    label = _chat_name(provider)
    tail = "I'll answer this as soon as a login frees up."
    if resets_at is None:
        return f"Out of {label} for now. {tail}"
    local = datetime.fromtimestamp(resets_at, tz)
    clock = f"{local.hour % 12 or 12}:{local.minute:02d}{'am' if local.hour < 12 else 'pm'}".replace(":00", "")
    zone = _ZONE_ABBREVIATIONS.get(local.strftime("%Z"), local.strftime("%Z"))
    day = "" if local.date() == datetime.fromtimestamp(now, tz).date() else local.strftime("%a ")
    return f"Out of {label} until about {day}{clock} {zone}. {tail}".replace("  ", " ")


def gave_up_reply(count: int, provider: Any, *, expired: bool) -> str:
    """Only a full outage window warrants the 24-hour notice."""
    if not expired:
        what = "your held message" if count == 1 else f"your {count} held messages"
        return f"I couldn't confirm replies to {what}. Please check before resending."
    what = "your held message was" if count == 1 else f"your {count} held messages were"
    return f"Still out of {_chat_name(provider)} after 24 hours, so {what} not run. Send again when you're ready."


@dataclass
class HeldSession:
    """One chat session's open outage: its held messages (oldest first) and replay state."""

    first_wall_at: float
    resets_at: Optional[float]
    provider: Any
    events: list[Any] = field(default_factory=list)
    # The message_id of the replay turn in flight (None between attempts). A replay is told apart
    # from a new message, and its own end/outcome from any other turn's on the same session, by
    # this id alone: native admission accepts no extra metadata, and the walled row keeps its
    # original id in the dedup ledger, so every attempt carries a fresh one.
    replay_id: Optional[str] = None
    rewalled: bool = False
    completed: bool = False  # returning from admission alone is not a completed turn
    turn_done: asyncio.Event = field(default_factory=asyncio.Event)
    task: Optional[asyncio.Task] = None


def _clean_copy(event: Any) -> Any:
    """A fresh event with only the platform-visible fields: the held one may be a queue-restored
    copy carrying execution bookkeeping (turn-marker hand-off, claimed owner) that must not leak
    into a second admission."""
    return dataclasses.replace(event)


class UsageWallHolds:
    """Per-runner registry of open outages keyed by session key, plus the replay loop.

    ``clock`` and ``sleep`` are injected so tests drive time without waiting."""

    def __init__(
        self, clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self._held: dict[str, HeldSession] = {}
        # Before auth there may be no canonical session key. Match only a live server-issued id.
        self.in_flight: dict[str, HeldSession] = {}
        self._clock = clock
        self._sleep = sleep

    def get(self, key: str) -> Optional[HeldSession]:
        return self._held.get(key)

    def open(self, runner: Any, key: str, event: Any, resets_at: Optional[float], provider: Any) -> None:
        """Start an outage for ``key`` holding ``event`` and start its replay loop."""
        st = HeldSession(first_wall_at=self._clock(), resets_at=resets_at, provider=provider, events=[_clean_copy(event)])
        self._held[key] = st
        st.task = asyncio.get_running_loop().create_task(self._replay_loop(runner, key, st))

    def _next_delay(self, st: HeldSession) -> float:
        """Seconds to the next attempt: every 5 minutes, and once at reset + margin."""
        delay = float(RETRY_INTERVAL_SECONDS)
        if st.resets_at is not None:
            until_reset = st.resets_at + RESET_MARGIN_SECONDS - self._clock()
            if 0 < until_reset < delay:
                delay = until_reset
        return delay

    async def _replay_loop(self, runner: Any, key: str, st: HeldSession) -> None:
        # create_task inherits the failed FIFO execution. Keep profile scope, but never
        # reuse its admission privilege or write results into its capture dictionary.
        from gateway.session_ingress import executing_admission
        from gateway.session_results import execution_result

        executing_admission.set(False)
        execution_result.set(None)
        expired = False
        try:
            while True:
                await self._sleep(self._next_delay(st))
                if self._clock() - st.first_wall_at >= GIVE_UP_SECONDS:
                    expired = True
                    break
                if await self._attempt(runner, key, st):
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            # Never a silent drop: a wedged or crashed replay ends the outage with the give-up line.
            logger.exception("usage-wall replay for %s failed; giving up on %d held message(s)", key, len(st.events))
        finally:
            # Close intake before awaiting the notice, or an arrival during send is lost.
            if self._held.get(key) is st:
                del self._held[key]
        try:
            await self._give_up(runner, st, expired=expired)
        except Exception:
            logger.exception("usage-wall give-up reply for %s failed", key)

    async def _attempt(self, runner: Any, key: str, st: HeldSession) -> bool:
        """Run held messages in order as normal turns. True once all ran; False on a re-wall."""
        try:
            while st.events:
                head = st.events[0]
                adapter = runner._delivery_adapter_for(head.source)
                if adapter is None:
                    return False
                st.rewalled = False
                st.completed = False
                st.turn_done.clear()
                replay = _clean_copy(head)
                # A fresh identity: the walled attempt's id is already in the admission ledger (a
                # reused one dedups against it and never runs). It also lets ``intercept`` pass
                # exactly this message, as a held message coming back and not a new one.
                st.replay_id = replay.message_id = f"usage-wall-replay:{uuid.uuid4().hex}"
                self.in_flight[st.replay_id] = st
                try:
                    await adapter.handle_message(replay)
                    await asyncio.wait_for(st.turn_done.wait(), REPLAY_TURN_TIMEOUT_SECONDS)
                finally:
                    del self.in_flight[st.replay_id]
                if not st.completed:
                    raise RuntimeError("usage-wall replay exited without a completed turn")
                if st.rewalled:
                    return False
                st.events.pop(0)
                await self._wait_adapter_idle(adapter, key)
            return True
        finally:
            st.replay_id = None

    async def _wait_adapter_idle(self, adapter: Any, key: str) -> None:
        """The turn is done once its reply is delivered; the next held message must not land
        while the adapter still treats the session as busy (it would steer or interrupt)."""
        for _ in range(_ADAPTER_IDLE_WAIT_SECONDS * 5):
            if key not in (getattr(adapter, "_active_sessions", None) or ()):
                return
            await self._sleep(0.2)

    async def _give_up(self, runner: Any, st: HeldSession, *, expired: bool) -> None:
        if not st.events:
            return
        head = st.events[0]
        adapter = runner._delivery_adapter_for(head.source)
        if adapter is None:
            raise RuntimeError("no adapter for usage-wall give-up reply")
        result = await adapter.send(
            head.source.chat_id, gave_up_reply(len(st.events), st.provider, expired=expired),
            metadata=runner._thread_metadata_for_source(head.source, None),
        )
        if result is not None and not result.success:
            raise RuntimeError("adapter failed to deliver usage-wall give-up reply")


def holds_for(runner: Any) -> UsageWallHolds:
    """The runner's registry (created on first use; test runners are built partially)."""
    return runner.__dict__.setdefault("_usage_wall_holds", UsageWallHolds())


def on_turn_failed(runner: Any, agent_result: dict, event: Any, key: str, response: str) -> str:
    """Seam: a human turn finished failed. Returns the text to deliver: ``response`` untouched
    unless the turn ended on a usage wall, in which case the first wall of an outage gets the one
    held-message line and every later one gets ``""`` (silence)."""
    if event.internal or event.get_command() or not is_usage_wall(agent_result):
        return response
    holds = holds_for(runner)
    st = holds.get(key)
    if st is not None:
        if st.replay_id is not None and event.message_id == st.replay_id:
            st.rewalled = True  # still at the head of ``events``; the loop retries it later
        else:
            st.events.append(_clean_copy(event))
        return ""
    from hermes_time import get_timezone

    tz = get_timezone()
    resets_at = reset_epoch(agent_result, holds._clock(), tz)
    holds.open(runner, key, event, resets_at, agent_result.get("provider"))
    logger.info("usage wall on session %s: holding message, resets_at=%s", key, resets_at)
    return held_reply(agent_result.get("provider"), resets_at, holds._clock(), tz)


def intercept(runner: Any, event: Any, key: str) -> bool:
    """Seam: True when a new human message was taken into an open hold (it gets no reply).

    Only at admission: a turn the durable FIFO is executing was admitted before the wall and runs
    (and may re-wall, which holds it silently in :func:`on_turn_failed`)."""
    from gateway.session_ingress import executing_admission

    if event.internal or event.get_command() or executing_admission.get():
        return False
    st = holds_for(runner).get(key)
    if st is None or (st.replay_id is not None and event.message_id == st.replay_id):
        return False  # no outage, or the held message coming back through admission
    st.events.append(_clean_copy(event))
    return True


def signal_replay_exit(handler):
    """Wake even on refusal. Native admission awaits the nested FIFO execution, so
    a successful inner turn records completion before the outer handler returns."""
    @wraps(handler)
    async def wrapped(runner, event):
        holds = runner.__dict__.get("_usage_wall_holds")
        st = holds.in_flight.get(event.message_id) if holds and holds.in_flight else None
        try:
            return await handler(runner, event)
        finally:
            if st is not None and st.replay_id == event.message_id:
                st.turn_done.set()
    return wrapped


def turn_ended(runner: Any, key: str, event: Any) -> None:
    """Seam: a turn on ``key`` finished; wakes the replay loop only when it was the replayed one,
    never for an unrelated turn on the same session."""
    st = holds_for(runner).get(key)
    if st is not None and st.replay_id is not None and event.message_id == st.replay_id:
        st.completed = True
        st.turn_done.set()
