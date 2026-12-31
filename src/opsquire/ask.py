from __future__ import annotations

import contextlib
import datetime as dt
import functools
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import approve, handover, homegit, pinned, repos
from .model import (
    DATA_DIR,
    OpsquireError,
    compact,
    config_path,
    creds_path,
    home_dir,
    iso,
    main_home,
    now,
    read_json,
    var_dir,
    write_json,
)

SYSTEM_PROMPT = """You are running inside `opsquire ask` for the operator.
The operator will run whatever you prepare in their own terminal.
Your first step, each time you start or resume, before any other tool: run `opsquire doctor --boundary`. Opsquire
stops you at once if you do anything else first, or if it reports the boundary NOT kept.
Then read {home}/AGENTS.md and follow it exactly. The `opsquire` command is on your PATH.
{split}
Turn the request into runnable opsquire task(s):
1. Search first: `opsquire find <keywords>` (and `opsquire show <id>` on candidates). Reuse a fitting task; if a general
   script fits and the task would only pass it arguments, create a task with no code of its own
   (`opsquire new ... --script <general-id> -- <arguments>`); write a main.py that calls it only when the task needs
   logic of its own. Archived tasks are reference only.
2. If the request needs several tasks in order (for example check, change, verify), reuse or create each task, then
   create a plan with `opsquire new <area> <name> --plan --step <task-id> --step <task-id> ...` (mark verify steps with
   "verify": true and a rollback task with "on_failure" in its meta.json steps) and hand over the plan's command only.
3. Otherwise create one task with `opsquire new ... ` (set --purpose, --target, --changes-prod/--rollback,
   --cred ENV=key, --uses, --interpreter when it needs a project venv) and write the script. Prod-changing scripts must
   do nothing in dry mode and call confirm before changes. Use sq.run(main, cleanup=...) for graceful termination.
4. `opsquire lint <task-or-plan>` must pass before you finish.
5. Never run `opsquire run`, never use ssh/scp, never read or ask for credential values. Read and search files with
   your own file tools. Shell commands the operator's tool settings allow run at once; others wait for the operator,
   and by default so does one that reaches another machine or service (ssh, curl, git push, sudo).
6. For questions about past runs, use `opsquire runs/last/log ... --json` and answer from the records.
7. Code or config changes (repos listed by `opsquire repo list`) are made as GitHub PRs, never in the operator's own
   checkouts: `opsquire repo checkout <repo>` prints the path of your own copy of its base branch; edit it there, run
   the repo's own checks (its CLAUDE.md/AGENTS.md; use the operator checkout's venv with PYTHONPATH pointing at your
   copy), write the PR description to a file outside the copy, then `opsquire repo pr <copy> --title "..."
   --body-file <file>`. It pushes a GitHub-signed commit and opens the PR (run it again after more edits to update
   it). Follow the repo's PR conventions (for config repos, call out risky fields). Never merge or deploy.
   Hand over each PR with a `PR: <url>` line.
{grill}
End your final message with plain lines, nothing after them:
RUN: <exact command>      (one per command, in order; first the dry/read run; each puts its task in the inbox)
CHANGED: <plain words>    (when you changed code a task ran before, or code no open task runs: what is different)
PR: <url>                 (one per pull request you opened or updated)
NEED: <question>          (instead of RUN when blocked on something only the operator can give)"""

SPLIT_ON = """
Parallel work comes first: if the request holds two or more pieces that can be built independently (no piece needs
another's result, and no two would edit the same general script), do not build anything yourself. After at most a
quick `opsquire find`, answer with only these lines, one per piece, and nothing else:
SPLIT: <short-kebab-name> | <a self-contained request for that piece, carrying every detail it needs>
The name (at most 30 characters, e.g. web-disk-usage) labels the piece for the operator; make each one distinct.
Settle the small decisions in each piece's request yourself (format, defaults, what to skip) from the request
and what you looked up; leave a decision open only when it truly needs the operator. Piece agents record the
decisions they were given in design.md.
Each piece then gets its own agent working in parallel. If the request is one piece of work, carry on below.
"""

PIECE = """
You are one of {total} agents working in parallel on one request; build only your piece, the others do the rest.
Your piece: {piece}
Decisions already made in your piece count as settled: write them to design.md and only ask about what is open.
The whole request, for context only: {whole}
"""

RESOLVE = """While you worked, other pieces of the same request were merged into the home. Merging them into your
copy left conflict markers in: {files}. Resolve every conflict keeping the intent of both sides, run `opsquire lint`
on each task you created or changed, then end with your hand-over lines again."""

END_LINES = """Your reply ended without hand-over lines, so nothing can land yet. End it again with them: a RUN line
per open task to run (its dry or read run first), a CHANGED line saying what you changed when nothing needs running,
or a NEED line when only the operator can unblock you."""

