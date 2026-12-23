#!/usr/bin/env bash
# Public health-check (macOS/zsh). Verifies both clone integrity AND that install.sh took.
# Does NOT depend on the private release gate (that lives outside the repo).
#
# Exit status:
#   0  everything that is set up is healthy (may include "not yet installed" warnings)
#   1  a real problem: broken canonical symlink, leaked private profile, or a home
#      symlink that exists but points somewhere other than this repo.
# Uses only POSIX tools (grep, not rg) so it runs on a bare machine.
set -uo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
fail=0
notinstalled=0
# shellcheck source=setup/profile.sh
. "$REPO/setup/profile.sh"
PROFILE_HOME="${XDG_CONFIG_HOME:-$HOME/.config}/agent-rules"
GENERATED="$PROFILE_HOME/generated-rules.md"
profile_args "$@" && [ "$DRY" -eq 0 ] && [ "$CONFIGURE" -eq 0 ] || {
  echo 'Usage: doctor.sh [--profile FILE]' >&2; exit 2
}
HUB="$REPO/core.md"
if [ -n "$PROFILE" ]; then
  profile_load "$PROFILE" || { echo 'FAIL: invalid profile' >&2; exit 2; }
  rendered=$(mktemp) || exit 1
  trap 'rm -f "$rendered"' EXIT
  profile_render > "$rendered" || { echo 'FAIL: could not render profile rules' >&2; exit 1; }
  HUB="$GENERATED"
  if [ -f "$HUB" ] && [ ! -L "$HUB" ] && cmp -s "$rendered" "$HUB"; then
    echo 'ok: generated rules match the profile'
  else
    echo 'FAIL: generated rules are missing or drifted'; fail=1
  fi
elif [ -e "$GENERATED" ] || [ -L "$GENERATED" ]; then
  echo 'FAIL: profiled rules are installed; pass --profile FILE to verify them' >&2; exit 1
fi

# grep -rIl over the tree, honoring the same exclusions the private gate uses. Prints
# matching paths (excluding this script + the two files that legitimately name the sentinel).
sentinel_hits() {
  grep -rIl 'AGENT-RULES-PRIVATE-VOICE-PROFILE' "$REPO" \
    --exclude-dir='.git' 2>/dev/null \
    | grep -v -e '/your-voice/template.md$' -e '/your-voice/SKILL.md$' -e '/setup/doctor.sh$' \
    || true
}

echo "== canonical-file model (clone integrity) =="
if [ -e "$REPO/CLAUDE.md" ] || [ -L "$REPO/CLAUDE.md" ]; then
  echo "FAIL: CLAUDE.md present; AGENTS.md is the only instruction file (Claude Code reads it directly)"; fail=1
else
  echo "ok: AGENTS.md only (no CLAUDE.md)"
fi

echo "== no private voice profile in tree =="
hits="$(sentinel_hits)"
if [ -n "$hits" ]; then
  echo "FAIL: a private voice profile is present:"; echo "$hits" | sed 's/^/    /'; fail=1
else
  echo "ok: no private voice profile"
fi

echo "== hub install: each tool's load-point carries THIS repo's hub (per map) =="
# install.sh wires these. Tool not installed -> skip. Absent -> warn. Wrong/drifted -> FAIL.
check_link() {  # check_link <dest> <expected-src>
  local dest="$1" want="$2"
  if [ -L "$dest" ]; then
    local cur; cur="$(readlink "$dest")"
    if [ "$cur" = "$want" ]; then echo "ok: $dest -> $want"
    else echo "FAIL: $dest -> $cur (expected $want)"; fail=1; fi
  elif [ -e "$dest" ]; then
    # A real file here isn't corruption — install.sh deliberately refuses to clobber it.
    # It just means this dest is managed by something other than this repo.
    echo "warn: $dest is a real file (not linked; install.sh will refuse until moved)"; notinstalled=1
  else
    echo "warn: $dest not linked (run ./setup/install.sh)"; notinstalled=1
  fi
}

