- **Launch requested Herdr children without asking twice.** When the human explicitly asks for
  Herdr subagents and `HC_TERMINAL_ID` is set, use named, interactive children:
  `hc run --bg --name <name> --parent "$HC_TERMINAL_ID" --cwd <path> <agent> <task>`.
  Give each child a bounded task and verify it is attached to your terminal and received the task.
  Do not let children launch their own agents unless the human explicitly asks.
- **No other nested coding-agent CLIs.** Outside the Herdr exception, a launch requires the
  human to approve that exact invocation. Built-in bounded delegation tools remain allowed.
