# How repository memory works

Keep rules in [AGENTS.md](../../AGENTS.md). Record decisions and incidents (`project`), external resources (`reference`) or confirmed corrections (`feedback`) here. Exclude personal preferences, secrets, machine paths and transient task state.

Update an equivalent entry before adding one. Use one `<name>.md` per decision, with YAML `name` (kebab-case file stem), `description`, `type`, `updated` (YYYY-MM-DD), `source` (`init` or `session`) and `evidence` (list of commits, paths or URLs). State the fact, **Why:** and **How to apply:**. Link related entries with `[[name]]` and keep one link per entry under its type in [MEMORY.md](MEMORY.md).

Verify dated claims against current sources. Flag stale session entries for review rather than silently deleting them. Propose repeated team-wide feedback as a rule instead of promoting it automatically. Do not commit memory separately unless asked.
