from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import pytest
from claims import Claim, ClaimConflict, ClaimLost, ClaimStore, State, new_token, now
from conftest import FakeGitHub
from github import PullRequest
from ticket import Queue, Refused, Tickets

PR = "https://example.invalid/pr/1"


def launch(queue: Queue, tickets: Tickets) -> tuple[int, str]:
    picked = queue.next(set())
    assert picked["result"] == "start", picked
    tickets.start(picked["issue"], picked["token"])
    return picked["issue"], picked["token"]


def in_review(queue: Queue, tickets: Tickets, github: FakeGitHub) -> int:
    issue, token = launch(queue, tickets)
    github.prs[PR] = PullRequest(PR, "OPEN", False, None)
    tickets.finish(issue, token, PR)
    return issue


def state(store: ClaimStore, issue: int) -> State | None:
    stored = store.read(issue)
    return stored.claim.state if stored else None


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
    def test_active_ticket_needs_explicit_takeover(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        issue, old = launch(queue, tickets)
        with pytest.raises(Refused, match="takeover is explicit"):
            tickets.start(issue)
        tickets.start(issue, takeover=True)
        github.prs[PR] = PullRequest(PR, "OPEN", False, None)
        for act in (
            lambda: tickets.verify(issue, old),
            lambda: tickets.handoff(issue, old, "x"),
            lambda: tickets.park(issue, old, "x"),
            lambda: tickets.finish(issue, old, PR),
        ):
            with pytest.raises(ClaimLost):
                act()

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


class TestPark:
    def test_question_is_posted_once_then_edited_or_silent(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        issue, token = launch(queue, tickets)
        tickets.park(issue, token, "A or B?")
        github.say(issue, "I'll check with Sam")
        issue, token = launch(queue, tickets)
        tickets.park(issue, token)
        assert len(github.comments(issue)) == 2
        github.say(issue, "still checking")
        issue, token = launch(queue, tickets)
        tickets.park(issue, token, "Only B remains open?")
        assert len(github.comments(issue)) == 3
        assert github.edits == [1]

    def test_handoff_is_one_comment(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        issue, token = launch(queue, tickets)
        tickets.handoff(issue, token, "one")
        tickets.handoff(issue, token, "two")
        assert len(github.comments(issue)) == 1

    def test_local_paths_are_refused_before_anything_changes(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub, store: ClaimStore
    ) -> None:
        github.add(1)
        issue, token = launch(queue, tickets)
        with pytest.raises(Refused, match="local path"):
            tickets.park(issue, token, f"see {Path.home()}/notes")
        assert state(store, issue) is State.RUNNING


class TestRequeue:
    @pytest.mark.parametrize(
        ("trusted", "body", "expected"),
        [
            (True, "go with B", "start"),
            (False, "go with B", "nothing"),
            (True, "<!-- work-ticket:agent -->\nnote", "nothing"),
        ],
    )
    def test_only_a_trusted_persons_reply_restarts(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub,
        trusted: bool, body: str, expected: str,
    ) -> None:  # fmt: skip
        github.add(1)
        issue, token = launch(queue, tickets)
        tickets.park(issue, token, "A or B?")
        assert queue.next(set())["result"] == "nothing"
        github.say(issue, body, trusted=trusted)
        assert queue.next(set())["result"] == expected

    def test_answered_ticket_goes_first_and_carries_the_reply(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(5)
        issue, token = launch(queue, tickets)
        tickets.park(issue, token, "A or B?")
        github.add(2)
        github.say(5, "B")
        picked = queue.next(set())
        assert picked["issue"] == 5
        started = tickets.start(5, picked["token"])
        assert started["replies"] == [{"author": "dev", "body": "B"}]
        assert github.issue(5).labels == {"ready-for-agent"}

    def test_requested_changes_restart_once(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        issue = in_review(queue, tickets, github)
        assert queue.next(set())["result"] == "nothing"
        github.prs[PR] = PullRequest(PR, "OPEN", False, now() + timedelta(seconds=1))
        picked = queue.next(set())
        assert tickets.start(issue, picked["token"])["changes_requested"]
        assert github.prs[PR].draft
        github.prs[PR] = PullRequest(PR, "OPEN", False, now() - timedelta(minutes=1))
        tickets.finish(issue, picked["token"], PR)
        assert queue.next(set())["result"] == "nothing"

    def test_reply_during_the_work_restarts_after_a_silent_park(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        issue, token = launch(queue, tickets)
        tickets.park(issue, token, "A or B?")
        github.say(issue, "checking")
        issue, token = launch(queue, tickets)
        github.say(issue, "B")
        tickets.park(issue, token)
        picked = queue.next(set())
        assert tickets.start(issue, picked["token"])["replies"][0]["body"] == "B"

    def test_changes_requested_during_the_work_restart(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        issue, token = launch(queue, tickets)
        asked = now()
        github.prs[PR] = PullRequest(PR, "OPEN", False, asked)
        tickets.finish(issue, token, PR)
        assert queue.next(set())["issue"] == issue

    def test_start_survives_a_failure_and_can_be_repeated(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        issue = in_review(queue, tickets, github)
        github.broken = True
        started = tickets.start(issue)
        assert started["warnings"]
        github.broken = False
        assert not tickets.start(issue, started["token"])["warnings"]
        assert github.prs[PR].draft


class TestRelease:
    def test_refused_when_the_queue_would_pick_it_again(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        issue, token = launch(queue, tickets)
        with pytest.raises(Refused, match="park it"):
            tickets.release(issue, token)
        tickets.park(issue, token, "A or B?")
        github.say(issue, "B")
        issue, token = launch(queue, tickets)
        with pytest.raises(Refused, match="park it"):
            tickets.release(issue, token)

    def test_silent_when_a_teammate_took_the_issue(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub, store: ClaimStore
    ) -> None:
        github.add(1)
        issue, token = launch(queue, tickets)
        github.add(1, assignees=frozenset({"teammate"}))
        tickets.release(issue, token)
        assert store.read(issue) is None
        assert github.comments(issue) == []
        assert queue.next(set())["result"] == "nothing"

    def test_failed_launch_can_always_be_released(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        picked = queue.next(set())
        tickets.release(1, picked["token"])
        assert queue.next(set())["issue"] == 1


class TestNext:
    def test_a_failed_refresh_does_not_open_a_second_thread(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:  # fmt: skip
        github.add(1)
        github.add(2)
        issue, _ = launch(queue, tickets)

        def unreachable(*_: object) -> None:
            raise RuntimeError("push failed")

        monkeypatch.setattr(queue.store, "update", unreachable)
        assert queue.next({issue})["result"] == "busy"

    def test_junk_claim_does_not_stop_the_queue(
        self, queue: Queue, github: FakeGitHub, store: ClaimStore
    ) -> None:
        tree = store._git("hash-object", "-t", "tree", "-w", "/dev/null").stdout.strip()
        junk = store._git("commit-tree", tree, "-m", "junk").stdout.strip()
        store._push(1, None, junk)
        github.add(1)
        github.add(2)
        assert queue.next(set())["issue"] == 2

    def test_skips_unworkable_and_picks_lowest(
        self, queue: Queue, github: FakeGitHub
    ) -> None:
        github.add(1, open_blockers=(9,))
        github.add(2, assignees=frozenset({"me"}))
        github.add(3, pull_requests=(PR,))
        github.prs[PR] = PullRequest(PR, "OPEN", False, None)
        github.add(5)
        github.add(4)
        assert queue.next(set())["issue"] == 4

    def test_filters(self, queue: Queue, github: FakeGitHub) -> None:
        github.add(1)
        github.add(2)
        assert queue.next(set(), issues={2})["issue"] == 2

    def test_one_ticket_per_launcher_and_no_overlap_between_launchers(
        self, make_queue: Callable[[], Queue], github: FakeGitHub
    ) -> None:
        github.add(1)
        github.add(2)
        first, second = make_queue(), make_queue()
        assert first.next(set())["issue"] == 1
        assert first.next(set())["result"] == "busy"
        assert second.next(set())["issue"] == 2

    def test_manual_start_does_not_use_the_slot(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        github.add(2)
        tickets.start(1)
        assert queue.next(set())["issue"] == 2

    def test_merge_waits_for_a_green_default_branch(
        self, queue: Queue, github: FakeGitHub
    ) -> None:
        github.add(1)
        github.main_red = True
        assert queue.next(set(), merge=True)["result"] == "nothing"
        assert queue.next(set())["result"] == "start"

    def test_closed_issue_drops_its_record(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub, store: ClaimStore
    ) -> None:
        github.add(1)
        in_review(queue, tickets, github)
        github.add(1, open=False)
        queue.next(set())
        assert store.read(1) is None


class TestLiveness:
    def test_silent_thread_is_parked_until_someone_replies(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub, store: ClaimStore,
        age: Callable[..., None],
    ) -> None:  # fmt: skip
        github.add(1)
        issue, token = launch(queue, tickets)
        github.say(issue, "said while it was running")
        age(issue, minutes=15)
        assert queue.next(set())["result"] == "busy"
        tickets.handoff(issue, token, "progress")
        age(issue, minutes=15)
        assert queue.next(set())["result"] == "busy"
        age(issue, minutes=15)
        assert queue.next(set())["result"] == "nothing"
        assert state(store, issue) is State.PARKED
        assert github.issue(issue).labels == {"needs-info"}
        assert len(github.comments(issue)) == 3
        with pytest.raises(ClaimLost):
            tickets.verify(issue, token)
        github.say(issue, "try again")
        picked = queue.next(set())
        replies = tickets.start(issue, picked["token"])["replies"]
        assert [r["body"] for r in replies] == [
            "said while it was running",
            "try again",
        ]

    def test_failed_flag_is_retried_not_silent(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub, store: ClaimStore,
        age: Callable[..., None],
    ) -> None:  # fmt: skip
        github.add(1)
        issue, _ = launch(queue, tickets)
        age(issue, hours=1)
        github.broken = True
        queue.next(set())
        github.broken = False
        assert state(store, issue) is State.RUNNING
        age(issue, hours=3)
        queue.next(set())
        assert state(store, issue) is State.PARKED
        assert len(github.comments(issue)) == 1

    def test_worker_starting_during_the_check_keeps_its_claim(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub, store: ClaimStore,
        age: Callable[..., None],
    ) -> None:  # fmt: skip
        github.add(1)
        picked = queue.next(set())
        age(1, hours=1)
        before = store.read(1)
        assert before
        tickets.start(1, picked["token"])
        with pytest.raises(ClaimConflict):
            queue._give_up(1, before)
        tickets.verify(1, picked["token"])

    def test_a_finished_ticket_clears_failed_starts(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        queue.local.failed_starts = 1
        issue, token = launch(queue, tickets)
        queue.local.threads[str(issue)] = "thread"
        tickets.park(issue, token, "A or B?")
        queue.next(set())
        assert queue.local.failed_starts == 0

    def test_a_deleted_issue_does_not_stop_the_queue(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        issue, token = launch(queue, tickets)
        tickets.park(issue, token, "A or B?")
        del github.all_issues[1]
        github.add(2)
        assert queue.next(set())["issue"] == 2

    def test_running_thread_stays_fresh_for_other_launchers(
        self, make_queue: Callable[[], Queue], tickets: Tickets, github: FakeGitHub,
        age: Callable[..., None],
    ) -> None:  # fmt: skip
        github.add(1)
        mine, other = make_queue(), make_queue()
        issue, token = launch(mine, tickets)
        age(issue, hours=3)
        assert mine.next({issue})["result"] == "busy"
        other.next(set())
        tickets.verify(issue, token)

    def test_stale_ticket_of_another_launcher_is_parked(
        self, make_queue: Callable[[], Queue], tickets: Tickets, github: FakeGitHub,
        store: ClaimStore, age: Callable[..., None],
    ) -> None:  # fmt: skip
        github.add(1)
        issue, _ = launch(make_queue(), tickets)
        age(issue, hours=3)
        make_queue().next(set())
        assert state(store, issue) is State.PARKED

    def test_threads_that_never_start_pause_without_comments(
        self, queue: Queue, github: FakeGitHub, age: Callable[..., None]
    ) -> None:
        github.add(1)
        for _ in range(2):
            assert queue.next(set())["result"] == "start"
            age(1, hours=1)
        assert queue.next(set())["result"] == "paused"
        assert github.comments(1) == []

    def test_unstarted_answer_is_not_lost(
        self,
        queue: Queue,
        tickets: Tickets,
        github: FakeGitHub,
        age: Callable[..., None],
    ) -> None:
        github.add(1)
        issue, token = launch(queue, tickets)
        tickets.park(issue, token, "A or B?")
        github.say(issue, "B")
        assert queue.next(set())["result"] == "start"
        age(issue, hours=1)
        picked = queue.next(set())
        assert picked["result"] == "start"
        assert tickets.start(issue, picked["token"])["replies"]
