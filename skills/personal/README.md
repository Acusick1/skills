# Personal

Skills specific to this fork. Not part of upstream.

- [backlog](./backlog/SKILL.md): work a shared ticket backlog unattended from Claude Code or T3 Code, with one agent per ticket and the project's own tracker.
- [docs-gardening](./docs-gardening/SKILL.md): review or rewrite human-facing Markdown docs against the loaded documentation rules.
- [issue-to-pr](./issue-to-pr/SKILL.md): take one ready-for-agent issue to a reviewed, CI-green pull request, asking the user only for decisions no agent can settle.
- [memory-gardening](./memory-gardening/SKILL.md): prune and restructure Claude Code's persistent memory, promoting shared rules into AGENTS.md.
- [onboard-repo](./onboard-repo/SKILL.md): bring a repo onto the shared agent practices (AGENTS.md, docs/agents config, triage labels, project board, lint over prose) and open a PR.
- [work-queue](./work-queue/SKILL.md): a command that, while it runs in a terminal, checks a repo every few minutes and opens one thread per ready-for-agent issue, for one person or several on the same repo.
- [work-ticket](./work-ticket/SKILL.md): own one issue in one conversation, with a claim, a handoff comment anyone can resume from, and an optional merge.
