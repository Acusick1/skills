"""Which ticket this machine should work next, if any."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any

import shared  # noqa: F401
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
from config import LocalState
from github import Issue, IssueGone
from ticket import Tickets, Tracker, unavailable

STALE_AFTER = timedelta(hours=2)
START_WITHIN = timedelta(minutes=30)
# Longer than one check, so a thread that looks idle once is not declared dead.
DEAD_AFTER = timedelta(minutes=20)
FAILED_STARTS_BEFORE_PAUSE = 2


@dataclass
class Queue:
    """Decides what one check should do, from the claims and the tracker."""

    store: ClaimStore
    github: Tracker
    local: LocalState
    log: list[str] = field(default_factory=list)
    unstarted: set[int] = field(default_factory=set)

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
                "the last threads never started; fix the cause, "
                "then run `work-queue start` again"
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
                self.log.append(f"#{issue.number}: another queue took it")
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
