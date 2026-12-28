"""Runs claim.sh against a throwaway local remote, one clone per computer."""

import subprocess
from pathlib import Path

import pytest

CLAIM = Path(__file__).parents[1] / "scripts" / "claim.sh"
BRANCH = "issue-7-agent"
RACERS = 8


def git(where: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(where), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def start(where: Path, *args: str) -> subprocess.Popen:
    return subprocess.Popen(
        [str(CLAIM), *args], cwd=where, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )


def claim(where: Path, *args: str) -> int:
    process = start(where, *args)
    process.communicate()
    return process.returncode


def claimed(where: Path, *args: str) -> str:
    """Claims, and returns the claim commit it prints."""
    process = start(where, *args)
    out, _ = process.communicate()
    assert process.returncode == 0
    return out.decode().strip()


def holder(where: Path) -> str:
    """The "Still yours?" check of issue-to-pr."""
    git(where, "fetch", "-q", "origin", BRANCH)
    return git(
        where, "log", "-1", "--first-parent", "--format=%H",
        f"--grep=^chore: [a-z]* {BRANCH}$", f"origin/{BRANCH}",
    )


def race(clones: list[Path], *args: str) -> list[int]:
    processes = [start(clone, *args) for clone in clones]
    for process in processes:
        process.communicate()
    return [process.returncode for process in processes]


@pytest.fixture
def clones(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    # One identity and one clock: only the token tells the claims apart.
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Someone")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "someone@example.com")
        monkeypatch.setenv(f"GIT_{role}_DATE", "2030-01-01T00:00:00Z")
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    made = []
    for n in range(RACERS):
        clone = tmp_path / f"computer-{n}"
        subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True, capture_output=True)
        if n == 0:
            git(clone, "checkout", "-q", "-b", "main")
            git(clone, "commit", "-q", "--allow-empty", "-m", "start")
            git(clone, "push", "-q", "origin", "main")
        made.append(clone)
    return made


def tip(clone: Path) -> str:
    git(clone, "fetch", "-q", "origin")
    return git(clone, "rev-parse", f"origin/{BRANCH}")


def test_only_one_of_many_racing_claims_wins(clones):
    for attempt in range(5):
        branch = f"issue-{attempt}-agent"
        codes = race(clones, "claim", branch, "origin/main")
        assert codes.count(0) == 1, codes


def test_a_claimed_branch_cannot_be_claimed_again(clones):
    first, second, *_ = clones
    assert claim(first, "claim", BRANCH, "origin/main") == 0
    held = tip(first)
    assert claim(second, "claim", BRANCH, "origin/main") != 0
    assert claim(first, "claim", BRANCH, "origin/main") != 0
    assert tip(first) == held


def test_a_branch_a_person_pushed_cannot_be_claimed(clones):
    first, second, *_ = clones
    git(first, "push", "-q", "origin", f"origin/main:refs/heads/{BRANCH}")
    assert claim(second, "claim", BRANCH, "origin/main") != 0


@pytest.mark.parametrize("kind", ["resume", "takeover"])
def test_only_one_of_many_racing_takers_wins(clones, kind):
    assert claim(clones[0], "claim", BRANCH, "origin/main") == 0
    seen = [tip(clone) for clone in clones][0]
    codes = race(clones, kind, BRANCH, seen)
    assert codes.count(0) == 1, codes


def test_a_branch_that_moved_since_it_was_judged_is_refused(clones):
    first, second, *_ = clones
    assert claim(first, "claim", BRANCH, "origin/main") == 0
    seen = tip(second)
    git(first, "fetch", "-q", "origin")
    git(first, "checkout", "-q", "-B", BRANCH, f"origin/{BRANCH}")
    git(first, "commit", "-q", "--allow-empty", "-m", "work")
    git(first, "push", "-q", "origin", BRANCH)
    assert claim(second, "takeover", BRANCH, seen) != 0


def test_the_previous_holder_cannot_push_after_a_takeover(clones):
    first, second, *_ = clones
    assert claim(first, "claim", BRANCH, "origin/main") == 0
    tip(first)
    git(first, "checkout", "-q", "-B", BRANCH, f"origin/{BRANCH}")
    assert claim(second, "takeover", BRANCH, tip(second)) == 0
    git(first, "commit", "-q", "--allow-empty", "-m", "late work")
    with pytest.raises(subprocess.CalledProcessError):
        git(first, "push", "origin", BRANCH)


@pytest.mark.parametrize("taker", [0, 1], ids=["same computer", "another computer"])
def test_the_holder_is_whoever_claimed_last(clones, taker):
    mine = claimed(clones[0], "claim", BRANCH, "origin/main")
    assert holder(clones[0]) == mine
    theirs = claimed(clones[taker], "takeover", BRANCH, tip(clones[taker]))
    assert holder(clones[0]) == theirs != mine


def test_the_holder_survives_work_and_a_merge_from_the_default_branch(clones):
    first, second, *_ = clones
    mine = claimed(first, "claim", BRANCH, "origin/main")
    git(second, "checkout", "-q", "-B", "main", "origin/main")
    git(second, "commit", "-q", "--allow-empty", "-m", "chore: claim issue-8-agent")
    git(second, "push", "-q", "origin", "main")
    tip(first)
    git(first, "checkout", "-q", "-B", BRANCH, f"origin/{BRANCH}")
    git(first, "commit", "-q", "--allow-empty", "-m", "work")
    git(first, "merge", "-q", "--no-edit", "origin/main")
    git(first, "push", "-q", "origin", BRANCH)
    assert holder(first) == mine


def test_nobody_holds_a_deleted_branch(clones):
    claimed(clones[0], "claim", BRANCH, "origin/main")
    holder(clones[0])
    git(clones[1], "push", "-q", "origin", f":{BRANCH}")
    with pytest.raises(subprocess.CalledProcessError):
        holder(clones[0])


def test_a_pre_push_hook_cannot_block_a_claim(clones):
    hook = clones[0] / ".git" / "hooks" / "pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    assert claim(clones[0], "claim", BRANCH, "origin/main") == 0


def test_a_takeover_keeps_the_work_and_is_countable(clones):
    first, second, *_ = clones
    (first / "work.txt").write_text("done so far")
    assert claim(first, "claim", BRANCH, "origin/main") == 0
    tip(first)
    git(first, "checkout", "-q", "-B", BRANCH, f"origin/{BRANCH}")
    git(first, "add", "work.txt")
    git(first, "commit", "-q", "-m", "work")
    git(first, "push", "-q", "origin", BRANCH)
    for kind in ("takeover", "resume", "takeover"):
        assert claim(second, kind, BRANCH, tip(second)) == 0
    tip(second)
    assert git(second, "show", f"origin/{BRANCH}:work.txt") == "done so far"
    subjects = git(
        second, "log", "--format=%s", "--grep=^chore: takeover ", f"origin/main..origin/{BRANCH}"
    )
    assert len(subjects.splitlines()) == 2


def test_an_unknown_kind_is_refused(clones):
    assert claim(clones[0], "steal", BRANCH, "origin/main") == 2
