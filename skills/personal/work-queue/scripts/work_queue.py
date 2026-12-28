#!/usr/bin/env python3
"""Keep one ticket thread active while a repo has ready-for-agent issues."""

from __future__ import annotations

import argparse
import signal
import subprocess
import sys
import time
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path

import shared  # noqa: F401
from claims import HELD, Claim, ClaimConflict, ClaimLost, ClaimStore, State, now
from config import (
    Event,
    LastCheck,
    LocalState,
    Settings,
    Thread,
    local_state,
    only_queue,
    running,
)
from config import state_path as path_for
from github import GitHub, origin_name
from picker import WAITING_CHECK, Paused, Queue, Start, Working
from ticket import Tickets, Tracker
from tools import TOOLS, MayHaveOpened, tool_for

RECENT = 10
POLL_SECONDS = 1
STOP_SECONDS = 10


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
        close=lambda t: tool_for(settings, t.tool).close(t.id),
    )
    only = set(settings.issues) if settings.issues is not None else None
    outcome = queue.next(settings.merge, only, settings.label)
    if isinstance(outcome, Start):
        return open_thread(local, settings, Tickets(store, github), outcome)
    if isinstance(outcome, Working):
        return "working on " + ", ".join(f"#{n}" for n in outcome.issues)
    summary = "paused" if isinstance(outcome, Paused) else "nothing to start"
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
    local.threads[str(ticket.issue)] = Thread(
        settings.tool, thread, settings.merge, token=ticket.token
    )
    started = f"#{ticket.issue} started: {tool_for(settings).where(thread)}"
    local.record(started)
    return started


def start(args: argparse.Namespace, repo: Path, name: str) -> None:
    """Check until interrupted or stopped. Closing the terminal ends it too."""
    settings = Settings(
        repo=str(repo),
        tool=args.tool,
        model=args.model,
        provider=args.provider,
        permission_mode=args.permission_mode,
        merge=args.merge,
        issues=args.issues,
        label=args.label,
        every=args.every,
    )
    github = GitHub(repo)
    github.require_origin()
    _ = github.labels, github.login
    path = path_for(name)
    # So that a ticket whose thread is being opened is given back.
    for ending_signal in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(ending_signal, signal.default_int_handler)
    with only_queue(path):
        with local_state(path) as local:
            local.settings, local.stop_requested = settings, False
            local.failed_starts = 0
            merging = "merges" if settings.merge else "stops at the pull request"
            print(f"checking {name} every {args.every} minutes; {merging}")
            print("keep this open: Ctrl-C stops the queue", flush=True)
            for issue, thread in local.threads.items():
                if thread.merge and not settings.merge:
                    print(f"#{issue} was opened to merge, and still will")
        with suppress(KeyboardInterrupt):
            keep_checking(path, repo, timedelta(minutes=args.every))
        print(f"\nstopped checking {name}; open threads carry on")


def keep_checking(path: Path, repo: Path, every: timedelta) -> None:
    first = True
    while True:
        with local_state(path) as local:
            if local.stop_requested:
                return
            seen = local.events[-1].id if local.events else 0
            last = recorded_check(local, repo)
            new = [e for e in local.events if e.id > seen]
            waiting = any(t.waiting_since for t in local.threads.values())
        for event in new:
            print(line_for(event), flush=True)
        if first and not new:
            print(described(last), flush=True)
        first = False
        due = now() + (min(every, WAITING_CHECK) if waiting else every)
        while now() < due:
            time.sleep(POLL_SECONDS)
            if LocalState.from_json(path.read_text()).stop_requested:
                return


def watch(name: str) -> None:
    """Print events as a queue in another terminal records them."""
    path = path_for(name)
    if not path.exists():
        raise RuntimeError(f"no queue for {name}")
    seen = None
    try:
        while True:
            # Asked first, so that the last events of a queue that ends are shown.
            on = running(path)
            local = LocalState.from_json(path.read_text())
            if seen is None:
                seen = local.events[-RECENT:][0].id - 1 if local.events else 0
            for event in local.events:
                if event.id > seen:
                    print(line_for(event), flush=True)
                    seen = event.id
            if not on:
                print("this queue is not running")
                return
            time.sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        print("\nstopped watching; the queue is still running (`work-queue stop`)")


