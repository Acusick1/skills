"""How each tool opens a conversation and says whether it is still working."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any, ClassVar, Protocol

from config import Settings

TOOL_TIMEOUT_SECONDS = 90
REFUSED = (
    "Nobody is here to approve this, so it was refused. Continue in a way that needs "
    "no approval. If there is none, park the ticket and say what needs approving."
)
UNANSWERED = (
    "Nobody is here to answer. Settle it from the issue and the repo if they decide "
    "it. Otherwise park the ticket with the question."
)


class Activity(Enum):
    ACTIVE = auto()
    WAITING = auto()
    STOPPED = auto()


class MayHaveOpened(RuntimeError):
    """The tool gave no clear answer, so a conversation may exist."""


class Tool(Protocol):
    def open(self, title: str, prompt: str) -> str:
        """Start a conversation and return its id."""
        ...

    def activity(self, thread: str) -> Activity: ...

    def where(self, thread: str) -> str:
        """How a person opens the conversation."""
        ...

    def close(self, thread: str) -> None:
        """End a conversation that waits for a person, where the tool can."""
        ...


def run(settings: Settings, *command: str) -> str:
    try:
        result = subprocess.run(
            command,
            cwd=settings.repo,
            check=False,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=TOOL_TIMEOUT_SECONDS,
        )
    except FileNotFoundError as error:
        raise RuntimeError(f"`{command[0]}` is not installed or not on PATH") from error
    except subprocess.TimeoutExpired as error:
        raise MayHaveOpened(f"{' '.join(command[:3])} timed out") from error
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"{' '.join(command[:3])}: {detail}")
    return result.stdout


def parsed(output: str) -> Any:
    try:
        return json.loads(output)
    except ValueError as error:
        raise MayHaveOpened(f"not JSON: {output.strip()[:200]}") from error


def text_at(data: Any, *keys: str) -> str:
    for key in keys:
        data = data.get(key) if isinstance(data, dict) else None
    if not isinstance(data, str) or not data:
        raise MayHaveOpened(f"no {'.'.join(keys)} in the output")
    return data


@dataclass
class T3Code:
    settings: Settings

    # `waiting` is a thread waiting for its own background work, not for a person.
    ACTIVE = frozenset({"preparing", "queued", "starting", "running", "waiting"})

    def open(self, title: str, prompt: str) -> str:
        command = ["t3", "thread", "start", self.settings.repo, prompt]
        command += ["--title", title, "--json"]
        if self.settings.model:
            command += ["--provider", self.settings.provider or "claudeAgent"]
            command += ["--model", self.settings.model]
        return text_at(parsed(run(self.settings, *command)), "threadId")

    def activity(self, thread: str) -> Activity:
        try:
            output = run(self.settings, "t3", "thread", "show", thread, "--json")
        except RuntimeError as error:
            if "no longer available" in str(error):
                return Activity.STOPPED
            raise
        found = parsed(output)
        status = text_at(found, "thread", "status")
        if found["thread"].get("pendingRequestCount"):
            return Activity.WAITING
        return Activity.ACTIVE if status in self.ACTIVE else Activity.STOPPED

    def where(self, thread: str) -> str:
        return f"T3 Code, thread {thread}"

    def close(self, thread: str) -> None:
        """T3 Code cannot end a thread from outside. It has lost the ticket by
        now, so it stops at its next `ticket` command if someone answers it."""


def hook(event: str, matcher: str, output: dict[str, Any]) -> dict[str, Any]:
    answer = json.dumps({"hookSpecificOutput": {"hookEventName": event, **output}})
    command = f"printf %s {shlex.quote(answer)}"
    return {
        event: [
            {"matcher": matcher, "hooks": [{"type": "command", "command": command}]}
        ]
    }


# Refuses whatever would otherwise wait for a person, and tells the agent why.
UNATTENDED = {
    "hooks": hook(
        "PermissionRequest",
        "*",
        {"decision": {"behavior": "deny", "message": REFUSED}},
    )
    | hook(
        "PreToolUse",
        "AskUserQuestion",
        {"permissionDecision": "deny", "permissionDecisionReason": UNANSWERED},
    )
}


@dataclass
class ClaudeCode:
    settings: Settings

    ACTIVITY: ClassVar = {"working": Activity.ACTIVE, "blocked": Activity.WAITING}
    STARTED = re.compile(r"backgrounded\W+([0-9a-f]{8})\b")

    def open(self, title: str, prompt: str) -> str:
        command = ["claude", "--bg", "--name", title]
        command += ["--settings", json.dumps(UNATTENDED)]
        if self.settings.model:
            command += ["--model", self.settings.model]
        if self.settings.permission_mode:
            command += ["--permission-mode", self.settings.permission_mode]
        output = run(self.settings, *command, prompt)
        started = self.STARTED.search(output)
        if not started:
            raise MayHaveOpened(f"claude --bg printed no session id: {output.strip()}")
        return started[1]

    def activity(self, thread: str) -> Activity:
        sessions: list[dict[str, Any]] = parsed(
            run(self.settings, "claude", "agents", "--json", "--all")
        )
        if not isinstance(sessions, list):
            raise RuntimeError("claude agents --json printed no list")  # noqa: TRY004
        state = next((s.get("state") for s in sessions if s.get("id") == thread), None)
        return self.ACTIVITY.get(state, Activity.STOPPED)

    def where(self, thread: str) -> str:
        return f"Claude Code, `claude attach {thread}`"

    def close(self, thread: str) -> None:
        run(self.settings, "claude", "stop", thread)


TOOLS: dict[str, type[T3Code | ClaudeCode]] = {
    "t3": T3Code,
    "claude": ClaudeCode,
}


def tool_for(settings: Settings, name: str | None = None) -> Tool:
    return TOOLS[name or settings.tool](settings)
