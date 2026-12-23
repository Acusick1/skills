---
name: work-queue
description: Keep one ticket thread active while a repo has ready-for-agent issues. Usage `/work-queue [start | check | status | stop] [merge] [issues=<n>,<n> | label=<label>]`.
disable-model-invocation: true
---

# Work queue

Drives the `work-queue` command for this session's repo. The command checks the repo every few minutes from this machine's crontab. When a ready issue exists and its last ticket is ready for review, merged or parked, it claims the next one and opens a thread that runs `work-ticket`. The check is a script, so an idle repo costs no agent time. Several people can each run a queue on the same repo: claims stop them taking the same ticket.

Starting a queue is the user's authorisation for every thread it opens and, with `merge`, for those threads to merge what they mark ready. Without `merge`, they stop at the pull request.

`work-queue` is on PATH once `scripts/link-skills.sh` has run; otherwise use `<this skill's directory>/scripts/work_queue.py`. `work-queue <command> --help` lists the options.

- **`start`** (the default when no queue exists): needs `--tool`, the tool new threads open in: `t3` (T3 Code) or `claude` (Claude Code background sessions, listed by `claude agents`). Use the tool this session runs in unless the user names one. Pass `--merge`, `--issues` or `--label` only when the user asked for them. T3 Code also needs `--model` when the project has no default model.
- **`check`**: check now.
- **`status`** (the default when a queue exists): settings, last check, why issues were skipped, and open threads.
- **`stop`**: remove the schedule. Open threads carry on.

Running `start` again replaces the settings, and clears a pause after two threads in a row failed to start.

If `start` reports that `gh` timed out, a locked keyring is the usual cause, and every scheduled check would hang the same way. Have the user unlock it, or agree to `--env DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent`, which makes `gh` use the token in its own config file. If it reports a missing `triage-labels.md`, the repo needs onboarding: stop and say so.

Report the command's output, and do no ticket work in this conversation.
