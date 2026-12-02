#!/usr/bin/env python3
"""Print a Claude Code subagent transcript as it grows. Run by herdr_subagent.py."""
import base64
import json
import os
import sys
import time

LINGER_SECONDS = 15


def report(state: str, message: str = "") -> None:
    """Tell Herdr this terminal is a Claude agent (OSC 7501), so it shows the Claude icon and status."""
    pairs = [f"state={state}", "app=claude"]
    message = " ".join(message.split())[:200]
    if message:
        pairs.append("msg=" + base64.b64encode(message.encode()).decode())
    sys.stdout.write("\x1b]7501;" + ":".join(pairs) + "\x1b\\")


def show(entry: dict) -> None:
    msg = entry.get("message")
    if entry.get("type") not in ("user", "assistant") or not isinstance(msg, dict):
        return
    content = msg.get("content")
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content or []
    for block in blocks:
        kind = block.get("type")
        if kind == "text" and block.get("text", "").strip():
            print(f"[{msg.get('role')}] {block['text']}")
        elif kind == "tool_use":
            print(f"  -> {block.get('name')} {json.dumps(block.get('input'))[:200]}")
            tool_input = block.get("input") or {}
            detail = tool_input.get("description") or tool_input.get("command") or ""
            report("working", f"{block.get('name')}: {detail}")
        elif kind == "tool_result":
            print(f"  <- {str(block.get('content'))[:200]}")


def follow(path: str, done_marker: str) -> None:
    """Print transcript entries as they are written, until the stop hook creates done_marker."""
    while not os.path.exists(path):
        if os.path.exists(done_marker):
            return
        time.sleep(0.3)
    partial = ""
    with open(path) as transcript:
        while True:
            line = transcript.readline()
            if line:
                partial += line
                if partial.endswith("\n"):
                    try:
                        show(json.loads(partial))
                    except json.JSONDecodeError:
                        pass
                    partial = ""
                    sys.stdout.flush()
            elif os.path.exists(done_marker):
                return
            else:
                time.sleep(0.3)


def main() -> None:
    path, kind, done_marker = sys.argv[1], sys.argv[2], sys.argv[3]
    print(f"{kind} subagent (read-only view)\n{path}\n")
    report("working", "starting")
    sys.stdout.flush()
    follow(path, done_marker)
    report("done", "finished")
    print(f"\n[finished: closing in {LINGER_SECONDS}s]", flush=True)
    os.remove(done_marker)
    time.sleep(LINGER_SECONDS)

if __name__ == "__main__":
    main()
