"""Behavior of the read-only dependency view."""

import json
import sqlite3
import time
from urllib.parse import unquote

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli import kanban_db as kb
from plugins.kanban.dashboard import plugin_api


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "board.db"
    kb.init_db(path)
    monkeypatch.setattr(kb, "kanban_db_path", lambda board: path)
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        yield conn
    conn.close()


def insert(db, key, status="todo", reason="", **extra):
    fields = dict(
        id=key,
        title="Build " + key,
        status=status,
        created_at=int(time.time()),
        workspace_kind="scratch",
        **extra,
    )
    db.execute(
        f"INSERT INTO tasks ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)})",
        tuple(fields.values()),
    )
    if reason:
        event(db, key, status, reason)


def event(db, key, status, reason):
    db.execute(
        "INSERT INTO task_events(task_id,kind,payload,created_at) VALUES (?,?,?,0)",
        (key, status, json.dumps({"reason": reason})),
    )


def links(db, pairs):
    db.executemany("INSERT INTO task_links(parent_id,child_id) VALUES (?,?)", pairs)


def read(db):
    from plugins.kanban.dashboard.blockers import read_blockers

    return read_blockers(db, "default")["cards"]


def test_endpoint_read_only(db):
    insert(db, "t_12345678", "blocked", "[needs-jack:user-task]")
    event(
        db,
        "t_12345678",
        "blocked",
        "[awaiting-approval:merge] https://github.com/cybership-io/v2/pull/4945 item=0123456789abcdef",
    )
    eid = db.execute("select max(id) from task_events").fetchone()[0]
    db.commit()
    version = db.execute("PRAGMA data_version").fetchone()[0]
    app = FastAPI()
    app.include_router(plugin_api.router)
    with TestClient(app) as client:
        response = client.get("/blockers?board=default")
        assert response.status_code == 200
        assert client.get("/blockers?board=../bad").status_code == 400
    assert db.execute("PRAGMA data_version").fetchone()[0] == version
    card = response.json()["cards"]["t_12345678"]
    assert card["reason"] == "Merge PR #4945"
    assert f"/action-items?i=default:t_12345678@{eid}" in [
        unquote(link["url"]) for link in card["links"]
    ]


@pytest.mark.parametrize(
    "status,reason,group,line",
    [
        (
            "blocked",
            "[awaiting-approval:send-email] then=ready",
            "Waiting on Jack",
            "Send email",
        ),
        (
            "blocked",
            "[awaiting-approval:send-message]",
            "Waiting on Jack",
            "Send message",
        ),
        ("blocked", "[needs-jack:user-task]", "Waiting on Jack", "Do a task"),
        ("blocked", "[decision:choice]", "Waiting on Jack", "Decision"),
        (
            "scheduled",
            "WAKE_WHEN=ci:cybership-io/v2#13@" + "a" * 40,
            "Waiting on CI",
            "#13",
        ),
        ("scheduled", "WAKE_WHEN=run:org/repo/456", "Waiting on CI", "456"),
        (
            "scheduled",
            "WAKE_WHEN=merged:org/repo#12",
            "Waiting on a merge or release",
            "org/repo#12",
        ),
        (
            "scheduled",
            "release PR #4925 reaching main",
            "Waiting on a merge or release",
            "#4925",
        ),
        ("blocked", "[hold:migration-order]", "Migration order", "migration"),
        ("blocked", "[hold:apple-support]", "Holds", "Held for Apple Support"),
        ("scheduled", "mobile freeze", "Holds", "freeze"),
        ("scheduled", "WAKE_WHEN=done:t_12345678", "Waiting on another card", "Parent"),
        (
            "scheduled",
            "WAKE_WHEN=done:t_12345678 On wake: confirm merge + prod release",
            "Waiting on another card",
            "Parent",
        ),
        (
            "scheduled",
            "WAKE_WHEN=done:t_12345678 On wake: confirm release to prod",
            "Waiting on another card",
            "Parent",
        ),
        (
            "blocked",
            "[captain:dependency] t_12345678",
            "Waiting on another card",
            "Parent",
        ),
        ("blocked", "[needs-attention]", "Crashed or stuck", "attention"),
        ("blocked", "[captain-op:review]", "Captain triage", "review"),
        (
            "scheduled",
            "SCHEDULED_UNTIL=2099-12-28T09:00:00-06:00",
            "Timed re-check",
            "Re-check Dec 28",
        ),
        (
            "scheduled",
            "SCHEDULED_UNTIL=2023-01-01T00:00:00Z",
            "Crashed or stuck",
            "overdue",
        ),
        ("triage", "", "Other", "triage"),
    ],
)
def test_groups(db, status, reason, group, line):
    insert(db, "t_12345678")
    db.execute("UPDATE tasks SET title='Parent'")
    insert(db, "child", status, reason)
    card = read(db)["child"]
    assert card["group"] == group
    assert line.lower() in card["reason"].lower()


