from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from claims import Claim, ClaimConflict, ClaimStore, State, Stored, new_token, now
from fakes import FakeGitHub
from ticket import Tickets


class TestClaims:
    def test_one_of_many_concurrent_claims_wins(self, store: ClaimStore) -> None:
        def attempt(_: int) -> bool:
            try:
                store.write(1, Claim(State.RESERVED, new_token(), "me", now()), None)
            except ClaimConflict:
                return False
            return True

        with ThreadPoolExecutor(8) as pool:
            assert sum(pool.map(attempt, range(8))) == 1

    def test_unreachable_remote_is_an_error_not_a_conflict(
        self, store: ClaimStore, tmp_path: Path
    ) -> None:
        (tmp_path / "remote.git").rename(tmp_path / "gone")
        with pytest.raises(Exception) as caught:
            store.write(1, Claim(State.RESERVED, new_token(), "me", now()), None)
        assert not isinstance(caught.value, ClaimConflict)


class TestStart:
    def test_takeover_of_unclaimed_manual_work_reassigns(
        self, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1, assignees=frozenset({"teammate"}))
        tickets.start(1, takeover=True)
        assert github.issue(1).assignees == {"me"}

    def test_fresh_ticket_is_left_for_the_issue_to_pr_gate(
        self, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1, labels=frozenset(), assignees=frozenset({"teammate"}))
        tickets.start(1)
        assert github.issue(1).labels == frozenset()
        assert github.issue(1).assignees == {"teammate"}

    def test_replies_made_during_the_work_reach_the_thread(
        self, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        github.say(1, "part of the issue")
        token = tickets.start(1)["token"]
        github.say(1, "use B instead")
        assert tickets.verify(1, token)["replies"] == [
            {"author": "dev", "body": "use B instead"}
        ]
        assert tickets.verify(1, token)["replies"] == []
        github.say(1, "and add a test")
        replies = tickets.start(1, takeover=True)["replies"]
        assert [r["body"] for r in replies] == ["use B instead", "and add a test"]


class TestComments:
    def test_nothing_is_posted_twice_when_recording_it_fails(
        self, tickets: Tickets, github: FakeGitHub, store: ClaimStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:  # fmt: skip
        github.add(1)
        token = tickets.start(1)["token"]
        real = store.update

        def unrecorded(
            issue: int, token: str, change: Callable[[Claim], Claim]
        ) -> Stored:
            held = store.held(issue, token)
            if change(held.claim) != held.claim:
                raise RuntimeError("push failed")
            return real(issue, token, change)

        for act in (
            lambda: tickets.handoff(1, token, "progress"),
            lambda: tickets.park(1, token, "A or B?"),
        ):
            before = len(github.comments(1))
            with monkeypatch.context() as patch:
                patch.setattr(store, "update", unrecorded)
                with pytest.raises(RuntimeError):
                    act()
            act()
            assert len(github.comments(1)) == before + 1
