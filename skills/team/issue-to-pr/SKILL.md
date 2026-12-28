---
name: issue-to-pr
description: Take one named ready-for-agent issue to a reviewed, CI-green pull request. Use when the user or a calling skill gives a specific issue (`#12`, `ABC-12`) to implement through to a PR, or to resume one parked earlier.
---

# Issue to PR

Takes one issue from the tracker to a pull request that is ready to merge. It owns that issue, its branch, its worktree and its PR. Choosing issues, sharing them between agents and merging belong to `backlog` or a person.

It needs a repo set up with `/onboard-repo`, with CI that runs on pull requests, and `gitleaks` on this computer.

## The tracker

Read `docs/agents/issue-tracker.md` and `docs/agents/triage-labels.md` from the default branch (`git show origin/<default>:docs/agents/issue-tracker.md`; the local checkout may be on another branch). The **bold** tracker operations below (**Read for the gate**, **Claim**, **Branch**, **Park** and the rest) are defined in the tracker file, mostly in its `## Agent work` section. `triage-labels.md` gives the repo's own names for `ready-for-agent` and `needs-info`.

**Scan** everything you post: comments, PR titles and PR bodies.

## Decisions

A decision is a person's only when nothing an agent can reach settles it: not the issue and its comments, ADRs, docs, the code, nor a second agent asked to weigh the evidence. Settle everything else yourself and record it as a judgement call in the PR body.

Ask a person on the issue, where anyone on the team can answer: stop as in "Stopping", with the question, its options and your recommendation as the reason. One of the **Answers** posted after the question settles it. When the user answers in this conversation instead, record the answer with **Comment on an issue**, **Unpark**, and start again from step 1.

## 1. Check the gate, then claim

**Read for the gate**. When the issue was parked and its **Answers** settle the reason, **Unpark** it. Then continue only if all hold:

- The issue is **Open** and labelled `ready-for-agent`.
- The **Assignee check** says it is free, or yours.
- No blocker is **Open**.
- No **Branch** of this issue is on the remote, and none of its **Linked PRs** is open, except when you **resume**. You resume when a calling skill says the issue is yours, when you just unparked the issue, or when the user asks you to. Its PR, if it has one, is then a draft on that branch.
- It states acceptance criteria or a testable outcome.

If any fails, stop and report which, changing nothing on the tracker. Otherwise **Claim** it.

When resuming, read the draft PR's body, its reviews by people with write access, and the issue's **Answers**, for what is already done, asked for and decided. A question they leave open goes back to the issue as in "Decisions". A newly claimed branch holds only an empty claim commit.

## 2. Branch and draft PR

`<branch>` is the issue's **Branch** name, or the existing one when resuming, and `<dir>` is that name with `/` replaced by `-` and the time (`date +%s`) added, so that no two agents share a directory. After `git fetch origin`:

- **New work**: `git worktree add --no-track -b <branch> <repo>/worktrees/<dir> origin/<default>` (a tracking branch would push to the default branch).
- **Resuming**: remove any worktree this computer still has for the branch (`git worktree remove --force`), then `git worktree add -B <branch> <repo>/worktrees/<dir> origin/<branch>` (this resets any stale local copy).

Your **claim commit** marks the branch as yours. A calling skill may give you one. Otherwise make it now, with `claim` for new work and `resume` for resuming:

```bash
git commit --no-verify --allow-empty -m "chore: <claim|resume> <branch>" -m "Claim $(uuidgen)"
git push --no-verify -u origin <branch>
git rev-parse HEAD
```

If the push is refused, someone else got there first: remove the worktree and stop, changing nothing on the tracker.

When resuming, now merge `origin/<default>` into the branch.

Set the worktree up as the repo's docs say, commit hooks included.

Make the first commit as soon as there is real work, push, and open a **draft** PR whose body starts with the **PR link line**, so the tracker shows the issue in progress. A resumed branch keeps the draft it has.

Commit and push as you go, so a computer that drops out loses little. Add commits and never rewrite pushed ones.

**Still yours?** Before each push, and before each write to the issue or the PR, check that this prints your claim commit:

```bash
git fetch origin <branch> && git log -1 --first-parent --format=%H --grep='^chore: [a-z]* <branch>$' origin/<branch>
```

If it prints another commit, or fails because the branch is gone, or a push is refused, another agent has the issue. Remove your own worktree, report that and stop, leaving the branch, issue and PR to them.

## 3. Implement

Read the code around the change before writing any. Call the Skill tool with `tdd` where the change has a testable seam. Choose the seams yourself from the acceptance criteria (this overrides `tdd`'s step of confirming them with the user), and list them in the PR body as judgement calls. Format and lint only the files you changed. Run single test files as you go, and the repo's default test run (what CI runs, with the environment its workflow sets and dummy values for its secrets) once before step 4; never tests that need live services or real credentials. Run any failing test on `origin/<default>` too: one that also fails there is pre-existing, so note it in the PR body and continue.

Then **exercise** the change the way a user would reach it: run the CLI command, call the endpoint, render the page. For a config or docs change, observe its effect (the collected tests, the rendered page). Passing tests are not evidence the feature works. Use dummy credentials only, and run nothing with outward side effects (deploys, writes to shared databases, messages).

Done when every acceptance criterion is met and exercised.

## 4. CI, review, fix

Up to three review rounds:

1. Push. Once `gh pr checks <pr>` lists checks, wait with `gh pr checks <pr> --watch`. On failure, find the run with `gh run list --branch <branch>`, read `gh run view <id> --log-failed`, fix and push. After three failed fixes in one round, stop.
2. Call the Skill tool with `code-review`, with `origin/<default>` as the fixed point, this issue as the spec, and the worktree path. Tell it the reviewers are read-only (no checkout, edit or commit in the worktree), and give them the findings already answered in the PR body so they are not raised again. Its reviewers run as subagents, each with a fresh context window, that did not write the change. Dispatch them so you block on their results, and wait for both reports before going on.
3. Fix every hard Standards violation and every Spec finding (missing, partial, wrong or unrequested). Fix each judgement-call finding or answer it in the PR body. Answer a finding that a recorded decision settles by citing that decision, and take one that needs a person (such as a deliberate deviation from the issue) through "Decisions". Run another round only if this round's fixes changed behaviour.

Done when CI is green and no hard Standards violation or Spec finding is open, or three rounds are spent.

## 5. Hand over

Rewrite the PR body (call the Skill tool with `pr`), keeping the **PR link line** at the top: what changed and why, how you exercised it, the seams you chose, review findings you answered rather than fixed, and every other judgement call you made.

Mark the PR ready (`gh pr ready <pr>`) when CI is green on the last pushed commit, the review ran in subagents, and no hard Standards violation, Spec finding or decision is open. Otherwise stop as in "Stopping", with what is open as the reason.

Remove the worktree (`--force` is fine once everything is pushed; it only discards ignored files such as `.venv`). Report the PR link and stop there.

## Stopping

When you stop after claiming and before the PR is ready:

1. Push what you have.
2. **Park** the issue with the reason, so it leaves the agent queue until a person clears it.
3. Once a draft PR is open, link that comment in its body, under the **PR link line**.
4. Remove the worktree.

End your final message with the same reason.
