- **Launch requested Herdr children without asking twice.** When the human asks for
  subagents, in any wording, and `HC_TERMINAL_ID` is set, use named, interactive children:
  `hc run --bg --name <name> --parent "$HC_TERMINAL_ID" --cwd <path> <agent> <task>`.
  Get `SPACE=$(hc get "$HC_TERMINAL_ID" | jq -r '.labels["herdr.space"] // empty')`. If it isn't
  empty, add `--label "herdr.space=$SPACE"` before `--cwd`, which gives each child its own tab.
  Use `pi` unless they name another agent. Never substitute a one-shot or hidden run (`pi -p`, `agy -p`, a background job).
  Give each child a bounded task and verify it is attached to your terminal and received the task.
  Include this instruction in every launch prompt, substituting your actual terminal ID for `<parent-id>`:
  “When done or blocked, run `hc send <parent-id> 'Summary or blocker'` with your actual result or
  blocker before posting your final reply.” Do not let children launch their own agents unless the
  human explicitly asks.
- **No other nested coding-agent CLIs.** Outside the Herdr exception, a launch requires the
  human to approve that exact invocation. Built-in bounded delegation tools remain allowed.
