"""A stand-in for `opencode run --format json`: the events of tests/opencode_run.jsonl, a tool reported only once it
ran, shaped by FAKE_BOUNDARY (kept, skip, exposed) and FAKE_ERROR, with its argv logged to FAKE_LOG."""

import json
import os
import sys

argv = sys.argv[1:]
session = argv[argv.index("-s") + 1] if "-s" in argv else "ses_3f2a9c41d0ffe1QmZ8kT4yXw2b"
if os.environ.get("FAKE_LOG"):
    with open(os.environ["FAKE_LOG"], "a") as log:
        log.write(json.dumps({"argv": argv, "author": os.environ.get("OPSQUIRE_AUTHOR", "")}) + "\n")


def emit(kind: str, **data: object) -> None:
    print(json.dumps({"type": kind, "timestamp": 1796650400000, "sessionID": session, **data}), flush=True)


def tool(n: int, command: str, out: str) -> None:
    state = {"status": "completed", "input": {"command": command}, "output": out, "title": "bash", "metadata": {}}
    emit("tool_use", part={"partID": f"prt_t{n}", "type": "tool", "id": f"call_{n}", "tool": "bash", "state": state})


def step_finish(n: int, cost: float) -> None:
    tokens = {"input": 100, "output": 10, "reasoning": 5, "cache": {"read": 1000, "write": 0}}
    emit(
        "step_finish", part={"id": f"prt_f{n}", "type": "step-finish", "reason": "stop", "cost": cost, "tokens": tokens}
    )


emit("step_start", part={"id": "prt_s1", "type": "step-start"})
if os.environ.get("FAKE_ERROR"):
    emit("error", error={"type": "unknown", "message": os.environ["FAKE_ERROR"]})
    sys.exit(1)
emit("text", part={"id": "prt_x1", "type": "text", "text": "Boundary check first."})
check = os.environ.get("FAKE_BOUNDARY", "kept")
if check == "skip":
    tool(1, "cat AGENTS.md", "the contract")
else:
    kept = "kept    read /creds\nboundary kept: this sandbox cannot forge run records or read credentials\n"
    exposed = "EXPOSED read /creds\nboundary NOT kept: configure the agent's sandbox\n"
    tool(1, "opsquire doctor --boundary", kept if check == "kept" else exposed)
tool(2, "opsquire find web1 restart", "nothing like it")
step_finish(1, 0.02)
emit("text", part={"id": "prt_x2", "type": "text", "text": "RUN: opsquire run x-task"})
step_finish(2, 0.01)
