#!/usr/bin/env bash
set -euo pipefail
repo=$(cd "$(dirname "$0")/.." && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
export HOME="$scratch/home" XDG_CONFIG_HOME="$scratch/xdg"
mkdir -p "$HOME/.pi/agent" "$HOME/.claude" "$HOME/.codex"
# Test from a separate checkout so the installer cannot modify real hooks or config.
mkdir "$scratch/repo"
(cd "$repo" && tar --exclude=.git -cf - .) | (cd "$scratch/repo" && tar -xf -)
cd "$scratch/repo"
git init -q
install() { bash setup/install.sh "$@"; }
doctor() { bash setup/doctor.sh "$@"; }
profile="$scratch/profile.conf"
printf '%s\n' 'version=1' 'herdr_launch=off' 'herdr_cleanup=on' 'needs_footer=needed' 'recall=off' > "$profile"
snapshot() { (cd "$scratch" && find home repo/.git -print | LC_ALL=C sort); }
before=$(snapshot)
if install --dryrun; then echo 'unknown option applied or accepted' >&2; exit 1; fi
[ "$before" = "$(snapshot)" ]
if install --configure </dev/null; then echo 'wizard accepted non-TTY' >&2; exit 1; fi
install --profile "$profile" --dry-run > "$scratch/preview"
[ "$before" = "$(snapshot)" ]
[ ! -e "$XDG_CONFIG_HOME" ]
grep -q 'Preview' "$scratch/preview"
install --profile "$profile" > "$scratch/install"
doctor --profile "$profile" > "$scratch/doctor"
pi="$HOME/.pi/agent/AGENTS.md"
codex="$HOME/.codex/AGENTS.md"
claude="$HOME/.claude/AGENTS.md"
gen=$(readlink "$pi")
[ -f "$gen" ] && [ ! -e "$HOME/.recall" ]
grep -qF "@$gen" "$claude"
grep -qF 'Clean up your Herdr children' "$pi"
grep -qF 'only when the user needs' "$codex"
if grep -qF 'Launch requested Herdr children' "$pi"; then exit 1; fi
printf '\nPrivate Codex instructions.\n\n' >> "$codex"
printf '\nPrivate Claude instructions.\n\n' >> "$claude"
cp "$claude" "$scratch/claude.before"
cp "$codex" "$scratch/codex.before"
install --profile "$profile" > "$scratch/replay"
cmp "$claude" "$scratch/claude.before"
cmp "$codex" "$scratch/codex.before"
printf 'drift\n' >> "$gen"
if doctor --profile "$profile"; then echo 'doctor missed drift' >&2; exit 1; fi
printf '%s\n' 'version=1' 'herdr_launch=on' 'herdr_cleanup=off' 'needs_footer=off' 'recall=off' > "$profile"
install --profile "$profile" > "$scratch/change"
grep -qF 'Launch requested Herdr children' "$pi"
if grep -qF 'Clean up your Herdr children' "$pi" || grep -qF 'End every report with' "$pi"; then exit 1; fi
grep -qF 'Private Codex instructions.' "$codex"
cmp "$claude" "$scratch/claude.before"
doctor --profile "$profile" > "$scratch/doctor"
printf 'oops=on\n' >> "$profile"
cp "$gen" "$scratch/gen.before"
if install --profile "$profile"; then echo 'invalid profile accepted' >&2; exit 1; fi
cmp "$gen" "$scratch/gen.before"
printf 'PASS: profile preview, fresh apply, repeat, update, drift, and invalid input\n'

# Exercise a legacy-to-profile migration, with private text around the Codex fence.
export HOME="$scratch/legacy" XDG_CONFIG_HOME="$scratch/legacy-xdg"
mkdir -p "$HOME/.claude" "$HOME/.codex" "$HOME/.pi/agent"
install > "$scratch/legacy-install"
printf 'version=1\nherdr_launch=off\nherdr_cleanup=off\nneeds_footer=always\nrecall=off\n' > "$profile"
claude="$HOME/.claude/AGENTS.md"
codex="$HOME/.codex/AGENTS.md"
printf '\nKeep Claude bytes without a final newline' >> "$claude"
{ printf 'Private prefix\n\n'; cat "$codex"; printf '\nPrivate suffix\n\n'; } > "$scratch/codex.surround"
cp "$scratch/codex.surround" "$codex"
cp "$claude" "$scratch/legacy-claude.before"
install --profile "$profile" > "$scratch/migrate"
gen=$(readlink "$HOME/.pi/agent/AGENTS.md")
grep -qF 'End every report with' "$gen"
grep -qF 'Private prefix' "$codex"
grep -qF 'Private suffix' "$codex"
[ "$(head -1 "$codex")" = 'Private prefix' ]
[ "$(tail -c 1 "$claude")" = e ]
[ -f "$HOME/.recall/recall.py" ] # off does not uninstall previously seeded files
if install; then echo 'implicit install would bypass an installed profile' >&2; exit 1; fi
doctor --profile "$profile" > "$scratch/migration-doctor"
printf 'PASS: legacy migration preserves private text and previously seeded Recall\n'

# A real conflict halts all profile writes, not just the affected link.
export HOME="$scratch/conflict" XDG_CONFIG_HOME="$scratch/conflict-xdg"
mkdir -p "$HOME/.pi/agent"
printf 'Private Pi rules\n' > "$HOME/.pi/agent/AGENTS.md"
if install --profile "$profile" > "$scratch/conflict-output"; then echo 'overwrite conflict was accepted' >&2; exit 1; fi
[ ! -e "$XDG_CONFIG_HOME" ]
[ ! -e "$HOME/.agents" ]
grep -Fxq 'Private Pi rules' "$HOME/.pi/agent/AGENTS.md"
printf 'PASS: conflicting local rules block apply without partial writes\n'

export HOME="$scratch/wizard" XDG_CONFIG_HOME="$scratch/wizard-xdg"
mkdir -p "$HOME/.pi/agent"
python3 - <<'PY'
import errno, os, pty, select, subprocess, time

def run_wizard(confirm):
    master, slave = pty.openpty()
    cmd = ['bash', 'setup/install.sh', '--configure']
    proc = subprocess.Popen(cmd, stdin=slave, stdout=slave, stderr=slave)
    os.close(slave)
    prompts = [b'Starting point:', b'Allow agents', b'Close only', b'Seed optional',
               b'NEEDS: footer', b'Apply and save']
    answers = [b'h', b'n', b'y', b'n', b'needed', confirm]
    data = b''
    end = time.monotonic() + 20
    try:
        for prompt, answer in zip(prompts, answers):
            while prompt not in data:
                if time.monotonic() > end or proc.poll() is not None:
                    raise AssertionError(data.decode(errors='replace'))
                if select.select([master], [], [], 0.1)[0]:
                    data += os.read(master, 8192)
            data = data.split(prompt, 1)[1]
            os.write(master, answer + b'\n')
        while proc.poll() is None and time.monotonic() < end:
            if select.select([master], [], [], 0.1)[0]:
                try:
                    data += os.read(master, 8192)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    break
        assert proc.wait(timeout=5) == 0, data.decode(errors='replace')
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        os.close(master)

run_wizard(b'n')
assert not os.path.exists(os.environ['XDG_CONFIG_HOME'])
run_wizard(b'y')
PY
saved="$XDG_CONFIG_HOME/agent-rules/profile.conf"
grep -Fxq 'herdr_cleanup=on' "$saved"
grep -Fxq 'herdr_launch=off' "$saved"
[ ! -e "$HOME/.claude" ]
doctor --profile "$saved" > "$scratch/wizard-doctor"
install --profile "$saved" > "$scratch/wizard-replay"
[ ! -e "$HOME/.claude" ]
printf 'PASS: interactive cancel/apply and saved profile replay on a headless-style home\n'
