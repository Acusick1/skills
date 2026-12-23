"""How each tool opens a conversation and says whether it is still working."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from typing import Any, Protocol

from config import Settings

TOOL_TIMEOUT_SECONDS = 90


class Tool(Protocol):
    def open(self, title: str, prompt: str) -> str:
        """Start a conversation and return its id."""
        ...

    def is_running(self, thread: str) -> bool: ...

    def where(self, thread: str) -> str:
        """How a person opens the conversation."""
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
        raise RuntimeError(f"{' '.join(command[:3])} timed out") from error
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"{' '.join(command[:3])}: {detail}")
    return result.stdout


@dataclass
class T3Code:
    settings: Settings

    RUNNING = frozenset({"preparing", "queued", "starting", "running", "waiting"})

    def open(self, title: str, prompt: str) -> str:
        command = ["t3", "thread", "start", self.settings.repo, prompt]
        command += ["--title", title, "--json"]
        if self.settings.model:
            command += ["--provider", self.settings.provider or "claudeAgent"]
            command += ["--model", self.settings.model]
        return json.loads(run(self.settings, *command))["threadId"]

    def is_running(self, thread: str) -> bool:
        try:
            output = run(self.settings, "t3", "thread", "show", thread, "--json")
        except RuntimeError as error:
            if "no longer available" in str(error):
                return False
            raise
        shown = json.loads(output)
        return shown["thread"]["status"] in self.RUNNING

    def where(self, thread: str) -> str:
        return f"T3 Code, thread {thread}"


@dataclass
class ClaudeCode:
    settings: Settings

    STARTED = re.compile(r"backgrounded\W+([0-9a-f]{8})\b")

    def open(self, title: str, prompt: str) -> str:
        command = ["claude", "--bg", "--name", title]
        if self.settings.model:
            command += ["--model", self.settings.model]
        if self.settings.permission_mode:
            command += ["--permission-mode", self.settings.permission_mode]
        output = run(self.settings, *command, prompt)
        started = self.STARTED.search(output)
        if not started:
            raise RuntimeError(f"claude --bg printed no session id: {output.strip()}")
        return started[1]

    def is_running(self, thread: str) -> bool:
        sessions: list[dict[str, Any]] = json.loads(
            run(self.settings, "claude", "agents", "--json", "--all")
        )
        return any(s.get("id") == thread and s["state"] == "working" for s in sessions)

    def where(self, thread: str) -> str:
        return f"Claude Code, `claude attach {thread}`"


TOOLS: dict[str, type[T3Code | ClaudeCode]] = {
    "t3": T3Code,
    "claude": ClaudeCode,
}


def tool_for(settings: Settings, name: str | None = None) -> Tool:
    return TOOLS[name or settings.tool](settings)
