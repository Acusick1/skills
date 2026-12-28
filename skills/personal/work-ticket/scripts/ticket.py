#!/usr/bin/env python3
"""Claim, hand over and finish one GitHub issue."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol

import supported  # noqa: F401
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
from github import AGENT_MARKER, Comment, CommentGone, GitHub, Issue, PullRequest


class Tracker(Protocol):
    @property
    def login(self) -> str: ...
    @property
    def url(self) -> str: ...
    def issue(self, number: int) -> Issue: ...
    def ready_issues(self) -> list[Issue]: ...
    def comments(self, issue: int) -> list[Comment]: ...
    def post_comment(self, issue: int, body: str) -> int: ...
    def edit_comment(self, comment: int, body: str) -> None: ...
    def set_labels(self, issue: Issue, add: str, remove: set[str]) -> None: ...
    def assign_only_me(self, issue: Issue) -> None: ...
    def unassign_me(self, issue: Issue) -> None: ...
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
        latest = max((c.id for c in comments), default=0)
        # Comments made before the ticket was first taken are part of the issue,
        # not replies.
        since = latest
        if origin:
            since = origin.seen_comment
        elif base and base.state is State.RUNNING:
            since = base.seen_comment
        fresh = Claim(State.RUNNING, new_token(), self.github.login, now())
        claim = replace(
            base or fresh,
            state=State.RUNNING,
            token=token or fresh.token,
            holder=self.github.login,
            at=now(),
            instance=base.instance if base and token else None,
            seen_comment=since,
            restart_after=None,
            told_comment=latest,
            handled_review=pr.changes_requested_at if pr else None,
            was_unassigned=base.was_unassigned
            if base and base.state is State.RUNNING
            else not details.assignees,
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
        return {
            "token": claim.token,
            "title": details.title,
            "handoff_comment": claim.handoff_comment,
            "question_comment": claim.question_comment,
            "pr": claim.pr,
            "changes_requested": bool(pr and pr.changes_requested_at),
            "replies": replies(comments, since),
            "warnings": warnings,
        }

    def verify(self, issue: int, token: str) -> dict[str, Any]:
        """Confirm the claim, and return what people said since the last look.
        They count as seen once the ticket is handed over, in case this thread
        stops before acting on them."""
        claim = self.store.held(issue, token).claim
        since = told(claim)
        comments = self.github.comments(issue)
        latest = max((c.id for c in comments), default=since)
        self.store.update(issue, token, lambda c: replace(c, told_comment=latest))
        return {"replies": replies(comments, since)}

    def handoff(self, issue: int, token: str, body: str) -> None:
        text = checked(body)
        claim = self.store.update(issue, token, lambda c: c).claim
        text = f"**Agent handoff** (held by {claim.holder})\n\n{text}"
        comment = self._edit_or_post(
            issue,
            claim.handoff_comment,
            text,
            lambda c: c.body.startswith(f"{AGENT_MARKER}\n**Agent handoff**"),
        )
        if comment == claim.handoff_comment:
            return
        self.store.update(issue, token, lambda c: replace(c, handoff_comment=comment))

    def _edit_or_post(
        self,
        issue: int,
        comment: int | None,
        text: str,
        same: Callable[[Comment], bool],
    ) -> int:
        """`same` recognises the comment when its id is not known: posting can
        succeed when recording it fails, so look before posting."""
        if comment:
            try:
                self.github.edit_comment(comment, text)
            except CommentGone:
                pass
            else:
                return comment
        for c in self.github.comments(issue):
            if c.author == self.github.login and same(c):
                if c.body.strip() != f"{AGENT_MARKER}\n{text}":
                    self.github.edit_comment(c.id, text)
                return c.id
        return self.github.post_comment(issue, text)

    def park(
        self, issue: int, token: str, body: str | None = None, new: bool = False
    ) -> None:
        """Hand the ticket to a person. While a question is open, the default is
        to stay silent or edit it: only `new` posts a second comment."""
        claim = self.store.held(issue, token).claim
        question = claim.question_comment
        if body is None and question is None:
            raise Refused("say what a person needs to answer")
        if body is None and all(c.id != question for c in self.github.comments(issue)):
            raise Refused("the question was deleted from the issue; ask it again")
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
        if text:
            since = max(claim.seen_comment, claim.restart_after or 0)
            question = self._edit_or_post(
                issue,
                None if new else question,
                text,
                lambda c: c.id > since and c.body.strip() == f"{AGENT_MARKER}\n{text}",
            )
        self.store.update(
            issue,
            token,
            lambda c: replace(
                c,
                state=State.PARKED,
                instance=None,
                seen_comment=told(c),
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
                seen_comment=told(c),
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
            # Left behind, the work's own assignment would hide the ticket for good.
            mine = {self.github.login} & details.assignees
            if not stored.claim.was_unassigned:
                mine = set()
            freed = replace(details, assignees=details.assignees - mine)
            if stored.claim.previous or not unavailable(self.github, freed):
                raise Refused("the queue would pick this up again; park it instead")
            if mine:
                self.github.unassign_me(details)
        self.restore(issue, stored)

    def restore(self, issue: int, stored: Stored) -> None:
        if stored.claim.previous:
            self.store.write(issue, Claim.from_dict(stored.claim.previous), stored.sha)
        else:
            self.store.delete(issue, stored.sha)


def told(claim: Claim) -> int:
    return max(claim.seen_comment, claim.told_comment or 0)


def replies(comments: list[Comment], since: int) -> list[dict[str, str]]:
    return [
        {"author": c.author, "body": c.body}
        for c in comments
        if c.id > since and c.from_person
    ]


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


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument("--repo", type=Path, default=Path.cwd())
    commands = root.add_subparsers(dest="command", required=True)

    def worker(name: str, summary: str) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=summary)
        command.add_argument("issue", type=int)
        return command

    start = worker("start", "take the ticket and print what is known about it")
    start.add_argument("--token", help="from the queue, when it reserved the ticket")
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

    return root


def run(args: argparse.Namespace) -> dict[str, Any]:
    store = ClaimStore(args.repo)
    github = GitHub(args.repo)
    github.require_origin()
    tickets = Tickets(store, github)
    if args.command == "start":
        return tickets.start(args.issue, args.token, args.takeover)
    if args.command == "verify":
        return tickets.verify(args.issue, args.token)
    if args.command == "handoff":
        tickets.handoff(args.issue, args.token, body_from(args.body_file) or "")
    elif args.command == "park":
        tickets.park(args.issue, args.token, body_from(args.body_file), args.new)
    elif args.command == "finish":
        tickets.finish(args.issue, args.token, args.pr)
    elif args.command == "release":
        tickets.release(args.issue, args.token)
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
