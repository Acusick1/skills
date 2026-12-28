# Issue tracker: Linear

Issues and specs for this repo live in Linear: workspace `<WORKSPACE>`, team `<TEAM_KEY>` (<TEAM_NAME>)<SCOPE>. Use the Linear MCP server's tools for every tracker operation, and `gh` only for pull requests.

Refer to an issue by its identifier, such as `<TEAM_KEY>-12`. `RetrieveEntities` accepts identifiers. The tools that write take the UUID it returns as `id`, shown below as `<uuid>`.

## Conventions

- **Create an issue**: `CreateIssue` with `team: {"key": "<TEAM_KEY>"}`<SCOPE_CREATE>, a `title`, and a Markdown `description`. Search first with `SearchEntities` (`entityType: "Issue"`, `queries: ["<keywords>"]`), so you don't create a duplicate.
- **Read an issue**: `RetrieveEntities` with `entities: [{"type": "Issue", "id": "<identifier>"}]` and this `selectByType`, since the default leaves out the description and comments:

  ```json
  {"Issue": {
    "identifier": true, "title": true, "url": true, "description": true,
    "status": true, "statusType": true, "labels": true, "assignee": true,
    "parentIssue": true, "subIssues": true,
    "pullRequests": {"select": {"url": true, "status": true, "sourceBranch": true}},
    "relations": {"select": {"relationType": true, "direction": true,
      "issue": {"select": {"identifier": true, "statusType": true}}}},
    "comments": {"select": {"id": true, "body": true, "author": true, "createdAt": true, "updatedAt": true, "url": true,
      "replies": {"select": {"body": true, "author": true, "createdAt": true}}}}
  }}
  ```

- **List issues**: `ListIssues` with `view: <LIST_VIEW>`, `limit: 50`, `select: {"identifier": true, "title": true, "url": true, "statusType": true, "assignee": true, "labels": true}`, and a `filter` that always holds `"team": {"$is": "<TEAM_ID>"}`, plus conditions such as `"labels": {"$all": ["<label>"]}` or `"statusType": {"$is": "started"}`. While `page.hasMore` is true, call again with `skip` raised by 50.
- **Make an issue a sub-issue of a parent**: `parent: {"id": "<parent uuid>"}` on `CreateIssue` or `UpdateIssue`.
- **Blocking**: Linear's native relations. Pass `[{"isBlockedBy": "<blocker uuid>"}]` as `relationships` on `CreateIssue`, or as `issueRelations` on `UpdateIssue`. An issue is unblocked when no blocker is **Open**.
- **Comment on an issue**: `PostComment` with `target: {"type": "Issue", "id": "<uuid>"}` and `body`. Change your own comment with `EditComment`.
- **Apply / remove labels**: `UpdateIssue` with `issue: {"id": "<uuid>"}` and `labels: [{"type": "add", "labels": [{"name": "<label>"}]}, {"type": "remove", "labels": [{"name": "<label>"}]}]`, keeping only the entries you need.
- **Close**: comment the explanation, then `UpdateIssue` with `state: {"type": "completed"}`, or `{"type": "canceled"}` for won't-do.

## When a skill says "publish to the issue tracker"

Create a Linear issue as in **Create an issue** above.

## When a skill says "fetch the relevant ticket"

Read it as in **Read an issue** above.

## Agent work

Used by `backlog`, `issue-to-pr` and `status-update`. `<id>` is the identifier in lowercase.

- **Open**: the status type is not `completed`, `canceled` or `duplicate`.
- **Find ready work**: **List issues** with the conditions `"labels": {"$all": ["ready-for-agent"]}` and `"statusType": {"$not": ["completed", "canceled", "duplicate"]}`, sorted by identifier number with the lowest first.
- **Find parked work**: the same with `"labels": {"$all": ["needs-info"]}`.
- **Read for the gate**: **Read an issue**. Blockers are the issues in `relations` that block this one.
- **Answers**: comments and replies from members of the workspace, leaving out those that start with `**Agent:**`. Agents post as the person running them, so that marker is what tells the two apart.
- **Assignee check**: the issue is free if `assignee` is empty, and yours if it is you (`GetCurrentUser`).
- **Branch**: `<id>-agent`, the same for everyone, so that only one agent can create it. (Linear's own `gitBranchName` can hold the reader's username.) A branch belongs to the issue when `<id>-` starts its name or follows a `/`. Find one with `git ls-remote --heads origin | grep -E '(^|/)<id>-'`.
- **Linked PRs**: `gh pr list --state all --limit 200 --json number,url,state,isDraft,headRefName --jq '.[] | select(.headRefName | test("(^|/)<id>-"))'`, plus the issue's `pullRequests`, which can be on any branch.
- **PR link line**: `Fixes <identifier>`, on the first line of the PR body. Linear's GitHub integration links the PR to the issue and closes the issue on merge.
- **Scan**: write the text to a file outside the repo and run `betterleaks stdin --redact < <file>`. Post it, from that file, only on exit 0. Exit 1 lists the secrets it found: take them out and scan again. Any other exit means the scan itself failed: stop and report that. Every comment, PR title and PR body goes through this first.
- **Handoff**: the comment by a member of the workspace that starts with `**Agent:** Handoff` and was updated last. Write it with **Scan**, then `EditComment` with `comment: {"id": "<comment uuid>"}` and `body`. Linear lets people edit only their own comments, so when you have none on this issue, copy what still holds into a new one with **Comment on an issue**.
- **Claim**: `UpdateIssue` with `assignee: {"id": "<your user uuid>"}`, adding `state: {"type": "started"}` unless the status type is already `started`. Then read the issue back: if the assignee is someone else, they got there first, so stop, changing nothing else.
- **Take over**: `UpdateIssue` with `assignee: {"id": "<your user uuid>"}`.
- **Park**: **Scan** `**Agent:** <reason>`, post it with **Comment on an issue**, then remove `ready-for-agent` and add `needs-info`. Keep the assignee and status, so the issue shows who stopped and where.
- **Unpark**: `UpdateIssue` to remove `needs-info`, add `ready-for-agent`, and set `assignee: null`, so anyone's agent can take it.

## Wayfinding operations

Used by `/wayfinder`. The **map** is a parent issue with **child** issues as tickets.

- **Map**: an issue labelled `wayfinder:map`, holding the Notes / Decisions-so-far / Fog body.
- **Child ticket**: a sub-issue of the map (see **Make an issue a sub-issue of a parent**), labelled `wayfinder:<type>` (`research`/`prototype`/`grilling`/`task`). Once claimed, the ticket is assigned to the driving dev.
- **Blocking**: see **Blocking** under Conventions.
- **Frontier query**: `RetrieveEntities` on the map, selecting `subIssues` with `identifier`, `title`, `statusType`, `assignee` and `relations` (with the same nested `select` as in **Read an issue**), and raising `offset` while `page.hasMore` is true. Keep the **Open** issues with no assignee and no open blocker, in map order. The first wins.
- **Claim**: `UpdateIssue` with `assignee: {"id": "<your user uuid>"}`, the session's first write.
- **Resolve**: comment the answer, close the issue, then append a context pointer (gist + link) to the map's Decisions-so-far.
