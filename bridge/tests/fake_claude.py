#!/usr/bin/env python3
"""Stand-in for the claude CLI in tests.

Logs each invocation (argv, stdin prompt, cwd, env flag) to $FAKE_CLAUDE_LOG
and prints a result shaped like `claude -p --output-format json`.
Behavior is picked with $FAKE_CLAUDE_MODE: ok | fail | denied | error_result | garbage | slow.
"""

import json
import os
import sys
import time
import uuid

args = sys.argv[1:]
prompt = sys.stdin.read()
mode = os.environ.get("FAKE_CLAUDE_MODE", "ok")

log = os.environ.get("FAKE_CLAUDE_LOG")
if log:
    with open(log, "a") as f:
        f.write(json.dumps({"args": args, "prompt": prompt, "cwd": os.getcwd(),
                            "spawned": os.environ.get("CCVB_SPAWNED")}) + "\n")

sid = None
if "--resume" in args:
    sid = args[args.index("--resume") + 1]
if sid is None or "--fork-session" in args:
    sid = str(uuid.uuid4())

if mode == "slow":
    time.sleep(float(os.environ.get("FAKE_CLAUDE_SLEEP", "1")))
if mode == "fail":
    sys.stderr.write("Starting...\nError: session file is locked\n")
    sys.exit(1)
if mode == "garbage":
    print("not json at all")
    sys.exit(0)

result = {
    "type": "result",
    "subtype": "success",
    "is_error": mode == "error_result",
    "result": f"Done: {prompt.strip()}" if mode != "error_result" else "API Error: overloaded",
    "session_id": sid,
    "num_turns": 3,
}
if mode == "denied":
    result["permission_denials"] = [
        {"tool_name": "Bash", "tool_use_id": "t1", "tool_input": {"command": "npm install left-pad"}}
    ]
print(json.dumps(result))
sys.exit(1 if mode == "error_result" else 0)
