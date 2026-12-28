---
name: status-update
description: Report the state of a repo's agent work queue, or the result of a `backlog` run, in chat and optionally to a Slack channel. Use when the user asks for a status update, standup, progress report or "what's going on?", wants it posted to Slack, or when `backlog` hands over a run report.
---

# Status update

Builds one update from the tracker and GitHub, and changes nothing on either. It needs a repo set up with `/onboard-repo`.

Read `docs/agents/issue-tracker.md` and `docs/agents/triage-labels.md` from the default branch (`git show origin/<default>:docs/agents/issue-tracker.md`; the local checkout may be on another branch). The **bold** tracker operations below are defined in the tracker file's `## Agent work` section. `triage-labels.md` gives the repo's own names for `ready-for-agent` and `needs-info`.

## 1. Build the update

**From a run report** passed by `backlog`: use it as given, and group its issues by outcome.

**Otherwise**, gather the state of the queue, narrowed to any project or label the user names. Put each issue in the first group it fits:

1. **Waiting on a person**: **Open** issues labelled `needs-info`, each with what it waits for, from its comments, in one line.
2. **Ready for review**: issues with a **Linked PR** that is open and not a draft.
3. **In progress**: issues with a **Linked PR** that is an open draft, and issues from **Find ready work** that have an assignee. Name the assignee: they have the issue.
4. **Queued**: the rest of **Find ready work**.
5. **Merged recently**: `gh pr list --state merged --search "merged:>=<date>" --json number,title,url,headRefName`, kept to PRs on a **Branch** of a tracker issue, for the last 7 days or since the date the user gives.

Done when every issue in scope sits in exactly one group.

## 2. Write it

Keep the order above, so what needs a person comes first. One line per issue: its reference linked to the tracker, its title, and the PR link where there is one. Leave out empty groups, and say so in one line when all are empty.

## 3. Send it

Reply in chat with the update.

When the user asks for Slack, or a run report arrives and the repo has an updates channel, also post it with the Slack MCP server's send-message tool. The channel is the one the user names, or the one in `docs/agents/updates.md` on the default branch. The post goes out as the person running the session, and being asked for it is the authorisation. Write it as one message in Slack `mrkdwn` (`*bold*`, `<url|text>` links), under a one-line headline such as "Agent queue: 2 PRs to review, 1 question waiting", and add the message link to your chat reply.
