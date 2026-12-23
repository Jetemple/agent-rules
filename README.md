# agent-rules

A public, work-free operating manual for running coding agents (Claude Code, Codex CLI,
OpenCode, and similar) — dogfooded configs, rules, and workflows kept in sync across machines.

It works as a **config hub**: `core.md` holds the shared, tool-agnostic rules; `map` says
where each tool reads its global instructions; `setup/install.sh` wires each installed
tool's load-point back at the hub. On a new or existing machine, run the setup wizard once
or apply a saved profile from your own bootstrap script.

## What's here

| path | what |
|---|---|
| `core.md` | the shared base rules every agent tool loads |
| `map` / `workflow-map` / `prompt-map` | tool → load-point → hub-file; workflow → skill catalogs; prompt template → runtime prompt dir |
| `AGENTS.md` | repo-local rules for working in this checkout (Claude Code reads it directly) |
| `check-privacy.sh` | pre-commit privacy guard; identity patterns live outside the repo |
| `rules/` | composable rule snippets |
| `workflows/` | own generic skills (`council`, `decision-to-plan`, `drain-memory`, `handoff`, `web-scout`, `wrap`, `your-voice`) |
| `setup/` | `install.sh`, `doctor.sh`, example configs (macOS/zsh) |
| `tools/recall/` | a semantic memory-recall CLI (`recall.py` engine + `launcher.py`); shareable across machines via a reader/writer snapshot ([setup](tools/recall/README.md#setup)) |

## Quick start

The rules installer uses Bash, Git, and standard command-line utilities. Install and initialize
whichever agent CLIs you want first. The installer doesn't install or authenticate them.
Optional Recall has separate Python and llama.cpp requirements; see its [setup guide](tools/recall/README.md#setup).

Clone into a dot folder (e.g. `~/.agent-rules`), not a project folder — every tool's global
load-point points back at this checkout.

```sh
git clone git@github.com:Jetemple/agent-rules.git ~/.agent-rules   # or HTTPS
cd ~/.agent-rules
./setup/install.sh --configure  # choose settings, preview, then confirm
profile="${XDG_CONFIG_HOME:-$HOME/.config}/agent-rules/profile.conf"
./setup/doctor.sh --profile "$profile"
```

### Profiles and scripted setup

Start with **Work**, **Personal**, **Headless**, or **Custom**, then edit any choice. Work,
Headless, and Custom start with optional features off; Personal offers to seed Recall's files,
not to configure Recall or open a vault. All start with the `NEEDS:` footer only when the user
needs to act. Presets are defaults, not security boundaries. Keep private rules, skills, and
credentials in the appropriate environment; one active profile manages each home directory.

Use the wizard again to revise its saved profile, or give any bootstrap script an explicit
profile file. There are no prompts in the scripted path:

```sh
./setup/install.sh --profile "$profile" --dry-run
./setup/install.sh --profile "$profile"
./setup/doctor.sh --profile "$profile"
```

The wizard saves selections outside the repo after applying successfully. Scripted installs
leave the input file unchanged; keep it if you want to replay or verify it later. The format is
versioned plain text, not shell code. Example for a headless box after opting into cleanup:

```ini
version=1
herdr_launch=off
herdr_cleanup=on
needs_footer=needed
recall=off
```

- `herdr_launch` allows the named Herdr child launch only after you ask for Herdr subagents.
  `herdr_cleanup` covers only children the agent started and whose results it accepted. Neither
  switch installs Herdr, and cleanup alone grants no launch permission.
- `needs_footer` is `always`, `needed`, or `off`. For existing unprofiled installs, the core
  retains its existing default.
- `recall` controls **seeding** (`on` or `off`), not access or uninstallation. `off` leaves any
  existing Recall files alone. Don't use profiles to switch between work and personal memory
  in the same home.

The profile renderer writes `generated-rules.md` alongside the wizard's saved profile. It
updates known hub symlinks, the exact hub import in Claude's personal file, and the Codex managed
block; other personal content is preserved. The preview refuses conflicts instead of replacing
unrelated links or rules. For a Claude overlay created by hand, add the canonical `core.md`
import shown below before migrating. After applying a profile, pass it again to install or
verify; unprofiled commands won't silently revert your selection. Open a new agent session
for the updated instructions to load.

### Legacy install and shared wiring

On an unprofiled machine, `./setup/install.sh --dry-run`, `./setup/install.sh`, and
`./setup/doctor.sh` still work without a profile. Both modes use the shared registries:

1. Wires each *installed* tool's load-point from `map` (tools without a config dir are skipped).
2. Links every skill in `workflow-map` into each listed catalog (`agents`, `codex`, `claude`).
   Every registry is validated whole first; a bad row installs nothing.
3. Links runtime-specific prompt templates from `prompt-map` (Pi's `/goal`, for now) into the
   runtime's prompt dir (`pi` → `~/.pi/agent/prompts`). A byte-identical real file is adopted;
   a differing one is left alone and reported.
4. Creates a `~/.claude/AGENTS.md` stub with a hub import if absent. It doesn't create or
   remove `~/.claude/CLAUDE.md`.
5. Installs the privacy-guard pre-commit hook. An executable
   `~/.config/agent-rules/pre-commit-extra` may add private checks; it runs before, never
   instead of, the canonical guard.
6. Creates `~/.config/agent-rules/private-patterns` if absent. **Edit it:** add your name,
   handles, and employer as regexes so `check-privacy.sh` blocks them.

For machine-private skills or source overrides, create `~/.config/agent-rules/workflow-map`
(same three-column format). A private entry with the same name replaces the public one:

```text
wrap ~/.private/wrap agents,codex,claude
```

## How the hub wires each tool

Each `map` row is `tool  load-point  hub-file  mode`:

| mode | what install.sh writes | use when |
|---|---|---|
| `link` | a symlink straight at `core.md`; live on every edit | the tool needs the shared rules and nothing else |
| `block` | a real file with `core.md` inside a managed fence; your own rules live outside it | the tool can't import files but needs private rules too |

The fence:

```
# >>> agent-rules hub (managed by install.sh — do not edit) >>>
…core.md, verbatim…
# <<< agent-rules hub <<<
```

`block` isn't live: re-run the installer after editing `core.md`. Profile installs also need a
rerun to regenerate the shared output. `doctor.sh` compares the fenced content and fails on
managed drift. Profile installs refuse mismatched markers; the legacy installer backs those
files up to `.bak`.

Codex is `block`: it doesn't expand `@import` lines and has no extra-instructions key. Claude
stays a private real file that pulls the hub in with one line
(`@/absolute/path/to/agent-rules/core.md`), because it expands imports and its global file
holds personal rules that don't belong in a public repo.

Secrets, the recall corpus and `memory.db`, and voice profiles are never tracked; they stay
on each machine.

## Compaction

`core.md` assumes auto-compaction is on. The 200k-token window below is a choice; size it to
the model you run.

Claude Code settings JSON (`setup/settings.example.json`):

```json
{
  "autoCompactEnabled": true,
  "env": {
    "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "200000",
    "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "100"
  }
}
```

The window is capped at the model's real context; `100` defers compaction as far as Claude's
safety buffers allow. `/context` shows the live trigger (the status line still measures the
full window). A running session may not pick up the change until restart.

Codex, in `~/.codex/config.toml`:

```toml
model_auto_compact_token_limit = 200000
```

## Dependencies (not republished here)

- **Superpowers** — a separate skills marketplace; several workflows here assume it is
  installed. This repo links it as a dependency, doesn't republish its skills.
- **[firefox-agent-bridge](https://github.com/Jetemple/firefox-agent-bridge)** — provides the `ff`
  CLI that `web-scout` requires to drive a signed-in Firefox.
- **`embeddinggemma-300M` (GGUF)** — the embedding model `tools/recall` uses, served by
  llama.cpp (`llama serve`). See [tools/recall/README.md](tools/recall/README.md#setup).

## Platform

macOS / zsh. Windows is not supported yet.

## License

MIT — see `LICENSE`.
