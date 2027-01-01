"""Hold lines for the blocking page: who paused a card and what ends the pause.

Read-only. `read_holds` works from the board alone; `live_facts` adds the few
GitHub facts a hold can name (approved open PRs, merged PRs, PRs already on
`main`), behind at most two cached `gh api graphql` calls that fail to nothing.
"""

import json
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime

from plugins.kanban.dashboard.blockers import _CARD, _PR, _REPO, _deadline, _pr, sanitize

HOLD_TAG = re.compile(r"\[hold:([\w-]+)")

# People and queues whose hold reads "Paused by ..."; any other tag is an outside party.
_PAUSERS = {
    "jack": "Jack",
    "captain": "Captain",
    "main-captain": "Captain",
    "engineering": "Engineering",
}

_APPROVED = re.compile(
    r"approved open (?:\(?v2\)? )?PRs? (?:are|is) (\d{1,6}) or fewer", re.IGNORECASE
)
_MERGED_WAKE = re.compile(rf"WAKE_WHEN=merged:(?:(?P<repo>{_REPO})#|#)?(?P<num>\d{{1,9}})")
_UNTIL_MERGES = re.compile(
    rf"\buntil\s+(?P<ref>(?:{_REPO}|v2|assistant|hermes-agent)?#\d{{1,9}})\s+(?:is\s+|gets\s+)?merge[sd]?\b",
    re.IGNORECASE,
)
_DONE_WAKE = re.compile(r"WAKE_WHEN=done:(t_[a-zA-Z0-9]{8})\b")
# Any other machine-written wake kind (ci, readiness, run, exited, or one never seen before).
_OTHER_WAKE = re.compile(r"WAKE_WHEN=(?P<kind>[a-z][\w-]{0,30}):(?P<rest>\S*)")
_WAKE_LINES = {
    "readiness": "Starts again when its readiness check passes.",
    "run": "Starts again when a workflow run finishes.",
    "exited": "Starts again when a process exits.",
}
# The comment phrasings that state a hold's end (design rule 4).
_STATES_END = re.compile(
    r"\bend condition\s*[:\-\u2013\u2014]|\b(?:hold|wait|pause) ends when\b|\blifts? when\b",
    re.IGNORECASE,
)
# A reason sentence that says when the pause lifts (rule 5): a verb and a time word.
_END_VERB = re.compile(r"\b(?:wake|lifts?|lifted|resumes?|ends?|kept open)\b", re.IGNORECASE)
_END_WHEN = re.compile(r"\b(?:when|after|until|only)\b", re.IGNORECASE)
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z\u201c\"(\[])|;\s+|\n+")
_MET = re.compile(
    r"\b(?:is|are|was|were|has been|have been|now)\s+met\b|\bconditions?\s+met\b", re.IGNORECASE
)
# Anything before "met" that makes it a plan, a question or a negation, not a report.
_NOT_YET = re.compile(
    r"\b(?:not|no|never|once|if|when|until|unless|whether|before|yet)\b|n't", re.IGNORECASE
)
_ABOUT_END = re.compile(
    r"\b(?:conditions?|criteria|hold|wait|gate|lift|end)\b", re.IGNORECASE
)
_DONE_WORD = re.compile(r"\b(?:done|complete[sd]?|finish(?:es|ed)?)\b", re.IGNORECASE)
# A second half the board cannot see (a person's answer, another clause). A sentence with one
# never counts as "its cards are done" by card status alone: a false "may be ready" would send
# someone to start a card that must stay paused.
_SECOND_HALF = re.compile(
    r"\b(?:and|plus|also|both|then|but|jack|captain|approv\w*|answer\w*|says?|decid\w*|confirm\w*"
    r"|agrees?|sign(?:s|ed)?[- ]?off|review\w*|ok|okay|go)\b|&",
    re.IGNORECASE,
)

# A reason sentence that names what the card waits for (rule 6, after the date rule).
_WAITING = re.compile(r"\b(?:waiting for|waits for|waiting until)\b", re.IGNORECASE)
_RELEASE = re.compile(r"\breleases?\b", re.IGNORECASE)
_V2 = "cybership-io/v2"

