"""One repo's queue on this machine: its settings, and what the last check saw."""

from __future__ import annotations

import fcntl
import json
import secrets
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

import shared  # noqa: F401
from claims import now

EVENTS_KEPT = 200


@dataclass
class Settings:
    repo: str
    tool: str
    path: str
    model: str | None = None
    provider: str | None = None
    permission_mode: str | None = None
    merge: bool = False
    issues: list[int] | None = None
    label: str | None = None
    every: int = 5
    env: dict[str, str] = field(default_factory=dict)


@dataclass
class Thread:
    tool: str
    id: str
    merge: bool = False
    quiet_since: str | None = None
    unseen: bool = False


@dataclass
class LastCheck:
    at: str
    summary: str
    log: list[str]


@dataclass
class Event:
    id: int
    at: str
    text: str


@dataclass
class LocalState:
    """The instance id is opaque because it is pushed with every claim."""

    settings: Settings | None = None
    instance: str = field(default_factory=lambda: secrets.token_hex(8))
    threads: dict[str, Thread] = field(default_factory=dict)
    failed_starts: int = 0
    last_check: LastCheck | None = None
    scheduled: bool = False
    events: list[Event] = field(default_factory=list)

    def record(self, text: str) -> None:
        last = self.events[-1].id if self.events else 0
        event = Event(last + 1, now().isoformat(timespec="seconds"), text)
        self.events = [*self.events, event][-EVENTS_KEPT:]

    @classmethod
    def from_json(cls, text: str) -> LocalState:
        data = json.loads(text)
        settings, last = data["settings"], data["last_check"]
        return cls(
            settings=Settings(**settings) if settings else None,
            instance=data["instance"],
            threads={n: Thread(**t) for n, t in data["threads"].items()},
            failed_starts=data["failed_starts"],
            last_check=LastCheck(**last) if last else None,
            scheduled=data["scheduled"],
            events=[Event(**e) for e in data["events"]],
        )


class Busy(Exception):
    """Another command is using this repo's queue."""


def state_dir() -> Path:
    # Not XDG_STATE_HOME: cron does not have it, so checks would look elsewhere.
    return Path.home() / ".local" / "state" / "work-queue"


def state_path(repo_name: str) -> Path:
    return state_dir() / f"{repo_name.replace('/', '--')}.json"


@contextmanager
def local_state(path: Path, wait: bool = False) -> Generator[LocalState]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError as error:
            raise Busy("a check is already running for this repo") from error
        state = (
            LocalState.from_json(path.read_text()) if path.exists() else LocalState()
        )
        try:
            yield state
        finally:
            fresh = path.with_suffix(".tmp")
            fresh.touch(mode=0o600)
            fresh.write_text(json.dumps(asdict(state), indent=2))
            fresh.replace(path)
