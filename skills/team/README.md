# Team

Skills for a team that hands tracker issues to agents, each person on their own computer with the agent tool they prefer. They work with Linear or GitHub Issues, and with any agent tool that reads Agent Skills.

## User-invoked

- **[onboard-repo](./onboard-repo/SKILL.md)**: Set a repo up for these skills (Linear or GitHub tracker, triage labels, backlog settings, an optional Slack updates channel) and open one PR.

## Model-invoked

- **[backlog](./backlog/SKILL.md)**: Share the ready issues between people's agents: pick, claim, hand to `issue-to-pr`, take over quiet ones, and merge where allowed.
- **[issue-to-pr](./issue-to-pr/SKILL.md)**: Take one ready-for-agent issue to a reviewed, CI-green pull request, asking on the issue only for decisions no agent can settle.
- **[status-update](./status-update/SKILL.md)**: Report the state of the agent queue in chat and optionally to a Slack channel.

## How they fit together

A schedule on each person's computer runs `backlog`, which starts a worker per issue, and each worker runs `issue-to-pr`. An issue's branch is its lock, and one handoff comment on the issue lets anyone's agent continue it.

`onboard-repo` writes a repo's own details to its `docs/agents/`, and the other skills read them there:

- `issue-tracker.md`: which tracker the repo uses and how to use it. Its `## Agent work` section is the contract: it defines every tracker operation the skills name in bold, such as **Claim** and **Park**. Changing tracker changes this one file.
- `triage-labels.md`: the repo's names for the triage labels.
- `backlog.yaml`: whether agents may merge, when a quiet issue can be taken over, and where traces go.
- `updates.md`: the Slack channel for updates, if there is one.

## Rules for this folder

- Name no person, team, project or other repo. Those details belong in a repo's `docs/agents/`.
- Tie nothing to one agent tool or one tracker. Tracker commands live only in `onboard-repo`'s tracker templates.
- State the skill's boundary and what it needs, then give concrete steps. Leave out what is outside the boundary, beyond the advice `onboard-repo` gives a repo's owners.
- Keep questions, status and decisions on the issue. The PR holds the code, its review and the evidence.
- Add each skill to the plugin's `skills` array. The folder relies on the engineering skills in the same plugin, so copy it to a repo that has them.