_CLIP = 160
_NO_END = "This card doesn't say what ends the pause."
# A comment is read only this far, so a long report cannot slow the one comments query.
_COMMENT_CHARS = 4000
# One GraphQL call names at most this many PRs; extra ones lose their flag, never gain a false one.
_MAX_PRS = 25
_GH_TIMEOUT = 8
_CACHE_SECONDS = 60
_APPROVED_QUERY = "repo:cybership-io/v2 is:pr is:open review:approved"


@dataclass
class _End:
    """What ends one hold, before names and dates are filled in."""

    kind: str  # approved | merged | done | wake | sentence | date | none
    sentence: str = ""  # for a "wake" end: the wake kind (ci, readiness, ...)
    detail: str = ""  # for a "wake" end: what follows the kind
    prs: list[tuple[str, int]] = field(default_factory=list)
    # v2 PRs the end needs on main, not merely merged: merged to dev is not out yet.
    # Other repos named in the same sentence stay in `prs` under the merge rule.
    release_prs: list[tuple[str, int]] = field(default_factory=list)
    cards: list[str] = field(default_factory=list)  # cards whose completion ends the hold
    mentions: list[str] = field(default_factory=list)  # every card id the sentence names
    approved_max: int | None = None
    until: datetime | None = None


def _sentences(text):
    return [s.strip() for s in _SENTENCE.split(text) if s.strip()]


def _clip(text):
    if len(text) <= _CLIP:
        return text
    return text[:_CLIP].rsplit(" ", 1)[0].rstrip(" ,;:.-") + "…"


def _pr_key(match):
    """(repo, number) of one `_PR` match, via the label code the page already uses."""
    repo, number = _pr(match)[1].removeprefix("https://github.com/").split("/pull/")
    return repo, int(number)


def _named_prs(text):
    return list(dict.fromkeys(_pr_key(m) for m in _PR.finditer(text)))


def _stated(text):
    """Design rules 1 to 3: an end the text spells out in a fixed shape."""
    approved = _APPROVED.search(text)
    if approved:
        return _End("approved", approved_max=int(approved[1]))
    merged = _MERGED_WAKE.search(text)
    if merged:
        # A bare `merged:#N` means the main product repo, the only one hold tags name that way.
        repo = merged["repo"] or "cybership-io/v2"
        return _End("merged", prs=[(repo, int(merged["num"]))])
    until = _UNTIL_MERGES.search(text)
    if until:
        return _End("merged", prs=[_pr_key(_PR.search(until["ref"]))])
    done = _DONE_WAKE.search(text)
    if done:
        return _End("done", cards=[done[1]])
    wake = _OTHER_WAKE.search(text)
    if wake:
        # Named, never ready: the board cannot tell when a check, run or process has finished.
        return _End("wake", sentence=wake["kind"], detail=wake["rest"])


def _from_sentence(sentence):
    """An end the card states in its own words. Rules 1 to 3 still apply to it."""
    end = _stated(sentence)
    if end:
        return end
    mentions = _CARD.findall(sentence)
    # The leading [hold:jack] tag names who paused it, not a second condition.
    plain = re.sub(r"\[[^\]]*\]", " ", sentence)
    named = _named_prs(sentence)
    # A release end covers the main product repo only.
    release_prs = [p for p in named if p[0] == _V2] if _RELEASE.search(plain) else []
    # A PR only counts as the end when the sentence is about merging it. Beside a release PR,
    # one from another repo always counts: dropping it would flag the hold while it is open.
    prs = [p for p in named if p not in release_prs] if release_prs or "merg" in sentence.lower() else []
    if release_prs and re.search(r"#\d", _PR.sub(" ", sentence)):
        release_prs = prs = []  # it also names a PR whose repo is unknown: nothing to check
    cards = mentions if _DONE_WORD.search(plain) and not _SECOND_HALF.search(plain) else []
    return _End(
        "sentence",
        sentence=sentence,
        prs=prs,
        release_prs=release_prs,
        cards=cards,
        mentions=mentions,
    )


def _end_sentence(body):
    """The sentence in a comment that states the end, or None."""
    text = re.sub(r"[*`>]", "", body)
    match = _STATES_END.search(text)
    if not match:
        return None
    parts = _sentences(text[match.start() :])
    # "End condition:" alone on a line: the condition is the next line.
    sentence = " ".join(parts[:2]) if parts[0].endswith(":") else parts[0]
    return sentence[:1].upper() + sentence[1:]