# Must match install.sh exactly.
BLOCK_BEGIN='# >>> agent-rules hub (managed by install.sh — do not edit) >>>'
BLOCK_END='# <<< agent-rules hub <<<'
check_block() {  # check_block <dest> <expected-src> — fenced region must equal hub file verbatim
  local dest="$1" want="$2" draft
  if [ -n "$PROFILE" ]; then
    draft=$(mktemp) || { fail=1; return; }
    if profile_block "$want" "$dest" "$draft" "$BLOCK_BEGIN" "$BLOCK_END" && cmp -s "$draft" "$dest"; then
      echo "ok: $dest managed block matches the profile"
    else
      echo "FAIL: $dest managed block is missing or drifted"; fail=1
    fi
    rm -f "$draft"
    return
  fi
  if [ ! -e "$dest" ]; then
    echo "warn: $dest has no managed block (run ./setup/install.sh)"; notinstalled=1; return
  fi
  if [ -L "$dest" ]; then
    echo "FAIL: $dest is a symlink but map says mode=block (run ./setup/install.sh)"; fail=1; return
  fi
  if ! grep -qF "$BLOCK_BEGIN" "$dest" || ! grep -qF "$BLOCK_END" "$dest"; then
    echo "FAIL: $dest is missing a managed-block marker (corrupt; re-run ./setup/install.sh)"; fail=1; return
  fi
  local got; got="$(awk -v b="$BLOCK_BEGIN" -v e="$BLOCK_END" '
    $0==b {inblk=1; next} $0==e {inblk=0; next} inblk {print}' "$dest")"
  if [ "$got" = "$(cat "$want")" ]; then
    echo "ok: $dest managed block matches $want"
  else
    echo "FAIL: $dest managed block has DRIFTED from $want (re-run ./setup/install.sh)"; fail=1
  fi
}
expand() { printf '%s' "${1/#\~/$HOME}"; }
while read -r tool loadpoint hubfile mode; do
  case "$tool" in ''|\#*) continue;; esac
  dest="$(expand "$loadpoint")"
  if [ ! -d "$(dirname "$dest")" ]; then
    echo "skip (not installed): $tool ($dest)"; continue
  fi
  source="$REPO/$hubfile"
  if [ "$hubfile" = core.md ]; then source="$HUB"; fi
  case "${mode:-link}" in
    block) if [ "$source" = "$GENERATED" ]; then source="$rendered"; fi; check_block "$dest" "$source" ;;
    link|'') check_link "$dest" "$source" ;;
    *) echo "FAIL: $tool has unknown mode '$mode' in map (want link|block)"; fail=1 ;;
  esac
done < "$REPO/map"

echo "== workflows: each effective registry entry is healthy =="
. "$REPO/setup/workflows.sh"
workflow_output=""
if ! workflow_output="$(workflow_entries "$REPO")"; then
  echo "FAIL: workflow map is invalid; no workflow entries were checked." >&2
  fail=1
else
  while read -r origin name source targets; do
    [ -n "$origin" ] || continue
    src="$(workflow_source "$REPO" "$origin" "$source")"
    [ -d "$src" ] || { echo "FAIL: workflow '$name' source missing: $src"; fail=1; continue; }
    workflow_targets=()
    IFS=, read -r -a workflow_targets <<< "$targets"
    for target in "${workflow_targets[@]}"; do
      catalog="$(workflow_catalog "$target")" || {
        echo "FAIL: workflow '$name' has unknown target '$target'"; fail=1; continue
      }
      if [ -n "$PROFILE" ] && [ "$target" != agents ] && [ ! -d "$(dirname "$catalog")" ]; then
        echo "skip (not installed): $target ($catalog/$name)"; continue
      fi
      dest="$catalog/$name"
      if [ -d "$dest" ] && [ ! -L "$dest" ] && \
         [ "$(cd "$src" && pwd -P)" = "$(cd "$dest" && pwd -P)" ]; then
        echo "ok: $dest is the selected source directory"
      else
        check_link "$dest" "$src"
      fi
    done
  done <<< "$workflow_output"
fi

echo "== prompt templates: each registry entry is linked into its runtime =="
. "$REPO/setup/prompts.sh"
prompt_output=""
if ! prompt_output="$(prompt_entries "$REPO")"; then
  echo "FAIL: prompt map is invalid; no prompt-template entries were checked." >&2
  fail=1
else
  while read -r name source targets; do
    [ -n "$name" ] || continue
    prompt_targets=()
    IFS=, read -r -a prompt_targets <<< "$targets"
    for target in "${prompt_targets[@]}"; do
      dir="$(prompt_target_dir "$target")"
      if [ ! -d "$(dirname "$dir")" ]; then
        echo "skip (not installed): $target ($dir)"; continue
      fi
      check_link "$dir/$name.md" "$REPO/$source"
    done
  done <<< "$prompt_output"
fi

echo "== claude: personal overlay imports the hub =="
# Claude is special-cased (see map header): ~/.claude/AGENTS.md is a PERSONAL real file that
# @imports core.md. Claude Code reads it directly, so there is no ~/.claude/CLAUDE.md.
if [ -d "$HOME/.claude" ]; then
  if [ -f "$HOME/.claude/AGENTS.md" ]; then
    if [ -n "$PROFILE" ]; then
      claude_draft=$(mktemp) || exit 1
      if profile_claude "$HOME/.claude/AGENTS.md" "$claude_draft" && cmp -s "$claude_draft" "$HOME/.claude/AGENTS.md"; then
        echo "ok: ~/.claude/AGENTS.md imports $HUB"
      else
        echo "FAIL: ~/.claude/AGENTS.md does not have exactly one current managed import"; fail=1
      fi
      rm -f "$claude_draft"
    elif grep -Fxq "@$HUB" "$HOME/.claude/AGENTS.md"; then
      echo "ok: ~/.claude/AGENTS.md imports $HUB"
    else
      echo "warn: ~/.claude/AGENTS.md has no '@$HUB' line — hub rules not loaded by Claude"; notinstalled=1
    fi
  else
    echo "warn: ~/.claude/AGENTS.md missing (run ./setup/install.sh to create the stub)"; notinstalled=1
  fi
  if [ -e "$HOME/.claude/CLAUDE.md" ] || [ -L "$HOME/.claude/CLAUDE.md" ]; then
    echo "warn: ~/.claude/CLAUDE.md exists; review it for conflicting instructions"
    if [ -z "$PROFILE" ]; then notinstalled=1; fi
  else
    echo "ok: no ~/.claude/CLAUDE.md (Claude Code reads AGENTS.md)"
  fi
