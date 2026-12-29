---
name: backlog
description: Share one tracker's ready-for-agent issues between several people's agents, each on their own computer. Use when a prompt or schedule says to check the backlog, to work an issue from it (`work ABC-12`, `work #12`), or to pick up issues that were answered or went quiet.
---

# Backlog

Picks issues, claims them, hands each to `issue-to-pr`, and merges the result when that is allowed. The tracker and git hold all the shared state, so any teammate's agent can continue where another stopped.

- `check` looks over the backlog once and starts a worker for each issue it picks.
- `work <id>` takes one issue from claim to ready or merged PR.

Either can add `merge` or `no merge`. `check` can add `at most <n> at once`, which is 3 when unsaid.

It needs a repo set up with `/onboard-repo`, and `gh`, `betterleaks` and the tracker's tools working on this computer.

## Shared state

Run `gh auth status --active` and `betterleaks version`, and stop with a report if either fails: an agent that can't post can't say why it stopped.

Run `git fetch origin`, then read `issue-tracker.md`, `triage-labels.md` and `backlog.yaml` in `docs/agents/` from the default branch (`git show origin/<default>:docs/agents/backlog.yaml`). The **bold** operations below are defined in the tracker file, mostly in its `## Agent work` section. `triage-labels.md` gives the repo's own names for `ready-for-agent` and `needs-info`.

- **The branch is the lock.** A claim is an empty commit on the issue's **Branch**, with the subject `chore: claim <branch>`, `chore: resume <branch>` or `chore: takeover <branch>`. Whoever pushed the newest one has the issue. The assignee shows people who that is.
- **Last activity** is the later of two times: the date of the branch's last commit (`git log -1 --format=%cI origin/<branch>`), and the last edit of any comment on the issue that starts with `**Agent:**`.

An issue can be taken when it fits one of these:

| State | Fits when |
| --- | --- |
| **Quiet** | labelled `ready-for-agent`, has a **Branch** with a claim, and its last activity is older than `takeover_after`. Its newest **Linked PR**, if any, is an open draft, or is ready for review with `Merge: yes` in the handoff. |
| **Answered** | labelled `needs-info`, has a **Branch** with a claim, and has an **Answer** posted after both the branch's last commit and the newest `**Agent:**` comment. |
| **New** | labelled `ready-for-agent`, with no **Branch**, no **Open** blocker, and no open or merged **Linked PR**. The **Assignee check** says it is free, or, for `work`, yours. |

Everything else is in someone's hands: an agent's, a reviewer's or the person's who was asked.

## Check

1. Sort the issues from **Find ready work** and **Find parked work** into the table's states.
2. Decide how many to start, from none upwards. Weigh:
   - which issues are independent, so that two agents don't change the same code;
   - how many PRs already wait for review or merging;
   - whether the workers you have are progressing, failing or waiting on people;
   - whether CI on the default branch is green.

   The maximum is a safety limit and never a target. It counts the issues assigned to you that have a branch and are not quiet, parked or ready for review. Take quiet and answered issues before new ones.
3. Start one background agent per issue, each with a fresh context and able to start subagents of its own. Its prompt is `Use the backlog skill: work <id>.`, with this run's `merge` or `no merge` added if it had one, and the repo's path.
4. Report in a few lines: what you started, which quiet or answered issues you left and why, and any issue still open after its PR was merged or closed. Then end the check without waiting for the workers.

## Work

### 1. Claim

Find the issue's state in the table. If it fits none, report that and stop.

Run the claim from the repo, using the commit you judged the state by:

| State | Command |
| --- | --- |
| **New** | `<this skill's directory>/scripts/claim.sh claim <branch> origin/<default>` |
| **Answered** | `<this skill's directory>/scripts/claim.sh resume <branch> <tip sha>` |
| **Quiet** | `<this skill's directory>/scripts/claim.sh takeover <branch> <tip sha>` |

Exit 0 means the issue is yours, and the command prints your **claim commit**: keep it for the whole run. On anything else, stop, leaving the tracker as it is.

After a resume, **Unpark** the issue, then **Claim** it.

After a takeover, `git fetch origin` and count the branch's takeovers: `git log --oneline --grep='^chore: takeover ' origin/<default>..origin/<branch>`. When the count is a multiple of three, **Park** the issue: say that agents keep stopping on it, where the handoff says they got to, and that a reply lets an agent try again. Then stop. Otherwise, **Take over** the assignment.

### 2. Do the work

From here on, before everything you write to the issue or PR, merging included, check that this prints your claim commit:

```bash
git fetch origin <branch> && git log -1 --first-parent --format=%H --grep='^chore: [a-z]* <branch>$' origin/<branch>
```

Anything else means another agent has the issue: stop, leaving the branch, issue and PR to them.

Write the **Handoff**, and keep it good enough for a stranger to finish from:

```markdown
**Agent:** Handoff

**Merge:** yes | no | not asked
**Branch / PR:** <branch> / <PR link>
**Done:** ...
**Next:** ...
**Decided:** <choice, and why>
**Tried and dropped:** <approach, and why>
```

Its `Merge` line is the first of these that fits:

- `no`: `merge.allow` is false, this run says `no merge`, or the issue already says no, in its handoff or in a person's words.
- `yes`: this run says `merge`, the handoff already says yes, or `merge.default` is true.
- `not asked`.

An issue whose PR is already ready, with no **Answer** posted since that asks for a change, goes straight to step 3. For any other, turn a ready PR back into a draft (`gh pr ready <pr> --undo`), then call the Skill tool with `issue-to-pr`, giving it the issue and your claim commit. Follow it here, and update the handoff after each of its steps, after each review round, before it parks the issue, and often enough that `takeover_after` never passes without an edit.

If it stops while the issue is **Open**, still yours and not parked, **Park** the issue with the reason it gave.

Parking ends the run: report and stop, writing nothing more to the issue.

### 3. Finish

Update the handoff. Unless it says `Merge: yes`, a person merges: put under `Next` that turning the PR back into a draft sends it back to the agents, report the PR link and stop.

To merge:

1. Read `backlog.yaml` and the issue again, and work out the `Merge` line afresh. Go on only if it is still `yes`.
2. If the branch is behind the default branch, bring it up to date with `gh pr update-branch <pr>`. Then wait for CI on the PR's last commit, `<sha>` (`gh pr view <pr> --json headRefOid`): once `gh pr checks <pr>` lists its checks, `gh pr checks <pr> --watch`.
3. If CI fails, the branch conflicts with the default branch, or anything but claims and those updates was committed since the PR was marked ready, turn the PR back into a draft and go back to "Do the work", so what gets merged has had CI and a review.
4. Run `gh pr merge <pr> --match-head-commit <sha>` with a method the repo allows, preferring `--squash`. If another PR merged first and this branch is behind again, start this list again.
5. If GitHub refuses the merge for any other reason, **Park** the issue with that reason. Approvals and exceptions to the repo's rules come from people only.

Report the result.

## Run it unattended

Each person runs their own schedule, in the agent tool they use. The computer has to stay awake, and the tool's permission mode has to let agents push, comment and start other agents without asking.

- **Claude Code**: `/loop 10m Use the backlog skill: check, merge.`
- **T3 Code**: a scheduled task with the prompt `Use the backlog skill: check, merge.`, opening a new thread each time, so one stuck check can't hold up the next.

Leave out `merge` to have people merge. Starting a run with it approves merging for every issue that run picks up.
