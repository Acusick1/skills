"""The crontab line that runs a repo's check. One per repo, found by its marker."""

from __future__ import annotations

import fcntl
import shlex
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from config import state_dir


def marker(repo_name: str) -> str:
    return f"# work-queue:{repo_name}"


def without(crontab: str, repo_name: str) -> str:
    end = marker(repo_name)
    kept = [line for line in crontab.splitlines() if not line.endswith(end)]
    return "".join(f"{line}\n" for line in kept)


def entry(repo_name: str, repo: str, every: int, log: Path) -> str:
    script = Path(__file__).resolve().with_name("work_queue.py")
    command = shlex.join(
        [sys.executable, str(script), "--repo", repo, "check", "--quiet"]
    )
    # An unescaped % is a newline to cron.
    line = f"{command} >> {shlex.quote(str(log))} 2>&1".replace("%", r"\%")
    return f"*/{every} * * * * {line} {marker(repo_name)}\n"


@contextmanager
def only_editor() -> Generator[None]:
    """All repos share one crontab, and an edit rewrites the whole of it."""
    state_dir().mkdir(parents=True, exist_ok=True)
    with (state_dir() / "crontab.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def read() -> str:
    try:
        result = subprocess.run(
            ["crontab", "-l"], check=False, capture_output=True, text=True
        )
    except FileNotFoundError as error:
        raise RuntimeError("`crontab` is not installed") from error
    if result.returncode and "no crontab" not in result.stderr:
        raise RuntimeError(f"crontab -l: {result.stderr.strip()}")
    return result.stdout


def write(crontab: str) -> None:
    subprocess.run(["crontab", "-"], check=True, input=crontab, text=True)


def install(repo_name: str, repo: str, every: int, log: Path) -> None:
    with only_editor():
        write(without(read(), repo_name) + entry(repo_name, repo, every, log))


def remove(repo_name: str) -> None:
    with only_editor():
        write(without(read(), repo_name))


def installed(repo_name: str) -> bool:
    return any(line.endswith(marker(repo_name)) for line in read().splitlines())
