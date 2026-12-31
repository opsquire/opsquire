"""Connect opsquire to the agent tools on this machine: install its skill for Claude Code and Codex, so agents in any
folder follow the contract, and Claude Code's Stop hook, so a session reads the runs it handed over and leaves no task
it wrote unhanded; print the config an MCP client needs for `opsquire mcp`; and make the home a local-only git
repository (parallel asks work in its worktrees). Idempotent."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

from .homegit import ensure_repo
from .model import DATA_DIR, home_dir, write_text

SKILL_SRC = DATA_DIR / "skills" / "opsquire" / "SKILL.md"
COMMAND_PLACEHOLDER = "{{opsquire_command}}"


def own_command() -> str:
    """How to call this opsquire from a shell that does not have it on PATH, as agents' non-login shells often do."""
    found = shutil.which("opsquire")
    if found:
        return str(Path(found).resolve())
    script = Path(sys.argv[0])
    if script.name == "opsquire" and script.is_file():
        return str(script.resolve())
    return f"{sys.executable} -m opsquire"


def claude_skill_files() -> list[Path]:
    """Every Claude Code config dir an agent may use: $CLAUDE_CONFIG_DIR when set (terminal sessions) and the
    default ~/.claude (apps started without that variable)."""
    dirs = [os.environ.get("CLAUDE_CONFIG_DIR", ""), str(Path.home() / ".claude")]
    unique = list(dict.fromkeys(Path(d).expanduser() for d in dirs if d))
    return [d / "skills" / "opsquire" / "SKILL.md" for d in unique]


def skill_files() -> list[tuple[str, Path]]:
    """Each agent's skill file: every Claude Code config dir, and Codex's home ($CODEX_HOME, default ~/.codex) when
    Codex is installed. Both read the same SKILL.md."""
    codex = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    found = [("codex", codex / "skills" / "opsquire" / "SKILL.md")] if codex.is_dir() else []
    return [("claude", f) for f in claude_skill_files()] + found


def install_skill(dry: bool) -> list[str]:
    """Install or update the opsquire skill for each agent; one line per file."""
    want = SKILL_SRC.read_text().replace(COMMAND_PLACEHOLDER, own_command())
    lines = []
    for agent, dest in skill_files():
        if dest.is_file() and dest.read_text() == want:
            lines.append(f"{agent} skill: unchanged ({dest})")
            continue
        verb = "updated" if dest.exists() else "installed"
        if dry:
            lines.append(f"{agent} skill: would be {verb} ({dest})")
            continue
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            write_text(dest, want)
        except OSError as e:
            lines.append(f"{agent} skill: NOT {verb} ({dest}): {e.strerror or e}")
            continue
        lines.append(f"{agent} skill: {verb} ({dest})")
    return lines


HOOK_MARK = "unread --hook"


def install_stop_hook(dry: bool) -> list[str]:
    """A Claude Code Stop hook in each config dir: a session cannot end its turn while a run it handed over has
    finished and it has not read the record, and is reminded once per edit of a task it wrote but left neither
    handed over, held nor closed (reads.stop_hook). Existing settings are kept; an unreadable file is left alone."""
    lines = []
    command = f"{own_command()} {HOOK_MARK}"
    for skill in claude_skill_files():
        path = skill.parent.parent.parent / "settings.json"
        try:
            settings = json.loads(path.read_text()) if path.is_file() else {}
        except (OSError, ValueError) as e:
            lines.append(f"claude stop hook: NOT installed ({path}): cannot read it: {e}")
            continue
        if not isinstance(settings, dict):
            lines.append(f"claude stop hook: NOT installed ({path}): not a JSON object")
            continue
        stop = settings.setdefault("hooks", {}).setdefault("Stop", [])
        present = [g for g in stop for h in g.get("hooks", []) if HOOK_MARK in str(h.get("command", ""))]
        if present:
            lines.append(f"claude stop hook: present ({path})")
            continue
        if dry:
            lines.append(f"claude stop hook: would be installed ({path})")
            continue
        stop.append({"hooks": [{"type": "command", "command": command, "timeout": 30}]})
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            write_text(path, json.dumps(settings, indent=2) + "\n")
        except OSError as e:
            lines.append(f"claude stop hook: NOT installed ({path}): {e.strerror or e}")
            continue
        lines.append(f"claude stop hook: installed ({path})")
    return lines


def mcp_config() -> str:
    """The MCP server entry for `opsquire mcp`, for the operator to add to a client; no agent's config is written. Not
    named "opsquire", the approval server's name in ask agents' configs."""
    command = own_command()
    argv = [command, "mcp"] if Path(command).is_file() else [sys.executable, "-m", "opsquire", "mcp"]
    server = {"type": "stdio", "command": argv[0], "args": argv[1:]}
    return "mcp server, for an MCP client's config: " + json.dumps({"mcpServers": {"opsquire-mcp": server}})


def integrate(dry: bool) -> list[str]:
    return [*install_skill(dry), *install_stop_hook(dry), mcp_config(), ensure_repo(home_dir(), dry)]
