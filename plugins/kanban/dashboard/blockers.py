"""Read-only explanation of the active board's wait graph."""

import os
import re
import time
from collections import Counter, defaultdict, deque
from datetime import datetime
from typing import TypedDict
from urllib.parse import quote

from hermes_platform.host.facts import os_family

_DEFAULT_REPO = "cybership-io/v2"
_REPO = r"[\w.-]{1,100}/[\w.-]{1,100}"
# Short names card text uses for the repos on this board. An unknown `name#n`
# stays plain text instead of being guessed as the default repo.
_SHORT_REPOS = {
    "v2": _DEFAULT_REPO,
    "assistant": "JackRKelly/assistant",
    "hermes-agent": "JackRKelly/hermes-agent",
}
_PR = re.compile(
    rf"https?://github\.com/(?P<url_repo>{_REPO})/pull/(?P<url_num>\d+)\S*"
    rf"|(?<![\w./-])(?P<repo>{_REPO})#(?P<num>\d+)"
    rf"|(?<![\w./-])(?P<short>{'|'.join(map(re.escape, _SHORT_REPOS))})#(?P<short_num>\d+)"
    # Both `PR#n` and bare `#n` default to the main repo.
    r"|(?<![\w-])(?i:pr)?#(?P<bare_num>\d+)"
)
_CARD = re.compile(r"\bt_[a-zA-Z0-9]{8}\b")


class _CardBase(TypedDict):
    id: str
    title: str
    assignee: str
    status: str
    group: str
    reason: str
    links: list[dict[str, str]]


class BlockerCard(_CardBase, total=False):
    """One card as the dashboard JS reads it; layout keys come from `_layout`."""

    radius: int
    root: bool
    hold: dict  # who paused it, what ends it, and whether that may already have happened
    component: int
    layer: int
    order: int


def _pr(match):
    repo = (
        match["url_repo"]
        or match["repo"]
        or _SHORT_REPOS.get(match["short"])
        or _DEFAULT_REPO
    )
    number = match["url_num"] or match["num"] or match["short_num"] or match["bare_num"]
    label = ("" if repo == _DEFAULT_REPO else repo) + "#" + number
    return label, f"https://github.com/{repo}/pull/{number}"


def sanitize(text, titles=None):
    """Only substitute already cleaned titles; cyclic title references terminate here."""
    text = re.sub(r'\[[^\]]*(?:\]|$)|`|\b[\w.-]+=(?:"[^"]*"|\S*)', " ", text)
    text = re.sub(r"https?://mail\.google\.com/\S*", "email draft", text)
    text = re.sub(r"[\w.%+'-]{1,64}@[\w-]+(?:\.[\w-]+)+", "(email)", text)
    text = _PR.sub(lambda m: _pr(m)[0], text)
    text = re.sub(
        # The last branch drops 16-hex mail thread ids; the digit lookahead spares words.
        r"https?://\S+|(?:~|\$HOME|\.{1,2}|(?<![\w.-]))/\S+|[a-fA-F0-9]{40,}"
        r"|\b(?=[a-f]*\d)[a-f\d]{16}\b",
        " ",
        text,
    )
    text = _CARD.sub(lambda m: (titles or {}).get(m[0], ""), text)
    return " ".join(text.split()).strip(" ,;:·—-")


def _deadline(reason):
    match = re.search(r"SCHEDULED_UNTIL=([\dT:+.Z-]+)", reason)
    if match:
        try:
            return datetime.fromisoformat(match[1])
        except ValueError:
            return None


def _stuck(row, reason, until, now):
    if "[needs-attention" in reason:
        return "Needs attention"
    if row["status"] == "ready" and now - row["since"] > 7200:
        return "Ready for over two hours"
    if row["status"] == "scheduled" and until:
        try:
            if now - until.timestamp() > 3600:
                return "Re-check overdue by over an hour"
        except (ValueError, OverflowError, OSError):
            return None
    pid = re.search(r"WAKE_WHEN=exited:([1-9]\d{0,9})@", reason)
    # On Windows os.kill with zero can terminate a process. Only probe on POSIX.
    if pid and os_family() != "win32":
        try:
            os.kill(int(pid[1]), 0)
        except ProcessLookupError:
            return "The process has exited"
        except (PermissionError, OverflowError):
            return None


def _references(source, run):
    if "#" not in source and "github.com/" not in source and not run:
        return {}
    links = dict(_pr(m) for m in _PR.finditer(source))
    if run:
        repo = run[1] or _DEFAULT_REPO
        links["Run " + run[2]] = f"https://github.com/{repo}/actions/runs/{run[2]}"
    for repo, number in re.findall(
        rf"https://github.com/({_REPO})/actions/runs/(\d+)", source
    ):
        links["Run " + number] = f"https://github.com/{repo}/actions/runs/{number}"
    return links