def _says_met(body):
    for sentence in _sentences(re.sub(r"[*`>]", "", body)):
        if not _ABOUT_END.search(sentence):
            continue
        for match in _MET.finditer(sentence):
            if not _NOT_YET.search(sentence[: match.start()]):
                return True
    return False


def _find_end(reason, fresh):
    """(end, met): `fresh` is the card's comments since its park, newest first."""
    end = _stated(reason)
    if end is None:
        for _, body in fresh:
            sentence = _end_sentence(body)
            if sentence:
                end = _from_sentence(sentence)
                break
    if end is None:
        sentence = next(
            (
                s
                for s in _sentences(reason)
                if _END_VERB.search(s) and _END_WHEN.search(s) and sanitize(s)
            ),
            None,
        )
        if sentence:
            end = _from_sentence(sentence)
    if end is None:
        until = _deadline(reason)
        waiting = next((s for s in _sentences(reason) if _WAITING.search(s) and sanitize(s)), None)
        if until:
            end = _End("date", until=until)
        elif waiting:
            end = _from_sentence(waiting)
        else:
            end = _End("none")
    # A newer end statement cancels an older "it is met".
    met = False
    for _, body in fresh:
        if _end_sentence(body):
            break
        if _says_met(body):
            met = True
            break
    return end, met


def _day(when):
    return f"{when:%b} {when.day}"


def _who(tag):
    if tag is None:
        return "On hold"
    if tag in _PAUSERS:
        return "Paused by " + _PAUSERS[tag]
    return "On hold, waiting for " + tag.replace("-", " ").replace("_", " ").title()


def _comments(conn, ids, since):
    """One query for every hold card: id -> [(created_at, body)], newest first."""
    found = {}
    for key, created, body in conn.execute(
        "SELECT task_id, created_at, substr(body, 1, ?) FROM task_comments"
        " WHERE task_id IN (SELECT value FROM json_each(?)) AND created_at > ?"
        " ORDER BY created_at DESC, id DESC",
        (_COMMENT_CHARS, json.dumps(ids), since),
    ):
        found.setdefault(key, []).append((created, body))
    return found


def _named_cards(conn, ids):
    if not ids:
        return {}
    return {
        r[0]: (sanitize(r[1]), r[2])
        for r in conn.execute(
            "SELECT id, title, status FROM tasks WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(ids)),),
        )
    }


def _text(end, titles):
    """The line a hold shows for its end."""
    if end.kind == "approved":
        return f"Starts again when {end.approved_max} or fewer approved PRs are open."
    if end.kind == "merged":
        return "Starts again when " + _pr_label(end.prs[0]) + " merges."
    if end.kind == "done":
        return f"Starts again when \u201c{titles.get(end.cards[0]) or 'another card'}\u201d is done."
    if end.kind == "sentence":
        # An id with no known title leaves "()" behind once sanitize drops it.
        shown = re.sub(r"\s+([.,;:!?])", r"\1", re.sub(r"\(\s*\)", "", sanitize(end.sentence, titles)))
        shown = " ".join(shown.split())
        return _clip(shown) if shown else _NO_END
    if end.kind == "wake":
        return _wake_text(end.sentence, end.detail)
    if end.kind == "date":
        return f"Next look: {_day(end.until)}."
    return _NO_END


def _wake_text(kind, detail):
    """The line for a `WAKE_WHEN=<kind>:` end; a kind this page does not know says so."""
    if kind == "ci":
        named = _named_prs(detail)
        if named:
            return f"Starts again when the tests for {_pr_label(named[0])} finish."
        return "Starts again when its automatic tests finish."
    return _WAKE_LINES.get(kind) or f"Waits for an event this page can't read ({kind})."


def _pr_label(key):
    repo, number = key
    return ("" if repo == "cybership-io/v2" else repo) + f"#{number}"


def _join(parts):
    """One name, "a and b", or "a, b and c"."""
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def _ready(end, met, titles, finished, now):
    """Why the end may already have come, from the board alone. None when it has not."""
    if end.cards and all(c in finished for c in end.cards):
        names = _join([f"\u201c{titles.get(c) or 'a card'}\u201d" for c in end.cards])
        return names + (" are done" if len(end.cards) > 1 else " is done")
    if end.kind == "date":
        try:
            late = now - end.until.timestamp() > 3600
        except (ValueError, OverflowError, OSError):
            late = False
        if late:
            return f"its date, {_day(end.until)}, has passed"
    if met:
        return "a note on the card says so"
    return None