def line_for(event: Event) -> str:
    return f"{datetime.fromisoformat(event.at).astimezone():%a %H:%M}  {event.text}"


def recorded_check(local: LocalState, repo: Path) -> LastCheck:
    """Any failure is recorded, since nobody may be watching."""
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


def status(name: str) -> str:
    path = path_for(name)
    if not path.exists():
        return f"no queue for {name}"
    local = LocalState.from_json(path.read_text())
    settings, last = local.settings, local.last_check
    if settings is None:
        return f"no queue for {name}"
    on = running(path)
    lines = [
        f"{name}: " + (f"every {settings.every} minutes" if on else "not running"),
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
    if local.events:
        lines += ["recent:", *(f"  {line_for(e)}" for e in local.events[-RECENT:])]
    return "\n".join(lines)


def stop(name: str) -> str:
    path = path_for(name)
    if not running(path):
        return f"no queue is running for {name}"
    with local_state(path) as local:
        local.stop_requested = True
    # So that `start` can follow at once.
    for _ in range(STOP_SECONDS * 5):
        if not running(path):
            break
        time.sleep(0.2)
    else:
        return f"asked the queue for {name} to stop; it is still ending"
    return f"stopped checking {name}; open threads carry on"


def numbers(text: str) -> list[int]:
    found = [int(part) for part in text.replace("#", "").split(",") if part.strip()]
    if not found:
        # No filter at all would work every ready issue.
        raise argparse.ArgumentTypeError("names no issue")
    return found


def minutes(text: str) -> int:
    value = int(text)
    if not 1 <= value <= 15:
        raise argparse.ArgumentTypeError("must be from 1 to 15 minutes")
    return value


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="work-queue", description=__doc__)
    root.add_argument("--repo", type=Path, default=Path.cwd())
    commands = root.add_subparsers(dest="command", required=True)
    starting = commands.add_parser(
        "start",
        help="check every few minutes and show progress, until Ctrl-C",
    )
    starting.add_argument("--tool", required=True, choices=sorted(TOOLS))
    starting.add_argument("--model")
    starting.add_argument("--provider", help="t3 only; defaults to claudeAgent")
    starting.add_argument("--permission-mode", help="claude only")
    starting.add_argument("--merge", action="store_true", help="merge ready PRs")
    starting.add_argument("--issues", type=numbers, help="only these, such as 4,7")
    starting.add_argument("--label", help="only issues that also carry this label")
    starting.add_argument("--every", type=minutes, default=5, metavar="MINUTES")
    commands.add_parser("status", help="show settings, last check and open threads")
    commands.add_parser(
        "watch", help="show the progress of a queue in another terminal"
    )
    commands.add_parser("stop", help="stop a queue in another terminal")
    return root


def repo_root(path: Path) -> Path:
    def ask(*question: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--path-format=absolute", *question],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode:
            raise RuntimeError(f"{path} is not in a git repository")
        return result.stdout.strip()

    # A submodule's git directory is inside its parent repo's.
    if ask("--show-superproject-working-tree"):
        return Path(ask("--show-toplevel"))
    # The main checkout, even from a worktree that may be removed later.
    return Path(ask("--git-common-dir")).parent


def main() -> int:
    args = parser().parse_args()
    output = ""
    try:
        repo = repo_root(args.repo)
        name = origin_name(repo)
        if args.command == "start":
            start(args, repo, name)
        elif args.command == "watch":
            watch(name)
        elif args.command == "status":
            output = status(name)
        else:
            output = stop(name)
    except (RuntimeError, OSError, subprocess.CalledProcessError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted")
        return 130
    if output:
        print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
