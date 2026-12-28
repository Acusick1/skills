"""Ticket state held as one git ref per issue, changed only by compare-and-swap."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

REF_PREFIX = "refs/claims/issue-"
GIT_TIMEOUT_SECONDS = 60


class State(StrEnum):
    RESERVED = "reserved"
    RUNNING = "running"
    PARKED = "parked"
    IN_REVIEW = "in_review"


HELD = frozenset({State.RESERVED, State.RUNNING})


class ClaimConflict(Exception):
    """Someone else changed the ref first."""


class NotAClaim(RuntimeError):
    """A claim ref points at something these commands did not write."""


class ClaimLost(Exception):
    """The caller's token no longer holds the ticket."""


def now() -> datetime:
    return datetime.now(UTC)


def new_token() -> str:
    return secrets.token_hex(8)


@dataclass(frozen=True)
class Claim:
    """`seen_comment` and `handled_review` mark what the last thread had read, so
    anything newer still needs an agent. A ticket whose thread stopped also waits
    for a comment after `restart_after`. `previous` is what a release restores.
    `was_unassigned` means that whoever is assigned now was assigned by the work."""

    state: State
    token: str
    holder: str
    at: datetime
    instance: str | None = None
    handoff_comment: int | None = None
    question_comment: int | None = None
    seen_comment: int = 0
    restart_after: int | None = None
    told_comment: int | None = None
    handled_review: datetime | None = None
    pr: str | None = None
    was_unassigned: bool = False
    previous: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        handled = self.handled_review
        return {
            **asdict(self),
            "at": self.at.isoformat(),
            "handled_review": handled.isoformat() if handled else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Claim:
        handled = data["handled_review"]
        fields: dict[str, Any] = {
            **data,
            "state": State(data["state"]),
            "at": datetime.fromisoformat(data["at"]),
            "handled_review": datetime.fromisoformat(handled) if handled else None,
        }
        return cls(**fields)


@dataclass(frozen=True)
class Stored:
    sha: str
    claim: Claim


class ClaimStore:
    def __init__(self, repo: Path) -> None:
        self.repo = repo

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "work-ticket",
            "GIT_AUTHOR_EMAIL": "work-ticket@example.invalid",
            "GIT_COMMITTER_NAME": "work-ticket",
            "GIT_COMMITTER_EMAIL": "work-ticket@example.invalid",
        }
        try:
            return subprocess.run(
                ["git", "-C", str(self.repo), *args],
                capture_output=True,
                text=True,
                check=check,
                env=env,
                stdin=subprocess.DEVNULL,
                timeout=GIT_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(f"git {args[0]} timed out") from error
        except subprocess.CalledProcessError as error:
            raise RuntimeError(f"git {args[0]}: {error.stderr.strip()}") from error

    def _remote_shas(self, pattern: str) -> dict[int, str]:
        lines = self._git("ls-remote", "origin", pattern).stdout.splitlines()
        pairs = (line.split("\t") for line in lines)
        return {int(ref.removeprefix(REF_PREFIX)): sha for sha, ref in pairs}

    def _load(self, sha: str) -> Claim:
        if self._git("cat-file", "-e", sha, check=False).returncode:
            self._git(
                "fetch", "-q", "--no-tags", "--no-write-fetch-head", "origin", sha
            )
        message = self._git("log", "-1", "--format=%B", sha).stdout
        try:
            return Claim.from_dict(json.loads(message))
        except (ValueError, KeyError, TypeError) as error:
            raise NotAClaim(f"{sha} is not a claim") from error

    def read_all(self) -> dict[int, Stored]:
        found: dict[int, Stored] = {}
        for issue, sha in sorted(self._remote_shas(f"{REF_PREFIX}*").items()):
            try:
                found[issue] = Stored(sha, self._load(sha))
            except NotAClaim as error:
                # The ref still blocks a new claim, so skipping it is safe.
                print(f"#{issue}: {error}", file=sys.stderr)
        return found

    def read(self, issue: int) -> Stored | None:
        sha = self._remote_shas(f"{REF_PREFIX}{issue}").get(issue)
        return Stored(sha, self._load(sha)) if sha else None

    def _push(self, issue: int, expected: str | None, new: str | None) -> None:
        ref = f"{REF_PREFIX}{issue}"
        result = self._git(
            "push",
            "--no-verify",
            f"--force-with-lease={ref}:{expected or ''}",
            "origin",
            f"{new or ''}:{ref}",
            check=False,
        )
        if result.returncode == 0:
            return
        actual = self._remote_shas(ref).get(issue)
        if actual == new:
            return
        if actual != expected:
            raise ClaimConflict(f"issue {issue} was claimed or changed by someone else")
        raise RuntimeError(f"could not push {ref}: {result.stderr.strip()}")

    def write(self, issue: int, claim: Claim, expected: str | None) -> Stored:
        # An empty tree carries no workflow files, so the push cannot trigger CI.
        tree = self._git("hash-object", "-t", "tree", "-w", "/dev/null").stdout.strip()
        message = json.dumps(claim.to_dict())
        sha = self._git("commit-tree", tree, "-m", message).stdout.strip()
        self._push(issue, expected, sha)
        return Stored(sha, claim)

    def delete(self, issue: int, expected: str) -> None:
        self._push(issue, expected, None)

    def held(self, issue: int, token: str) -> Stored:
        stored = self.read(issue)
        if (
            stored is None
            or stored.claim.token != token
            or stored.claim.state not in HELD
        ):
            holder = (
                f"{stored.claim.holder} ({stored.claim.state})" if stored else "nobody"
            )
            raise ClaimLost(
                f"this thread no longer holds issue {issue}; it is with {holder}"
            )
        return stored

    def update(
        self, issue: int, token: str, change: Callable[[Claim], Claim]
    ) -> Stored:
        """Apply a change as the token's holder. The launcher and the worker both
        refresh a live claim, so losing a race to the same token is retried."""
        for _ in range(5):
            stored = self.held(issue, token)
            try:
                return self.write(
                    issue, replace(change(stored.claim), at=now()), stored.sha
                )
            except ClaimConflict:
                continue
        raise ClaimConflict(f"issue {issue} kept changing; try again")
