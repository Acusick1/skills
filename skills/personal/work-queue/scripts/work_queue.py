#!/usr/bin/env python3
"""Keep one ticket thread active while a repo has ready-for-agent issues."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import schedule
import shared  # noqa: F401
from claims import ClaimLost, ClaimStore, now
from config import Busy, LastCheck, LocalState, Settings, Thread, local_state
from config import state_path as path_for
from github import GitHub
from picker import Queue
from ticket import Tickets, Tracker
from tools import TOOLS, tool_for


def use_environment(settings: Settings) -> None:
    """Give a check the same environment from cron as from a terminal, so that
    what `start` tried is what the schedule gets."""
    kept = {
        k: os.environ[k] for k in ("HOME", "USER", "XDG_STATE_HOME") if k in os.environ
    }
    os.environ.clear()
    os.environ.update(kept | {"PATH": settings.path, "LANG": "C.UTF-8"} | settings.env)


def check(local: LocalState, store: ClaimStore, github: Tracker) -> LastCheck:
    settings = local.settings
    if settings is None:
        raise RuntimeError("no queue here yet; run `work-queue start` first")
    running = {
        int(issue)
        for issue, thread in local.threads.items()
        if tool_for(settings, thread.tool).is_running(thread.id)
    }
    queue = Queue(store, github, local)
    only = set(settings.issues) if settings.issues else None
    picked = queue.next(running, settings.merge, only, settings.label)
    summary = str(picked["result"])
    if summary == "start":
        summary = open_thread(local, settings, Tickets(store, github), picked)
    elif summary == "busy":
        summary = "working on " + ", ".join(f"#{n}" for n in picked["issues"])
    elif summary == "nothing":
        summary = "nothing to start"
    return LastCheck(now().isoformat(timespec="seconds"), summary, picked["log"])


def open_thread(
    local: LocalState, settings: Settings, tickets: Tickets, picked: dict[str, object]
) -> str:
    issue, token = int(str(picked["issue"])), str(picked["token"])
    passing = f"{issue} token={token}" + (" merge" if settings.merge else "")
    try:
        thread = tool_for(settings).open(
            f"#{issue} {picked['title']}",
            f"Call the Skill tool with `work-ticket`, passing `{passing}`.",
        )
    except RuntimeError:
        local.failed_starts += 1
        tickets.release(issue, token)
        raise
    local.threads[str(issue)] = Thread(settings.tool, thread)
    return f"started #{issue}: {tool_for(settings).where(thread)}"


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
    with local_state(path) as local:
        github = GitHub(repo)
        _ = github.labels, github.login
        local.settings, local.failed_starts = settings, 0
        local.last_check = check(local, ClaimStore(repo), github)
        summary = local.last_check.summary
    schedule.install(name, str(repo), args.every, path.with_suffix(".log"))
    merging = "merges" if settings.merge else "stops at the pull request"
    return f"{summary}\nchecking {name} every {args.every} minutes; {merging}"


def run_check(repo: Path, name: str, quiet: bool) -> str:
    with local_state(path_for(name)) as local:
        if local.settings is None:
            raise RuntimeError("no queue here yet; run `work-queue start` first")
        use_environment(local.settings)
        before = local.last_check
        try:
            local.last_check = check(local, ClaimStore(repo), GitHub(repo))
        except (RuntimeError, ClaimLost) as error:
            failed = LastCheck(
                now().isoformat(timespec="seconds"), f"failed: {error}", []
            )
            local.last_check = failed
            if quiet and before and before.summary == failed.summary:
                return ""
            raise
        last = local.last_check
    # The log records changes, not every idle check.
    if quiet and before and (before.summary, before.log) == (last.summary, last.log):
        return ""
    return "\n".join([f"{last.at} {last.summary}", *(f"  {line}" for line in last.log)])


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
        return 0
    except (RuntimeError, ClaimLost, subprocess.CalledProcessError) as error:
        print(f"{now():%Y-%m-%dT%H:%M:%SZ} error: {error}", file=sys.stderr)
        return 1
    if output:
        print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
