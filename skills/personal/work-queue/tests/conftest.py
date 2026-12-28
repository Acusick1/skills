from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

import pytest

PERSONAL = Path(__file__).parents[2]
sys.path[:0] = [
    str(PERSONAL / "work-queue" / "scripts"),
    str(PERSONAL / "work-ticket" / "scripts"),
    str(PERSONAL / "work-ticket" / "tests"),
]

from claims import ClaimStore
from config import LocalState
from fakes import FakeGitHub, age, github, store, tickets
from picker import Queue
from tools import Activity

__all__ = ["age", "github", "store", "tickets"]


@pytest.fixture
def make_queue(store: ClaimStore, github: FakeGitHub) -> Callable[[], Queue]:
    return lambda: Queue(store, github, LocalState(), lambda _: Activity.STOPPED)


@pytest.fixture
def queue(make_queue: Callable[[], Queue]) -> Queue:
    return make_queue()
