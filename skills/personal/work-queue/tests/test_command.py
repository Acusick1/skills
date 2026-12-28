from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
from collections.abc import Generator
from datetime import timedelta
from pathlib import Path

import pytest
import tools
import work_queue
from claims import ClaimLost, ClaimStore, now
from config import (
    LastCheck,
    LocalState,
    Settings,
    Thread,
    local_state,
    only_queue,
    running,
)
from fakes import FakeGitHub
from github import PullRequest, origin_name
from ticket import Tickets
from tools import Activity, MayHaveOpened

NAME = "owner/repo"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(repo=str(tmp_path), tool="claude", merge=True)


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

    @pytest.mark.parametrize(
        ("status", "pending", "expected"),
        [
            # What T3 Code reports while a question is open.
            ("running", 1, Activity.WAITING),
            ("running", 0, Activity.ACTIVE),
            # Its last turn ended, but a background task or subagent still runs.
            ("waiting", 0, Activity.ACTIVE),
        ],
    )
    def test_t3_waits_for_a_person_only_with_a_pending_request(
        self, settings: Settings, cli: FakeRun,
        status: str, pending: int, expected: Activity,
    ) -> None:  # fmt: skip
        cli.output = json.dumps(
            {"thread": {"status": status, "pendingRequestCount": pending}}
        )
        assert tools.T3Code(settings).activity("mcp:1") is expected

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
        claude.close("0a1b2c3d")
        assert cli.commands[-1] == ("claude", "stop", "0a1b2c3d")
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

    @pytest.mark.parametrize(
        ("event", "matcher", "reason"),
        [
            ("PermissionRequest", "*", tools.REFUSED),
            ("PreToolUse", "AskUserQuestion", tools.UNANSWERED),
        ],
    )
    def test_claude_threads_refuse_what_would_wait_for_a_person(
        self, settings: Settings, cli: FakeRun, event: str, matcher: str, reason: str
    ) -> None:
        cli.output = "backgrounded · 0a1b2c3d · title\n"
        tools.ClaudeCode(settings).open("title", "prompt")
        command = cli.commands[0]
        passed = json.loads(command[command.index("--settings") + 1])
        (entry,) = passed["hooks"][event]
        assert entry["matcher"] == matcher
        shell = ["sh", "-c", entry["hooks"][0]["command"]]
        printed = subprocess.run(shell, capture_output=True, text=True, check=True)
        output = json.loads(printed.stdout)["hookSpecificOutput"]
        assert output["hookEventName"] == event
        assert "deny" in (
            output.get("permissionDecision"),
            output.get("decision", {}).get("behavior"),
        )
        assert reason in printed.stdout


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

    def test_a_waiting_thread_is_closed(
        self, settings: Settings, cli: FakeRun, store: ClaimStore, github: FakeGitHub
    ) -> None:
        github.add(1)
        local = LocalState(settings=settings)
        cli.output = "backgrounded · 0a1b2c3d"
        self.check(local, store, github)
        thread = local.threads["1"]
        assert thread.token
        Tickets(store, github).start(1, thread.token)
        thread.waiting_since = (now() - timedelta(minutes=6)).isoformat()
        cli.output = '[{"id": "0a1b2c3d", "state": "blocked"}]'
        assert self.check(local, store, github) == "nothing to start"
        assert cli.commands[-1] == ("claude", "stop", "0a1b2c3d")

    def test_interrupting_a_launch_gives_the_ticket_back(
        self, settings: Settings, store: ClaimStore, github: FakeGitHub,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:  # fmt: skip
        def interrupted(*_: object) -> str:
            raise KeyboardInterrupt

        github.add(1)
        monkeypatch.setattr(tools, "run", interrupted)
        with pytest.raises(KeyboardInterrupt):
            self.check(LocalState(settings=settings), store, github)
        assert store.read(1) is None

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
            local.settings = settings
            local.record("first")
        on = iter([True, False])
        monkeypatch.setattr(work_queue, "running", lambda _: next(on))

        def later(_: float) -> None:
            with local_state(path) as local:
                local.record("second")

        monkeypatch.setattr(work_queue.time, "sleep", later)
        work_queue.watch(NAME)
        shown = [line.split("  ")[-1] for line in capsys.readouterr().out.splitlines()]
        assert shown == ["first", "second", "this queue is not running"]


class TestQueueProcess:
    @pytest.fixture
    def path(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        path = tmp_path / "state" / "repo.json"
        monkeypatch.setattr(work_queue, "path_for", lambda _: path)
        return path

    def test_checks_repeat_until_stop(
        self, path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:  # fmt: skip
        checks: list[int] = []

        def check(local: LocalState, _: Path) -> LastCheck:
            checks.append(1)
            local.record(f"event {len(checks)}")
            return LastCheck(now().isoformat(), "nothing to start", [])

        def sleep(_: float) -> None:
            if len(checks) == 3:
                # Its own waiting for the queue to end must not call this again.
                monkeypatch.setattr(work_queue.time, "sleep", lambda _: None)
                assert "still ending" in work_queue.stop(NAME)

        monkeypatch.setattr(work_queue, "recorded_check", check)
        monkeypatch.setattr(work_queue.time, "sleep", sleep)
        with only_queue(path):
            work_queue.keep_checking(path, tmp_path, timedelta(milliseconds=20))
        shown = [line.split("  ")[-1] for line in capsys.readouterr().out.splitlines()]
        assert shown == ["event 1", "event 2", "event 3"]

    @pytest.fixture
    def signals(self) -> Generator[None]:
        before = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)}
        yield
        for number, handler in before.items():
            signal.signal(number, handler)

    @pytest.mark.usefixtures("signals")
    @pytest.mark.parametrize("ending", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
    def test_start_runs_after_an_earlier_stop_and_ends_cleanly_on_a_signal(
        self, path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str], ending: signal.Signals,
    ) -> None:  # fmt: skip
        class Ready(FakeGitHub):
            def __init__(self, _: Path) -> None:
                super().__init__()

            def require_origin(self) -> None: ...

        checks: list[Settings | None] = []

        def check(local: LocalState, _: Path) -> LastCheck:
            checks.append(local.settings)
            os.kill(os.getpid(), ending)
            return LastCheck(now().isoformat(), "nothing to start", [])

        monkeypatch.setattr(work_queue, "GitHub", Ready)
        monkeypatch.setattr(work_queue, "recorded_check", check)
        with local_state(path) as local:
            local.stop_requested = True
        args = work_queue.parser().parse_args(["start", "--tool", "t3", "--merge"])
        assert isinstance(args, argparse.Namespace)
        work_queue.start(args, tmp_path, NAME)
        assert [s and s.merge for s in checks] == [True]
        assert "stopped checking" in capsys.readouterr().out
        assert not running(path)

    def test_a_waiting_thread_is_checked_every_minute(
        self, path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        checks: list[int] = []

        def check(local: LocalState, _: Path) -> LastCheck:
            checks.append(1)
            local.threads["1"] = Thread("t3", "x", waiting_since=now().isoformat())
            local.stop_requested = len(checks) == 2
            return LastCheck(now().isoformat(), "working on #1", [])

        monkeypatch.setattr(work_queue, "recorded_check", check)
        monkeypatch.setattr(work_queue, "WAITING_CHECK", timedelta(milliseconds=20))
        monkeypatch.setattr(work_queue, "POLL_SECONDS", 0.01)
        work_queue.keep_checking(path, tmp_path, timedelta(hours=1))
        assert len(checks) == 2

    def test_one_queue_per_repo(self, path: Path) -> None:
        assert not running(path)
        with only_queue(path):
            assert running(path)
            with pytest.raises(RuntimeError, match="already running"), only_queue(path):
                pass
        assert not running(path)
        assert work_queue.stop(NAME) == f"no queue is running for {NAME}"

    @pytest.mark.parametrize("text", ["", ",", "#"])
    def test_an_empty_issue_list_is_refused(self, text: str) -> None:
        with pytest.raises(SystemExit):
            work_queue.parser().parse_args(["start", "--tool", "t3", "--issues", text])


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
    def test_round_trip(self, settings: Settings, tmp_path: Path) -> None:
        path = tmp_path / "state" / "repo.json"
        with local_state(path) as local:
            local.settings = settings
            local.threads["1"] = Thread("t3", "mcp:1")
        with local_state(path) as again:
            assert again == local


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
        assert origin_name(root) == NAME

    def test_a_submodule_is_its_own_repo(self, tmp_path: Path) -> None:
        def git(*args: str) -> None:
            identity = ("-c", "user.name=a", "-c", "user.email=a@example.invalid")
            allow = ("-c", "protocol.file.allow=always")
            subprocess.run(["git", *identity, *allow, *args], cwd=tmp_path, check=True)

        for name in ("parent", "child"):
            git("init", "-q", name)
            git("-C", name, "commit", "-q", "--allow-empty", "-m", "x")
        git("-C", "parent", "submodule", "add", "-q", str(tmp_path / "child"), "sub")
        sub = tmp_path / "parent" / "sub"
        git("-C", str(sub), "remote", "set-url", "origin", f"https://github.com/{NAME}")
        root = work_queue.repo_root(sub)
        assert root.samefile(sub)
        assert origin_name(root) == NAME
