---
name: onboard-repo
description: Set a repo up for the shared agent skills (Linear or GitHub tracker, triage labels, backlog settings, an optional Slack updates channel) and open one PR.
disable-model-invocation: true
---

# Onboard a repo

Sets one repo up for `backlog`, `issue-to-pr`, `status-update` and the engineering skills. It writes `docs/agents/`, the `## Agent skills` block and the tracker's triage labels, and opens one PR for a person to merge. The repo's GitHub settings, CI and integrations stay with its owners: this skill only advises on them.

It needs `gh` signed in, and for a Linear tracker the Linear MCP server connected.

It follows the process of `setup-matt-pocock-skills`, adding a Linear template and the settings that skill lacks. Read that skill's `SKILL.md` now, at `../../engineering/setup-matt-pocock-skills/` from this folder's real path (resolve symlinks first). The steps below call it **the setup skill** and say which of its parts to use.

## 1. Explore

Read before changing anything:

- Everything the setup skill's "1. Explore" lists.
- The default branch, and whether `.gitignore` covers `worktrees/`.
- Whether CI runs on pull requests.
- In Linear: the workspace and the user's teams (`GetCurrentUser` with `select: {"organization": true, "teams": true}`), and any project, label or issues there that belong to this repo (`SearchEntities` with the repo's name).
- Where the work is now: the newest open issues in GitHub and in Linear. An existing `docs/agents/issue-tracker.md` records an earlier choice, which may be out of date.

## 2. Ask

Go through every recommendation below with the user, one question at a time. Put the recommended answer first, with the reason for it and what exploration found. Ask even when the answer looks settled, so the user sees each choice being made.

1. **Tracker.** Recommend **Linear** when one of the user's teams tracks this repo's work, and **GitHub** Issues otherwise. When the existing docs name a different tracker from the one holding the newest work, say so.
2. **Linear team** (Linear only): pick from the user's teams.
3. **Narrowing** (Linear only): when the team's work spans several repos, the Linear project or issue label that marks this repo's issues.
4. **Merging**: may agents merge PRs in this repo when the person starting a run asks them to? Recommend yes: a run that doesn't ask still leaves merging to a person. This sets `merge.allow`.
5. **Updates channel**: an optional Slack channel for `status-update`. Recommend none. When the user names one, find it with the Slack MCP server's channel search and show its topic, so they can confirm it fits.
6. **Traces**: the address of a shared OpenTelemetry store, where people can choose to send recordings of their agents' sessions for teammates to look into. Recommend the team's store when it has one, and none until then. Say that traces hold full session content, and that each person still opts in on their own computer. This sets `traces`.

Use the five default triage labels and single-context domain docs without asking.

Then show the drafts the setup skill's "3. Confirm and edit" lists, plus `docs/agents/backlog.yaml`, `docs/agents/updates.md` and the labels to create, and wait for the user's go-ahead.

## 3. Work in a worktree

`git fetch origin`, then create `<repo>/worktrees/onboard-agent-skills` on a new branch `onboard-agent-skills` from `origin/<default>`. Make sure `.gitignore` there covers `worktrees/`, where `issue-to-pr` puts its worktrees.

## 4. Write

Follow the setup skill's "4. Write", with these files in place of its seed choices:

- **`docs/agents/issue-tracker.md`** for **Linear**: this skill's [issue-tracker-linear.md](./issue-tracker-linear.md), with `<WORKSPACE>`, `<TEAM_KEY>`, `<TEAM_NAME>` and `<TEAM_ID>` (its UUID) filled in, and the rest by narrowing:

  | Narrowing | `<SCOPE>` | `<SCOPE_CREATE>` | `<LIST_VIEW>` |
  | --- | --- | --- | --- |
  | None | nothing | nothing | `{"type": "Team", "teamId": "<team uuid>", "facet": "all", "includeSubTeams": false}` |
  | Project | `` , project `<name>` `` | `` , `project: {"id": "<project uuid>"}` `` | `{"type": "Project", "projectId": "<project uuid>"}` |
  | Label | `` , issues labelled `<name>` `` | `` , `labels: [{"name": "<name>"}]` `` | `{"type": "IssueLabel", "issueLabelId": "<label uuid>"}` |

  Write the real names and UUIDs. Leave the template's other lowercase placeholders, such as `<id>` and `<uuid>`: the skills fill those per issue.
- **`docs/agents/issue-tracker.md`** for **GitHub**: the setup skill's `issue-tracker-github.md`, with "PRs as a request surface" left at **no** and this skill's [agent-work-github.md](./agent-work-github.md) inserted before its "Wayfinding operations".
- **`docs/agents/triage-labels.md`** and **`docs/agents/domain.md`**: the setup skill's seeds.
- **`docs/agents/backlog.yaml`**: this skill's [backlog.yaml](./backlog.yaml), with `merge.allow` and `traces` set to the user's answers.
- **`docs/agents/updates.md`**: this skill's [updates.md](./updates.md), with `<CHANNEL>` replaced by `#<channel>` or `none`.

Add these sub-blocks to the end of the `## Agent skills` block:

```markdown
### Backlog

Agents [may merge when a run asks | never merge]. See `docs/agents/backlog.yaml`.

### Updates

[Slack channel `#<channel>` | Chat only]. See `docs/agents/updates.md`.
```

Done when `grep -nE '<[A-Z_]+>' docs/agents/*` prints nothing and the block names each file written.

## 5. Labels

Create each of the five triage labels the tracker lacks:

- **Linear**: look each one up with `ListIssueLabels` (its `name`, and `view: {"type": "Team", "team": {"key": "<TEAM_KEY>"}}`), and create the missing ones with `CreateIssueLabel` (`name`, and `team: {"key": "<TEAM_KEY>"}`).
- **GitHub**: `gh label list --limit 1000`, then `gh label create <name>`.

Done when the tracker lists all five.

## 6. PR

Commit, push, and open the PR, calling the Skill tool with `pr` for its body. List the files written and the labels created, then the settings you recommend to the repo's owners, leaving out those already in place:

- CI runs on every pull request. `issue-to-pr` waits for it.
- The default branch requires green CI and a review before merging. Agents never approve, so with a review required, a person approves every PR, including those agents may merge.
- For Linear, its GitHub integration has access to this repo, so PRs link to issues and close them on merge.

Remove the worktree once pushed. Tell the user the PR link, your recommendations, and that the repo is ready once the PR merges: label an issue `ready-for-agent` and run `backlog`, or ask for a status update. Each person who runs agents needs `gh`, `betterleaks` and the tracker's tools on their computer.
