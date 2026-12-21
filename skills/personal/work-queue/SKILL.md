---
name: work-queue
description: Work through a repo's ready-for-agent issues one after another via issue-to-pr, optionally merging each ready PR. Usage `/work-queue [merge] [issues=<n>,<n> | label=<label>]`.
disable-model-invocation: true
---

# Work queue

Drains a repo's `ready-for-agent` issues, one at a time, in this session's repo. Invoking it is the user's authorisation to run `issue-to-pr` on every issue it picks and, with `merge`, to merge what it marks ready. Without `merge`, merge nothing.

Arguments:

- `merge`: merge PRs that `issue-to-pr` marks ready.
- `issues=<n>,<n>`: consider only these issues.
- `label=<label>`: consider only issues that also carry this label.

The triage labels and issue tracker are in `docs/agents/` on the default branch (`git show origin/<default>:docs/agents/triage-labels.md`; the local checkout may be on another branch). Use `triage-labels.md`'s names wherever this skill says `ready-for-agent` or `needs-info`, and `issue-tracker.md`'s definition of an open blocker. If the files are missing, stop and say the repo needs onboarding.

Keep a **tried** list for the whole run, with each issue's outcome, and a **skipped** list, rebuilt each pass.

## 1. Pick the next issue

Fetch `gh issue list --state open --label <ready-for-agent> [--label <label>] --limit 1000 --json number,blockedBy,body`, keep only `issues=` if given, and remove issues already tried. **Skip** any with an open blocker (a body-line blocker's state needs `gh issue view <m> --json state`), recording it on the skipped list with its open blockers. Skipped issues are not tried, so every pass checks them again: a merge can close their blockers. The `issue-to-pr` gate owns every other eligibility rule.

Done when the lowest-numbered issue left is picked. If none is left, go to "Summary".

## 2. Work it

Dispatch a subagent whose instruction is: "Call the Skill tool with `issue-to-pr`, passing `<n> autonomous`." One subagent at a time. Add `<n>` to the tried list.

Wait for it to finish, then classify the outcome from the tracker:

- **ready**: a linked PR (`gh issue view <n> --json closedByPullRequestsReferences`, then `gh pr view <url> --json state,isDraft,headRefName`) on `issue-<n>-*` is open and not a draft.
- **parked**: the issue carries `needs-info`. The latest issue comment holds the question or the reason it stopped.
- **not taken**: the issue still carries `ready-for-agent` and has no ready PR: the `issue-to-pr` gate refused it, or the worker ended without handing over. Take the reason from the subagent's final message, since neither case leaves one on the tracker.

Done when the issue is classified into one outcome. Then go to step 3 for a **ready** PR with `merge`, otherwise back to step 1.

## 3. Merge (with `merge` only)

If the PR's last commit lacks green CI (`gh pr checks <pr>`; a repo with no checks counts as green), record it as ready (unmerged). Otherwise:

1. Merge it with an allowed method (`gh repo view --json squashMergeAllowed,mergeCommitAllowed,rebaseMergeAllowed`), squash where several are allowed, passing `--match-head-commit <the sha whose CI you checked>`. Merge through branch protection only: if the merge is refused, record the PR as ready (unmerged) with the error and go back to step 1. Otherwise record **merged**.
2. Wait for the post-merge workflow runs on the default branch: get the merge sha from `gh pr view <pr> --json mergeCommit`, poll `gh run list --commit <sha>` until runs appear (none within five minutes means the repo has no post-merge workflows), then `gh run watch <id> --exit-status` for each. List the runs once more after they finish, since some start late, and watch any new ones.
3. If any run fails, record the failing run's link and go to "Summary".

Done when the PR is merged and every post-merge run is green, or it is recorded as unmerged. Then go back to step 1.

## Summary

Report the tried issues in order, each with its outcome and link, then the skipped list:

- merged (PR link)
- ready, unmerged (PR link)
- parked (link to the question or reason comment)
- not taken (with the reason)
- skipped (with its open blockers)

Then state why the loop stopped: no issue left to pick, or the failing post-merge run's link.