def read_holds(conn, items, titles, now):
    """Hold lines for `items`, a list of (card_id, reason, parked_at), in two queries.

    Returns {card_id: {"who", "end", "ready"?, "need"?}}. `need` holds only what
    the live route may check on GitHub.
    """
    if not items:
        return {}
    comments = _comments(conn, [key for key, _, _ in items], min(since for _, _, since in items))
    parsed = {}
    for key, reason, since in items:
        fresh = [c for c in comments.get(key, ()) if c[0] > since]
        parsed[key] = _find_end(reason, fresh)
    wanted = {c for end, _ in parsed.values() for c in end.cards + end.mentions}
    names = _named_cards(conn, wanted)
    titles = {**titles, **{k: v[0] for k, v in names.items()}}
    finished = {k for k, v in names.items() if v[1] in ("done", "archived")}
    holds = {}
    for key, reason, _ in items:
        end, met = parsed[key]
        tag = HOLD_TAG.search(reason)
        hold = {"who": _who(tag[1] if tag else None), "end": _text(end, titles)}
        ready = _ready(end, met, titles, finished, now)
        if ready:
            hold["ready"] = ready
        need = {}
        if end.approved_max is not None:
            need["approved_max"] = end.approved_max
        if end.prs:
            need["prs"] = [f"{repo}#{number}" for repo, number in end.prs]
        if end.release_prs:
            need["release"] = [f"{repo}#{number}" for repo, number in end.release_prs]
        if need:
            hold["need"] = need
        holds[key] = hold
    return holds


# ---- live GitHub facts ----------------------------------------------------

_cache = {}
_cache_lock = threading.Lock()


def _query(approved, prs):
    decls = []
    fields = []
    if approved:
        fields.append(f'approved: search(type: ISSUE, query: "{_APPROVED_QUERY}") {{ issueCount }}')
    for i, _ in enumerate(prs):
        decls += [f"$o{i}: String!", f"$n{i}: String!", f"$p{i}: Int!"]
        fields.append(
            f"p{i}: repository(owner: $o{i}, name: $n{i}) "
            f"{{ pullRequest(number: $p{i}) {{ state mergedAt mergeCommit {{ oid }} }} }}"
        )
    head = f"query({', '.join(decls)}) " if decls else "query "
    return head + "{ " + " ".join(fields) + " }"


def _main_query(oids):
    """Is each merge commit on main? `aheadBy` 0 means main already has it."""
    decls = ["$o: String!", "$n: String!"] + [f"$h{i}: String!" for i, _ in enumerate(oids)]
    compares = " ".join(f"c{i}: compare(headRef: $h{i}) {{ aheadBy }}" for i, _ in enumerate(oids))
    return (
        f"query({', '.join(decls)}) {{ repository(owner: $o, name: $n) "
        f'{{ ref(qualifiedName: "refs/heads/main") {{ {compares} }} }} }}'
    )


def _run_graphql(query, variables, run):
    """One `gh api graphql` call, or None on any failure. Values go in as variables."""
    args = ["gh", "api", "graphql", "-f", "query=" + query]
    for name, value in variables:
        args += ["-F" if isinstance(value, int) else "-f", f"{name}={value}"]
    try:
        done = run(args, capture_output=True, text=True, timeout=_GH_TIMEOUT, check=False)
        if done.returncode != 0:
            return None
        data = json.loads(done.stdout)["data"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _ask_github(approved, prs, run):
    """The first call: the approved count and each PR's state. None on any failure."""
    variables = []
    for i, (repo, number) in enumerate(prs):
        owner, name = repo.split("/")
        variables += [(f"o{i}", owner), (f"n{i}", name), (f"p{i}", number)]
    return _run_graphql(_query(approved, prs), variables, run)


def _ask_main(oids, run):
    """The second call: {oid: is on main} for merge commits of the main product repo, or None."""
    owner, name = _V2.split("/")
    variables = [("o", owner), ("n", name)] + [(f"h{i}", oid) for i, oid in enumerate(oids)]
    data = _run_graphql(_main_query(oids), variables, run)
    ref = ((data or {}).get("repository") or {}).get("ref")
    if not isinstance(ref, dict):
        return None  # no answer for main: show nothing rather than guess
    found = {}
    for i, oid in enumerate(oids):
        ahead = (ref.get(f"c{i}") or {}).get("aheadBy")
        if isinstance(ahead, int) and not isinstance(ahead, bool):
            found[oid] = ahead == 0
    return found


def _merge_commit(node):
    commit = (((node or {}).get("pullRequest") or {}).get("mergeCommit") or {}).get("oid")
    # The id goes into a request as a variable; only a full hash is worth asking about.
    return commit if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit) else None


