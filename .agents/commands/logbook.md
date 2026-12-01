---
description: Start, add to, or publish a Trackio experiment logbook
argument-hint: "  |  --cell \"...\"  |  --publish [username/space]"
---

You were invoked as `/logbook $ARGUMENTS`. Interpret the arguments and act:

- **No arguments** → `trackio logbook open` and follow the logbook guide in the **Trackio** skill (`logbook.md`) for the rest of the session.
- **`--publish [username/space]`** → publish the current logbook with `trackio logbook publish [username/space]` (omit the id if one is already linked). The Space is public by default; attached traces and Workspace files go to private `<space>-traces` / `<space>-artifacts` repos. Add `--private` or `--public` only if the user asks. Report the Space URL back.
- **`--cell <text>`** → the user is manually recording a finding that may have been missed. Run `trackio logbook cell markdown "<text>"`, adding `--page` / `--title` if appropriate (put any URLs directly in the body text; use `cell code --code <file>` instead if the finding is code plus output). Confirm what you logged and to which page.

In every case, keep following the logbook guide: add pages to the table of contents as they become relevant, log findings onto pages (never the index), and keep the main page a clean table of contents.

When working locally in a logbook, locate the current agent runtime's JSON/JSONL session file and attach it once with `trackio logbook attach trace <filepath>`. The runtime owns that path; do not add a vendor-specific hook. Attaching early establishes the baseline for the Trace and Workspace views.
