#!/usr/bin/env python3
"""Claim, hand over and queue GitHub issues, one conversation per issue."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from typing import Any, Protocol

from claims import (
    HELD,
    Claim,
    ClaimConflict,
    ClaimLost,
    ClaimStore,
    State,
    Stored,
    new_token,
    now,
)
from github import Comment, GitHub, Issue, IssueGone, PullRequest

STALE_AFTER = timedelta(hours=2)
START_WITHIN = timedelta(minutes=30)
# Longer than one check, so a thread that looks idle once is not declared dead.
DEAD_AFTER = timedelta(minutes=20)
FAILED_STARTS_BEFORE_PAUSE = 2


class Tracker(Protocol):
    @property
    def login(self) -> str: ...
    def issue(self, number: int) -> Issue: ...
    def ready_issues(self) -> list[Issue]: ...
    def comments(self, issue: int) -> list[Comment]: ...
    def post_comment(self, issue: int, body: str) -> int: ...
    def edit_comment(self, comment: int, body: str) -> None: ...
    def set_labels(self, issue: Issue, add: str, remove: set[str]) -> None: ...
    def assign_only_me(self, issue: Issue) -> None: ...
    def pull_request(self, url: str) -> PullRequest: ...
    def convert_to_draft(self, url: str) -> None: ...
    def default_branch_failing(self) -> bool: ...
    @property
    def labels(self) -> dict[str, str]: ...


class Refused(Exception):
    """The command does not apply to the ticket as it stands."""


def unavailable(github: Tracker, issue: Issue) -> str | None:
    """Why the queue must leave a ticket with no history alone."""
    if not issue.open:
        return "closed"
    if issue.open_blockers:
        return f"blocked by {issue.open_blockers}"
    if issue.assignees:
        return "assigned, so someone has it"
    if any(github.pull_request(url).state == "OPEN" for url in issue.pull_requests):
        return "already has a pull request"
    return None


@dataclass
class Tickets:
    """What the thread working on a ticket can do with it."""

    store: ClaimStore
    github: Tracker

    def start(
        self, issue: int, token: str | None = None, takeover: bool = False
    ) -> dict[str, Any]:
        """Take the ticket. Repeating it with the same token finishes a start that
        failed partway."""
        stored = self.store.held(issue, token) if token else self.store.read(issue)
        base = stored.claim if stored else None
        if base and base.state in HELD and not token and not takeover:
            raise Refused(
                f"issue {issue} is being worked on by {base.holder}, last active "
                f"{base.at:%Y-%m-%d %H:%M} UTC; takeover is explicit"
            )
        details = self.github.issue(issue)
        comments = self.github.comments(issue)
        pr = self.github.pull_request(base.pr) if base and base.pr else None

        origin = base
        if base and base.state in HELD:
            origin = Claim.from_dict(base.previous) if base.previous else None
        fresh = Claim(State.RUNNING, new_token(), self.github.login, now())
        claim = replace(
            base or fresh,
            state=State.RUNNING,
            token=token or fresh.token,
            holder=self.github.login,
            at=now(),
            instance=base.instance if base and token else None,
            seen_comment=max((c.id for c in comments), default=0),
            handled_review=pr.changes_requested_at if pr else None,
            previous=origin.to_dict() if origin else None,
        )
        if token:
            self.store.update(issue, token, lambda _: claim)
        else:
            self.store.write(issue, claim, stored.sha if stored else None)

        # From here the caller must always receive the token.
        warnings: list[str] = []

        def attempt(change: Callable[[], None]) -> None:
            try:
                change()
            except RuntimeError as error:
                warnings.append(str(error))

        if pr and pr.state == "OPEN" and not pr.draft:
            attempt(lambda: self.github.convert_to_draft(pr.url))
        # A ticket with no history keeps its labels and assignee, so that
        # issue-to-pr's gate judges it exactly as it would without a queue.
        if takeover or origin:
            attempt(
                lambda: self.github.set_labels(
                    details, "ready-for-agent", {"needs-info", "needs-triage"}
                )
            )
            attempt(lambda: self.github.assign_only_me(details))
        since = (origin or claim).seen_comment
        return {
            "token": claim.token,
            "title": details.title,
            "handoff_comment": claim.handoff_comment,
            "question_comment": claim.question_comment,
            "pr": claim.pr,
            "changes_requested": bool(pr and pr.changes_requested_at),
            "replies": [
                {"author": c.author, "body": c.body}
                for c in comments
                if c.id > since and c.from_person
            ],
            "warnings": warnings,
        }

    def verify(self, issue: int, token: str) -> None:
        self.store.update(issue, token, lambda claim: claim)

    def handoff(self, issue: int, token: str, body: str) -> None:
        text = checked(body)
        claim = self.store.update(issue, token, lambda c: c).claim
        text = f"**Agent handoff** (held by {claim.holder})\n\n{text}"
        if claim.handoff_comment:
            self.github.edit_comment(claim.handoff_comment, text)
            return
        comment = self.github.post_comment(issue, text)
        self.store.update(issue, token, lambda c: replace(c, handoff_comment=comment))

    def park(
        self, issue: int, token: str, body: str | None = None, new: bool = False
    ) -> None:
        """Hand the ticket to a person. While a question is open, the default is
        to stay silent or edit it: only `new` posts a second comment."""
        question = self.store.held(issue, token).claim.question_comment
        if body is None and question is None:
            raise Refused("say what a person needs to answer")
        # The state changes last: a parked ticket still labelled ready counts as
        # answered, and one without its comment would wait unseen.
        text = (
            f"{checked(body)}\n\nReply here and an agent will pick this up again."
            if body is not None
            else None
        )
        self.github.set_labels(
            self.github.issue(issue), "needs-info", {"ready-for-agent"}
        )
        if text and question and not new:
            self.github.edit_comment(question, text)
        elif text:
            question = self.github.post_comment(issue, text)
        self.store.update(
            issue,
            token,
            lambda c: replace(
                c,
                state=State.PARKED,
                instance=None,
                question_comment=question,
                previous=None,
            ),
        )

    def finish(self, issue: int, token: str, pr: str) -> None:
        found = self.github.pull_request(pr)
        if found.state == "CLOSED" or (found.state == "OPEN" and found.draft):
            raise Refused(f"{pr} is not ready for review or merged")
        self.store.update(
            issue,
            token,
            lambda c: replace(
                c,
                state=State.IN_REVIEW,
                instance=None,
                pr=pr,
                question_comment=None,
                previous=None,
            ),
        )

    def release(self, issue: int, token: str) -> None:
        """Give the ticket back without a comment. Refused when the queue would
        only pick it up again."""
        stored = self.store.held(issue, token)
        if stored.claim.state is State.RUNNING:
            details = self.github.issue(issue)
            if stored.claim.previous or not unavailable(self.github, details):
                raise Refused("the queue would pick this up again; park it instead")
        self.restore(issue, stored)

    def restore(self, issue: int, stored: Stored) -> None:
        if stored.claim.previous:
            self.store.write(issue, Claim.from_dict(stored.claim.previous), stored.sha)
        else:
            self.store.delete(issue, stored.sha)


@dataclass
class LocalState:
    """What one launcher remembers between checks. The instance id is opaque
    because it is pushed with every claim."""

    instance: str = field(default_factory=new_token)
    threads: dict[str, str] = field(default_factory=dict)
    failed_starts: int = 0


@contextmanager
def local_state(path: Path) -> Generator[LocalState]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        file.seek(0)
        text = file.read()
        state = LocalState(**json.loads(text)) if text else LocalState()
        try:
            yield state
        finally:
            file.seek(0)
            file.truncate()
            json.dump(asdict(state), file, indent=2)


@dataclass
class Queue:
    """One launcher's scheduled check."""

    store: ClaimStore
    github: Tracker
    local: LocalState
    log: list[str] = field(default_factory=list)
    unstarted: set[int] = field(default_factory=set)

    def threads(self) -> dict[str, str | None]:
        _ = self.github.labels  # Setup relies on this to report a missing mapping.
        return {
            str(n): self.local.threads.get(str(n))
            for n, stored in self.store.read_all().items()
            if self._mine(stored.claim)
        }

    def _mine(self, claim: Claim) -> bool:
        return claim.state in HELD and claim.instance == self.local.instance

    def next(
        self,
        running: set[int],
        merge: bool = False,
        issues: set[int] | None = None,
        label: str | None = None,
    ) -> dict[str, Any]:
        claims = self.store.read_all()
        busy = [n for n, s in claims.items() if self._still_held(n, s, running)]
        mine = [n for n in busy if self._mine(claims[n].claim)]
        live = {str(n) for n in mine}
        if self.local.threads.keys() - live - {str(n) for n in self.unstarted}:
            self.local.failed_starts = 0
        self.local.threads = {n: t for n, t in self.local.threads.items() if n in live}
        if mine:
            return self._result("busy", issues=mine)
        if self.local.failed_starts >= FAILED_STARTS_BEFORE_PAUSE:
            self.log.append(
                "the last threads never started; fix the setup, then resume"
            )
            return self._result("paused")
        if merge and self.github.default_branch_failing():
            self.log.append("the default branch is failing")
            return self._result("nothing")
        # Checking on threads may have released or parked some of these.
        claims = self.store.read_all()
        for issue, stored in self._candidates(claims, issues, label):
            fresh = Claim(State.RESERVED, new_token(), self.github.login, now())
            claim = replace(
                stored.claim if stored else fresh,
                state=State.RESERVED,
                token=fresh.token,
                holder=fresh.holder,
                at=fresh.at,
                instance=self.local.instance,
                previous=stored.claim.to_dict() if stored else None,
            )
            try:
                self.store.write(issue.number, claim, stored.sha if stored else None)
            except ClaimConflict:
                self.log.append(f"#{issue.number}: another launcher took it")
                continue
            return self._result(
                "start", issue=issue.number, title=issue.title, token=claim.token
            )
        return self._result("nothing")

    def _result(self, result: str, **details: object) -> dict[str, Any]:
        return {"result": result, **details, "log": self.log}

    def _still_held(self, issue: int, stored: Stored, running: set[int]) -> bool:
        claim = stored.claim
        if claim.state not in HELD:
            return False
        age = now() - claim.at
        try:
            if not self._mine(claim):
                if age < STALE_AFTER:
                    return True
                self._give_up(issue, stored)
                return False
            if issue in running:
                if claim.state is State.RUNNING:
                    self.local.failed_starts = 0
                self.store.update(issue, claim.token, lambda c: c)
                return True
            if age < (START_WITHIN if claim.state is State.RESERVED else DEAD_AFTER):
                return True
            self._give_up(issue, stored)
            return False
        except (ClaimConflict, ClaimLost):
            self.log.append(f"#{issue}: changed during the check")
            return True
        except RuntimeError as error:
            # An unreachable ticket still counts as this launcher's, so that one
            # failed call cannot start a second thread.
            self.log.append(f"#{issue}: {error}")
            return self._mine(claim)

    def _give_up(self, issue: int, stored: Stored) -> None:
        tickets = Tickets(self.store, self.github)
        claim = stored.claim
        if claim.state is State.RESERVED:
            tickets.restore(issue, stored)
            self.log.append(f"#{issue}: its thread never started")
            if self._mine(claim):
                self.unstarted.add(issue)
                self.local.failed_starts += 1
            return
        try:
            finished = not self.github.issue(issue).open
        except IssueGone:
            finished = True
        if finished:
            self.store.delete(issue, stored.sha)
            return
        # A fresh token first, so the silent thread cannot act on the ticket and
        # only one launcher comments.
        fenced = replace(
            claim,
            token=new_token(),
            instance=None,
            at=now(),
            restart_after=max((c.id for c in self.github.comments(issue)), default=0),
        )
        self.store.write(issue, fenced, stored.sha)
        tickets.park(
            issue,
            fenced.token,
            "The agent working on this stopped before finishing "
            f"(last active {claim.at:%Y-%m-%d %H:%M} UTC). "
            'Reply with anything, such as "try again", to restart it.',
            new=True,
        )
        self.log.append(f"#{issue}: its thread stopped, parked")

    def _candidates(
        self,
        claims: dict[int, Stored],
        only: set[int] | None,
        label: str | None,
    ) -> Iterator[tuple[Issue, Stored | None]]:
        def wanted(issue: Issue) -> bool:
            if only is not None and issue.number not in only:
                return False
            if label is not None and label not in issue.labels:
                return False
            if issue.open_blockers:
                self.log.append(f"#{issue.number}: blocked by {issue.open_blockers}")
                return False
            return True

        for number, stored in claims.items():
            if stored.claim.state in HELD:
                continue
            try:
                issue = self.github.issue(number)
                if not issue.open:
                    self.store.delete(number, stored.sha)
                elif self._wants_agent(issue, stored) and wanted(issue):
                    yield issue, stored
            except IssueGone:
                self.store.delete(number, stored.sha)
            except (ClaimConflict, RuntimeError) as error:
                self.log.append(f"#{number}: {error}")

        for issue in sorted(self.github.ready_issues(), key=lambda i: i.number):
            if issue.number in claims or not wanted(issue):
                continue
            try:
                reason = unavailable(self.github, issue)
            except RuntimeError as error:
                reason = str(error)
            if reason:
                self.log.append(f"#{issue.number}: {reason}")
            else:
                yield issue, None

    def _wants_agent(self, issue: Issue, stored: Stored) -> bool:
        claim = stored.claim
        if claim.state is State.PARKED:
            return self.github.labels["ready-for-agent"] in issue.labels or any(
                c.from_person and c.id > max(claim.seen_comment, claim.restart_after)
                for c in self.github.comments(issue.number)
            )
        if claim.pr is None:
            return False
        pr = self.github.pull_request(claim.pr)
        if pr.state == "MERGED":
            # Reopened after the merge, so its history no longer applies.
            self.store.delete(issue.number, stored.sha)
            return False
        if pr.state != "OPEN":
            self.log.append(f"#{issue.number}: open, but its pull request is not")
            return False
        requested, handled = pr.changes_requested_at, claim.handled_review
        return requested is not None and (handled is None or requested > handled)


