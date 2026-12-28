---
name: work-queue
description: Keep one ticket thread active while a repo has ready-for-agent issues. Usage `/work-queue [start | watch | status | stop] [merge] [issues=<n>,<n> | label=<label>]`.
disable-model-invocation: true
---

# Work queue

Drives the `work-queue` command for this session's repo. The command runs in the user's terminal and checks the repo every few minutes for as long as it is open. When a ready issue exists and its last ticket is ready for review, merged or parked, it claims the next one and opens a thread that runs `work-ticket`. The check is a script, so an idle repo costs no agent time. Several people can each run a queue on the same repo: claims stop them taking the same ticket.

Starting a queue is the user's authorisation for every thread it opens and, with `merge`, for those threads to merge what they mark ready. Without `merge`, they stop at the pull request.

`work-queue` is on PATH once `scripts/link-skills.sh` has run; otherwise use `<this skill's directory>/scripts/work_queue.py`. `work-queue <command> --help` lists the options.

- **`start`** (the default when no queue is running): it does not return, so give the user the full command to run in a terminal rather than running it here. It prints progress until Ctrl-C, `stop` or closing the terminal ends the queue. It needs `--tool`, the tool new threads open in: `t3` (T3 Code) or `claude` (Claude Code background sessions, listed by `claude agents`). Use the tool this session runs in unless the user names one. Pass `--merge`, `--issues` or `--label` only when the user asked for them. T3 Code also needs `--model` when the project has no default model.
- **`watch`**: the same progress, from another terminal. It does not return either.
- **`status`** (the default when a queue is running): settings, last check, why issues were skipped, open threads, and recent events with their links.
- **`stop`**: end the queue from another terminal. Open threads carry on, and the next `start` follows them again.

Threads run with nobody there. In `claude`, anything that would ask for permission or an answer is refused, and the agent is told to find another way or park the ticket. Pass `--permission-mode` with the mode the user wants for unattended work: without it, most commands need permission and so are refused. T3 Code threads can still ask. In either tool, a thread that waits for a person for about five minutes loses its ticket: the queue parks it with a comment and moves on. A reply on the issue restarts it.

To change the settings, or to clear the pause that follows two threads in a row failing to start, `stop` the queue and `start` it again. Open threads keep the settings they were opened with.

A finished ticket restarts when a reviewer requests changes. GitHub does not allow that on your own pull request, so ask for more work in the ticket's thread, or with `/work-ticket <n>`.

If `start` reports that `gh` timed out, a locked keyring is the usual cause. Have the user unlock it, or put `DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent` before the command, which makes `gh` use the token in its own config file. If it reports a missing `triage-labels.md`, the repo needs onboarding: stop and say so.

Report the command's output, and do no ticket work in this conversation.