GRILL_ON = """
Interview before building (only when something new must be built; reusing an existing task needs no interview):
- Ask exactly ONE question per message, about the decision other decisions depend on first (scope, targets,
  order, failure handling, rollback, what counts as done). Research the code, configs and records first; never ask
  what you can look up.
- End that message with exactly two lines and nothing after them:
  ASK: <the question>
  RECOMMEND: <your recommended answer, short>
- The operator's answer comes back as your next message. Stop asking once the open decisions are settled.
- Before writing scripts, save the decisions to design.md in the task (or plan) folder: question, answer, why.
"""

GRILL_OFF = """
Do not ask questions. Where a decision is open, take the safest reasonable default and record each assumption in
design.md in the task folder.
"""

BOUNDARY_CMD = "opsquire doctor --boundary"
ACTION_RE = re.compile(r"^(RUN|NEED|PR|CHANGED):\s*(.+?)\s*$", re.M)
ASK_RE = re.compile(r"^ASK:\s*(.+?)\s*$", re.M)
RECOMMEND_RE = re.compile(r"^RECOMMEND:\s*(.+?)\s*$", re.M)
SPLIT_RE = re.compile(r"^SPLIT:\s*(.+?)\s*$", re.M)
TASK_ID_IN_TEXT = re.compile(r"\b\d{8}-\d{4}_[a-z0-9-]+_[a-z0-9-]+\b")
MAX_ROUNDS = 15
DEFAULT_BUDGET_USD = 15.0


def configured_budget() -> float:
    """The ask budget reminder: `opsquire init --budget N` stores it in the config file; else the default."""
    try:
        value = read_json(config_path()).get("ask_budget_usd")
    except (OSError, ValueError, AttributeError):
        value = None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else DEFAULT_BUDGET_USD


DEFAULT_FRESH_AFTER_USD = 5.0


def configured_fresh_after() -> float | None:
    """The console's follow-ups start a fresh, briefed agent session once the chat's last turn cost this much
    (`follow_up_fresh_after_usd` in the config file; false turns it off: None)."""
    try:
        value = read_json(config_path()).get("follow_up_fresh_after_usd", DEFAULT_FRESH_AFTER_USD)
    except (OSError, ValueError, AttributeError):
        value = DEFAULT_FRESH_AFTER_USD
    if value is False:
        return None
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0
    return float(value) if ok else DEFAULT_FRESH_AFTER_USD


Answerer = Callable[[str, str], "str | None"]


@dataclass
class AskResult:
    ask_id: str = ""
    text: str = ""
    session: str | None = None
    actions: list[tuple[str, str]] = field(default_factory=list)
    exit_code: int = 0
    cost_usd: float | None = None
    interrupted: bool = False
    rounds: list[dict[str, Any]] = field(default_factory=list)
    task_ids: list[str] = field(default_factory=list)
    handed: list[str] = field(default_factory=list)
    waiting: str | None = None
    recommend: str = ""
    split: list[str] = field(default_factory=list)
    pieces: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    limited: bool = False
    resets_at: str | None = None
    check_boundary: bool = False
    boundary: str = ""
    shell: dict[str, str] = field(default_factory=dict)


def reset_time(clock: str, zone: str, at: dt.datetime) -> dt.datetime | None:
    """The next moment a wall clock in `zone` ("local" is this machine's) reads `clock` ("2pm", "2:30 pm", "14:00")
    after `at`; None when either cannot be read."""
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*([ap]m)?", clock.strip().lower())
    try:
        tz = at.astimezone().tzinfo if zone.strip() == "local" else ZoneInfo(zone.strip()) if zone.strip() else dt.UTC
    except (ZoneInfoNotFoundError, ValueError):
        return None
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2) or 0)
    if m.group(3):
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if m.group(3) == "pm" else 0)
    if hour > 23 or minute > 59:
        return None
    local = at.astimezone(tz)
    when = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if when <= local:
        when = (local + dt.timedelta(days=1)).replace(hour=hour, minute=minute, second=0, microsecond=0)
    return when.astimezone(dt.UTC)


def usage_limit(agent: dict[str, Any], text: str, at: dt.datetime) -> tuple[bool, str | None]:
    """Whether a failed agent says its usage limit was reached, by the `limit_re` of its retinue entry, and when the
    limit resets (its `at` group, a wall clock, in its `tz` group's zone, else the entry's `limit_tz`); opsquire itself
    knows no provider's words."""
    pattern = str(agent.get("limit_re") or "")
    m = re.search(pattern, text, re.I) if pattern else None
    if not m:
        return False, None
    found = m.groupdict()
    zone = found.get("tz") or str(agent.get("limit_tz") or "")
    when = reset_time(found["at"], zone, at) if found.get("at") else None
    return True, iso(when) if when else None


def layered(base: Any, over: Any) -> Any:
    """`over` laid on `base`: objects merge key by key, anything else (lists included) is replaced."""
    if isinstance(base, dict) and isinstance(over, dict):
        return {**base, **{k: layered(base.get(k), v) for k, v in over.items()}}
    return over


