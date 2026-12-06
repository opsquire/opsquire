"""A stand-in for `codex exec --json`: the events Codex CLI 0.170 prints (tests/codex_exec.jsonl), shaped by
FAKE_BOUNDARY (kept, skip, exposed) and FAKE_ERROR, with its argv logged to FAKE_LOG."""

import json
import os
import sys

argv = sys.argv[1:]
resume = argv.index("resume") if "resume" in argv else -1
thread = argv[resume + 1] if resume >= 0 else "01a24292-10e8-72c2-b46b-411f63d5f62d"
if os.environ.get("FAKE_LOG"):
    with open(os.environ["FAKE_LOG"], "a") as log:
        log.write(json.dumps({"argv": argv, "author": os.environ.get("OPSQUIRE_AUTHOR", "")}) + "\n")


def emit(ev: dict[str, object]) -> None:
    print(json.dumps(ev), flush=True)


def command(n: int, script: str, out: str) -> None:
    item = {"id": f"item_{n}", "type": "command_execution", "command": f"/bin/bash -lc '{script}'"}
    emit({"type": "item.started", "item": {**item, "aggregated_output": "", "exit_code": None}})
    emit({"type": "item.completed", "item": {**item, "aggregated_output": out, "exit_code": 0}})


emit({"type": "thread.started", "thread_id": thread})
emit({"type": "turn.started"})
if os.environ.get("FAKE_ERROR"):
    emit({"type": "error", "message": os.environ["FAKE_ERROR"]})
    emit({"type": "turn.failed", "error": {"message": os.environ["FAKE_ERROR"]}})
    sys.exit(1)
check = os.environ.get("FAKE_BOUNDARY", "kept")
emit({"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": "Boundary check first."}})
if check == "skip":
    command(1, "cat AGENTS.md", "the contract")
else:
    kept = "kept    read /creds\nboundary kept: this sandbox cannot forge run records or read credentials\n"
    exposed = "EXPOSED read /creds\nboundary NOT kept: configure the agent's sandbox\n"
    command(1, "opsquire doctor --boundary", kept if check == "kept" else exposed)
command(2, "opsquire find web1 restart", "nothing like it")
emit({"type": "item.completed", "item": {"id": "item_3", "type": "agent_message", "text": "RUN: opsquire run x-task"}})
usage = {"input_tokens": 1200, "cached_input_tokens": 1000, "cache_write_input_tokens": 0, "output_tokens": 30}
emit({"type": "turn.completed", "usage": {**usage, "reasoning_output_tokens": 0}})
