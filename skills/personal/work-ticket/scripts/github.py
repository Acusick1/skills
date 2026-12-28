"""The GitHub reads and writes the ticket commands need, through `gh`."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from pathlib import Path
from typing import Any

GH_TIMEOUT_SECONDS = 60
AGENT_MARKER = "<!-- work-ticket:agent -->"
TRUSTED = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
BLOCKED_BY = re.compile(r"^(?P<lead>[\s#*-]*)blocked by\b(?P<rest>.*)$", re.IGNORECASE)
HEADING = re.compile(r"^#+\s")
LOCAL_ISSUE = re.compile(r"(?<![\w/-])#(\d+)")
LABEL_ROW = re.compile(r"^\|\s*`([^`]+)`\s*\|\s*`([^`]+)`\s*\|", re.MULTILINE)


class IssueGone(RuntimeError):
    """The issue was deleted, moved or never existed."""


class CommentGone(RuntimeError):
    """Someone deleted the comment."""


@dataclass(frozen=True)
class Comment:
    id: int
    author: str
    trusted: bool
    body: str

    @property
    def from_person(self) -> bool:
        return self.trusted and not self.body.startswith(AGENT_MARKER)


@dataclass(frozen=True)
class PullRequest:
    url: str
    state: str
    draft: bool
    changes_requested_at: datetime | None


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    open: bool
    labels: frozenset[str]
    assignees: frozenset[str]
    body: str
    open_blockers: tuple[int, ...]
    pull_requests: tuple[str, ...]


def named_blockers(body: str) -> set[int]:
    """Blockers written in the body: on the "Blocked by" line, or listed under it."""
    found: set[int] = set()
    lines = iter(body.splitlines())
    for line in lines:
        match = BLOCKED_BY.match(line)
        if not match:
            continue
        found |= {int(n) for n in LOCAL_ISSUE.findall(match["rest"])}
        if match["rest"].strip(" :*"):
            continue
        listed = False
        for below in lines:
            if HEADING.match(below) or (
                listed and not below.strip() and "#" not in match["lead"]
            ):
                break
            listed = listed or bool(below.strip())
            found |= {int(n) for n in LOCAL_ISSUE.findall(below)}
    return found


def origin_name(repo: Path) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "remote", "get-url", "origin"],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise RuntimeError(f"git remote: {result.stderr.strip()}")
    url = result.stdout.strip().removesuffix("/").removesuffix(".git")
    return "/".join(url.replace(":", "/").split("/")[-2:])


ISSUE_FIELDS = (
    "number,title,state,labels,assignees,body,blockedBy,closedByPullRequestsReferences"
)


class GitHub:
    def __init__(self, repo: Path) -> None:
        self.repo = repo

    def _run(self, *args: str, stdin: str | None = None) -> str:
        try:
            result = subprocess.run(
                ["gh", *args],
                cwd=self.repo,
                check=False,
                capture_output=True,
                text=True,
                input=stdin or "",
                timeout=GH_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(
                f"gh {args[0]} timed out; a locked keyring can cause this"
            ) from error
        if result.returncode:
            message = f"gh {' '.join(args[:3])}: {result.stderr.strip()}"
            # "Could not resolve to a Repository" means lost access, not a lost issue.
            if args[0] == "issue" and "Could not resolve to an issue" in message:
                raise IssueGone(message)
            raise RuntimeError(message)
        return result.stdout

    def _json(self, *args: str, stdin: str | None = None) -> Any:
        return json.loads(self._run(*args, stdin=stdin))

    @cached_property
    def login(self) -> str:
        return self._json("api", "user")["login"]

    @cached_property
    def _repo_info(self) -> dict[str, Any]:
        return self._json(
            "repo", "view", "--json", "nameWithOwner,url,defaultBranchRef"
        )

    @property
    def name(self) -> str:
        return self._repo_info["nameWithOwner"]

    def require_origin(self) -> None:
        """Claims go to origin, but in a fork `gh` can choose the upstream repo."""
        origin = origin_name(self.repo)
        if self.name.lower() != origin.lower():
            raise RuntimeError(
                f"gh uses {self.name} but origin is {origin}; "
                f"run `gh repo set-default {origin}`, or if the repo was renamed, "
                "update origin with `git remote set-url`"
            )

    @property
    def url(self) -> str:
        return self._repo_info["url"]

    @property
    def default_branch(self) -> str:
        return self._repo_info["defaultBranchRef"]["name"]

    @cached_property
    def labels(self) -> dict[str, str]:
        """This repo's names for the canonical triage labels."""
        path = f"repos/{self.name}/contents/docs/agents/triage-labels.md"
        try:
            text = self._run("api", path, "-H", "Accept: application/vnd.github.raw")
        except RuntimeError as error:
            if "HTTP 404" not in str(error):
                raise
            raise RuntimeError(
                "docs/agents/triage-labels.md is missing on the default branch; "
                "the repo needs onboarding"
            ) from error
        names = dict(LABEL_ROW.findall(text))
        missing = {"ready-for-agent", "needs-info", "needs-triage"} - names.keys()
        if missing:
            raise RuntimeError(f"triage-labels.md does not map {sorted(missing)}")
        return names

    def _is_open(self, issue: int) -> bool:
        try:
            data = self._json("issue", "view", str(issue), "--json", "state")
        except IssueGone:
            return False
        return data["state"] == "OPEN"

    def _issue(self, data: dict[str, Any]) -> Issue:
        native = {
            b["number"] for b in data["blockedBy"]["nodes"] if b["state"] == "OPEN"
        }
        named = named_blockers(data["body"])
        return Issue(
            number=data["number"],
            title=data["title"],
            open=data["state"] == "OPEN",
            labels=frozenset(label["name"] for label in data["labels"]),
            assignees=frozenset(a["login"] for a in data["assignees"]),
            body=data["body"],
            open_blockers=tuple(
                sorted(native | {n for n in named - native if self._is_open(n)})
            ),
            pull_requests=tuple(
                pr["url"] for pr in data["closedByPullRequestsReferences"]
            ),
        )

    def issue(self, number: int) -> Issue:
        return self._issue(
            self._json("issue", "view", str(number), "--json", ISSUE_FIELDS)
        )

    def ready_issues(self) -> list[Issue]:
        label = self.labels["ready-for-agent"]
        found = self._json(
            "issue", "list", "--state", "open", "--label", label,
            "--limit", "1000", "--json", ISSUE_FIELDS,
        )  # fmt: skip
        return [self._issue(data) for data in found]

    def comments(self, issue: int) -> list[Comment]:
        pages = self._json(
            "api", "--paginate", "--slurp",
            f"repos/{self.name}/issues/{issue}/comments?per_page=100",
        )  # fmt: skip
        return [
            Comment(
                id=c["id"],
                author=c["user"]["login"],
                trusted=c["author_association"] in TRUSTED
                and c["user"]["type"] == "User",
                body=c["body"] or "",
            )
            for page in pages
            for c in page
        ]

    def post_comment(self, issue: int, body: str) -> int:
        path = f"repos/{self.name}/issues/{issue}/comments"
        payload = json.dumps({"body": f"{AGENT_MARKER}\n{body}"})
        return self._json("api", path, "--input", "-", stdin=payload)["id"]

    def edit_comment(self, comment: int, body: str) -> None:
        path = f"repos/{self.name}/issues/comments/{comment}"
        payload = json.dumps({"body": f"{AGENT_MARKER}\n{body}"})
        try:
            self._run("api", "--method", "PATCH", path, "--input", "-", stdin=payload)
        except RuntimeError as error:
            if "HTTP 404" in str(error):
                raise CommentGone(str(error)) from error
            raise

    def set_labels(self, issue: Issue, add: str, remove: set[str]) -> None:
        """`add` and `remove` are canonical names."""
        wanted = self.labels[add]
        unwanted = {self.labels[name] for name in remove} & issue.labels
        args = [f"--add-label={wanted}"] if wanted not in issue.labels else []
        args += [f"--remove-label={name}" for name in sorted(unwanted)]
        if args:
            self._run("issue", "edit", str(issue.number), *args)

    def assign_only_me(self, issue: Issue) -> None:
        args = ["--add-assignee=@me"] if self.login not in issue.assignees else []
        args += [
            f"--remove-assignee={a}" for a in sorted(issue.assignees - {self.login})
        ]
        if args:
            self._run("issue", "edit", str(issue.number), *args)

    def unassign_me(self, issue: Issue) -> None:
        self._run("issue", "edit", str(issue.number), "--remove-assignee=@me")

    def pull_request(self, url: str) -> PullRequest:
        data = self._json("pr", "view", url, "--json", "url,state,isDraft,reviews")
        # Only a reviewer's latest verdict counts; a comment is not a verdict.
        verdicts: dict[str, dict[str, Any]] = {}
        for review in sorted(data["reviews"], key=lambda r: r["submittedAt"] or ""):
            if (
                review["state"] != "COMMENTED"
                and review["authorAssociation"] in TRUSTED
            ):
                verdicts[review["author"]["login"]] = review
        requested = [
            datetime.fromisoformat(r["submittedAt"])
            for r in verdicts.values()
            if r["state"] == "CHANGES_REQUESTED"
        ]
        return PullRequest(
            url=data["url"],
            state=data["state"],
            draft=data["isDraft"],
            changes_requested_at=max(requested, default=None),
        )

    def convert_to_draft(self, url: str) -> None:
        self._run("pr", "ready", url, "--undo")

    def default_branch_failing(self) -> bool:
        sha = self._json("api", f"repos/{self.name}/commits/{self.default_branch}")[
            "sha"
        ]
        runs = self._json("run", "list", "--commit", sha, "--json", "conclusion")
        bad = {"failure", "timed_out", "startup_failure"}
        return any(run["conclusion"] in bad for run in runs)
