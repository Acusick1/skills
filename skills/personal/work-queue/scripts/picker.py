"""Which ticket this machine should work next, if any."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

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
from config import LocalState, Thread
from github import Issue, IssueGone
from ticket import Tickets, Tracker, unavailable
from tools import Activity

STALE_AFTER = timedelta(hours=2)
START_WITHIN = timedelta(minutes=30)
# Longer than one check, so a thread that looks stopped once is not given up on.
DEAD_AFTER = timedelta(minutes=20)
# Time for someone watching to answer before the ticket is parked.
WAIT_FOR_PERSON = timedelta(minutes=5)
# The queue checks every minute while a thread waits, so a longer gap was sleep.
WAITING_CHECK = timedelta(minutes=1)
WAITING_GAP = timedelta(minutes=3)
FAILED_STARTS_BEFORE_PAUSE = 2


@dataclass
class Start:
    """A ticket this check claimed, which needs a thread."""

    issue: int
    title: str
    token: str


@dataclass
class Working:
    issues: list[int]


class Idle:
    """Nothing to start."""


class Paused:
    """Threads keep failing to start."""


@dataclass
class Queue:
    """Decides what one check should do, from the claims and the tracker."""

    store: ClaimStore
    github: Tracker
    local: LocalState
    activity: Callable[[Thread], Activity]
    log: list[str] = field(default_factory=list)
    unstarted: set[int] = field(default_factory=set)
    flagged: set[int] = field(default_factory=set)
    report: Callable[[int, Claim | None], None] = lambda *_: None
    close: Callable[[Thread], None] = lambda _: None

    def _mine(self, claim: Claim) -> bool:
        return claim.state in HELD and claim.instance == self.local.instance

    def next(
        self,
        merge: bool = False,
        issues: set[int] | None = None,
        label: str | None = None,
    ) -> Start | Working | Idle | Paused:
        claims = self.store.read_all()
        busy = [n for n, s in claims.items() if self._still_held(n, s)]
        mine = [n for n in busy if self._mine(claims[n].claim)]
        live = {str(n) for n in mine}
        for issue in self.unstarted:
            self.local.threads.pop(str(issue), None)
        gone = {int(n) for n in self.local.threads.keys() - live}
        if gone:
            self.local.failed_starts = 0
        # Forgotten only once reported, so a failure here is retried.
        for issue in sorted(gone | self.flagged):
            stored = self.store.read(issue)
            self.report(issue, stored.claim if stored else None)
            self.local.threads.pop(str(issue), None)
        if mine:
            return Working(mine)
        if self.local.failed_starts >= FAILED_STARTS_BEFORE_PAUSE:
            self.log.append(
                "the last threads never started; fix the cause, "
                "then run `work-queue start` again"
            )
            return Paused()
        if merge and self.github.default_branch_failing():
            self.log.append("the default branch is failing")
            return Idle()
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
            return Start(issue.number, issue.title, claim.token)
        return Idle()

    def _slept(self, longest_gap: timedelta = DEAD_AFTER) -> bool:
        last = self.local.last_check
        if last is None:
            return False
        return now() - datetime.fromisoformat(last.at) > longest_gap

    def _alive(self, issue: int, claim: Claim, thread: Thread) -> bool:
        """Whether to keep waiting for a thread. Refreshes the claim of a working
        one, so that other queues leave it alone."""
        unseen = False
        try:
            activity = self.activity(thread)
        except RuntimeError as error:
            self.log.append(f"#{issue}: cannot see its thread: {error}")
            unseen = True
        else:
            if activity is not Activity.STOPPED:
                if activity is Activity.WAITING:
                    if thread.waiting_since is None or self._slept(WAITING_GAP):
                        thread.waiting_since = now().isoformat()
                    since = datetime.fromisoformat(thread.waiting_since)
                    if now() - since >= WAIT_FOR_PERSON:
                        return False
                    self.log.append(f"#{issue}: its thread is waiting for you")
                else:
                    thread.waiting_since = None
                if claim.state is State.RUNNING:
                    self.local.failed_starts = 0
                thread.quiet_since = None
                self.store.update(issue, claim.token, lambda c: c)
                return True
            thread.waiting_since = None
        # Time the machine was asleep says nothing about the thread.
        if thread.quiet_since is None or thread.unseen != unseen or self._slept():
            thread.quiet_since, thread.unseen = now().isoformat(), unseen
        quiet_since = max(datetime.fromisoformat(thread.quiet_since), claim.at)
        return now() - quiet_since < (STALE_AFTER if unseen else DEAD_AFTER)

    def _still_held(self, issue: int, stored: Stored) -> bool:
        claim = stored.claim
        if claim.state not in HELD:
            return False
        age = now() - claim.at
        try:
            if not self._mine(claim):
                if age < STALE_AFTER:
                    return True
                self._give_up(issue, stored)
                if claim.state is State.RUNNING:
                    self.flagged.add(issue)
                return False
            thread = self.local.threads.get(str(issue))
            limit = START_WITHIN if claim.state is State.RESERVED else DEAD_AFTER
            # A new token means that an earlier check gave up on the thread but
            # could not finish parking, so what it does now no longer matters.
            lost = thread is not None and thread.token not in (None, claim.token)
            if not lost and (
                self._alive(issue, claim, thread) if thread else age < limit
            ):
                return True
            waiting = thread is not None and thread.waiting_since is not None
            self._give_up(issue, stored, waiting)
            if thread and waiting:
                self._close(issue, thread)
            return False
        except (ClaimConflict, ClaimLost):
            self.log.append(f"#{issue}: changed during the check")
            return True
        except RuntimeError as error:
            # An unreachable ticket still counts as this launcher's, so that one
            # failed call cannot start a second thread.
            self.log.append(f"#{issue}: {error}")
            return self._mine(claim)

    def _close(self, issue: int, thread: Thread) -> None:
        # It no longer holds the ticket, so one left open does no harm.
        try:
            self.close(thread)
        except RuntimeError as error:
            self.log.append(f"#{issue}: could not close its thread: {error}")

    def _give_up(self, issue: int, stored: Stored, waiting: bool = False) -> None:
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
            at=now(),
            # So that the next thread gets every reply this one was given.
            told_comment=None,
            # Kept when an earlier attempt to park this failed partway, so that a
            # reply to its comment still counts.
            restart_after=claim.restart_after
            if claim.restart_after is not None
            else max((c.id for c in self.github.comments(issue)), default=0),
        )
        self.store.write(issue, fenced, stored.sha)
        tickets.park(
            issue,
            fenced.token,
            (
                "The agent working on this stopped to ask for something in its own "
                "thread, and nobody was there to answer. "
                if waiting
                else "The agent working on this stopped before finishing. "
            )
            + 'Reply with anything, such as "try again", to restart it.',
            new=True,
        )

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

    def _with_a_person(self, issue: Issue, claim: Claim) -> str | None:
        """Why a parked ticket is no longer an agent's to continue."""
        if others := sorted(issue.assignees - {claim.holder}):
            return f"assigned to {', '.join(others)}"
        for name in ("ready-for-human", "wontfix"):
            label = self.github.labels.get(name)
            if label in issue.labels:
                return f"labelled {label}"
        return None

    def _wants_agent(self, issue: Issue, stored: Stored) -> bool:
        claim = stored.claim
        if claim.state is State.PARKED:
            answered = self.github.labels["ready-for-agent"] in issue.labels or any(
                c.from_person
                and c.id > max(claim.seen_comment, claim.restart_after or 0)
                for c in self.github.comments(issue.number)
            )
            taken = answered and self._with_a_person(issue, claim)
            if taken:
                self.log.append(f"#{issue.number}: {taken}")
            return answered and not taken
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