def checked(body: str) -> str:
    if str(Path.home()) in body:
        raise Refused("the comment contains a local path; remove it before posting")
    if not body.strip():
        raise Refused("the comment is empty")
    return body.strip()


def body_from(path: str | None) -> str | None:
    if path is None:
        return None
    return sys.stdin.read() if path == "-" else Path(path).read_text()


def numbers(text: str) -> set[int]:
    return {int(part) for part in text.replace("#", "").split(",") if part.strip()}


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument("--repo", type=Path, default=Path.cwd())
    commands = root.add_subparsers(dest="command", required=True)

    def worker(name: str, summary: str) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=summary)
        command.add_argument("issue", type=int)
        return command

    start = worker("start", "take the ticket and print what is known about it")
    start.add_argument("--token", help="from the launcher, when it reserved the ticket")
    start.add_argument("--takeover", action="store_true")
    for name, summary in {
        "verify": "fail unless this thread still holds the ticket",
        "handoff": "create or edit the one handoff comment",
        "park": "ask a person, and stop holding the ticket",
        "finish": "record that the pull request is ready or merged",
        "release": "give the ticket back unchanged",
    }.items():
        command = worker(name, summary)
        command.add_argument("--token", required=True)
        if name == "handoff":
            command.add_argument("--body-file", required=True, help="- for stdin")
        if name == "park":
            command.add_argument("--body-file", help="- for stdin; omit to stay silent")
            command.add_argument("--new", action="store_true")
        if name == "finish":
            command.add_argument("--pr", required=True)

    def launcher(name: str, summary: str) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=summary)
        command.add_argument("--launcher", required=True, help="such as t3 or claude")
        return command

    launcher("threads", "list the threads this launcher is waiting on")
    launcher("resume", "clear a pause after failed starts")
    following = launcher("next", "check on threads and reserve the next ticket")
    following.add_argument("--running", type=numbers, default=set())
    following.add_argument("--merge", action="store_true")
    following.add_argument("--issues", type=numbers)
    following.add_argument("--label")
    launched = launcher("launched", "record the thread opened for a ticket")
    launched.add_argument("issue", type=int)
    launched.add_argument("--thread", required=True)
    return root


