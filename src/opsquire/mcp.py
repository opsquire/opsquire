"""`opsquire mcp` is a stdio MCP server for agents that speak MCP: one tool per command the contract lets an agent use,
and nothing else, so no tool starts a run, decides a task or writes a run record whatever the client allows. Each
call runs its command as its own process, under the author fixed when the server started, and returns what the
command printed (its --json output where it has one). Tool arguments are the command's own options, by name.
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import subprocess
import sys
from typing import Any, TextIO

from . import __version__
from .cli import parser

# tool: the command line it runs, and the options of that command it takes
TOOLS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "doctor_boundary": (("doctor", "--boundary"), ()),
    "find": (("find",), ("words", "limit", "eval")),
    "ls": (("ls",), ("area", "status", "kind")),
    "show": (("show",), ("task",)),
    "new": (
        ("new",),
        (
            "area",
            "name",
            "purpose",
            "lang",
            "general",
            "plan",
            "step",
            "changes_prod",
            "no_verify",
            "target",
            "lock",
            "lock_reason",
            "cred",
            "uses",
            "rollback",
            "link",
            "thread",
            "hold",
            "stage",
            "interpreter",
        ),
    ),
    "lint": (("lint",), ("task",)),
    "handover": (("handover",), ("task", "apply", "verify", "why", "changed", "again", "withdraw")),
    "wait": (("wait",), ("task", "since", "timeout")),
    "runs": (("runs",), ("task", "status", "area", "since", "limit")),
    "last": (("last",), ()),
    "log": (("log",), ("run", "events")),
    "piece_open": (("piece", "open"), ("target", "group", "request")),
    "piece_land": (("piece", "land"), ("target",)),
    "home": (("home",), ()),
    "contract": (("contract",), ()),
}
SCRIPT_ARGS = {"handover": "args"}


@functools.cache
def subcommands() -> argparse._SubParsersAction[argparse.ArgumentParser]:
    return next(a for a in parser()._actions if isinstance(a, argparse._SubParsersAction))


def options(name: str) -> list[argparse.Action]:
    argv, dests = TOOLS[name]
    return [a for a in subcommands().choices[argv[0]]._actions if a.dest in dests]


def has_json(name: str) -> bool:
    return any("--json" in a.option_strings for a in subcommands().choices[TOOLS[name][0][0]]._actions)


def is_list(a: argparse.Action) -> bool:
    return isinstance(a, argparse._AppendAction) or a.nargs in ("*", "+")


def schema(a: argparse.Action) -> dict[str, Any]:
    if isinstance(a, argparse._StoreTrueAction):
        out: dict[str, Any] = {"type": "boolean"}
    elif is_list(a):
        out = {"type": "array", "items": {"type": "string"}}
    else:
        out = {"type": "integer" if a.type is int else "number" if a.type is float else "string"}
    if a.choices:
        out["enum"] = list(a.choices)
    return out | ({"description": a.help} if a.help else {})


def tool(name: str) -> dict[str, Any]:
    argv, _ = TOOLS[name]
    sub = subcommands()
    helps = {c.dest: c.help for c in sub._choices_actions}
    flag = [a.help for a in sub.choices[argv[0]]._actions if set(a.option_strings) & set(argv[1:])]
    props = {a.dest: schema(a) for a in options(name)}
    if name in SCRIPT_ARGS:
        props[SCRIPT_ARGS[name]] = {
            "type": "array",
            "items": {"type": "string"},
            "description": "script arguments (after --)",
        }
    return {
        "name": name,
        "description": f"opsquire {' '.join(argv)}: {flag[0] if flag else helps[argv[0]]}",
        "inputSchema": {
            "type": "object",
            "properties": props,
            "required": [a.dest for a in options(name) if a.required],
            "additionalProperties": False,
        },
    }


def fits(a: argparse.Action, value: Any) -> bool:
    if isinstance(a, argparse._StoreTrueAction):
        return isinstance(value, bool)
    if is_list(a):
        return isinstance(value, list) and all(isinstance(v, str) for v in value)
    if isinstance(value, bool):
        return False
    kind = int if a.type is int else int | float if a.type is float else str
    return isinstance(value, kind) and (not a.choices or value in a.choices)


def command_line(name: str, args: dict[str, Any]) -> list[str]:
    """The opsquire command line a tool call runs; ValueError for arguments the tool does not take."""
    acts = options(name)
    unknown = sorted(set(args) - {a.dest for a in acts} - {SCRIPT_ARGS.get(name)})
    if unknown:
        raise ValueError(f"{name} takes no {', '.join(unknown)}")
    missing = [a.dest for a in acts if a.required and a.dest not in args]
    if missing:
        raise ValueError(f"{name} needs {', '.join(missing)}")
    out = list(TOOLS[name][0])
    for a in (a for a in acts if a.dest in args):
        value = args[a.dest]
        if not fits(a, value):
            raise ValueError(f"{name}: {a.dest} is not {schema(a)['type']}" + (f" in {a.choices}" if a.choices else ""))
        values = [str(v) for v in (value if isinstance(value, list) else [value])]
        if not a.option_strings:
            # a positional starting with - would be read as an option the tool does not offer
            if any(v.startswith("-") for v in values):
                raise ValueError(f"{name}: {a.dest} cannot start with -")
            out += values
        elif isinstance(value, bool):
            out += [a.option_strings[-1]] if value else []
        else:
            out += [f"{a.option_strings[-1]}={v}" for v in values]
    if has_json(name):
        out.append("--json")
    extra = SCRIPT_ARGS.get(name)
    if extra and extra in args:
        if not (isinstance(args[extra], list) and all(isinstance(v, str) for v in args[extra])):
            raise ValueError(f"{name}: {extra} is not an array of strings")
        out += ["--", *args[extra]]
    return out


def call(argv: list[str], author: str) -> dict[str, Any]:
    r = subprocess.run(
        [sys.executable, "-m", "opsquire", *argv],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env={**os.environ, "OPSQUIRE_AUTHOR": author},
    )
    texts = [t for t in (r.stdout, r.stderr) if t.strip()] + ([f"exit {r.returncode}"] if r.returncode else [])
    return {"content": [{"type": "text", "text": t} for t in texts], "isError": r.returncode != 0}


def serve(inp: TextIO = sys.stdin, out: TextIO = sys.stdout) -> None:
    """Newline-delimited JSON-RPC on stdin and stdout until stdin closes."""
    author, client = os.environ.get("OPSQUIRE_AUTHOR", ""), ""

    def reply(msg_id: Any, result: Any = None, error: dict[str, Any] | None = None) -> None:
        body = {"jsonrpc": "2.0", "id": msg_id, **({"error": error} if error else {"result": result})}
        out.write(json.dumps(body) + "\n")
        out.flush()

    for line in inp:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict) or msg.get("id") is None:
            continue
        method, msg_id = msg.get("method"), msg["id"]
        params: dict[str, Any] = p if isinstance(p := msg.get("params"), dict) else {}
        if method == "initialize":
            info = params.get("clientInfo")
            client = str(info.get("name") or "") if isinstance(info, dict) else ""
            reply(
                msg_id,
                {
                    "protocolVersion": params.get("protocolVersion", "2025-06-18"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "opsquire", "version": __version__},
                },
            )
        elif method == "ping":
            reply(msg_id, {})
        elif method == "tools/list":
            reply(msg_id, {"tools": [tool(name) for name in TOOLS]})
        elif method == "tools/call":
            name, args = params.get("name"), params.get("arguments") or {}
            if not isinstance(name, str) or name not in TOOLS:
                reply(msg_id, error={"code": -32602, "message": f"no tool {name}; the tools are {', '.join(TOOLS)}"})
                continue
            try:
                if not isinstance(args, dict):
                    raise ValueError(f"{name}: arguments must be an object")
                reply(msg_id, call(command_line(name, args), author or f"mcp {client}".strip()))
            except ValueError as e:
                reply(msg_id, error={"code": -32602, "message": str(e)})
            except OSError as e:
                reply(msg_id, error={"code": -32603, "message": f"opsquire could not run {name}: {e}"})
        else:
            reply(msg_id, error={"code": -32601, "message": f"unknown method {method}"})
