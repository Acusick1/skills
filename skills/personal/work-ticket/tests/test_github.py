from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from github import AGENT_MARKER, Comment, CommentGone, GitHub, IssueGone, named_blockers


class CannedGitHub(GitHub):
    def __init__(self, answers: dict[str, Any]) -> None:
        super().__init__(Path())
        self.answers = answers

    def _run(self, *args: str, stdin: str | None = None) -> str:
        return json.dumps(self.answers[" ".join(args[:2])])


def review(author: str, state: str, day: int, role: str = "MEMBER") -> dict[str, Any]:
    return {
        "author": {"login": author},
        "authorAssociation": role,
        "state": state,
        "submittedAt": f"2026-01-{day:02}T10:00:00Z",
    }


class TestNamedBlockers:
    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            ("Blocked by: #3, #4", {3, 4}),
            ("**Blocked by:** #3", {3}),
            ("## Blocked by\n\n- #3\n- #4\n\n## Notes\n\nsee #9", {3, 4}),
            ("## Blocked by\n#3\n#4\n## Notes\n#9", {3, 4}),
            ("- Blocked by #3", {3}),
            ("**Blocked by**\n- #3\n\nSee #9", {3}),
            ("## Blocked by\n\nNone, can start immediately", set()),
            ("Blocked by: other/repo#9", set()),
            ("Not blocked by anything, see #9", set()),
        ],
    )
    def test_forms(self, body: str, expected: set[int]) -> None:
        assert named_blockers(body) == expected


class TestReviews:
    @pytest.mark.parametrize(
        ("reviews", "day"),
        [
            ([review("a", "CHANGES_REQUESTED", 1)], 1),
            ([review("a", "CHANGES_REQUESTED", 1), review("a", "COMMENTED", 2)], 1),
            ([review("a", "CHANGES_REQUESTED", 1), review("a", "APPROVED", 2)], None),
            ([review("a", "CHANGES_REQUESTED", 1, role="NONE")], None),
            ([review("a", "COMMENTED", 1)], None),
        ],
    )
    def test_latest_trusted_verdict(
        self, reviews: list[dict[str, Any]], day: int | None
    ) -> None:
        answer = {"url": "u", "state": "OPEN", "isDraft": False, "reviews": reviews}
        found = CannedGitHub({"pr view": answer}).pull_request("u").changes_requested_at
        assert (found.day if found else None) == day


class TestComments:
    def test_quoting_an_agent_still_counts_as_a_person(self) -> None:
        assert Comment(1, "dev", True, f"> {AGENT_MARKER}\n\nB").from_person
        assert not Comment(1, "dev", True, f"{AGENT_MARKER}\nB").from_person


class TestErrors:
    def failing(self, monkeypatch: pytest.MonkeyPatch, message: str) -> GitHub:
        def run(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(command, 1, "", message)

        monkeypatch.setattr(subprocess, "run", run)
        return GitHub(Path())

    def test_lost_access_is_not_a_deleted_issue(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        github = self.failing(
            monkeypatch,
            "GraphQL: Could not resolve to a Repository with the name 'o/r'.",
        )
        with pytest.raises(RuntimeError) as caught:
            github.issue(1)
        assert not isinstance(caught.value, IssueGone)
        github = self.failing(
            monkeypatch,
            "GraphQL: Could not resolve to an issue or pull request with the number of 1.",
        )
        with pytest.raises(IssueGone):
            github.issue(1)

    def test_a_deleted_comment_is_told_apart(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for message, gone in (("Not Found (HTTP 404)", True), ("HTTP 502", False)):
            github = self.failing(monkeypatch, message)
            github.__dict__["_repo_info"] = {"nameWithOwner": "o/r"}
            with pytest.raises(RuntimeError) as caught:
                github.edit_comment(1, "x")
            assert isinstance(caught.value, CommentGone) is gone