def _merged_on(node):
    """Datetime a PR merged, or None for open, closed or unknown."""
    pr = ((node or {}).get("pullRequest") or {})
    if pr.get("state") != "MERGED" or not pr.get("mergedAt"):
        return None
    try:
        return datetime.fromisoformat(pr["mergedAt"].replace("Z", "+00:00"))
    except ValueError:
        return None


def _kept(key, at, ask):
    """`ask()` unless a fresh answer for `key` is kept. Only a good answer is kept."""
    with _cache_lock:
        for stale in [k for k, (until, _) in _cache.items() if until <= at]:
            del _cache[stale]
        hit = _cache.get(key)
    if hit:
        return hit[1]
    data = ask()
    if data is not None:
        with _cache_lock:
            _cache[key] = (at + _CACHE_SECONDS, data)
    return data


def _split(ref):
    repo, number = ref.rsplit("#", 1)
    return repo, int(number)


def _on_main(board, needs, nodes, merged, at, run):
    """{pr: True or False} for release PRs asked about; {} when nothing is asked or the call fails."""
    # Only holds whose PRs have all merged are worth the second call: an open PR rules a hold out.
    wanted = sorted(
        {
            p
            for n in needs.values()
            if n.get("release") and all(merged.get(p) for p in n["release"])
            for p in n["release"]
        }
    )
    commits = {p: _merge_commit(nodes.get(p)) for p in wanted}
    oids = sorted({c for c in commits.values() if c})
    if not oids:
        return {}
    found = _kept((board, "main", tuple(oids)), at, lambda: _ask_main(oids, run))
    if found is None:
        return {}
    return {p: found.get(c) is True for p, c in commits.items() if c}


def live_facts(board, holds, run=None, clock=time.monotonic):
    """GitHub facts for the holds that need them: {"holds": {id: {"now"?, "ready"?}}}.

    At most two calls per board per minute: PR states, then which merged PRs are on
    main. Each answer is kept 60 s and never served past that. A failed call shows
    nothing from it rather than a guess.
    """
    run = run or subprocess.run
    needs = {k: h["need"] for k, h in holds.items() if h.get("need")}
    approved = any("approved_max" in n for n in needs.values())
    prs = sorted({p for n in needs.values() for p in n.get("prs", []) + n.get("release", [])})[:_MAX_PRS]
    if not approved and not prs:
        return {}
    at = clock()
    data = _kept(
        (board, approved, tuple(prs)), at, lambda: _ask_github(approved, [_split(p) for p in prs], run)
    )
    if data is None:
        return {}
    count = (data.get("approved") or {}).get("issueCount") if approved else None
    nodes = {p: data.get(f"p{i}") for i, p in enumerate(prs)}
    merged = {p: _merged_on(node) for p, node in nodes.items()}
    on_main = _on_main(board, needs, nodes, merged, at, run)
    out = {}
    for card, need in needs.items():
        facts = {}
        limit = need.get("approved_max")
        if limit is not None and isinstance(count, int):
            facts["now"] = count
            if count <= limit:
                facts["ready"] = f"{count} approved PRs are open, {limit} or fewer"
        named = need.get("prs") or []
        when = [merged.get(p) for p in named]
        out_prs = need.get("release") or []
        merged_ok = bool(named) and all(when)
        out_ok = bool(out_prs) and all(on_main.get(p) for p in out_prs)
        # A sentence naming both kinds is ready only when each part is met.
        if (merged_ok or not named) and (out_ok or not out_prs) and (merged_ok or out_ok):
            parts = []
            if merged_ok:
                parts.append(
                    ", ".join(f"{_pr_label(_split(p))} merged on {_day(w)}" for p, w in zip(named, when))
                )
            if out_ok:
                labels = [_pr_label(_split(p)) for p in out_prs]
                verb = "are" if len(labels) > 1 else "is"
                parts.append(f"{_join(labels)} {verb} in a release that is out")
            facts["ready"] = "; ".join(parts)
        if facts:
            out[card] = facts
    return {"holds": out}
