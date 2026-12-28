"""One repo's queue on this machine: its settings, and what the last check saw."""

from __future__ import annotations

import fcntl
import json
import secrets
import time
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
    model: str | None = None
    provider: str | None = None
    permission_mode: str | None = None
    merge: bool = False
    issues: list[int] | None = None
    label: str | None = None
    every: int = 5


@dataclass
class Thread:
    tool: str
    id: str
    merge: bool = False
    quiet_since: str | None = None
    unseen: bool = False
    waiting_since: str | None = None
    token: str | None = None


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
    stop_requested: bool = False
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
            stop_requested=data["stop_requested"],
            events=[Event(**e) for e in data["events"]],
        )


def state_path(repo_name: str) -> Path:
    directory = Path.home() / ".local" / "state" / "work-queue"
    return directory / f"{repo_name.replace('/', '--')}.json"


@contextmanager
def only_queue(path: Path) -> Generator[None]:
    """Held while a queue runs. The system drops the lock if the process dies."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".running").open("w") as lock:
        # `running` holds the lock for an instant, so one refusal proves nothing.
        for attempt in range(5):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if attempt == 4:
                    raise RuntimeError(
                        "a queue is already running for this repo; "
                        "`work-queue watch` shows it, `work-queue stop` ends it"
                    ) from error
                time.sleep(0.1)
        yield


def running(path: Path) -> bool:
    try:
        with path.with_suffix(".running").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


@contextmanager
def local_state(path: Path) -> Generator[LocalState]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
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