def _gate(reason, pr):
    match = re.search(r"\[(?:awaiting-approval:|needs-jack:|decision)([\w-]*)", reason)
    if match:
        return {
            "merge": ("Merge PR " + pr).strip(),
            "send-email": "Send email",
            "send-message": "Send message",
            "user-task": "Do a task",
            "other": "Review request",
        }.get(match[1].replace("_", "-"), "Decision")


def _dependency(row, reason, parents, titles):
    wake = re.search(r"WAKE_WHEN=done:(t_\w+)", reason)
    if not (
        wake
        or "[captain:dependency]" in reason
        or row["block_kind"] == "dependency"
        or (row["status"] == "todo" and parents)
    ):
        return None
    keys = list(parents) + ([wake[1]] if wake else _CARD.findall(reason))
    names = dict.fromkeys(titles[k] for k in keys if k in titles)
    return "Waiting on " + (", ".join(names) or "another card")


def _classify(row, reason, parents, titles, pr, run, now):
    until = _deadline(reason)
    hold = re.search(r"\[hold:([\w-]+)", reason)
    captain = re.search(r"\[captain(?:-op)?:([\w-]+)", reason)
    # A stale last_failure_error alone (quota-wall requeues keep one at 0 failures)
    # must not hide a real wait.
    failure = (row["consecutive_failures"] or 0) > 0 and "Last attempt failed"
    if row["status"] == "blocked" and "[needs-attention" in reason:
        failure = "Needs attention"
    ci = "WAKE_WHEN=ci:" in reason
    # A release mentioned in the wake instructions isn't the triggering event.
    release = "WAKE_WHEN=done:" not in reason and re.search(
        r"WAKE_WHEN=merged:|release PR\b|release\b.*?(?:main|prod)",
        reason,
        re.IGNORECASE,
    )
    # The ordering matters: a timer is often just a backstop for an event.
    rules = [
        (
            "Crashed or stuck",
            failure,
        ),  # Explicit failures override waits.
        (
            "Waiting on Jack",
            row["status"] == "blocked" and _gate(reason, pr),
        ),  # Human tap.
        (
            "Waiting on CI",
            (ci or run)
            and (
                "Checks for " + pr
                if pr
                else "Run " + run[2]
                if run
                else "Checks pending"
            ),
        ),  # Workflow.
        (
            "Waiting on a merge or release",
            release and ("Waiting for " + (pr or "release")),
        ),  # Promotion.
        (
            "Migration order",
            re.search(r"migration[- ]order", reason, re.IGNORECASE)
            and "Waiting for earlier migrations",
        ),  # Before named holds.
        (
            "Holds",
            hold and "Held for " + hold[1].replace("-", " ").title(),
        ),  # Named owner.
        (
            "Holds",
            re.search(r"mobile[- ]freeze", reason, re.IGNORECASE) and "Mobile freeze",
        ),  # Untagged freeze.
        (
            "Waiting on another card",
            _dependency(row, reason, parents, titles),
        ),  # Explicit or linked.
        (
            "Crashed or stuck",
            _stuck(row, reason, until, now),
        ),  # Stale without a stronger explanation.
        (
            "Captain triage",
            captain and "Captain: " + captain[1].replace("-", " "),
        ),  # Operator queue.
        (
            "Timed re-check",
            until and "WAKE_WHEN=" not in reason and f"Re-check {until:%b} {until.day}",
        ),  # Date only.
        (
            "Ready to start",
            row["status"] == "ready" and "Ready to start",
        ),  # Fresh ready cards are not blocked, just queued.
        (
            "Other",
            sanitize(reason, titles)
            or {
                "triage": "Needs triage",
                "running": "In progress",
                "ready": "Ready to start",
            }.get(row["status"], "No recorded reason"),
        ),  # Keep unknowns visible.
    ]
    return next((group, line) for group, line in rules if line)


def _card(row, parents, titles, board, now) -> BlockerCard:
    reason = str(row["reason"] or "")
    run = re.search(rf"WAKE_WHEN=run:(?:({_REPO})/)?(\d+)", reason)
    links = _references(reason + " " + row["title"], run)
    pr = next((label for label in links if "#" in label), "")
    group, line = _classify(row, reason, parents, titles, pr, run, now)
    key = row["id"]
    if group == "Waiting on Jack" and re.search(r"\bitem=[\da-f]{16}\b", reason):
        # The hash is a binding, not the ID used by the Action Items inbox.
        links["Action Items"] = "/action-items?i=" + quote(
            f"{board}:{key}@{row['event_id']}"
        )
    return BlockerCard(
        id=key,
        title=(
            sanitize(row["title"], titles)
            if _CARD.search(row["title"])
            else titles[key]
        )
        or "Untitled card",
        assignee=sanitize(row["assignee"] or "") or "Unassigned",
        status=row["status"],
        group=group,
        reason=sanitize(line) or group,
        links=[dict(label=k, url=v) for k, v in links.items()],
    )