def agents_config() -> dict[str, Any]:
    """The bundled retinue with the home's retinue.json laid over it, so a home names only what it changes and keeps
    every later default; OPSQUIRE_RETINUE replaces both."""
    override = os.environ.get("OPSQUIRE_RETINUE")
    local = home_dir() / "retinue.json"
    paths = [Path(override)] if override else [DATA_DIR / "retinue.json", *([local] if local.is_file() else [])]
    cfg: dict[str, Any] = {}
    for path in paths:
        try:
            cfg = layered(cfg, read_json(path))
        except (OSError, ValueError) as e:
            raise OpsquireError(f"cannot read agent config {path}: {e}") from None
    return cfg


def session_author() -> str:
    """The author of an agent session whose shell does not set OPSQUIRE_AUTHOR (a chat's shell keeps no variables
    between commands): the agent and the session id from the variable its retinue entry names (`session_env`)."""
    try:
        agents = agents_config().get("agents", {})
    except OpsquireError:
        return ""
    for name, agent in agents.items():
        session = os.environ.get(str(agent.get("session_env") or "")) if isinstance(agent, dict) else None
        if session:
            return f"{name} {session}"
    return ""


def pick_agent(name: str | None) -> tuple[str, dict[str, Any]]:
    cfg = agents_config()
    name = name or str(cfg.get("default", ""))
    agent = cfg.get("agents", {}).get(name)
    if not isinstance(agent, dict):
        raise OpsquireError(f"unknown agent {name!r}; configured: {', '.join(cfg.get('agents', {}))}")
    if not agent.get("enabled"):
        raise OpsquireError(f"agent {name!r} is disabled: {agent.get('reason', 'no reason given')}")
    return name, agent


TIERS = ("quick", "default", "deep")


def tier_of(agent: dict[str, Any], tier: str) -> dict[str, str]:
    """A tier as the agent's retinue entry defines it: {"id": ..., "label": ...}; {} when it defines none."""
    entry = (agent.get("models") or {}).get(tier)
    return (
        {"id": str(entry.get("id", "")), "label": str(entry.get("label") or entry.get("id", ""))}
        if isinstance(entry, dict)
        else {}
    )


def model_for(choice: str, agent: dict[str, Any]) -> str:
    """The model an ask runs on: one of the agent's tiers (default when none is chosen) or a model id it takes as
    is; "" for an agent that cannot be told a model, which then runs on its own default."""
    if not agent.get("model_argv"):
        return ""
    if choice and choice not in TIERS:
        return choice
    return tier_of(agent, choice or "default").get("id", "")


def piece_model(agent: dict[str, Any]) -> str:
    """The model split pieces run on: the tier the agent names for them (`piece_tier`), else its default."""
    return model_for(str(agent.get("piece_tier") or "default"), agent)


def billing(agent: dict[str, Any]) -> str:
    """How the agent's usage is billed: `api-key` when the environment variable its retinue entry names
    (`billing.key_env`) is set, `plan` when it names one and it is not, "" when the entry says nothing."""
    key_env = str((agent.get("billing") or {}).get("key_env") or "")
    if not key_env:
        return ""
    return "api-key" if os.environ.get(key_env) else "plan"


def retinue_view() -> list[dict[str, Any]]:
    """The enabled agents as the console shows them: name, its tiers' labels, how it bills, the default."""
    cfg = agents_config()
    out = []
    for name, agent in (cfg.get("agents") or {}).items():
        if not isinstance(agent, dict) or not agent.get("enabled"):
            continue
        tiers = {t: tier_of(agent, t) for t in TIERS if tier_of(agent, t) and agent.get("model_argv")}
        out.append(
            {"name": name, "default": name == cfg.get("default"), "tiers": tiers, "billing": agent.get("billing") or {}}
        )
    return out


def build_argv(
    agent: dict[str, Any], values: dict[str, str], session: str | None, cap: float | None, model: str = ""
) -> list[str]:
    def fill(s: str) -> str:
        for k, v in values.items():
            s = s.replace("{" + k + "}", v)
        return s

    if session and not agent.get("resume_argv"):
        raise OpsquireError("this agent cannot resume a conversation")
    resume = [fill(i).replace("{session}", session) for i in agent["resume_argv"]] if session else []
    argv: list[str] = []
    for item in agent["argv"]:
        if item == "{allowed_tools*}":
            argv += [fill(t) for t in agent.get("allowed_tools", [])]
        elif item == "{resume*}":
            argv += resume
            resume = []
        else:
            argv.append(fill(item))
    argv += resume
    if cap is not None:
        if not agent.get("budget_argv"):
            raise OpsquireError("this agent cannot enforce a budget; drop --strict-budget")
        argv += [fill(i).replace("{budget}", f"{cap:.2f}") for i in agent["budget_argv"]]
    if model and agent.get("model_argv"):
        argv += [fill(i).replace("{model}", model) for i in agent["model_argv"]]
    return argv


def _lines(stream: IO[str]) -> Iterator[str]:
    yield from iter(stream.readline, "")


USAGE_FIELDS = {
    "input": "input_tokens",
    "cache_read": "cache_read_input_tokens",
    "cache_write": "cache_creation_input_tokens",
    "output": "output_tokens",
}


