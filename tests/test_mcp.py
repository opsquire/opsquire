"""opsquire mcp: the stdio MCP server that offers an agent exactly the commands it may use."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

from support import CLI, OpsTestCase

from opsquire import mcp

AGENT_TOOLS = [
    "doctor_boundary",
    "find",
    "ls",
    "show",
    "new",
    "lint",
    "handover",
    "wait",
    "runs",
    "last",
    "log",
    "piece_open",
    "piece_land",
    "home",
    "contract",
]
NEVER = {
    "run",
    "close",
    "supersede",
    "reopen",
    "hold",
    "approve-server",
    "policy",
    "share",
    "init",
    "unlock",
    "offboard",
    "restore",
}


class McpTest(OpsTestCase):
    def server(self, cmd: list[str] | None = None) -> subprocess.Popen[str]:
        p = subprocess.Popen(
            cmd or [*CLI, "mcp"],
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )

        def stop() -> None:
            if p.poll() is None:
                p.kill()
            p.communicate()

        self.addCleanup(stop)
        return p

    def send(self, p: subprocess.Popen[str], method: str, params: dict[str, Any] | None = None, n: int = 1) -> None:
        assert p.stdin
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params or {}}) + "\n")
        p.stdin.flush()

    def rpc(self, p: subprocess.Popen[str], method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.send(p, method, params)
        assert p.stdout
        answer: dict[str, Any] = json.loads(p.stdout.readline())
        return answer

    def initialize(self, p: subprocess.Popen[str]) -> dict[str, Any]:
        hello = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "probe", "version": "1"}}
        return self.rpc(p, "initialize", hello)

    def call(self, p: subprocess.Popen[str], tool: str, **args: Any) -> dict[str, Any]:
        return self.rpc(p, "tools/call", {"name": tool, "arguments": args})

    def test_a_client_gets_exactly_the_agent_commands_and_their_output(self) -> None:
        del self.env["OPSQUIRE_AUTHOR"]
        p = self.server()
        self.assertEqual(self.initialize(p)["result"]["serverInfo"]["name"], "opsquire")
        assert p.stdin
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        listed = self.rpc(p, "tools/list")["result"]["tools"]
        self.assertEqual([t["name"] for t in listed], AGENT_TOOLS)
        new = next(t for t in listed if t["name"] == "new")["inputSchema"]
        self.assertEqual(new["required"], ["area", "name", "purpose"])
        self.assertEqual(new["properties"]["target"]["type"], "array")
        self.assertNotIn("author", new["properties"], "the server decides whose tasks are")

        made = self.call(p, "new", area="web1", name="disk-check", purpose="how full the disks are", target=["web1"])
        self.assertFalse(made["result"]["isError"], made)
        task = json.loads(made["result"]["content"][0]["text"])
        meta = json.loads((Path(task["path"]) / "meta.json").read_text())
        self.assertEqual(meta["author"], "mcp probe", "no OPSQUIRE_AUTHOR: the client's name from initialize")
        found = json.loads(self.call(p, "find", words=["disks"])["result"]["content"][0]["text"])
        self.assertEqual([h["id"] for h in found["history"]], [task["id"]])

        self.assertEqual(self.call(p, "run", task=task["id"])["error"]["code"], -32602, "run is no tool")
        self.assertFalse((self.home / "var/runs").exists())
        failed = self.call(p, "show", task="no-such-task")["result"]
        self.assertTrue(failed["isError"])
        self.assertIn("no task matches", failed["content"][0]["text"])
        self.assertIn(
            "takes no author", self.call(p, "new", area="a", name="b", purpose="c", author="x")["error"]["message"]
        )
        self.assertIn("needs purpose", self.call(p, "new", area="a", name="b")["error"]["message"])
        self.assertIn("cannot start with -", self.call(p, "show", task="--help")["error"]["message"])
        self.assertIn(
            "not boolean", self.call(p, "new", area="a", name="b", purpose="c", general="yes")["error"]["message"]
        )
        self.assertEqual(self.rpc(p, "ping")["result"], {}, "a failed call leaves the server serving")
        out, err = p.communicate(timeout=30)
        self.assertEqual((p.returncode, out), (0, ""), err)

    def test_the_author_is_opsquire_author_when_the_server_starts(self) -> None:
        self.env["OPSQUIRE_AUTHOR"] = "agent-7"
        p = self.server()
        self.initialize(p)
        made = self.call(p, "new", area="web1", name="uptime", purpose="how long the host is up")
        task = json.loads(made["result"]["content"][0]["text"])
        self.assertEqual(json.loads((Path(task["path"]) / "meta.json").read_text())["author"], "agent-7")

    def test_no_tool_runs_decides_or_writes_run_records(self) -> None:
        self.assertEqual(list(mcp.TOOLS), AGENT_TOOLS)
        self.assertEqual({argv[0] for argv, _ in mcp.TOOLS.values()} & NEVER, set())

    def test_integrate_prints_the_client_config_and_it_starts_the_server(self) -> None:
        self.env |= {"HOME": str(self.tmp / "user"), "CLAUDE_CONFIG_DIR": str(self.tmp / "claude")}
        r = self.cli("integrate", "--dry-run")
        line = next(x for x in r.stdout.splitlines() if x.startswith("mcp server"))
        server = json.loads(line.partition(": ")[2])["mcpServers"]["opsquire-mcp"]
        self.assertEqual(server["args"][-1], "mcp")
        self.assertFalse((self.tmp / "user").exists() or (self.tmp / "claude").exists(), "no agent's config written")
        p = self.server([server["command"], *server["args"]])
        self.assertEqual(self.initialize(p)["result"]["capabilities"], {"tools": {}})

    def test_ctrl_c_ends_the_server_and_the_command_it_runs(self) -> None:
        self.new("slow-read", "print(1)\n")
        p = self.server()
        self.initialize(p)
        self.send(p, "tools/call", {"name": "wait", "arguments": {"task": "slow-read", "timeout": 60}})
        time.sleep(1)
        os.killpg(p.pid, signal.SIGINT)
        out, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 130, err)
        self.assertNotIn("Traceback", err)
        with self.assertRaises(ProcessLookupError, msg="the wait it was running is gone too"):
            os.killpg(p.pid, 0)