def _walk(start, adjacent):
    seen = {start}
    stack = [start]
    while stack:
        for key in adjacent(stack.pop()):
            if key not in seen:
                seen.add(key)
                stack.append(key)
    return seen


def _layout(cards, parents, children):
    components = []
    seen = set()
    for key, card in cards.items():
        # A running card isn't waiting, so it isn't counted (the walk still passes through it).
        radius = sum(
            cards[k]["status"] != "running" for k in _walk(key, children.__getitem__) if k != key
        )
        card.update(radius=radius, root=not parents[key] and radius > 0)
        if key not in seen and (parents[key] or children[key]):
            part = _walk(key, lambda k: parents[k] + children[k])
            seen.update(part)
            components.append(part)
    for index, part in enumerate(sorted(components, key=len, reverse=True)):
        # Longest path in a DAG. Break a cycle deterministically if no source remains.
        remaining = {k: len(parents[k]) for k in sorted(part)}
        queue = deque(k for k, n in remaining.items() if not n)
        layers = Counter()
        orders = Counter()
        while remaining:
            key = queue.popleft() if queue else next(iter(remaining))
            del remaining[key]
            layer = layers[key]
            cards[key].update(component=index, layer=layer, order=orders[layer])
            orders[layer] += 1
            for child in children[key]:
                if child in remaining:
                    layers[child] = max(layers[child], layer + 1)
                    remaining[child] -= 1
                    if not remaining[child]:
                        queue.append(child)


def read_blockers(conn, board):
    """Fetch all relevant event heads and edges in one snapshot, never per card."""
    rows = {
        r["id"]: r
        for r in conn.execute("""
        SELECT t.id,t.status,t.title,t.assignee,t.block_kind,t.consecutive_failures,
               e.id AS event_id,coalesce(e.created_at,t.created_at) AS since,
               CASE WHEN t.status IN ('blocked','scheduled') AND json_valid(e.payload)
                    THEN json_extract(e.payload,'$.reason') END AS reason
        FROM tasks t LEFT JOIN task_events e ON e.id=CASE WHEN t.status IN ('blocked','scheduled','ready') THEN (
            -- Walk idx_events_task backwards only to the current park, not through all past runs.
            SELECT id FROM task_events WHERE task_id=t.id AND
              (kind=t.status OR (t.status='ready' AND kind IN ('promoted','unblocked','reclaimed','changes_requested')))
            ORDER BY created_at DESC,id DESC LIMIT 1
        ) END
        WHERE t.status IN ('todo','scheduled','blocked','triage','ready','running')
    """)
    }
    waiting = {k for k, r in rows.items() if r["status"] != "running"}
    pairs = [
        (a, b)
        for a, b in conn.execute("SELECT parent_id,child_id FROM task_links")
        if a in rows and b in rows
    ]
    # Running cards that lead to a waiting card stay as context, however long the chain of
    # them, so a walk from a waiting card can pass through them to the cards beyond.
    behind = defaultdict(list)
    for a, b in pairs:
        behind[b].append(a)
    included = set(waiting)
    stack = list(waiting)
    while stack:
        for a in behind[stack.pop()]:
            if a not in included:
                included.add(a)
                stack.append(a)
    edges = []
    parents = defaultdict(list)
    children = defaultdict(list)
    for a, b in pairs:
        if a in included and b in included:
            edges.append((a, b))
            parents[b].append(a)
            children[a].append(b)
    titles = {k: sanitize(r["title"]) for k, r in rows.items()}
    now = time.time()
    cards = {
        k: _card(r, parents[k], titles, board, now)
        for k, r in rows.items()
        if k in included
    }
    _layout(cards, parents, children)
    # holds.py imports this module, so it is read here, not at the top.
    from plugins.kanban.dashboard import holds

    # Any card parked with a `[hold:...]` tag, wherever it is grouped, plus the Holds group.
    held = [
        (k, str(rows[k]["reason"] or ""), rows[k]["since"])
        for k, card in cards.items()
        if card["group"] == "Holds" or "[hold:" in str(rows[k]["reason"] or "")
    ]
    for key, hold in holds.read_holds(conn, held, titles, now).items():
        cards[key]["hold"] = hold
    return dict(cards=cards, edges=edges)
