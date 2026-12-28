from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from claims import ClaimConflict, ClaimLost, ClaimStore, State, now
from config import LastCheck, Thread
from fakes import FakeGitHub
from github import PullRequest
from picker import Idle, Paused, Queue, Start, Working
from ticket import Refused, Tickets
from tools import Activity

PR = "https://example.invalid/pr/1"


def claimed(outcome: Start | Working | Idle | Paused) -> Start:
    assert isinstance(outcome, Start), outcome
    return outcome


def launch(queue: Queue, tickets: Tickets) -> tuple[int, str]:
    picked = claimed(queue.next())
    tickets.start(picked.issue, picked.token)
    return picked.issue, picked.token


def in_review(queue: Queue, tickets: Tickets, github: FakeGitHub) -> int:
    issue, token = launch(queue, tickets)
    github.prs[PR] = PullRequest(PR, "OPEN", False, None)
    tickets.finish(issue, token, PR)
    return issue


def state(store: ClaimStore, issue: int) -> State | None:
    stored = store.read(issue)
    return stored.claim.state if stored else None


class TestTakeover:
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
            (True, "go with B", Start),
            (False, "go with B", Idle),
            (True, "<!-- work-ticket:agent -->\nnote", Idle),
        ],
    )
    def test_only_a_trusted_persons_reply_restarts(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub,
        trusted: bool, body: str, expected: type,
    ) -> None:  # fmt: skip
        github.add(1)
        issue, token = launch(queue, tickets)
        tickets.park(issue, token, "A or B?")
        assert isinstance(queue.next(), Idle)
        github.say(issue, body, trusted=trusted)
        assert isinstance(queue.next(), expected)

    @pytest.mark.parametrize(
        ("change", "reason"),
        [
            ({"assignees": frozenset({"teammate"})}, "assigned to teammate"),
            ({"labels": frozenset({"ready-for-human"})}, "labelled ready-for-human"),
            ({"assignees": frozenset({"me"})}, None),
        ],
    )
    def test_a_person_who_takes_a_parked_ticket_keeps_it(
        self, tickets: Tickets, queue: Queue, github: FakeGitHub,
        change: dict[str, object], reason: str | None,
    ) -> None:  # fmt: skip
        github.labels["ready-for-human"] = "ready-for-human"
        github.add(1)
        tickets.park(1, tickets.start(1)["token"], "A or B?")
        github.all_issues[1] = replace(github.all_issues[1], **change)
        github.say(1, "I will do this one by hand")
        assert isinstance(queue.next(), Start) is (reason is None)
        assert queue.log == ([f"#1: {reason}"] if reason else [])

    def test_answered_ticket_goes_first_and_carries_the_reply(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(5)
        issue, token = launch(queue, tickets)
        tickets.park(issue, token, "A or B?")
        github.add(2)
        github.say(5, "B")
        picked = claimed(queue.next())
        assert picked.issue == 5
        started = tickets.start(5, picked.token)
        assert started["replies"] == [{"author": "dev", "body": "B"}]
        assert github.issue(5).labels == {"ready-for-agent"}

    def test_requested_changes_restart_once(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        issue = in_review(queue, tickets, github)
        assert isinstance(queue.next(), Idle)
        github.prs[PR] = PullRequest(PR, "OPEN", False, now() + timedelta(seconds=1))
        picked = claimed(queue.next())
        assert tickets.start(issue, picked.token)["changes_requested"]
        assert github.prs[PR].draft
        github.prs[PR] = PullRequest(PR, "OPEN", False, now() - timedelta(minutes=1))
        tickets.finish(issue, picked.token, PR)
        assert isinstance(queue.next(), Idle)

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
        picked = claimed(queue.next())
        assert tickets.start(issue, picked.token)["replies"][0]["body"] == "B"

    def test_changes_requested_during_the_work_restart(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        issue, token = launch(queue, tickets)
        asked = now()
        github.prs[PR] = PullRequest(PR, "OPEN", False, asked)
        tickets.finish(issue, token, PR)
        assert claimed(queue.next()).issue == issue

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
        assert isinstance(queue.next(), Idle)

    def test_the_threads_own_assignment_is_undone(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        issue, token = launch(queue, tickets)
        github.add(1, assignees=frozenset({"me"}))
        with pytest.raises(Refused, match="park it"):
            tickets.release(issue, token)
        github.add(1, assignees=frozenset({"me"}), open_blockers=(2,))
        tickets.release(issue, token)
        assert github.issue(issue).assignees == frozenset()
        github.add(1)
        assert claimed(queue.next()).issue == issue

    def test_the_assignment_is_undone_after_a_takeover_too(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        issue, _ = launch(queue, tickets)
        token = tickets.start(issue, takeover=True)["token"]
        assert github.issue(issue).assignees == {"me"}
        github.add(1, assignees=frozenset({"me"}), open_blockers=(2,))
        tickets.release(issue, token)
        assert github.issue(issue).assignees == frozenset()

    def test_a_persons_own_assignment_is_kept(
        self, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1, assignees=frozenset({"me"}))
        token = tickets.start(1)["token"]
        tickets.release(1, tickets.start(1, token)["token"])
        assert github.issue(1).assignees == {"me"}

    def test_failed_launch_can_always_be_released(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        picked = claimed(queue.next())
        tickets.release(1, picked.token)
        assert claimed(queue.next()).issue == 1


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
        queue.local.threads[str(issue)] = Thread("t3", "x")
        queue.activity = lambda _: Activity.ACTIVE
        assert isinstance(queue.next(), Working)

    def test_junk_claim_does_not_stop_the_queue(
        self, queue: Queue, github: FakeGitHub, store: ClaimStore
    ) -> None:
        tree = store._git("hash-object", "-t", "tree", "-w", "/dev/null").stdout.strip()
        junk = store._git("commit-tree", tree, "-m", "junk").stdout.strip()
        store._push(1, None, junk)
        github.add(1)
        github.add(2)
        assert claimed(queue.next()).issue == 2

    def test_skips_unworkable_and_picks_lowest(
        self, queue: Queue, github: FakeGitHub
    ) -> None:
        github.add(1, open_blockers=(9,))
        github.add(2, assignees=frozenset({"me"}))
        github.add(3, pull_requests=(PR,))
        github.prs[PR] = PullRequest(PR, "OPEN", False, None)
        github.add(5)
        github.add(4)
        assert claimed(queue.next()).issue == 4

    def test_filters(self, queue: Queue, github: FakeGitHub) -> None:
        github.add(1)
        github.add(2)
        assert claimed(queue.next(issues={2})).issue == 2

    def test_one_ticket_per_launcher_and_no_overlap_between_launchers(
        self, make_queue: Callable[[], Queue], github: FakeGitHub
    ) -> None:
        github.add(1)
        github.add(2)
        first, second = make_queue(), make_queue()
        assert claimed(first.next()).issue == 1
        assert isinstance(first.next(), Working)
        assert claimed(second.next()).issue == 2

    def test_manual_start_does_not_use_the_slot(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        github.add(2)
        tickets.start(1)
        assert claimed(queue.next()).issue == 2

    def test_merge_waits_for_a_green_default_branch(
        self, queue: Queue, github: FakeGitHub
    ) -> None:
        github.add(1)
        github.main_red = True
        assert isinstance(queue.next(merge=True), Idle)
        assert isinstance(queue.next(), Start)

    def test_closed_issue_drops_its_record(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub, store: ClaimStore
    ) -> None:
        github.add(1)
        in_review(queue, tickets, github)
        github.add(1, open=False)
        queue.next()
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
        assert isinstance(queue.next(), Working)
        tickets.handoff(issue, token, "progress")
        age(issue, minutes=15)
        assert isinstance(queue.next(), Working)
        age(issue, minutes=15)
        assert isinstance(queue.next(), Idle)
        assert state(store, issue) is State.PARKED
        assert github.issue(issue).labels == {"needs-info"}
        assert len(github.comments(issue)) == 3
        with pytest.raises(ClaimLost):
            tickets.verify(issue, token)
        github.say(issue, "try again")
        picked = claimed(queue.next())
        replies = tickets.start(issue, picked.token)["replies"]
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
        queue.next()
        github.broken = False
        assert state(store, issue) is State.RUNNING
        age(issue, hours=3)
        queue.next()
        assert state(store, issue) is State.PARKED
        assert len(github.comments(issue)) == 1

    def test_worker_starting_during_the_check_keeps_its_claim(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub, store: ClaimStore,
        age: Callable[..., None],
    ) -> None:  # fmt: skip
        github.add(1)
        picked = claimed(queue.next())
        age(1, hours=1)
        before = store.read(1)
        assert before
        tickets.start(1, picked.token)
        with pytest.raises(ClaimConflict):
            queue._give_up(1, before)
        tickets.verify(1, picked.token)

    def test_a_finished_ticket_clears_failed_starts(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        queue.local.failed_starts = 1
        issue, token = launch(queue, tickets)
        queue.local.threads[str(issue)] = Thread("t3", "thread")
        tickets.park(issue, token, "A or B?")
        queue.next()
        assert queue.local.failed_starts == 0

    def test_a_deleted_issue_does_not_stop_the_queue(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        issue, token = launch(queue, tickets)
        tickets.park(issue, token, "A or B?")
        del github.all_issues[1]
        github.add(2)
        assert claimed(queue.next()).issue == 2

    @pytest.mark.parametrize("activity", [Activity.ACTIVE, Activity.WAITING])
    def test_live_thread_stays_fresh_for_other_launchers(
        self, make_queue: Callable[[], Queue], tickets: Tickets, github: FakeGitHub,
        age: Callable[..., None], activity: Activity,
    ) -> None:  # fmt: skip
        github.add(1)
        mine, other = make_queue(), make_queue()
        issue, token = launch(mine, tickets)
        age(issue, hours=3)
        mine.local.threads[str(issue)] = Thread("t3", "x")
        mine.activity = lambda _: activity
        assert isinstance(mine.next(), Working)
        other.next()
        tickets.verify(issue, token)

    def test_stale_ticket_of_another_launcher_is_parked(
        self, make_queue: Callable[[], Queue], tickets: Tickets, github: FakeGitHub,
        store: ClaimStore, age: Callable[..., None],
    ) -> None:  # fmt: skip
        github.add(1)
        issue, _ = launch(make_queue(), tickets)
        age(issue, hours=3)
        make_queue().next()
        assert state(store, issue) is State.PARKED

    def test_threads_that_never_start_pause_without_comments(
        self, queue: Queue, github: FakeGitHub, age: Callable[..., None]
    ) -> None:
        github.add(1)
        for _ in range(2):
            assert isinstance(queue.next(), Start)
            age(1, hours=1)
        assert isinstance(queue.next(), Paused)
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
        assert isinstance(queue.next(), Start)
        age(issue, hours=1)
        picked = claimed(queue.next())
        assert tickets.start(issue, picked.token)["replies"]

    def test_a_thread_that_looks_stopped_gets_time_even_after_a_long_sleep(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub, store: ClaimStore,
        age: Callable[..., None],
    ) -> None:  # fmt: skip
        github.add(1)
        issue, _ = launch(queue, tickets)
        thread = queue.local.threads[str(issue)] = Thread("t3", "x")
        age(issue, hours=9)
        assert isinstance(queue.next(), Working)
        thread.quiet_since = (now() - timedelta(hours=9)).isoformat()
        asleep = (now() - timedelta(hours=9)).isoformat()
        queue.local.last_check = LastCheck(asleep, "", [])
        assert isinstance(queue.next(), Working)
        queue.local.last_check = LastCheck(now().isoformat(), "", [])
        thread.quiet_since = (now() - timedelta(minutes=21)).isoformat()
        assert isinstance(queue.next(), Idle)
        assert state(store, issue) is State.PARKED

    def test_a_thread_waiting_for_a_person_is_parked_and_the_next_ticket_starts(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub, store: ClaimStore,
    ) -> None:  # fmt: skip
        github.add(1)
        github.add(2)
        issue, token = launch(queue, tickets)
        thread = queue.local.threads[str(issue)] = Thread("claude", "x")
        closed: list[str] = []
        queue.close = lambda t: closed.append(t.id)
        queue.activity = lambda _: Activity.WAITING
        assert isinstance(queue.next(), Working)
        thread.waiting_since = (now() - timedelta(minutes=4)).isoformat()
        assert isinstance(queue.next(), Working)
        # Answered in time, so the next prompt gets its own five minutes.
        queue.activity = lambda _: Activity.ACTIVE
        assert isinstance(queue.next(), Working)
        queue.activity = lambda _: Activity.WAITING
        assert isinstance(queue.next(), Working)
        assert closed == []
        thread.waiting_since = (now() - timedelta(minutes=6)).isoformat()
        assert claimed(queue.next()).issue == 2
        assert closed == ["x"]
        assert state(store, issue) is State.PARKED
        assert "nobody was there to answer" in github.comments(issue)[-1].body
        with pytest.raises(ClaimLost):
            tickets.verify(issue, token)

    @pytest.mark.parametrize("minutes", [6, 540])
    def test_sleep_does_not_count_as_waiting(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub, minutes: int
    ) -> None:
        github.add(1)
        issue, _ = launch(queue, tickets)
        asleep = (now() - timedelta(minutes=minutes)).isoformat()
        thread = Thread("claude", "x", waiting_since=asleep)
        queue.local.threads[str(issue)] = thread
        queue.local.last_check = LastCheck(asleep, "", [])
        queue.activity = lambda _: Activity.WAITING
        assert isinstance(queue.next(), Working)

    @pytest.mark.parametrize("then", list(Activity))
    @pytest.mark.parametrize("failing", ["post_comment", "update"])
    def test_a_failed_park_is_finished_whatever_the_thread_does_next(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub, store: ClaimStore,
        monkeypatch: pytest.MonkeyPatch, then: Activity, failing: str,
    ) -> None:  # fmt: skip
        def down(*_: object) -> None:
            raise RuntimeError("GitHub is down")

        github.add(1)
        issue, token = launch(queue, tickets)
        since = (now() - timedelta(minutes=6)).isoformat()
        queue.local.threads[str(issue)] = Thread(
            "claude", "x", waiting_since=since, token=token
        )
        queue.activity = lambda _: Activity.WAITING
        with monkeypatch.context() as broken:
            broken.setattr(
                github if failing == "post_comment" else store, failing, down
            )
            assert isinstance(queue.next(), Working)
        queue.activity = lambda _: then
        assert isinstance(queue.next(), Idle)
        assert state(store, issue) is State.PARKED
        (comment,) = github.comments(issue)
        assert "nobody was there to answer" in comment.body

    def test_a_prompt_answered_before_the_thread_stopped_is_forgotten(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub
    ) -> None:
        github.add(1)
        issue, _ = launch(queue, tickets)
        since = (now() - timedelta(minutes=6)).isoformat()
        thread = Thread("claude", "x", waiting_since=since)
        queue.local.threads[str(issue)] = thread
        assert isinstance(queue.next(), Working)
        assert thread.waiting_since is None

    def test_a_closed_issue_is_dropped_without_a_comment(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub, store: ClaimStore
    ) -> None:
        github.add(1)
        issue, _ = launch(queue, tickets)
        github.add(1, open=False)
        since = (now() - timedelta(minutes=6)).isoformat()
        queue.local.threads[str(issue)] = Thread("claude", "x", waiting_since=since)
        queue.activity = lambda _: Activity.WAITING
        assert isinstance(queue.next(), Idle)
        assert store.read(issue) is None
        assert github.comments(issue) == []

    def test_a_thread_that_cannot_be_closed_still_loses_the_ticket(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub, store: ClaimStore
    ) -> None:
        def broken(_: Thread) -> None:
            raise RuntimeError("no such job")

        github.add(1)
        issue, _ = launch(queue, tickets)
        since = (now() - timedelta(minutes=6)).isoformat()
        queue.local.threads[str(issue)] = Thread("claude", "x", waiting_since=since)
        queue.activity, queue.close = lambda _: Activity.WAITING, broken
        assert isinstance(queue.next(), Idle)
        assert state(store, issue) is State.PARKED
        assert "#1: could not close its thread: no such job" in queue.log

    def test_a_thread_waiting_before_it_starts_counts_as_a_failed_start(
        self, queue: Queue, github: FakeGitHub, store: ClaimStore
    ) -> None:
        github.add(1)
        issue = claimed(queue.next()).issue
        since = (now() - timedelta(minutes=6)).isoformat()
        queue.local.threads[str(issue)] = Thread("claude", "x", waiting_since=since)
        queue.activity = lambda _: Activity.WAITING
        queue.next(issues=set())
        assert store.read(issue) is None
        assert queue.local.failed_starts == 1
        assert github.comments(issue) == []

    def test_a_thread_that_cannot_be_seen_is_given_up_after_two_hours(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub, store: ClaimStore,
        age: Callable[..., None],
    ) -> None:  # fmt: skip
        def unreachable(_: Thread) -> Activity:
            raise RuntimeError("T3 is closed")

        github.add(1)
        issue, _ = launch(queue, tickets)
        thread = queue.local.threads[str(issue)] = Thread("t3", "x")
        queue.activity = unreachable
        age(issue, hours=3)
        assert isinstance(queue.next(), Working)
        thread.quiet_since = (now() - timedelta(hours=1)).isoformat()
        assert isinstance(queue.next(), Working)
        queue.activity = lambda _: Activity.STOPPED
        assert isinstance(queue.next(), Working)
        queue.activity = unreachable
        assert isinstance(queue.next(), Working)
        thread.quiet_since = (now() - timedelta(hours=3)).isoformat()
        assert isinstance(queue.next(), Idle)
        assert state(store, issue) is State.PARKED

    def test_failing_to_record_the_park_does_not_repeat_the_comment(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub, store: ClaimStore,
        age: Callable[..., None], monkeypatch: pytest.MonkeyPatch,
    ) -> None:  # fmt: skip
        def unreachable(*_: object) -> None:
            raise RuntimeError("push failed")

        github.add(1)
        issue, _ = launch(queue, tickets)
        github.say(issue, "said while it was running")
        with monkeypatch.context() as patch:
            patch.setattr(queue.store, "update", unreachable)
            for _ in range(2):
                age(issue, hours=3)
                queue.next()
        github.say(issue, "try again")
        age(issue, hours=3)
        assert claimed(queue.next()).issue == issue
        assert len(github.comments(issue)) == 3

    def test_a_thread_that_dies_passes_its_replies_on_every_time(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub,
        age: Callable[..., None],
    ) -> None:  # fmt: skip
        github.add(1)
        issue, token = launch(queue, tickets)
        tickets.park(issue, token, "A or B?")
        github.say(issue, "B")
        issue, token = launch(queue, tickets)
        github.say(issue, "and a test")
        assert len(tickets.verify(issue, token)["replies"]) == 1
        expected = ["B", "and a test"]
        for attempt in range(2):
            comments = len(github.comments(issue))
            age(issue, hours=1)
            assert isinstance(queue.next(), Idle)
            assert len(github.comments(issue)) == comments + 1
            assert isinstance(queue.next(), Idle)
            github.say(issue, f"try again {attempt}")
            expected.append(f"try again {attempt}")
            picked = claimed(queue.next())
            replies = tickets.start(issue, picked.token)["replies"]
            assert [r["body"] for r in replies] == expected

    def test_a_park_that_fails_partway_is_retried_and_reported(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub, store: ClaimStore,
        age: Callable[..., None],
    ) -> None:  # fmt: skip
        reported: list[State | None] = []
        queue.report = lambda _, claim: reported.append(claim.state if claim else None)
        github.add(1)
        issue, _ = launch(queue, tickets)
        queue.local.threads[str(issue)] = Thread(
            "t3", "x", quiet_since=(now() - timedelta(hours=1)).isoformat()
        )
        age(issue, hours=1)
        github.broken = True
        assert isinstance(queue.next(), Working)
        github.broken = False
        assert isinstance(queue.next(), Working)
        age(issue, minutes=21)
        assert isinstance(queue.next(), Idle)
        assert reported == [State.PARKED]
        assert state(store, issue) is State.PARKED

    def test_a_reply_given_to_a_takeover_that_dies_is_passed_on(
        self, queue: Queue, tickets: Tickets, github: FakeGitHub,
        age: Callable[..., None],
    ) -> None:  # fmt: skip
        github.add(1)
        issue, _ = launch(queue, tickets)
        github.say(issue, "use B")
        assert len(tickets.start(issue, takeover=True)["replies"]) == 1
        age(issue, hours=3)
        assert isinstance(queue.next(), Idle)
        github.say(issue, "try again")
        picked = claimed(queue.next())
        replies = tickets.start(issue, picked.token)["replies"]
        assert [r["body"] for r in replies] == ["use B", "try again"]
