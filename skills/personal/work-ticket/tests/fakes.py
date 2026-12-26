from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

from claims import ClaimStore
from github import AGENT_MARKER, Comment, CommentGone, Issue, IssueGone, PullRequest
from ticket import Tickets


def git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@dataclass
class FakeGitHub:
    login: str = "me"
    url: str = "https://example.invalid"
    labels: dict[str, str] = field(
        default_factory=lambda: {
            name: name for name in ("ready-for-agent", "needs-info", "needs-triage")
        }
    )
    all_issues: dict[int, Issue] = field(default_factory=dict)
    all_comments: dict[int, list[Comment]] = field(default_factory=dict)
    prs: dict[str, PullRequest] = field(default_factory=dict)
    edits: list[int] = field(default_factory=list)
    main_red: bool = False
    broken: bool = False
    last_id: int = 0

    def add(self, number: int, **changes: object) -> None:
        issue = Issue(
            number, f"Issue {number}", True, frozenset({"ready-for-agent"}),
            frozenset(), "", (), (),
        )  # fmt: skip
        self.all_issues[number] = replace(issue, **changes)

    def say(
        self, issue: int, body: str, author: str = "dev", trusted: bool = True
    ) -> int:
        self.last_id += 1
        comment = Comment(self.last_id, author, trusted, body)
        self.all_comments.setdefault(issue, []).append(comment)
        return self.last_id

    def issue(self, number: int) -> Issue:
        if number not in self.all_issues:
            raise IssueGone("Could not resolve to an issue")
        return self.all_issues[number]

    def ready_issues(self) -> list[Issue]:
        return [
            i
            for i in self.all_issues.values()
            if i.open and "ready-for-agent" in i.labels
        ]

    def comments(self, issue: int) -> list[Comment]:
        return list(self.all_comments.get(issue, []))

    def post_comment(self, issue: int, body: str) -> int:
        if self.broken:
            raise RuntimeError("GitHub is down")
        return self.say(issue, f"{AGENT_MARKER}\n{body}", self.login)

    def edit_comment(self, comment: int, body: str) -> None:
        if all(c.id != comment for found in self.all_comments.values() for c in found):
            raise CommentGone("HTTP 404")
        self.edits.append(comment)

    def set_labels(self, issue: Issue, add: str, remove: set[str]) -> None:
        current = self.all_issues[issue.number]
        self.all_issues[issue.number] = replace(
            current, labels=(current.labels - remove) | {add}
        )

    def assign_only_me(self, issue: Issue) -> None:
        self.all_issues[issue.number] = replace(
            self.all_issues[issue.number], assignees=frozenset({self.login})
        )

    def unassign_me(self, issue: Issue) -> None:
        current = self.all_issues[issue.number]
        self.all_issues[issue.number] = replace(
            current, assignees=current.assignees - {self.login}
        )

    def pull_request(self, url: str) -> PullRequest:
        return self.prs[url]

    def convert_to_draft(self, url: str) -> None:
        if self.broken:
            raise RuntimeError("drafts are not available")
        self.prs[url] = replace(self.prs[url], draft=True)

    def default_branch_failing(self) -> bool:
        return self.main_red


@pytest.fixture
def store(tmp_path: Path) -> ClaimStore:
    git("init", "-q", "--bare", "remote.git", cwd=tmp_path)
    git("init", "-q", "clone", cwd=tmp_path)
    git("remote", "add", "origin", str(tmp_path / "remote.git"), cwd=tmp_path / "clone")
    return ClaimStore(tmp_path / "clone")


@pytest.fixture
def github() -> FakeGitHub:
    return FakeGitHub()


@pytest.fixture
def tickets(store: ClaimStore, github: FakeGitHub) -> Tickets:
    return Tickets(store, github)


@pytest.fixture
def age(store: ClaimStore) -> Callable[..., None]:
    def _age(issue: int, **delta: float) -> None:
        stored = store.read(issue)
        assert stored
        old = replace(stored.claim, at=stored.claim.at - timedelta(**delta))
        store.write(issue, old, stored.sha)

    return _age
