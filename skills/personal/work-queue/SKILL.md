---
name: work-queue
description: Set up or run the scheduled check that opens one thread per ready-for-agent issue. Usage `/work-queue [setup | check | resume | stop] [merge] [issues=<n>,<n> | label=<label>]`.
disable-model-invocation: true
---

# Work queue

Keeps one ticket thread active while the repo has work ready. A check runs every 15 minutes; when this launcher's last ticket is ready for review or parked, it reserves the next one and opens a thread that runs `work-ticket`. Several people can each run a launcher on the same repo: claims stop them taking the same ticket.

`setup` is the default. Setting up a launcher is the user's authorisation for every thread it opens and, with `merge`, for those threads to merge what they mark ready. Without `merge`, they stop at the pull request.

`ticket` below means `python3 <work-ticket's directory>/scripts/ticket.py --repo <repo root>`. The `work-ticket` skill is installed beside this one.

## Launchers

A launcher needs three things from its tool: a schedule, a way to open a thread with a prompt, and a way to tell whether a thread is running.

- **T3 Code**: follow [t3.md](./t3.md).
- **Any other tool**: there is no launcher yet. Say so, and offer to run `check` by hand.

## Setup

1. Run `gh auth status` with a 20 second timeout. A hang means a locked keyring, which would block every check: have the user fix it before going on.
2. Run `ticket threads --launcher <tool>`. An error about `triage-labels.md` means the repo needs onboarding: stop and say so.
3. Create the schedule as the launcher's page says, and tell the user when it next runs and how to stop it.

## Check

One pass, whoever runs it:

1. `ticket threads --launcher <tool>` lists the tickets this launcher is waiting on, with their thread ids. Look up each thread's status in the tool; a `null` id was never recorded, so find that thread by its title.
2. `ticket next --launcher <tool> --running <issues whose thread is running>`, plus `--merge`, `--issues <n>,<n>` or `--label <label>` as configured.
3. On `start`, open a thread titled `#<issue> <title>` with this prompt, then record it with `ticket launched <issue> --launcher <tool> --thread <id>`:

   > Call the Skill tool with `work-ticket`, passing `<issue> token=<token>`.

   Append `merge` after the token when configured. If the thread cannot be opened, run `ticket release <issue> --token <token>` and report the error.
4. On `busy` or `nothing`, do nothing.
5. On `paused`, two threads in a row never started. Tell the user once; after they fix the cause, `ticket resume --launcher <tool>`.

A check never comments on GitHub, messages a ticket's thread, or does a ticket's work. `next` parks a ticket whose thread stopped and says so on the issue.
