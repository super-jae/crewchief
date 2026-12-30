# Rules for every session in this repo

This project is built by a relay: many short sessions, one step each. You will not remember
earlier sessions. The files below are the memory. Trust them over your guesses.

## Start of every session
1. Read HANDOFF.md (what the last session did and what it left you).
2. Read the step you were given, then only the parts of SPEC.md and DECISIONS.md it needs.
3. Run `git log --oneline -10` and the test command to see the real state before editing.

## While working
- Do only your step. If you notice something for a later step, write it in HANDOFF.md instead.
- Keep reads small: open the files your step touches, not the whole repo.
- Never edit PLAN.md or anything under .relay/. The driver owns them.
- Do not use subagents. Do not search the web.
- If a spec detail is ambiguous, pick the simplest reading and record it in DECISIONS.md.

## End of every session
1. All tests pass.
2. Overwrite HANDOFF.md, under 40 lines: done, files touched, half-finished work, next steps, gotchas.
3. Commit everything with message "<step id>: <short summary>".
4. Stop. Do not start the next step.
