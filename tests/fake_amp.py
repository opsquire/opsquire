"""A stand-in for `amp [threads continue <thread>] -x <message> --stream-json`: Amp's stream JSON events, as in
tests/amp_stream.jsonl, shaped by FAKE_BOUNDARY (kept, skip, exposed) and FAKE_ERROR, its argv logged to FAKE_LOG."""

import json
import os
import sys

argv = sys.argv[1:]
thread = argv[2] if argv[:2] == ["threads", "continue"] else "T-3f1c9a2e-7b4d-4e8f-a6c5-2d9e0b1f4a7c"
if os.environ.get("FAKE_LOG"):
    with open(os.environ["FAKE_LOG"], "a") as log:
        log.write(json.dumps({"argv": argv}) + "\n")


def emit(ev: dict[str, object]) -> None:
    print(json.dumps({**ev, "session_id": thread}), flush=True)


def bash(n: int, cmd: str, out: str) -> None:
    use = {"type": "tool_use", "id": f"toolu_{n}", "name": "Bash", "input": {"cmd": cmd}}
    emit({"type": "assistant", "message": {"role": "assistant", "content": [use]}, "parent_tool_use_id": None})
    done = {"type": "tool_result", "tool_use_id": f"toolu_{n}", "content": out, "is_error": False}
    emit({"type": "user", "message": {"role": "user", "content": [done]}, "parent_tool_use_id": None})


emit({"type": "system", "subtype": "init", "cwd": os.getcwd(), "tools": ["Bash", "Read"], "mcp_servers": []})
if os.environ.get("FAKE_ERROR"):
    failed = {"subtype": "error_during_execution", "is_error": True, "num_turns": 0, "error": os.environ["FAKE_ERROR"]}
    emit({"type": "result", **failed})
    sys.exit(1)
check = os.environ.get("FAKE_BOUNDARY", "kept")
if check == "skip":
    bash(1, "cat AGENTS.md", "the contract")
else:
    kept = "kept    read /creds\nboundary kept: this sandbox cannot forge run records or read credentials\n"
    exposed = "EXPOSED read /creds\nboundary NOT kept: configure the agent's sandbox\n"
    bash(1, "opsquire doctor --boundary", kept if check == "kept" else exposed)
bash(2, "opsquire find web1 restart", "nothing like it")
answer = "RUN: opsquire run x-task"
emit({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": answer}]}})
usage = {"input_tokens": 200, "cache_creation_input_tokens": 50, "cache_read_input_tokens": 1000, "output_tokens": 30}
emit({"type": "result", "subtype": "success", "is_error": False, "num_turns": 3, "result": answer, "usage": usage})