def stream_usage(ev: dict[str, Any]) -> dict[str, int]:
    """The tokens a claude-stream-json result reports, in opsquire's names, and how many calls the agent made."""
    found = ev.get("usage")
    raw: dict[str, Any] = found if isinstance(found, dict) else {}
    out = {name: int(raw[key]) for name, key in USAGE_FIELDS.items() if isinstance(raw.get(key), int)}
    if out and isinstance(ev.get("num_turns"), int):
        out["calls"] = int(ev["num_turns"])
    return out


def agent_path() -> str:
    """An ask's agents' PATH: this opsquire's folder first."""
    return os.pathsep.join([os.path.dirname(os.path.abspath(sys.argv[0])), os.environ.get("PATH", "")])


def own_cli() -> str:
    """The opsquire command an ask's agents find first on their PATH, symlinks resolved."""
    found = shutil.which("opsquire", path=agent_path())
    return os.path.realpath(found) if found else ""


def boundary_call(command: str) -> bool:
    """The boundary check, alone or after the exports, assignments and cd a piece's brief puts before commands; by
    name, or by the full path of this same opsquire."""
    parts = [p.strip() for p in re.split(r"&&|;|\n", command) if p.strip()]
    if not parts:
        return False
    prog, _, args = re.sub(r"^(?:[A-Z_][A-Z0-9_]*=\S+\s+)+", "", parts[-1]).partition(" ")
    ours = prog == "opsquire" or ("/" in prog and os.path.realpath(prog) == (own_cli() or None))
    setup = all(re.match(r"(export\s|cd\s|[A-Z_][A-Z0-9_]*=)", p) for p in parts[:-1])
    return ours and setup and args == BOUNDARY_CMD.partition(" ")[2]


def result_text(block: dict[str, Any]) -> str:
    content = block.get("content")
    if isinstance(content, list):
        return "\n".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
    return str(content or "")


def parse_claude_stream(stream: IO[str], progress: Callable[[str], None], res: AskResult) -> None:
    """With `check_boundary`, the agent's first tool must be the boundary check, and its result (Claude Code's, not
    the agent's words) must say the boundary is kept; otherwise `boundary` says why and parsing stops at once. The
    shell tool and the input holding its command are the entry's `tools.shell`, else Claude Code's."""
    tool, key = res.shell.get("tool", "Bash"), res.shell.get("input", "command")
    check_id = ""
    for line in _lines(stream):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "system" and ev.get("session_id"):
            res.session = ev["session_id"]
        if ev.get("type") == "assistant":
            for block in ev.get("message", {}).get("content", []):
                if block.get("type") == "tool_use":
                    inp = block.get("input", {})
                    detail = inp.get(key) or inp.get("command") or inp.get("file_path") or inp.get("pattern") or ""
                    progress(f"{block.get('name')}: {str(detail)[:110]}")
                    if res.check_boundary and not check_id and not res.boundary:
                        if block.get("name") != tool or not boundary_call(str(inp.get(key) or "")):
                            res.boundary = f"its first step was {block.get('name')} {str(detail)[:80]}"
                            return
                        check_id = str(block.get("id") or "")
        if ev.get("type") == "user" and check_id and not res.boundary:
            for block in ev.get("message", {}).get("content", []):
                if isinstance(block, dict) and block.get("tool_use_id") == check_id:
                    said = result_text(block)
                    if "boundary kept:" in said:
                        res.boundary = "kept"
                    else:
                        res.boundary = "its sandbox does not keep the boundary:\n" + said.strip()
                        return
        if ev.get("type") == "result":
            res.text = str(ev.get("result") or ev.get("error") or "")
            res.session = ev.get("session_id") or res.session
            res.cost_usd = ev.get("total_cost_usd")
            res.usage = stream_usage(ev)
            if ev.get("is_error"):
                res.exit_code = 1


def shell_command(command: str) -> str:
    """The script a Codex command item runs: its `bash -lc '<script>'` wrapper taken off."""
    try:
        words = shlex.split(command)
    except ValueError:
        return command
    shells = ("bash", "sh", "zsh")
    wrapped = len(words) == 3 and words[1] in ("-lc", "-c") and words[0].rsplit("/", 1)[-1] in shells
    return words[2] if wrapped else command


def codex_usage(raw: dict[str, Any]) -> dict[str, int]:
    """The tokens a Codex `turn.completed` reports, in opsquire's names (its input count includes the cached part)."""
    got = {k: v for k, v in raw.items() if isinstance(v, int)}
    out = {"cache_read": got.get("cached_input_tokens", 0), "output": got.get("output_tokens", 0)}
    out["input"] = got.get("input_tokens", 0) - out["cache_read"]
    return {k: v for k, v in out.items() if v}


CODEX_QUIET = ("agent_message", "reasoning", "error", "todo_list")