@pytest.mark.platforms("posix")
def test_stuck(db, monkeypatch):
    def gone(pid, sig):
        assert (pid, sig) == (123, 0)
        raise ProcessLookupError

    monkeypatch.setattr("os.kill", gone)
    insert(db, "process", "scheduled", "WAKE_WHEN=exited:123@12345")
    insert(db, "failure", "blocked", "[needs-jack:decision]", consecutive_failures=1)
    insert(db, "old", "ready")
    db.execute("UPDATE tasks SET created_at=1 WHERE status='ready'")
    assert {c["group"] for c in read(db).values()} == {"Crashed or stuck"}


def test_run_and_pr_links(db):
    insert(db, "run", "scheduled", "WAKE_WHEN=run:org/repo/123 on org/repo#7")
    insert(db, "bare", "scheduled", "WAKE_WHEN=run:123")
    cards = read(db)
    assert {link["url"] for link in cards["run"]["links"]} == {
        "https://github.com/org/repo/actions/runs/123",
        "https://github.com/org/repo/pull/7",
    }
    assert (
        cards["bare"]["links"][0]["url"]
        == "https://github.com/cybership-io/v2/actions/runs/123"
    )


@pytest.mark.parametrize(
    "reason,label,url",
    [
        # Reason shapes copied from live cards, with ids and hashes made up.
        (
            "tip 563dfead; waits for the bot body editor install (assistant#1107), then TL;DR",
            "JackRKelly/assistant#1107",
            "https://github.com/JackRKelly/assistant/pull/1107",
        ),
        (
            "[captain:apply-triage] 1 CLI op: its work is done: assistant#1202 merged b4872492",
            "JackRKelly/assistant#1202",
            "https://github.com/JackRKelly/assistant/pull/1202",
        ),
        (
            "WAKE_WHEN=merged:JackRKelly/assistant#1220",
            "JackRKelly/assistant#1220",
            "https://github.com/JackRKelly/assistant/pull/1220",
        ),
        (
            "waiting on hermes-agent#130 review",
            "JackRKelly/hermes-agent#130",
            "https://github.com/JackRKelly/hermes-agent/pull/130",
        ),
        (
            "Merge after v2#5404 lands",
            "#5404",
            "https://github.com/cybership-io/v2/pull/5404",
        ),
        ("Merge #77 first", "#77", "https://github.com/cybership-io/v2/pull/77"),
        ("Merge PR#77 first", "#77", "https://github.com/cybership-io/v2/pull/77"),
        ("Merge pR#77 first", "#77", "https://github.com/cybership-io/v2/pull/77"),
    ],
)
def test_pr_reference_keeps_the_named_repo(db, reason, label, url):
    insert(db, "ref", "scheduled", reason)
    card = read(db)["ref"]
    assert [(link["label"], link["url"]) for link in card["links"]] == [(label, url)]


def test_unknown_short_repo_is_not_linked(db):
    insert(db, "ref", "scheduled", "see widgets#12 and (#5)")
    card = read(db)["ref"]
    assert [link["label"] for link in card["links"]] == ["#5"]
    assert "widgets#12" in card["reason"]


