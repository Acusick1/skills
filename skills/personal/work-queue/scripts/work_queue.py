#!/usr/bin/env python3
"""Keep one ticket thread active while a repo has ready-for-agent issues."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path

import schedule
import shared  # noqa: F401
from claims import HELD, Claim, ClaimConflict, ClaimLost, ClaimStore, State, now
from config import Busy, Event, LastCheck, LocalState, Settings, Thread, local_state
from config import state_path as path_for
from github import GitHub
from picker import Paused, Queue, Start, Working
from ticket import Tickets, Tracker
from tools import TOOLS, MayHaveOpened, tool_for

RECENT = 10
POLL_SECONDS = 1


def use_environment(settings: Settings) -> None:
    """Give a check the same environment from cron as from a terminal, so that
    what `start` tried is what the schedule gets."""
    kept = {k: os.environ[k] for k in ("HOME", "USER") if k in os.environ}
    os.environ.clear()
    os.environ.update(kept | {"PATH": settings.path, "LANG": "C.UTF-8"} | settings.env)


def check(local: LocalState, store: ClaimStore, github: Tracker, log: list[str]) -> str:
    settings = local.settings
    if settings is None:
        raise RuntimeError("no queue here yet; run `work-queue start` first")
    queue = Queue(
        store,
        github,
        local,
        lambda t: tool_for(settings, t.tool).activity(t.id),
        log,
        report=lambda n, claim: local.record(ending(n, claim, github)),
    )
    only = set(settings.issues) if settings.issues else None
    match queue.next(settings.merge, only, settings.label):
        case Start() as ticket:
            summary = open_thread(local, settings, Tickets(store, github), ticket)
        case Working(issues):
            summary = "working on " + ", ".join(f"#{n}" for n in issues)
        case Paused():
            summary = "paused"
            record_change(local, summary)
        case _:
            summary = "nothing to start"
            record_change(local, summary)
    return summary


def record_change(local: LocalState, summary: str) -> None:
    if local.last_check is None or local.last_check.summary != summary:
        local.record(summary)


def ending(issue: int, claim: Claim | None, github: Tracker) -> str:
    """How a ticket left the queue, and where to look."""
    if claim is None:
        return f"#{issue} closed or given back"
    if claim.state in HELD:
        return f"#{issue} continues outside this queue, held by {claim.holder}"
    if claim.state is State.PARKED:
        link = f"{github.url}/issues/{issue}#issuecomment-{claim.question_comment}"
        return f"#{issue} needs an answer: {link}"
    merged = claim.pr and github.pull_request(claim.pr).state == "MERGED"
    return f"#{issue} {'merged' if merged else 'PR ready'}: {claim.pr}"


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
    except (RuntimeError, KeyboardInterrupt) as error:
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
    started = f"#{ticket.issue} started: {tool_for(settings).where(thread)}"
    local.record(started)
    return started


def start(args: argparse.Namespace, repo: Path, name: str) -> None:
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
    with local_state(path, wait=True) as local:
        schedule.install(name, str(repo), args.every, path.with_suffix(".log"))
        merging = "merges" if settings.merge else "stops at the pull request"
        print(f"checking {name} every {args.every} minutes; {merging}", flush=True)
        for issue, thread in local.threads.items():
            if thread.merge and not settings.merge:
                print(f"#{issue} was opened to merge, and still will")
        local.settings, local.scheduled, local.failed_starts = settings, True, 0
        seen = local.events[-1].id if local.events else 0
        last = recorded_check(local, repo)
        changed = bool(local.events) and local.events[-1].id > seen
    follow = sys.stdout.isatty()
    if not (follow and changed):
        print(described(last))
    if follow:
        watch(name, seen)


def watch(name: str, seen: int | None = None) -> None:
    """Print events as checks record them, until interrupted or stopped."""
    path = path_for(name)
    if not path.exists():
        raise RuntimeError(f"no queue for {name}")
    warned = False
    try:
        while True:
            local = LocalState.from_json(path.read_text())
            if seen is None:
                seen = local.events[-RECENT:][0].id - 1 if local.events else 0
            for event in local.events:
                if event.id > seen:
                    print(line_for(event), flush=True)
                    seen = event.id
            if not local.scheduled:
                print("this queue is stopped")
                return
            late = overdue(local)
            if late and not warned:
                print("no check has run lately; is cron running?", flush=True)
            warned = late
            time.sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        print("\nstopped watching; the queue is still running (`work-queue stop`)")


def line_for(event: Event) -> str:
    return f"{datetime.fromisoformat(event.at).astimezone():%a %H:%M}  {event.text}"


def overdue(local: LocalState) -> bool:
    if local.settings is None or local.last_check is None:
        return False
    age = now() - datetime.fromisoformat(local.last_check.at)
    return age > 3 * timedelta(minutes=local.settings.every)


def recorded_check(local: LocalState, repo: Path) -> LastCheck:
    """Any failure is recorded, since nobody watches a scheduled check."""
    before = local.last_check.log if local.last_check else []
    log: list[str] = []
    try:
        summary = check(local, ClaimStore(repo), GitHub(repo), log)
    except Exception as error:  # noqa: BLE001
        summary = f"failed: {error or type(error).__name__}"
        record_change(local, summary)
        # A check cut short has not shown that the earlier reasons are gone.
        log = list(dict.fromkeys([*before, *log]))
    for line in log:
        if line not in before:
            local.record(line)
    last = LastCheck(now().isoformat(timespec="seconds"), summary, log)
    local.last_check = last
    return last


def described(last: LastCheck) -> str:
    return "\n".join([f"{last.at} {last.summary}", *(f"  {line}" for line in last.log)])


def run_check(repo: Path, name: str, quiet: bool) -> str:
    with local_state(path_for(name)) as local:
        if local.settings is None:
            raise RuntimeError("no queue here yet; run `work-queue start` first")
        use_environment(local.settings)
        seen = local.events[-1].id if local.events else 0
        last = recorded_check(local, repo)
        new = [e for e in local.events if e.id > seen]
    return "\n".join(map(line_for, new)) if quiet else described(last)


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
        if on and overdue(local):
            lines.append(f"  overdue: see {path.with_suffix('.log')}")
        lines += [f"  {line}" for line in last.log]
    lines += [
        f"#{issue}: {tool_for(settings, thread.tool).where(thread.id)}"
        for issue, thread in local.threads.items()
    ]
    if local.events:
        lines += ["recent:", *(f"  {line_for(e)}" for e in local.events[-RECENT:])]
    return "\n".join(lines)


def stop(name: str) -> str:
    schedule.remove(name)
    path = path_for(name)
    if path.exists():
        with local_state(path, wait=True) as local:
            local.scheduled = False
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
        "start",
        help="check on a schedule, and show progress; run again to change settings",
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
    commands.add_parser("watch", help="show progress as it happens")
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
    output = ""
    try:
        repo = repo_root(args.repo)
        name = repo_name(repo)
        match args.command:
            case "start":
                start(args, repo, name)
            case "watch":
                watch(name)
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
    except KeyboardInterrupt:
        print("interrupted; `work-queue status` shows whether the queue is on")
        return 130
    if output:
        print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