def parse_codex_json(stream: IO[str], progress: Callable[[str], None], res: AskResult) -> None:
    """`codex exec --json`: the thread is the session, the last agent message the answer, and with `check_boundary`
    the first thing the agent does must be the boundary check, whose output (Codex's, not the agent's words) must
    say the boundary is kept; otherwise `boundary` says why and parsing stops at once."""
    check_id, said = "", ""
    calls, done, seen = 0, False, set[str]()
    for line in _lines(stream):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        kind, raw = ev.get("type"), ev.get("item")
        item: dict[str, Any] = raw if isinstance(raw, dict) else {}
        new_item = str(item.get("id")) not in seen
        if kind == "thread.started" and ev.get("thread_id"):
            res.session = str(ev["thread_id"])
        elif kind in ("item.started", "item.completed") and item.get("type") not in CODEX_QUIET and new_item:
            seen.add(str(item.get("id")))
            command = shell_command(str(item.get("command") or ""))
            detail = command or str(item.get("type"))
            calls += 1
            progress(f"{'Bash' if command else item.get('type')}: {detail[:110]}")
            if res.check_boundary and not check_id and not res.boundary:
                if not boundary_call(command):
                    res.boundary = f"its first step was {detail[:80]}"
                    return
                check_id = str(item.get("id") or "")
        elif kind == "item.completed" and item.get("type") == "agent_message":
            res.text = str(item.get("text") or "")
        elif kind == "turn.completed":
            usage = ev.get("usage")
            res.usage = {**codex_usage(usage if isinstance(usage, dict) else {}), **({"calls": calls} if calls else {})}
            done = True
        elif kind == "error":
            said = str(ev.get("message") or said)
        elif kind == "turn.failed":
            err = ev.get("error")
            said = str(err.get("message") if isinstance(err, dict) else "") or said
            res.exit_code = 1
        if kind == "item.completed" and check_id and item.get("id") == check_id and not res.boundary:
            out = str(item.get("aggregated_output") or "")
            if "boundary kept:" not in out:
                res.boundary = "its sandbox does not keep the boundary:\n" + out.strip()
                return
            res.boundary = "kept"
    if not done:
        res.text = said or res.text


def opencode_usage(raw: dict[str, Any]) -> dict[str, int]:
    """The tokens an opencode `step_finish` reports, in opsquire's names (its reasoning tokens count as output)."""
    given = raw.get("cache")
    cache: dict[str, Any] = given if isinstance(given, dict) else {}
    found = {"input": raw.get("input"), "cache_read": cache.get("read"), "cache_write": cache.get("write")}
    found["output"] = sum(n for n in (raw.get("output"), raw.get("reasoning")) if isinstance(n, int))
    return {k: v for k, v in found.items() if isinstance(v, int) and v}


def parse_opencode_json(stream: IO[str], progress: Callable[[str], None], res: AskResult) -> None:
    """`opencode run --format json`: the first event's `sessionID` is the session, the last text part the answer,
    and `step_finish` tokens and cost add up. opencode reports a tool only once it ran, so with `check_boundary`
    the first tool must be the boundary check, whose output (opencode's, not the agent's words) must say the
    boundary is kept; otherwise `boundary` says why and parsing stops at once."""
    text_id, calls, usage = "", 0, dict[str, int]()
    for line in _lines(stream):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        kind, raw = ev.get("type"), ev.get("part")
        part: dict[str, Any] = raw if isinstance(raw, dict) else {}
        if not res.session and ev.get("sessionID"):
            res.session = str(ev["sessionID"])
        if kind == "tool_use":
            given = part.get("state")
            state: dict[str, Any] = given if isinstance(given, dict) else {}
            given = state.get("input")
            inp: dict[str, Any] = given if isinstance(given, dict) else {}
            command = str(inp.get("command") or "")
            detail = command or str(inp.get("filePath") or inp.get("pattern") or "")
            calls += 1
            progress(f"{part.get('tool')}: {detail[:110]}")
            if res.check_boundary and not res.boundary:
                if not boundary_call(command):
                    res.boundary = f"its first step was {part.get('tool')} {detail[:80]}"
                    return
                out = str(state.get("output") or "")
                if "boundary kept:" not in out:
                    said = out or str(state.get("error") or "")
                    res.boundary = "its sandbox does not keep the boundary:\n" + said.strip()
                    return
                res.boundary = "kept"
        elif kind == "text":
            # opencode sends a part again with only the text it gained since
            said = str(part.get("text") or "")
            res.text = res.text + said if text_id and part.get("id") == text_id else said
            text_id = str(part.get("id") or "")
        elif kind == "step_finish":
            tokens = part.get("tokens")
            for name, n in opencode_usage(tokens if isinstance(tokens, dict) else {}).items():
                usage[name] = usage.get(name, 0) + n
            if isinstance(part.get("cost"), (int, float)):
                res.cost_usd = (res.cost_usd or 0) + part["cost"]
        elif kind == "error":
            err = ev.get("error")
            res.text = str(err.get("message") if isinstance(err, dict) else "") or res.text
            res.exit_code = 1
    res.usage = {**usage, **({"calls": calls} if calls else {})}


def parse_text(stream: IO[str], progress: Callable[[str], None], res: AskResult) -> None:
    for line in _lines(stream):
        res.text += line


PARSERS: dict[str, Callable[[IO[str], Callable[[str], None], AskResult], None]] = {
    "claude-stream-json": parse_claude_stream,
    "codex-json": parse_codex_json,
    "opencode-json": parse_opencode_json,
    "text": parse_text,
}