def test_headline_uses_the_named_repo(db):
    insert(db, "ref", "blocked", "[awaiting-approval:merge] assistant#1202")
    insert(db, "ci", "scheduled", "WAKE_WHEN=ci:hermes-agent#130@" + "a" * 40)
    cards = read(db)
    assert cards["ref"]["reason"] == "Merge PR JackRKelly/assistant#1202"
    assert cards["ci"]["reason"] == "Checks for JackRKelly/hermes-agent#130"


def test_release_without_pr_is_a_release_wait(db):
    insert(
        db,
        "rel",
        "blocked",
        "Waiting for release: merge tip not on staging or main",
    )
    assert read(db)["rel"]["group"] == "Waiting on a merge or release"


def test_stale_failure_error_does_not_hide_a_human_wait(db):
    insert(
        db,
        "quota",
        "blocked",
        "[needs-jack:decision]",
        consecutive_failures=0,
        last_failure_error="rate limit reached; retry after the quota window",
    )
    insert(db, "broken", "ready", "", consecutive_failures=2)
    cards = read(db)
    assert cards["quota"]["group"] == "Waiting on Jack"
    assert cards["broken"]["group"] == "Crashed or stuck"


def test_fresh_ready_card_is_not_other(db):
    insert(db, "fresh", "ready")
    assert read(db)["fresh"]["group"] == "Ready to start"


def test_free_text_reason_redacts_email_addresses(db):
    insert(db, "mail", "blocked", "Ask a.b+ops@example.org, cc team@sub.example.com.")
    assert read(db)["mail"]["reason"] == "Ask (email), cc (email)."


def test_sanitize_drops_mail_thread_ids():
    from plugins.kanban.dashboard.blockers import sanitize

    assert sanitize("reply in 19f3a1c0b7d2e456 now; deadbeefdeadbeef stays") == (
        "reply in now; deadbeefdeadbeef stays"
    )


def test_sanitize():
    from plugins.kanban.dashboard.blockers import sanitize

    assert (
        sanitize(
            "[hold:jack] then=ready WAKE_WHEN=ci:x/y#2 SCHEDULED_UNTIL=2099 thread=z account=x draft=z head=123 item=123 ~/file /Users/test/secret /private/tmp/k $HOME/foo t_12345678 t_aaaaaaaa "
            + "f" * 40
            + " https://github.com/cybership-io/v2/pull/16 https://mail.google.com/mail/u/0/#drafts/xyz",
            {"t_12345678": "Publish"},
        )
        == "Publish #16 email draft"
    )


def test_graph(db):
    for key, status in [
        ("x", "done"),
        ("y", "archived"),
        ("a", "running"),
        ("unused", "running"),
    ]:
        insert(db, key, status)
    for key in "bcdefgh":
        insert(db, key)
    links(db, ["xa", "yb", "ab", "ac", "bd", "cd", "de", "fg", "gf", "xh"])
    cards = read(db)
    assert set(cards) == set("abcdefgh")
    assert cards["a"]["root"] and cards["a"]["radius"] == 4
    assert cards["b"]["reason"] == "Waiting on Build a" and cards["b"]["radius"] == 2
    assert cards["f"]["radius"] == cards["g"]["radius"] == 1
    assert not cards["f"]["root"] and cards["h"]["group"] == "Other"
    assert cards["e"]["layer"] == 3 and cards["e"]["component"] == 0


def test_bulk_read(db):
    for i in range(1000):
        insert(db, str(i))
    links(
        db,
        [(str(i - 1), str(i)) for i in range(1, 1000)]
        + [(str(i - 2), str(i)) for i in range(2, 1000, 5)],
    )
    db.execute("PRAGMA query_only=ON")
    statements = []
    db.set_trace_callback(statements.append)
    start = time.monotonic()
    assert read(db)["0"]["radius"] == 999
    assert time.monotonic() - start < 3
    assert len(statements) <= 3
