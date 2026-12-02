#!/usr/bin/env python3
"""Show Claude Code built-in subagents in Herdr as read-only viewer terminals.

SubagentStart opens a viewer terminal under this session's Herdr terminal;
SubagentStop tells it to finish. Does nothing outside Herdr (no HC_TERMINAL_ID).
"""
import json
import os
import re
import subprocess
import sys
import tempfile

HC = os.path.expanduser("~/.local/bin/hc")
VIEWER = os.path.join(os.path.dirname(os.path.realpath(__file__)), "subagent_viewer.py")


def hc(*args: str) -> str:
    done = subprocess.run([HC, *args], capture_output=True, text=True, timeout=10)
    return done.stdout


def done_marker(agent_id: str) -> str:
    return os.path.join(tempfile.gettempdir(), f"herdr-subagent-{agent_id}.done")


def start(payload: dict, parent: str, name: str) -> None:
    session_dir = os.path.splitext(payload["transcript_path"])[0]
    transcript = f"{session_dir}/subagents/agent-{payload['agent_id']}.jsonl"
    labels = json.loads(hc("get", parent) or "{}").get("labels", {})
    args = ["run", "--bg", "--no-notify", "--rm", "--name", name,
            "--parent", parent, "--cwd", payload["cwd"]]
    if "herdr.space" in labels:
        args += ["--label", f"herdr.space={labels['herdr.space']}"]
    kind = payload.get("agent_type") or "subagent"
    hc(*args, "python3", VIEWER, transcript, kind, done_marker(payload["agent_id"]))


def main() -> None:
    parent = os.environ.get("HC_TERMINAL_ID")
    if not parent or not os.path.exists(HC):
        return
    payload = json.load(sys.stdin)
    kind = re.sub(r"[^a-z0-9_-]", "-", (payload.get("agent_type") or "subagent").lower())
    name = f"{kind[:25]}-{payload['agent_id'][:6]}"
    if payload["hook_event_name"] == "SubagentStart":
        start(payload, parent, name)
    else:
        # The viewer sees this file, shows "done" for a few seconds, then exits.
        open(done_marker(payload["agent_id"]), "w").close()


if __name__ == "__main__":
    main()
