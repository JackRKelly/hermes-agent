"""A release update must not detach a named branch whose commits the release lacks.

Live incident (a fork's deploy checkout, twice in November 2026): the install ran on its own
deploy branch, local patches on top of upstream. A plain non-interactive ``hermes update --yes``
on the stable channel ran ``git checkout --detach <release>``, so every local patch silently left
the running code while the update reported success. The branch path's parked-branch guard never
ran on the release path, so ``updates.auto_switch_parked_branch: false`` did not protect it.

Real git repositories throughout: the guard's answer depends on the commit graph.
"""

from __future__ import annotations

import subprocess

import pytest

from hermes_cli import update_cmd, update_receipt

GIT = ["git"]


def _git(repo, *args, check=True):
    return subprocess.run(GIT + list(args), cwd=repo, capture_output=True, text=True, check=check)


def _commit(repo, name, text):
    (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", f"add {name}")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


@pytest.fixture()
def checkout(tmp_path, monkeypatch):
    """A clone of an upstream whose ``v1.0`` release is ``main``'s tip; ``first`` is its parent."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q", "-b", "main")
    first = _commit(upstream, "shared.txt", "shared\n")
    release = _commit(upstream, "release.txt", "release\n")
    _git(upstream, "tag", "v1.0", release)
    clone = tmp_path / "checkout"
    _git(tmp_path, "clone", "-q", str(upstream), str(clone))
    monkeypatch.setattr(update_cmd._m(), "PROJECT_ROOT", clone)
    return clone, first, release


@pytest.fixture(autouse=True)
def config(monkeypatch):
    """The machine's config.yaml never reaches the guard; a test may set ``updates``."""
    import hermes_cli.config as hermes_config

    settings = {}
    monkeypatch.setattr(hermes_config, "load_config", lambda: settings)
    return settings


@pytest.fixture()
def stops(monkeypatch):
    """Every stop reason the run records in its receipt."""
    recorded = []
    monkeypatch.setattr(update_receipt, "record_stop_reason", recorded.append)
    return recorded


def _prepare(repo, current_branch, release, *, switch_branch=False):
    return update_cmd._prepare_checkout_for_update(
        GIT, "main", current_branch, is_fork=False, assume_yes=True, gateway_mode=False, gw_input_fn=None,
        switch_branch=switch_branch, target_ref=release, _windows_gateway_resume=None)


def _update_to_release(repo, current_branch, release, *, switch_branch=False):
    """The release path's two checkout phases, as ``_cmd_update_impl`` runs them."""
    plan = _prepare(repo, current_branch, release, switch_branch=switch_branch)
    update_cmd._pull_updates(GIT, "main", plan.auto_stash_ref, prompt_for_restore=False, gw_input_fn=None,
                             discard_local_changes=False, keep_stash=False, target_ref=release)


def _deploy_branch_with_a_patch(repo, base):
    _git(repo, "checkout", "-q", "-b", "deploy", base)
    return _commit(repo, "fork-patch.txt", "local patch\n")


def test_release_never_detaches_a_branch_with_commits_the_release_lacks(checkout, stops, capsys):
    repo, _first, release = checkout
    patched = _deploy_branch_with_a_patch(repo, release)

    with pytest.raises(SystemExit) as exc:
        _prepare(repo, "deploy", release)

    assert exc.value.code == 1
    assert _git(repo, "branch", "--show-current").stdout.strip() == "deploy"
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == patched
    assert _git(repo, "stash", "list").stdout.strip() == "", "the guard fires before any autostash"
    out = capsys.readouterr().out
    assert "CODE UPDATE SKIPPED" in out
    assert "'deploy' has 1 commit(s) that v1.0 does not contain" in out
    assert "hermes update --switch-branch" in out
    assert stops == ["parked_branch_blocked"]


def test_a_detached_checkout_still_lands_on_the_release(checkout, stops, capsys):
    """Detached is exempt even when HEAD holds a commit the release lacks: no branch runs there,
    so landing on the release leaves nothing behind that a branch would have kept."""
    repo, first, release = checkout
    _git(repo, "checkout", "-q", "--detach", first)
    _commit(repo, "detached-only.txt", "not in the release\n")
    assert _git(repo, "rev-list", "--count", f"{release}..HEAD").stdout.strip() == "1"

    _update_to_release(repo, "HEAD", release)

    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == release
    assert "CODE UPDATE SKIPPED" not in capsys.readouterr().out
    assert stops == []


def test_a_branch_that_cannot_be_compared_with_the_release_is_kept(checkout, stops, capsys):
    """Fail closed: when ``rev-list --count <release>..HEAD`` cannot answer, nothing moves."""
    repo, _first, release = checkout
    patched = _deploy_branch_with_a_patch(repo, release)
    unknown = "f" * 40  # no such object in the checkout, so the count fails

    with pytest.raises(SystemExit) as exc:
        _prepare(repo, "deploy", unknown)

    assert exc.value.code == 1
    assert _git(repo, "branch", "--show-current").stdout.strip() == "deploy"
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == patched
    assert _git(repo, "stash", "list").stdout.strip() == ""
    out = capsys.readouterr().out
    assert "CODE UPDATE SKIPPED" in out
    assert "could not be compared with" in out
    assert stops == ["parked_branch_blocked"]


def test_a_branch_the_release_contains_still_lands_on_the_release(checkout, stops, capsys):
    repo, first, release = checkout
    _git(repo, "checkout", "-q", "-b", "old-feature", first)

    _update_to_release(repo, "old-feature", release)

    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == release
    assert _git(repo, "branch", "--show-current").stdout.strip() == ""
    assert _git(repo, "rev-parse", "old-feature").stdout.strip() == first
    assert "CODE UPDATE SKIPPED" not in capsys.readouterr().out
    assert stops == []


def test_switch_branch_moves_a_patched_branch_onto_the_release(checkout, stops, capsys):
    repo, _first, release = checkout
    patched = _deploy_branch_with_a_patch(repo, release)

    _update_to_release(repo, "deploy", release, switch_branch=True)

    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == release
    assert _git(repo, "rev-parse", "deploy").stdout.strip() == patched, "the branch itself is never rewritten"
    assert "CODE UPDATE SKIPPED" not in capsys.readouterr().out
    assert stops == []


def test_auto_switch_opt_out_keeps_even_a_contained_branch(checkout, config, stops, capsys):
    """``updates.auto_switch_parked_branch: false`` means what it means on the branch path: the
    update never moves a parked branch, and ``--switch-branch`` does not lift it."""
    repo, first, release = checkout
    config["updates"] = {"auto_switch_parked_branch": False}
    _git(repo, "checkout", "-q", "-b", "old-feature", first)

    with pytest.raises(SystemExit) as exc:
        _prepare(repo, "old-feature", release, switch_branch=True)

    assert exc.value.code == 1
    assert _git(repo, "branch", "--show-current").stdout.strip() == "old-feature"
    assert "updates.auto_switch_parked_branch is set to false" in capsys.readouterr().out
    assert stops == ["parked_branch_blocked"]


def test_a_release_held_at_head_is_no_move_even_when_opted_out(checkout, config, stops, capsys):
    """A held (or already contained) release resolves to HEAD: there is nothing to refuse."""
    repo, _first, _release = checkout
    config["updates"] = {"auto_switch_parked_branch": False}
    patched = _deploy_branch_with_a_patch(repo, "main")

    plan = _prepare(repo, "deploy", patched)

    assert plan.commit_count == 0
    assert _git(repo, "branch", "--show-current").stdout.strip() == "deploy"
    assert "CODE UPDATE SKIPPED" not in capsys.readouterr().out
    assert stops == []
