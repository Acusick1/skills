from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from claims import Claim, ClaimConflict, ClaimStore, State, new_token, now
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
