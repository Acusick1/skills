#!/usr/bin/env python3
"""Keep one ticket thread active while a repo has ready-for-agent issues."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path

import schedule
import shared  # noqa: F401
from claims import ClaimConflict, ClaimLost, ClaimStore, now
from config import Busy, LastCheck, LocalState, Settings, Thread, local_state
from config import state_path as path_for
from github import GitHub
from picker import Paused, Queue, Start, Working
from ticket import Tickets, Tracker
from tools import TOOLS, MayHaveOpened, tool_for


def use_environment(settings: Settings) -> None:
    """Give a check the same environment from cron as from a terminal, so that
    what `start` tried is what the schedule gets."""
    kept = {k: os.environ[k] for k in ("HOME", "USER") if k in os.environ}
    os.environ.clear()
    os.environ.update(kept | {"PATH": settings.path, "LANG": "C.UTF-8"} | settings.env)


def check(local: LocalState, store: ClaimStore, github: Tracker) -> LastCheck:
    settings = local.settings
    if settings is None:
        raise RuntimeError("no queue here yet; run `work-queue start` first")
    queue = Queue(
        store, github, local, lambda t: tool_for(settings, t.tool).activity(t.id)
    )
    only = set(settings.issues) if settings.issues else None
    match queue.next(settings.merge, only, settings.label):
        case Start() as ticket:
            summary = open_thread(local, settings, Tickets(store, github), ticket)
        case Working(issues):
            summary = "working on " + ", ".join(f"#{n}" for n in issues)
        case Paused():
            summary = "paused"
        case _:
            summary = "nothing to start"
    return LastCheck(now().isoformat(timespec="seconds"), summary, queue.log)


def open_thread(
    local: LocalState, settings: Settings, tickets: Tickets, ticket: Start
) -> str:
    passing = f"{ticket.issue} token={ticket.token}"
    if settings.merge:
        passing += " merge"
    try:
        thread = tool_for(settings).open(
            f"#{ticket.issue} {ticket.title}",
            f"Call the Skill tool with `work-ticket`, passing `{passing}`.",
        )
    except RuntimeError as error:
        # A tool that is closed is retried at every check, but one that may be
        # opening threads unseen must not be.
        if isinstance(error, MayHaveOpened):
            local.failed_starts += 1
        # Whatever its state, so that a thread nobody can see loses the ticket.
        with suppress(RuntimeError, ClaimConflict, ClaimLost):
            held = tickets.store.held(ticket.issue, ticket.token)
            tickets.restore(ticket.issue, held)
        raise
    local.threads[str(ticket.issue)] = Thread(settings.tool, thread, settings.merge)
    return f"started #{ticket.issue}: {tool_for(settings).where(thread)}"


def start(args: argparse.Namespace, repo: Path, name: str) -> str:
    settings = Settings(
        repo=str(repo),
        tool=args.tool,
        path=os.environ["PATH"],
        model=args.model,
        provider=args.provider,
        permission_mode=args.permission_mode,
        merge=args.merge,
        issues=args.issues,
        label=args.label,
        every=args.every,
        env=dict(args.env),
    )
    use_environment(settings)
    path = path_for(name)
    github = GitHub(repo)
    if github.name.lower() != name.lower():
        raise RuntimeError(
            f"gh uses {github.name} but origin is {name}; run `gh repo set-default`"
        )
    _ = github.labels, github.login
    notes = []
    with local_state(path, wait=True) as local:
        schedule.install(name, str(repo), args.every, path.with_suffix(".log"))
        if not settings.merge:
            notes = [
                f"#{n} was opened to merge, and still will"
                for n, thread in local.threads.items()
                if thread.merge
            ]
        local.settings, local.failed_starts = settings, 0
        last = recorded_check(local, repo)
    merging = "merges" if settings.merge else "stops at the pull request"
    scheduled = f"checking {name} every {args.every} minutes; {merging}"
    return "\n".join([scheduled, *notes, described(last)])


def recorded_check(local: LocalState, repo: Path) -> LastCheck:
    """Any failure is recorded, since nobody watches a scheduled check."""
    try:
        last = check(local, ClaimStore(repo), GitHub(repo))
    except Exception as error:  # noqa: BLE001
        at = now().isoformat(timespec="seconds")
        last = LastCheck(at, f"failed: {error or type(error).__name__}", [])
    local.last_check = last
    return last


def described(last: LastCheck) -> str:
    return "\n".join([f"{last.at} {last.summary}", *(f"  {line}" for line in last.log)])


def run_check(repo: Path, name: str, quiet: bool) -> str:
    with local_state(path_for(name)) as local:
        if local.settings is None:
            raise RuntimeError("no queue here yet; run `work-queue start` first")
        use_environment(local.settings)
        before = local.last_check
        last = recorded_check(local, repo)
    # The log records changes, not every idle check.
    if quiet and before and (before.summary, before.log) == (last.summary, last.log):
        return ""
    return described(last)


def status(name: str) -> str:
    path = path_for(name)
    if not path.exists():
        return f"no queue for {name}"
    local = LocalState.from_json(path.read_text())
    settings, last = local.settings, local.last_check
    if settings is None:
        return f"no queue for {name}"
    on = schedule.installed(name)
    lines = [
        f"{name}: " + (f"every {settings.every} minutes" if on else "stopped"),
        f"tool: {settings.tool}, model: {settings.model or 'default'}",
        f"merge: {'on' if settings.merge else 'off'}",
    ]
    if last:
        at = datetime.fromisoformat(last.at).astimezone()
        lines.append(f"last check {at:%Y-%m-%d %H:%M}: {last.summary}")
        if on and now() - at > 3 * timedelta(minutes=settings.every):
            lines.append(f"  overdue: see {path.with_suffix('.log')}")
        lines += [f"  {line}" for line in last.log]
    lines += [
        f"#{issue}: {tool_for(settings, thread.tool).where(thread.id)}"
        for issue, thread in local.threads.items()
    ]
    return "\n".join(lines)


def stop(name: str) -> str:
    schedule.remove(name)
    return f"stopped checking {name}; open threads carry on"


def numbers(text: str) -> list[int]:
    return [int(part) for part in text.replace("#", "").split(",") if part.strip()]


def minutes(text: str) -> int:
    value = int(text)
    if not 1 <= value <= 15:
        raise argparse.ArgumentTypeError("must be from 1 to 15 minutes")
    return value


def assignment(text: str) -> tuple[str, str]:
    name, equals, value = text.partition("=")
    if not equals:
        raise argparse.ArgumentTypeError("must be NAME=VALUE")
    return name, value


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="work-queue", description=__doc__)
    root.add_argument("--repo", type=Path, default=Path.cwd())
    commands = root.add_subparsers(dest="command", required=True)
    starting = commands.add_parser(
        "start", help="check now, then on a schedule; run again to change settings"
    )
    starting.add_argument("--tool", required=True, choices=sorted(TOOLS))
    starting.add_argument("--model")
    starting.add_argument("--provider", help="t3 only; defaults to claudeAgent")
    starting.add_argument("--permission-mode", help="claude only")
    starting.add_argument("--merge", action="store_true", help="merge ready PRs")
    starting.add_argument("--issues", type=numbers, help="only these, such as 4,7")
    starting.add_argument("--label", help="only issues that also carry this label")
    starting.add_argument("--every", type=minutes, default=5, metavar="MINUTES")
    starting.add_argument(
        "--env", type=assignment, action="append", default=[], metavar="NAME=VALUE"
    )
    checking = commands.add_parser("check", help="check now")
    checking.add_argument("--quiet", action="store_true", help="print only changes")
    commands.add_parser("status", help="show settings, last check and open threads")
    commands.add_parser("stop", help="remove the schedule")
    return root


def repo_root(path: Path) -> Path:
    result = subprocess.run(
        [
            "git",
            "-C",
            str(path),
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise RuntimeError(f"{path} is not in a git repository")
    # The main checkout, even from a worktree that may be removed later.
    return Path(result.stdout.strip()).parent


def repo_name(repo: Path) -> str:
    url = subprocess.run(
        ["git", "-C", str(repo), "remote", "get-url", "origin"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return "/".join(url.removesuffix(".git").replace(":", "/").split("/")[-2:])


def main() -> int:
    args = parser().parse_args()
    try:
        repo = repo_root(args.repo)
        name = repo_name(repo)
        match args.command:
            case "start":
                output = start(args, repo, name)
            case "check":
                output = run_check(repo, name, args.quiet)
            case "status":
                output = status(name)
            case _:
                output = stop(name)
    except Busy as error:
        print(error, file=sys.stderr)
        return 0 if args.command == "check" and args.quiet else 1
    except (RuntimeError, OSError, subprocess.CalledProcessError) as error:
        print(f"{now():%Y-%m-%dT%H:%M:%SZ} error: {error}", file=sys.stderr)
        return 1
    if output:
        print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
