# One check of the backlog

A check starts work and reports stuck work. It does no ticket work itself, and ends within a few minutes.

Your **workers** are threads in your own tool titled `Backlog <repo> <ticket id>`. Leave every other thread alone.

1. **Look at your workers.** Take each one that is waiting on a prompt or question, or has ended, and compare it with its ticket's current handoff:
   - **The handoff names that thread**, and the ticket is unfinished with no open stop: stop the thread, then do its stop as in SKILL.md, saying what it was waiting on.
   - **The handoff names that thread**, and the ticket has an open stop or is finished: leave both alone. A person may be answering there.
   - **The ticket was never claimed**: stop the thread, start no other worker for that ticket, and say in your result that it needs a look on this computer.
   - **Otherwise** someone else has the ticket: stop the thread if it is still waiting, and leave the ticket alone.
2. **Tidy up.** Mark a ticket **Done** if its PR has merged, it has no open stop and the tracker hasn't moved it.
3. **Is there room?** End the check if you already have the project's limit of workers running.
4. **Pick one ticket**, the first that exists of:
   1. a parked ticket whose stop has been answered;
   2. a quiet ticket, as SKILL.md defines it;
   3. the first from **Find ready work** with no claim.

   Where merging is automatic, first look at the newest completed run of each workflow on the default branch (`gh run list --branch <default>`). If one failed, the backlog is paused: follow "A broken default branch" in SKILL.md, and pick only from the first kind, or that failure's own ticket if it is quiet.
5. **Start one worker** for it. The worker makes the claim, so losing one to a teammate costs nothing.

End with one line: what you started, stopped or found paused, or `idle`.

## Starting a worker

The prompt is: `Use the backlog skill: work <ticket id>.`

- **Claude Code:** `claude --bg --name "Backlog <repo> <ticket id>" --permission-mode auto --settings '{"permissions":{"denyInsteadOfPrompting":true}}' "<prompt>"`. The setting refuses a command that would otherwise wait for a person. See workers with `claude agents --json --all` and stop one with `claude stop <id>`.
- **T3 Code:** `t3 thread start --title "Backlog <repo> <ticket id>" <repo path> "<prompt>"`. It uses the person's own default model and permissions. See workers with `t3 thread list --json` and stop one with T3's thread interrupt tool.

## Scheduling checks

Only when the person asks. Agree the interval with them first: each check uses the model even when idle, and 30 minutes is a sensible start.

- **Claude Code:** `/loop 30m Use the backlog skill: check.` in a session kept open.
- **T3 Code:** a scheduled task with the prompt `Use the backlog skill: check.`, set to use a new thread for each run, so that one stuck check can't hold up the next.

Tell the person that checks stop when their computer sleeps, and that nobody is told if the schedule itself stops.
