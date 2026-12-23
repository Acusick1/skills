from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import schedule
import tools
import work_queue
from claims import ClaimLost, ClaimStore, now
from config import Busy, LastCheck, LocalState, Settings, Thread, local_state
from fakes import FakeGitHub
from github import PullRequest
from ticket import Tickets
from tools import Activity, MayHaveOpened

NAME = "owner/repo"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(repo=str(tmp_path), tool="claude", path="/bin", merge=True)


class FakeRun:
    """Stands in for the tools' command lines."""

    def __init__(self) -> None:
        self.commands: list[tuple[str, ...]] = []
        self.output: str | RuntimeError = ""

    def __call__(self, _: Settings, *command: str) -> str:
        self.commands.append(command)
        if isinstance(self.output, RuntimeError):
            raise self.output
        return self.output


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch) -> FakeRun:
    fake = FakeRun()
    monkeypatch.setattr(tools, "run", fake)
    return fake


class TestTools:
    def test_t3(self, settings: Settings, cli: FakeRun) -> None:
        settings.model = "some-model"
        t3 = tools.T3Code(settings)
        cli.output = '{"threadId": "mcp:1"}'
        assert t3.open("title", "prompt") == "mcp:1"
        assert cli.commands[0][-4:] == (
            "--provider", "claudeAgent", "--model", "some-model",
        )  # fmt: skip
        cli.output = '{"thread": {"status": "running"}}'
        assert t3.activity("mcp:1") is Activity.ACTIVE
        cli.output = '{"thread": {"status": "completed"}}'
        assert t3.activity("mcp:1") is Activity.STOPPED

    def test_a_deleted_t3_thread_is_not_running_but_an_outage_is_an_error(
        self, settings: Settings, cli: FakeRun
    ) -> None:
        cli.output = RuntimeError("Thread mcp:1 is no longer available.")
        assert tools.T3Code(settings).activity("mcp:1") is Activity.STOPPED
        cli.output = RuntimeError("connection refused")
        with pytest.raises(RuntimeError):
            tools.T3Code(settings).activity("mcp:1")

    def test_claude(self, settings: Settings, cli: FakeRun) -> None:
        claude = tools.ClaudeCode(settings)
        cli.output = "backgrounded · 0a1b2c3d · title\n"
        assert claude.open("title", "prompt") == "0a1b2c3d"
        cli.output = (
            '[{"pid": 1}, {"id": "0a1b2c3d", "state": "working"},'
            ' {"id": "ffffffff", "state": "done"}, {"id": "eeeeeeee", "state": "blocked"}]'
        )
        assert claude.activity("0a1b2c3d") is Activity.ACTIVE
        assert claude.activity("ffffffff") is Activity.STOPPED
        assert claude.activity("eeeeeeee") is Activity.WAITING
        cli.output = "something else"
        with pytest.raises(RuntimeError, match="no session id"):
            claude.open("title", "prompt")


class TestCheck:
    def check(self, local: LocalState, store: ClaimStore, github: FakeGitHub) -> str:
        return work_queue.check(local, store, github, [])

    def test_opens_a_thread_only_for_a_claimed_ticket(
        self, settings: Settings, cli: FakeRun, store: ClaimStore, github: FakeGitHub
    ) -> None:
        local = LocalState(settings=settings)
        assert self.check(local, store, github) == "nothing to start"
        assert cli.commands == []
        github.add(1)
        cli.output = "backgrounded · 0a1b2c3d"
        assert "0a1b2c3d" in self.check(local, store, github)
        stored = store.read(1)
        assert stored
        assert f"1 token={stored.claim.token} merge" in cli.commands[-1][-1]
        cli.output = '[{"id": "0a1b2c3d", "state": "working"}]'
        assert self.check(local, store, github) == "working on #1"

    @pytest.mark.parametrize(
        ("error", "then"),
        [
            (RuntimeError("no running server"), "#1 started"),
            (MayHaveOpened("timed out"), "paused"),
        ],
    )
    def test_a_closed_tool_is_retried_but_unseen_threads_pause(
        self, settings: Settings, cli: FakeRun, store: ClaimStore, github: FakeGitHub,
        error: RuntimeError, then: str,
    ) -> None:  # fmt: skip
        github.add(1)
        local = LocalState(settings=settings)
        cli.output = error
        for _ in range(2):
            with pytest.raises(RuntimeError):
                self.check(local, store, github)
            assert store.read(1) is None
        cli.output = "backgrounded · 0a1b2c3d"
        assert self.check(local, store, github).startswith(then)
        assert github.comments(1) == []

    def test_a_finished_tickets_unreachable_tool_does_not_matter(
        self, settings: Settings, cli: FakeRun, store: ClaimStore, github: FakeGitHub
    ) -> None:
        local = LocalState(settings=settings, threads={"1": Thread("t3", "mcp:1")})
        cli.output = RuntimeError("no running server")
        assert self.check(local, store, github) == "nothing to start"
        assert local.threads == {}