else
  echo "skip (not installed): claude (~/.claude absent)"
fi
check_seeded() {  # check_seeded <dest> — one-time-copy target; just needs to exist + be executable
  local dest="$1"
  if [ -x "$dest" ]; then echo "ok: $dest present and executable"
  elif [ -e "$dest" ]; then echo "warn: $dest present but not executable (chmod +x it)"; notinstalled=1
  else echo "warn: $dest not seeded (run ./setup/install.sh)"; notinstalled=1; fi
}
if [ -z "$PROFILE" ] || [ -d "$HOME/.claude" ]; then check_seeded "$HOME/.claude/statusline.sh"; fi

echo "== privacy guard =="
if [ -x "$REPO/check-privacy.sh" ]; then echo "ok: check-privacy.sh present + executable"
else echo "FAIL: check-privacy.sh missing or not executable"; fail=1; fi
if [ -n "$PROFILE" ] && [ ! -d "$REPO/.git" ]; then
  echo 'skip: no checkout-local .git/hooks directory to verify'
elif [ -L "$REPO/.git/hooks/pre-commit" ] && [ "$(readlink "$REPO/.git/hooks/pre-commit")" = "$REPO/setup/hooks/pre-commit" ]; then
  echo "ok: pre-commit hook installed (ours)"
elif [ -e "$REPO/.git/hooks/pre-commit" ]; then
  echo "warn: a pre-commit hook exists but is NOT this repo's guard hook"; notinstalled=1
else
  echo "warn: no pre-commit hook (run ./setup/install.sh)"; notinstalled=1
fi
if [ -f "$HOME/.config/agent-rules/private-patterns" ]; then
  echo "ok: private pattern file present"
else
  echo "warn: no ~/.config/agent-rules/private-patterns (guard runs generic checks only)"; notinstalled=1
fi

if [ -n "$PROFILE" ]; then
  if [ "$notinstalled" -ne 0 ]; then fail=1; fi
  if [ "$RECALL" = on ] && [ ! -f "$HOME/.recall/recall.py" ]; then
    echo 'FAIL: Recall was selected but its launcher was not seeded'; fail=1
  fi
  if [ "$fail" -ne 0 ]; then echo 'DOCTOR FOUND PROFILE ISSUES'; exit 1; fi
  echo 'DOCTOR OK (profile matches managed outputs)'
  exit 0
fi

echo "== recall (skipped if not set up) =="
# The public launcher gets a checksum check; private config/db never do.
launcher="$HOME/.recall/recall.py"
canonical_launcher="$REPO/tools/recall/launcher.py"
if [ -x "$launcher" ] && cmp -s "$launcher" "$canonical_launcher"; then
  echo "ok: recall launcher matches canonical launcher"
elif [ -e "$launcher" ]; then
  echo "warn: recall launcher/runtime differs; preserve it and run the documented migration gate"
  notinstalled=1
else
  echo "warn: recall launcher absent (run ./setup/install.sh)"
  notinstalled=1
fi
if [ -f "$REPO/tools/recall/recall.py" ]; then
  echo "ok: canonical recall engine present"
else
  echo "FAIL: canonical recall engine missing"; fail=1
fi
if [ -d "$HOME/.recall/.venv" ]; then echo "ok: recall venv present"
else echo "warn: no ~/.recall/.venv (see Setup in ~/.recall/README.md)"; notinstalled=1; fi
if [ -f "$HOME/.recall/config.json" ]; then echo "ok: ~/.recall/config.json present"
else echo "warn: no ~/.recall/config.json (copy config.example.json there)"; notinstalled=1; fi
# Resolve the configured db_path (default ~/.recall/memory.db) without echoing
# any other config value.
recall_db="$HOME/.recall/memory.db"
if [ -f "$HOME/.recall/config.json" ]; then
  cfg_db=$(python3 -c 'import json,os,sys;d=json.load(open(sys.argv[1]));p=d.get("db_path");print(os.path.expanduser(p) if p else "")' "$HOME/.recall/config.json" 2>/dev/null || true)
  [ -n "$cfg_db" ] && recall_db="$cfg_db"
fi
if [ -f "$recall_db" ]; then echo "ok: recall index built"
else echo "warn: recall index not built (run: python3 ~/.recall/recall.py index)"; notinstalled=1; fi

echo
if [ "$fail" -ne 0 ]; then
  echo "DOCTOR FOUND ISSUES"; exit 1
elif [ "$notinstalled" -ne 0 ]; then
  echo "DOCTOR OK (clone healthy; some install steps not done yet — see warnings above)"
else
  echo "DOCTOR OK (clone healthy and fully installed)"
fi