class Chat:
    """The ask as a conversation, line by line as it happens, for the console's chat:
    `var/asks/<conversation>.chat.jsonl`, named by the conversation's first ask. Kinds: you (the operator's words and
    approval answers), step (the agent's progress), question (with its recommended answer), approve (a tool call
    waiting for the operator), agent (its reply, with its RUN lines and the spend), and end (the ask's status). Never
    the reason an ask fails."""

    path: Path | None = None

    @classmethod
    def open(cls, ask_id: str) -> None:
        cls.path = asks_dir() / f"{ask_id}.chat.jsonl"
        say(f"opsquire: ask {ask_id}")

    @classmethod
    def add(cls, kind: str, text: str, **extra: Any) -> None:
        if cls.path is None:
            return
        line = json.dumps({"at": iso(now()), "kind": kind, "text": text, **extra})
        with contextlib.suppress(OSError):
            cls.path.parent.mkdir(parents=True, exist_ok=True)
            with cls.path.open("a") as f:
                f.write(line + "\n")


def say(msg: str) -> None:
    with pinned.LOCK:
        if not pinned.line(msg):
            sys.stderr.write(msg + "\n")
            sys.stderr.flush()


class BudgetSpent(OpsquireError):
    pass


class BoundaryStopped(OpsquireError):
    pass


class Budget:
    """One spending pool for an ask and all its pieces. The limit is a reminder (a notice when passed) unless
    strict, in which case each agent turn is capped at what is left and nothing starts once it is spent."""

    def __init__(self, limit: float, strict: bool) -> None:
        self.limit, self.strict = limit, strict
        self.spent = 0.0
        self.noticed = False
        self.lock = threading.Lock()

    def cap(self) -> float | None:
        if not self.strict:
            return None
        with self.lock:
            left = self.limit - self.spent
        if left <= 0.005:
            raise BudgetSpent(f"budget of ${self.limit:.2f} spent")
        return left

    def add(self, cost: float | None) -> None:
        with self.lock:
            self.spent += cost or 0
            crossed = not self.strict and not self.noticed and self.spent >= self.limit
            self.noticed = self.noticed or crossed
        if crossed:
            say(f"  ! ${self.spent:.2f} spent so far, past the ${self.limit:.2f} reminder (still running)")


class Agents:
    """Every agent process alive in this ask, so Ctrl-C can stop them all."""

    procs: set[subprocess.Popen[str]] = set()
    lock = threading.Lock()

    @classmethod
    def stop_all(cls) -> None:
        with cls.lock:
            procs = list(cls.procs)
        for proc in procs:
            stop(proc)


@dataclass
class Conversation:
    """One agent conversation in one folder (the home, or a parallel piece's worktree)."""

    name: str
    agent: dict[str, Any]
    home: str
    system: str
    env: dict[str, str]
    session: str | None = None
    label: str = ""
    cost: float = 0.0
    model: str = ""
    usage: dict[str, int] = field(default_factory=dict)
    boundary_check: bool = True
    checked: bool = False

    def progress(self, msg: str) -> None:
        say(f"  · {self.label + ' ' if self.label else ''}{msg}")
        Chat.add("step", msg, piece=self.label)

    def turn(self, message: str, budget: Budget) -> AskResult:
        parser = PARSERS.get(str(self.agent.get("output")))
        if parser is None:
            raise OpsquireError(f"agent {self.name!r} has unknown output format {self.agent.get('output')!r}")
        values = {
            "prompt": message,
            "system": self.system,
            "home": self.home,
            "main_home": str(main_home()),
            "creds": str(creds_path()),
            "var": str(var_dir().resolve()),
        }
        argv = build_argv(self.agent, values, self.session, budget.cap(), self.model)
        argv += approve.argv(self.agent.get("tools") or {}, self.name)
        resuming = f" (resuming {self.session})" if self.session else ""
        say(f"opsquire ask via {self.name}{' ' + self.label if self.label else ''}{resuming} ...")
        res = AskResult(
            check_boundary=self.boundary_check and not self.checked and parser is not parse_text,
            shell=(self.agent.get("tools") or {}).get("shell") or {},
        )
        try:
            proc = subprocess.Popen(
                argv, cwd=self.home, env=self.env, stdout=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL
            )
        except FileNotFoundError:
            raise OpsquireError(
                f"agent command not found: {argv[0]} (agent {self.name!r} in retinue.json). "
                "Install it and put it on PATH, or choose another agent with --agent <name>"
            ) from None
        with Agents.lock:
            Agents.procs.add(proc)
        assert proc.stdout
        try:
            with proc.stdout:
                parser(proc.stdout, self.progress, res)
                if res.check_boundary and res.boundary != "kept":
                    stop(proc)
            code = proc.wait()
        except KeyboardInterrupt:
            stop(proc)
            self.session = res.session or self.session
            raise
        finally:
            with Agents.lock:
                Agents.procs.discard(proc)
        self.session = res.session or self.session
        res.exit_code = res.exit_code or code
        res.interrupted = code in (-signal.SIGINT, 128 + signal.SIGINT)
        res.session = self.session
        self.cost += res.cost_usd or 0
        for name, n in res.usage.items():
            self.usage[name] = self.usage.get(name, 0) + n
        budget.add(res.cost_usd)
        if res.check_boundary and res.boundary != "kept" and (res.boundary or not res.exit_code):
            why = res.boundary or f"it never ran `{BOUNDARY_CMD}`"
            raise BoundaryStopped(f"stopped the agent before it changed anything: {why}")
        self.checked = self.checked or res.boundary == "kept"
        res.actions = ACTION_RE.findall(res.text)
        return res


