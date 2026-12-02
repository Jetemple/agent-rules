# Herdr subagent viewer

Shows Claude Code's built-in subagents (the Agent tool) in Herdr's agent sidebar, nested under
the session that started them. Built-in subagents run inside the parent `claude` process, so
Herdr never sees them on its own; it only sees terminals started with `hc run`.

These hooks open a read-only viewer terminal per subagent. The viewer tails the subagent's
transcript, so it costs no tokens. It reports Claude status to Herdr (OSC 7501), so the row
gets the Claude icon, a working spinner, and the current step. When the subagent stops, the
viewer shows done for 15 seconds and exits.

## Install

1. Symlink or copy both scripts into `~/.claude/hooks/` (keep them in the same folder).
2. Add the `SubagentStart` and `SubagentStop` entries from `setup/settings.example.json` to
   `~/.claude/settings.json`. Hooks take effect in running sessions too.

Outside Herdr (`HC_TERMINAL_ID` unset) the hooks do nothing. To undo, delete the two entries.

## How it works

- `herdr_subagent.py` on SubagentStart: `hc run --bg --no-notify --rm --parent $HC_TERMINAL_ID`
  with the parent's `herdr.space` label, running `subagent_viewer.py` on
  `<transcript_path minus .jsonl>/subagents/agent-<agent_id>.jsonl`. The SubagentStart payload
  has no `agent_transcript_path`, so the path is built from the session transcript.
- On SubagentStop it creates a marker file; the viewer sees it, reports `done`, and exits.
  It does not use `hc kill`: that sends SIGHUP, then SIGTERM about 1.5s later.

## Limits

- No real agent behind the row: you can't message it.
- A subagent resumed within 15s of finishing gets no viewer (the old one still holds the name).
- Tested on macOS with Claude Code 2.1.334 and hc 0.1.23.