def run(args: argparse.Namespace) -> dict[str, Any]:
    store = ClaimStore(args.repo)
    github = GitHub(args.repo)
    tickets = Tickets(store, github)
    match args.command:
        case "start":
            return tickets.start(args.issue, args.token, args.takeover)
        case "verify":
            tickets.verify(args.issue, args.token)
        case "handoff":
            tickets.handoff(args.issue, args.token, body_from(args.body_file) or "")
        case "park":
            tickets.park(args.issue, args.token, body_from(args.body_file), args.new)
        case "finish":
            tickets.finish(args.issue, args.token, args.pr)
        case "release":
            tickets.release(args.issue, args.token)
        case _:
            root = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
            name = f"{github.name.replace('/', '--')}--{args.launcher}.json"
            with local_state(root / "work-queue" / name) as local:
                queue = Queue(store, github, local)
                match args.command:
                    case "threads":
                        return {"threads": queue.threads()}
                    case "resume":
                        local.failed_starts = 0
                    case "launched":
                        local.threads[str(args.issue)] = args.thread
                    case "next":
                        return queue.next(
                            args.running, args.merge, args.issues, args.label
                        )
    return {"result": "ok"}


def main() -> int:
    try:
        print(json.dumps(run(parser().parse_args()), indent=2))
    except ClaimLost as error:
        print(f"claim lost: {error}", file=sys.stderr)
        return 3
    except (Refused, ClaimConflict) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 2
    except RuntimeError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