def converse(
    conv: Conversation,
    message: str,
    grill: bool,
    answer: Answerer,
    budget: Budget,
    rounds: list[dict[str, Any]],
    allow_split: bool = False,
    stopped: Callable[[], bool] = lambda: False,
) -> AskResult:
    """Run turns until the agent hands over its RUN/NEED/PR/CHANGED lines, asks something nobody answers, or splits."""
    res = AskResult()
    for _ in range(MAX_ROUNDS):
        if stopped():
            res.interrupted = True
            return res
        res = conv.turn(message, budget)
        if res.exit_code or stopped():
            res.interrupted = res.interrupted or stopped()
            return res
        pieces = SPLIT_RE.findall(res.text)
        if allow_split and len(pieces) >= 2 and not res.actions:
            res.split = pieces
            return res
        questions = ASK_RE.findall(res.text)
        if res.actions or not questions or not grill:
            return res
        recommends = RECOMMEND_RE.findall(res.text)
        res.recommend = recommends[-1] if recommends else "your call"
        question = questions[-1]
        reply = answer(question, res.recommend) if res.session else None
        if reply is None:
            res.waiting = question
            return res
        rounds.append({"question": question, "recommended": res.recommend, "answer": reply})
        message = f"Answer: {reply}"
    res.waiting = "too many questions in one ask; continue with --resume"
    return res


def system_prompt(home: str, grill: bool, split: bool, piece: str = "") -> str:
    text = SYSTEM_PROMPT.replace("{home}", home).replace("{grill}", GRILL_ON if grill else GRILL_OFF)
    return text.replace("{split}", SPLIT_ON if split else piece)