class TestEvents:
    def test_each_ticket_is_followed_from_start_to_outcome(
        self, settings: Settings, cli: FakeRun, store: ClaimStore, github: FakeGitHub
    ) -> None:
        local, tickets = LocalState(settings=settings), Tickets(store, github)
        cli.output = "backgrounded · 0a1b2c3d"

        def check() -> list[str]:
            seen = len(local.events)
            summary = work_queue.check(local, store, github, [])
            local.last_check = LastCheck(now().isoformat(), summary, [])
            return [e.text for e in local.events[seen:]]

        def token(issue: int) -> str:
            stored = store.read(issue)
            assert stored
            tickets.start(issue, stored.claim.token)
            return stored.claim.token

        assert check() == ["nothing to start"]
        assert check() == []
        for issue in (1, 2, 3):
            github.add(issue)
        assert check() == ["#1 started: Claude Code, `claude attach 0a1b2c3d`"]
        tickets.park(1, token(1), "A or B?")
        assert check() == [
            "#1 needs an answer: https://example.invalid/issues/1#issuecomment-1",
            "#2 started: Claude Code, `claude attach 0a1b2c3d`",
        ]
        github.prs["pr/2"] = PullRequest("pr/2", "OPEN", False, None)
        tickets.finish(2, token(2), "pr/2")
        assert check()[0] == "#2 PR ready: pr/2"
        github.prs["pr/3"] = PullRequest("pr/3", "MERGED", False, None)
        tickets.finish(3, token(3), "pr/3")
        assert check() == ["#3 merged: pr/3", "nothing to start"]

    def test_an_outcome_is_reported_once_github_is_back(
        self, settings: Settings, cli: FakeRun, store: ClaimStore, github: FakeGitHub,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:  # fmt: skip
        github.add(1)
        local, tickets = LocalState(settings=settings), Tickets(store, github)
        cli.output = "backgrounded · 0a1b2c3d"
        work_queue.check(local, store, github, [])
        stored = store.read(1)
        assert stored
        tickets.start(1, stored.claim.token)
        tickets.finish(1, stored.claim.token, self.merged(github))
        with monkeypatch.context() as patch:
            patch.setattr(github, "pull_request", self.unreachable)
            with pytest.raises(RuntimeError):
                work_queue.check(local, store, github, [])
        for _ in range(2):
            work_queue.check(local, store, github, [])
        assert [e.text for e in local.events].count("#1 merged: pr/1") == 1

    def merged(self, github: FakeGitHub) -> str:
        github.prs["pr/1"] = PullRequest("pr/1", "MERGED", False, None)
        return "pr/1"

    def unreachable(self, _: str) -> PullRequest:
        raise RuntimeError("GitHub is down")

    def test_a_failed_check_neither_repeats_nor_loses_reasons(
        self, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        outcomes = iter([(["blocked"], None), ([], "down"), (["blocked", "new"], "down"),
                         (["blocked", "new"], None)])  # fmt: skip

        def check(_: object, __: object, ___: object, log: list[str]) -> str:
            lines, error = next(outcomes)
            log += lines
            if error:
                raise RuntimeError(error)
            return "nothing to start"

        monkeypatch.setattr(work_queue, "check", check)
        local = LocalState(settings=settings)
        for _ in range(4):
            work_queue.recorded_check(local, tmp_path)
        assert [e.text for e in local.events] == ["blocked", "failed: down", "new"]

    def test_watch_shows_events_until_the_queue_stops(
        self, settings: Settings, tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:  # fmt: skip
        path = tmp_path / "repo.json"
        monkeypatch.setattr(work_queue, "path_for", lambda _: path)
        with local_state(path) as local:
            local.settings, local.scheduled = settings, True
            local.record("old")
            local.record("first")

        def later(_: float) -> None:
            with local_state(path) as local:
                local.record("second")
                local.scheduled = False

        monkeypatch.setattr(work_queue.time, "sleep", later)
        work_queue.watch(NAME, seen=1)
        shown = [line.split("  ")[-1] for line in capsys.readouterr().out.splitlines()]
        assert shown == ["first", "second", "this queue is stopped"]


class TestUnseenLaunch:
    def test_a_thread_that_started_unseen_loses_the_ticket(
        self, settings: Settings, store: ClaimStore, github: FakeGitHub,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:  # fmt: skip
        tokens: list[str] = []

        def slow(_: Settings, *command: str) -> str:
            tokens.append(command[-1].split("token=")[1].split()[0])
            Tickets(store, github).start(1, tokens[0])
            raise MayHaveOpened("timed out")

        github.add(1)
        monkeypatch.setattr(tools, "run", slow)
        local = LocalState(settings=settings)
        with pytest.raises(MayHaveOpened):
            work_queue.check(local, store, github, [])
        with pytest.raises(ClaimLost):
            Tickets(store, github).verify(1, tokens[0])
        assert local.failed_starts == 1

    @pytest.mark.parametrize("output", ["[]", "{}", '{"thread": {}}'])
    def test_unexpected_output_is_an_ordinary_error(
        self, settings: Settings, cli: FakeRun, output: str
    ) -> None:
        cli.output = output
        with pytest.raises(RuntimeError):
            tools.T3Code(settings).activity("mcp:1")


class TestLocalState:
    def test_round_trip_and_one_command_at_a_time(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        path = tmp_path / "state" / "repo.json"
        with local_state(path) as local:
            local.settings = settings
            local.threads["1"] = Thread("t3", "mcp:1")
            with pytest.raises(Busy), local_state(path):
                pass
        with local_state(path) as again:
            assert again == local


class TestSchedule:
    def test_replaces_only_its_own_line(self) -> None:
        other = "0 1 * * * backup\n" + schedule.entry(
            "owner/repo-two", "/two", 5, Path("/log")
        )
        mine = schedule.entry(NAME, "/a b/50%", 5, Path("/log"))
        assert mine.startswith("*/5 * * * * ")
        assert r"'/a b/50\%'" in mine
        assert schedule.without(other + mine, NAME) == other


class TestRepo:
    @pytest.mark.parametrize(
        "url",
        [
            "git@github.com:owner/repo.git",
            "https://github.com/owner/repo",
            "ssh://git@github.com/owner/repo.git",
        ],
    )
    def test_name_and_root_are_the_same_from_a_worktree(
        self, tmp_path: Path, url: str
    ) -> None:
        def git(*args: str) -> None:
            subprocess.run(["git", "-C", str(tmp_path), *args], check=True)

        git("init", "-q")
        git("remote", "add", "origin", url)
        git("-c", "user.name=a", "-c", "user.email=a@example.invalid",
            "commit", "-q", "--allow-empty", "-m", "x")  # fmt: skip
        git("worktree", "add", "-q", str(tmp_path / "tree"))
        root = work_queue.repo_root(tmp_path / "tree")
        assert root == tmp_path
        assert work_queue.repo_name(root) == NAME
