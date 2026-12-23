- **No nested coding-agent CLIs.** Never invoke an external coding-agent CLI (`opencode`,
  `codex exec`, `claude`, or equivalent), whether directly, through a wrapper, or as a fallback,
  unless the human explicitly approves that exact invocation. General authorization to implement,
  continue, or use subagents is not approval. Built-in bounded delegation tools remain allowed.