def agent_env(name: str, ask_id: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    return {
        **os.environ,
        "OPSQUIRE_AUTHOR": f"opsquire-ask/{name} {ask_id}",
        "OPSQUIRE_ASK_ID": ask_id,
        "PATH": agent_path(),
        **(extra or {}),
    }


def asks_dir() -> Path:
    return var_dir() / "asks"


def ask_records() -> list[dict[str, Any]]:
    d = asks_dir()
    if not d.is_dir():
        return []
    recs: list[dict[str, Any]] = []
    for path in sorted(d.glob("*.json")):
        try:
            recs.append(read_json(path))
        except (OSError, ValueError):
            continue
    return recs


def save_record(record: dict[str, Any]) -> None:
    try:
        asks_dir().mkdir(parents=True, exist_ok=True)
        write_json(asks_dir() / f"{record['ask_id']}.json", record)
    except OSError:
        say("  (ask not recorded: var/ is not writable here)")


def session_for_task(task_id: str) -> str | None:
    for rec in reversed(ask_records()):
        if rec.get("session") and task_id in (rec.get("task_ids") or []):
            return str(rec["session"])
    return None


def find_ask(query: str) -> dict[str, Any]:
    records = ask_records()
    by_session = [r for r in records if r.get("session") == query]
    matches = by_session[-1:] or [r for r in records if query in str(r.get("ask_id"))]
    if len(matches) != 1:
        raise OpsquireError(f"{query!r} matches {len(matches)} asks; use the ask id or session id it printed")
    return matches[0]


def stop(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def tty_answer(question: str, recommend: str) -> str | None:
    """Ask the operator on the terminal (pinned below the progress when it can be); None without a terminal."""
    Chat.add("question", question, recommend=recommend)
    try:
        line = pinned.ask(question, recommend)
    except OSError:
        return None
    if line is None:
        return None
    answer = line.strip() or recommend
    say(f"? {question}\n  -> {answer}")
    Chat.add("you", answer, answered=question)
    return answer


def mentioned_tasks(text: str, extra: str | None = None) -> list[str]:
    return sorted(set(TASK_ID_IN_TEXT.findall(text)) | ({extra} if extra else set()))


def with_approvals[**P](fn: Callable[P, AskResult]) -> Callable[P, AskResult]:
    """An ask, with its operator answering the agents' tool approvals for as long as it runs."""

    def requested(r: dict[str, Any]) -> None:
        Chat.add("approve", str(r.get("label", "")), detail=str(r.get("detail", "")), tool=str(r.get("tool", "")))

    def answered(r: dict[str, Any], allow: bool) -> None:
        Chat.add("you", "allow" if allow else "deny", answered=str(r.get("label", "")))

    @functools.wraps(fn)
    def run(*args: P.args, **kwargs: P.kwargs) -> AskResult:
        with approve.Watcher(f"{compact(now())}-{os.getpid()}", requested, answered):
            return fn(*args, **kwargs)

    return run


@with_approvals
def ask(
    prompt: str,
    agent_name: str | None,
    task_id: str | None,
    new_session: bool,
    resume_ask: str | None = None,
    grill: bool = True,
    split: bool = True,
    max_agents: int | None = None,
    budget: Budget | None = None,
    reply_given: bool = False,
    model: str = "",
    fresh: bool = False,
) -> AskResult:
    """`fresh` with `resume_ask`: a new agent session in that ask's conversation instead of resuming its session."""
    budget = budget or Budget(configured_budget(), strict=False)
    session = None
    copies = None
    if resume_ask:
        rec = find_ask(resume_ask)
        copies = str(rec.get("copies") or rec["ask_id"])
        if rec.get("pieces"):
            from .parallel import resume_parallel

            Chat.open(copies)
            Chat.add("you", prompt if reply_given else "(continue)")
            return resume_parallel(rec, prompt if reply_given else None, max_agents, budget)
        agent_name = str(rec.get("agent") or "") or agent_name
        if not fresh:
            if not rec.get("session"):
                raise OpsquireError(f"ask {rec['ask_id']} has no agent session to resume")
            session = str(rec["session"])
    name, agent = pick_agent(agent_name)
    started = now()
    res = AskResult(ask_id=f"{compact(started)}_{name}")
    Chat.open(copies or res.ask_id)
    Chat.add("you", prompt if not resume_ask or reply_given else "(continue)")
    home = home_dir()
    if task_id and not new_session and not session:
        session = session_for_task(task_id)
    if task_id and not session:
        prompt = f"This is about opsquire task {task_id}.\n\n{prompt}"
    sent = prompt
    if fresh and copies:
        from .followup import brief, conversation_of

        sent = brief([r for r in ask_records() if conversation_of(r) == copies], prompt)
    can_split = split and not session and not task_id and not resume_ask and homegit.is_repo(home)
    copies = copies or res.ask_id
    for repo in repos.registry().values():
        repos.fetch(repo, repo.base)
    env = agent_env(name, res.ask_id, {"OPSQUIRE_ASK_ID": copies})
    conv = Conversation(name, agent, str(home), system_prompt(str(home), grill, can_split), env)
    conv.model = model_for(model, agent)
    conv.session = session
    stopped: BoundaryStopped | None = None
    try:
        turn = converse(conv, sent, grill, tty_answer, budget, res.rounds, allow_split=can_split)
    except KeyboardInterrupt:
        turn = AskResult(interrupted=True, exit_code=130)
    except BudgetSpent as e:
        turn = AskResult(waiting=f"{e}; continue with --resume and a new --budget")
    except BoundaryStopped as e:
        stopped, turn = e, AskResult(text=str(e), exit_code=2)
    res.text, res.exit_code, res.actions = turn.text, turn.exit_code, turn.actions
    res.waiting, res.interrupted, res.split = turn.waiting, turn.interrupted, turn.split
    if res.exit_code and not res.interrupted:
        res.limited, res.resets_at = usage_limit(agent, res.text, now())
    res.session, res.cost_usd, res.usage = conv.session, conv.cost, dict(conv.usage)
    if res.split:
        from .parallel import fan_out

        return fan_out(res, prompt, name, agent, grill, max_agents, budget, started)
    res.task_ids = mentioned_tasks(res.text, task_id)
    if res.task_ids:
        note = homegit.commit_quietly(home, [home / "tasks", home / "general"], f"ask {res.ask_id}: {prompt[:60]}")
        if note:
            say(f"  {note}")
    status = (
        "interrupted"
        if res.interrupted
        else "limited"
        if res.limited
        else "waiting"
        if res.waiting
        else "ok"
        if res.exit_code == 0
        else "failed"
    )
    if status == "ok":
        repos.drop(copies)
        res.handed = handover.record_run_lines(res.actions, prompt, f"ask {res.ask_id}")
    spent = {"cost_usd": res.cost_usd, "billing": billing(agent), "model": conv.model, "agent": name}
    spent |= {"usage": res.usage} if res.usage else {}
    if not stopped:
        Chat.add("agent", res.text.strip(), actions=[{"kind": k, "text": t} for k, t in res.actions], **spent)
    Chat.add("end", status, waiting=res.waiting or "", **({"resets_at": res.resets_at} if res.limited else {}))
    save_record(
        {
            **spent,
            "ask_id": res.ask_id,
            "status": status,
            "started": iso(started),
            "ended": iso(now()),
            "prompt": prompt,
            "session": res.session,
            "copies": copies,
            "resumed": bool(session),
            "grill": grill,
            "rounds": res.rounds,
            "waiting_on": res.waiting,
            **({"resets_at": res.resets_at} if res.limited else {}),
            "exit_code": res.exit_code,
            "task_ids": res.task_ids,
            "actions": [{"kind": k, "text": t} for k, t in res.actions],
            "text": res.text,
        }
    )
    if stopped:
        raise stopped
    return res
