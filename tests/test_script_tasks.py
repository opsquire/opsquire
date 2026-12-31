"""Tasks with no code of their own: meta.json names the general script they run and its fixed arguments."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from unittest import mock

from support import OpsTestCase

from opsquire.model import validate_meta

DEPLOY = '''"""Deploy a version to hosts.

Usage: main.py --version V host [host ...]
"""

import os
import sys

import opsquire_helpers as sq


def main() -> None:
    if sq.APPLY:
        sq.confirm("Deploy?")
    sq.target("web1", "ok", f"{sq.MODE}: {' '.join(sys.argv[1:])}")
    if os.environ.get("TOKEN") and __file__.startswith(os.environ["OPSQUIRE_GENERAL"]):
        sq.result("has its credential and runs from the run's copy of general/")


if __name__ == "__main__":
    sq.run(main)
'''
FIXED = ["--version", "2", "web1"]


class ScriptTaskTest(OpsTestCase):
    def deploy(self, **meta: Any) -> Path:
        """A changing general script that is run with arguments and checks its own change when run to verify."""
        r = self.cli("new", "web1", "deploy", "--general", "--purpose", "deploy a version", *self.CHANGING)
        self.assertEqual(r.returncode, 0, r.stderr)
        folder = Path(r.stdout.strip())
        (folder / "main.py").write_text(DEPLOY)
        self.set_meta(folder, **({"runnable": True, "verify": "main.py"} | meta))
        return folder

    def reader(self) -> Path:
        folder = self.fixture("web1_report", "report what a host runs", body="import sys\n\nprint(sys.argv[1:])\n")
        self.set_meta(folder, runnable=True)
        return folder

    def task(self, name: str, script: str, *args: str, flags: tuple[str, ...] = ()) -> Path:
        r = self.cli("new", "web1", name, "--purpose", f"test {name}", "--script", script, *flags, "--", *args)
        self.assertEqual(r.returncode, 0, r.stderr)
        return Path(r.stdout.strip())

    def meta_errors(self, folder: Path, **fields: Any) -> list[str]:
        raw = json.loads((folder / "meta.json").read_text()) | fields
        with mock.patch.dict(os.environ, self.env):
            return validate_meta(raw, folder)[1]

    def test_meta_json_names_the_script_and_its_fixed_arguments(self) -> None:
        script = self.reader()
        folder = self.task("report", "web1_report", "--host", "web1")
        self.assertEqual(self.meta_errors(folder), [])
        self.assertEqual(self.meta_errors(folder, args=None), [], "a script that needs no arguments")
        self.assertEqual(
            self.meta_errors(folder, entry="main.py"),
            ['a task that runs general/web1_report has no entry script; set entry to ""'],
        )
        self.assertEqual(
            self.meta_errors(folder, args=["--retries", 3]),
            ["args must be a list of strings: the fixed arguments general/web1_report gets"],
        )
        self.assertEqual(
            self.meta_errors(folder, uses=[]),
            ["script 'web1_report' is not in uses: add it there, so a run brings it"],
        )
        shape = "script names the general script a task runs in place of an entry script, args its fixed arguments"
        self.assertEqual(self.meta_errors(folder, script=None), [shape], "arguments with no script to give them to")
        self.assertEqual(self.meta_errors(script, script="web1_report", uses=["web1_report"]), [shape])
        plan = self.make_plan(folder)
        self.assertEqual(self.meta_errors(plan, script="web1_report"), [shape], "a plan runs its steps, nothing else")
        marker = "runnable marks a general script whose entry does its work when run with arguments: true, or left out"
        self.assertEqual(self.meta_errors(folder, runnable=True), [marker])
        self.assertEqual(self.meta_errors(script, runnable="yes"), [marker])

    def test_new_makes_the_whole_task_in_one_command(self) -> None:
        self.deploy()
        folder = self.task("deploy-v2", "web1_deploy", *FIXED)
        self.assertEqual([p.name for p in folder.iterdir()], ["meta.json"])
        meta = json.loads((folder / "meta.json").read_text())
        self.assertEqual(
            (meta["entry"], meta["script"], meta["args"], meta["uses"]), ("", "web1_deploy", FIXED, ["web1_deploy"])
        )
        self.assertEqual(
            (meta["changes_prod"], meta["rollback"], meta["verify"]),
            (True, "undo", "main.py"),
            "what only the script can say comes from its meta.json",
        )
        unchecked = self.task("unchecked", "web1_deploy", *FIXED, flags=("--no-verify", "--uses", "web1_deploy"))
        meta = json.loads((unchecked / "meta.json").read_text())
        self.assertEqual((meta["verify"], meta["uses"]), (None, ["web1_deploy"]))
        r = self.cli("run", "unchecked", "--verify")
        self.assertEqual(r.returncode, 2)
        self.assertIn(
            "has no verify check (meta.json `verify`); set it to the one general/web1_deploy declares", r.stderr
        )

        self.reader()
        self.fixture("web1_lib", "functions other scripts load")
        refused = {
            ("--", "web1"): "arguments after -- are the fixed arguments of --script <general-id>",
            ("--script", "web1_report", "--general"): "--script makes a task; it does not go with --general or --plan",
            ("--script", "web1_report", "--changes-prod"): "general/web1_report only reads (changes_prod in its "
            "meta.json), and a task that only runs it does the same: leave out --changes-prod",
            ("--script", "web1_nothing"): "general/web1_nothing is not a general script with a valid meta.json",
            ("--script", "web1_lib"): 'set "runnable": true in general/web1_lib/meta.json; if it is a library '
            "(functions loaded with sq.use), write a main.py that calls it instead",
        }
        for flags, why in refused.items():
            r = self.cli("new", "web1", "refused", "--purpose", "never made", *flags)
            self.assertEqual(r.returncode, 2, flags)
            self.assertIn(why, r.stderr)
        self.assertEqual(self.cli("show", "refused").returncode, 2, "a refused command leaves nothing behind")

    def test_lint_checks_the_script_and_refuses_one_that_cannot_be_run_this_way(self) -> None:
        script = self.deploy()
        folder = self.task("deploy-v2", "web1_deploy", *FIXED)
        r = self.cli("lint", "deploy-v2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("general/web1_deploy/main.py", r.stdout, "the script's own lint is the task's")

        (script / "test_main.py").write_text(
            "import unittest\n\n\nclass T(unittest.TestCase):\n"
            "    def test_fails(self) -> None:\n        self.assertEqual(1, 2)\n"
        )
        r = self.cli("lint", "deploy-v2")
        self.assertEqual(r.returncode, 1, "the script's own tests are the task's")
        self.assertIn("test_fails", r.stdout)
        (script / "test_main.py").unlink()

        self.set_meta(script, runnable=None)
        r = self.cli("lint", "deploy-v2")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn(
            "error: general/web1_deploy is not marked to be run with arguments. If its main.py does its work when run "
            'as `main.py <arguments>`, set "runnable": true in general/web1_deploy/meta.json; if it is a library '
            "(functions loaded with sq.use), write a main.py that calls it instead",
            r.stdout,
        )
        r = self.cli("run", "deploy-v2")
        self.assertEqual((r.returncode, self.last("deploy-v2")["status"]), (2, "blocked"), "a run lints first")

        self.set_meta(script, runnable=True, changes_prod=False, verify=None, rollback="read-only", lock="shared")
        r = self.cli("lint", "deploy-v2")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn(
            "error: general/web1_deploy only reads (changes_prod in its meta.json), and a task that only runs it does "
            "the same: set this task's changes_prod to false, or correct general/web1_deploy/meta.json",
            r.stdout,
        )
        self.assertIn(
            "error: verify 'main.py' is not the verify check of general/web1_deploy, which is not declared (verify in "
            "its meta.json): a task that only runs it has that check or none",
            r.stdout,
        )

        self.set_meta(folder, uses=[])
        r = self.cli("lint", "deploy-v2")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("script 'web1_deploy' is not in uses: add it there, so a run brings it", r.stdout + r.stderr)
        self.set_meta(folder, uses=["web1_gone"], script="web1_gone")
        r = self.cli("lint", "deploy-v2")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("uses 'web1_gone' is not a general script", r.stdout + r.stderr)

    def test_a_dry_run_then_the_apply_run_the_script_and_the_record_says_which_and_with_what(self) -> None:
        script = self.deploy(credentials={"TOKEN": "metrics.prod.token"})
        folder = self.task("deploy-v2", "web1_deploy", *FIXED)
        r = self.cli("run", "deploy-v2", "--", "--canary")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rec = self.last("deploy-v2")
        self.assertEqual(
            (rec["mode"], rec["entry"], rec["script"], rec["argv"]),
            ("dry", "general/web1_deploy/main.py", {"id": "web1_deploy", "args": FIXED}, ["--canary"]),
        )
        self.assertEqual(rec["targets"]["web1"]["msg"], "dry: --version 2 web1 --canary", "fixed first, then given")
        self.assertEqual(rec["results"], ["has its credential and runs from the run's copy of general/"])
        self.assertEqual(rec["credentials_used"], ["TOKEN"])
        own = str((folder / "meta.json").relative_to(self.home))
        self.assertEqual(sorted(rec["files"]), ["general/web1_deploy/main.py", "general/web1_deploy/meta.json", own])
        spawn = next(e for e in self.events(rec) if e["event"] == "spawn")
        self.assertTrue(spawn["msg"].endswith("general/web1_deploy/main.py --version 2 web1 --canary"), spawn["msg"])

        r = self.cli("run", "deploy-v2", "--apply")
        self.assertEqual(r.returncode, 2, "the dry run was of other arguments")
        r = self.cli("run", "deploy-v2", "--apply", "--", "--canary", answers=[("[y/N]", "y")])
        self.assertEqual(r.returncode, 0, r.stdout)
        applied, check = self.cli("runs", "deploy-v2", "--json").stdout, self.last("deploy-v2")
        self.assertIn("apply: --version 2 web1 --canary", applied)
        self.assertEqual(
            (check["mode"], check["entry"], check["targets"]["web1"]["msg"]),
            ("verify", "general/web1_deploy/main.py", "verify: --version 2 web1 --canary"),
            "the script's own verify check, with the fixed arguments and the apply's",
        )

        self.set_meta(folder, args=["--version", "3", "web1"])
        r = self.cli("run", "deploy-v2", "--apply", "--", "--canary")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("the scripts changed since its last dry run", self.last("deploy-v2")["last_error"])
        self.assertEqual(self.cli("run", "deploy-v2").returncode, 0)
        self.assertEqual(self.last("deploy-v2")["targets"]["web1"]["msg"], "dry: --version 3 web1")
        (script / "main.py").write_text(DEPLOY.replace('"Deploy?"', '"Deploy now?"'))
        r = self.cli("run", "deploy-v2", "--apply")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("the scripts changed since its last dry run", self.last("deploy-v2")["last_error"])

    def test_a_handover_of_the_apply_waits_for_a_dry_run_of_these_arguments(self) -> None:
        self.deploy()
        folder = self.task("deploy-v2", "web1_deploy", *FIXED, flags=("--no-verify",))
        self.assertEqual(self.cli("lint", "deploy-v2").returncode, 0)
        r = self.cli("handover", "deploy-v2", "--apply")
        self.assertEqual(r.returncode, 2)
        self.assertIn("no dry run covers this apply (it never had a dry run)", r.stderr)
        self.hand_over("deploy-v2")
        item = self.inbox_item(folder.name)
        self.assertEqual(item and item["next"], "dry")
        self.assertEqual(self.cli("run", "deploy-v2").returncode, 0)
        self.hand_over("deploy-v2", "--apply")
        item = self.inbox_item(folder.name)
        self.assertEqual(item and item["next"], "apply")

        self.set_meta(folder, args=["--version", "3", "web1"])
        self.assertIsNone(self.inbox_item(folder.name), "other fixed arguments are other code: not ready any more")
        r = self.cli("handover", "deploy-v2")
        self.assertEqual(r.returncode, 2)
        own = (folder / "meta.json").relative_to(self.home)
        self.assertIn(f"its code changed since its last run ({own})", r.stderr)
        r = self.cli("handover", "deploy-v2", "--apply", "--changed", "version 3 now")
        self.assertEqual(r.returncode, 2)
        self.assertIn("the scripts changed since its last dry run", r.stderr)
        self.hand_over("deploy-v2", "--changed", "version 3 now")

    def test_a_plan_step_runs_the_script_as_its_pre_run_saw_it(self) -> None:
        script = self.deploy(credentials={"TOKEN": "metrics.prod.token"})
        check = self.new("check", "print('checked')\n")
        change = self.task("deploy-v2", "web1_deploy", *FIXED, flags=("--no-verify",))
        plan = self.make_plan(check, change)
        r = self.cli("run", plan.name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.last("deploy-v2")["targets"]["web1"]["msg"], "dry: --version 2 web1")
        pre = self.plan_rec(plan)["run_id"]

        self.set_meta(script, credentials={"TOKEN": "metrics.prod.missing"})
        r = self.cli("run", plan.name, "--apply", answers=[("[y/N]", "y")])
        self.assertEqual(r.returncode, 0, r.stdout)
        rec = self.last("deploy-v2")
        self.assertEqual(
            (rec["mode"], rec["status"], rec["entry"], rec["script"]),
            ("apply", "ok", "general/web1_deploy/main.py", {"id": "web1_deploy", "args": FIXED}),
        )
        applied = self.plan_rec(plan)
        self.assertEqual((applied["prerun"], rec["plan_run"], rec["frozen"] is None), (pre, applied["run_id"], False))
        self.assertEqual(rec["results"], ["has its credential and runs from the run's copy of general/"])

        r = self.cli("run", plan.name)
        self.assertEqual(r.returncode, 2, "a new pre-run needs what the script declares now")
        self.assertEqual(
            self.plan_rec(plan)["last_error"], f"step {change.name}: missing credential keys: metrics.prod.missing"
        )

    def test_find_the_catalog_and_new_say_which_scripts_a_task_can_run_with_no_code(self) -> None:
        self.deploy()
        self.fixture("web1_deploy-lib", "library of deploy helpers")
        hits = {h["id"]: h["runnable"] for h in json.loads(self.cli("find", "deploy", "--json").stdout)["reuse"]}
        self.assertEqual(hits, {"web1_deploy": True, "web1_deploy-lib": False})
        how = "no code needed: new <area> <name> --script web1_deploy -- <args>"
        self.assertEqual(self.cli("find", "deploy").stdout.count(how), 1)
        self.assertEqual(self.cli("docs").returncode, 0)
        catalog = (self.home / "docs/CATALOG.md").read_text().splitlines()
        marked = [line.split("**")[1] for line in catalog if "; a task can run it with no code: --script)" in line]
        self.assertEqual(marked, ["web1_deploy"])
        page = (self.home / "docs/web1_deploy.md").read_text()
        self.assertIn("`opsquire new <area> <name> --script web1_deploy -- <arguments>`", page)
        hint = "general/web1_deploy runs as a task with no code"
        wrapper = self.cli(
            "new", "web1", "wrap", "--purpose", "x", "--uses", "web1_deploy", "--uses", "web1_deploy-lib"
        )
        self.assertEqual((wrapper.returncode, wrapper.stderr.count(hint)), (0, 1), wrapper.stderr)
        self.assertNotIn("web1_deploy-lib runs as a task", wrapper.stderr)
        self.assertNotIn(hint, self.cli("new", "web1", "direct", "--purpose", "x", "--script", "web1_deploy").stderr)

    def test_show_and_the_console_say_what_the_task_runs(self) -> None:
        self.deploy()
        folder = self.task("deploy-v2", "web1_deploy", "--version", "2", "web 1")
        shown = self.cli("show", "deploy-v2")
        self.assertIn("\nruns: general/web1_deploy --version 2 'web 1'\n", shown.stdout)
        meta = json.loads(self.cli("show", "deploy-v2", "--json").stdout)["meta"]
        self.assertEqual((meta["script"], meta["args"]), ("web1_deploy", ["--version", "2", "web 1"]))
        view = self.task_view(folder.name)
        self.assertEqual(
            (view["entry"], view["script"], view["script_args"]), ("", "web1_deploy", "--version 2 'web 1'")
        )
        self.assertEqual(self.cli("run", "deploy-v2", "--", "--canary").returncode, 0)

        proc, call = self.console()
        try:
            code = call(f"/api/code?task={folder.name}")
        finally:
            self.stop_ui(proc)
        self.assertEqual(
            [f["short"] for f in code["files"]],
            ["meta.json", "general/web1_deploy/main.py", "general/web1_deploy/meta.json"],
            "the code to read before a run: the fixed arguments in meta.json, and the script",
        )

    def test_the_script_is_counted_and_kept_like_any_used_general_script(self) -> None:
        self.offboard_env(offboard_after_days=0)
        script = self.reader()
        folder = self.task("hosts", "web1_report", "--host", "web1")
        self.assertEqual(self.cli("lint", "hosts").returncode, 0)
        r = self.cli("offboard", "web1_report")
        self.assertEqual(r.returncode, 2)
        self.assertIn(f"web1_report: active task {folder.name} uses it", r.stderr)

        self.assertEqual(self.cli("run", "hosts", "--", "--verbose").returncode, 0)
        row = next(u for u in json.loads(self.cli("tend", "--json").stdout)["usage"] if u["id"] == "web1_report")
        self.assertEqual((row["users"], row["users_open"], row["runs_recent"]), (1, [], 1))
        found = json.loads(self.cli("find", "report", "host", "--json").stdout)
        example = next(h for h in found["reuse"] if h["id"] == "web1_report")["example"]
        self.assertEqual(
            (example["task"], example["argv"]),
            (folder.name, ["--host", "web1", "--verbose"]),
            "an example to copy carries every argument the script got",
        )

        self.assertEqual(self.cli("offboard", "hosts").returncode, 0)
        self.assertEqual(self.cli("offboard", "web1_report").returncode, 0)
        self.assertFalse(script.exists())
        r = self.cli("restore", "hosts", "--json")
        self.assertEqual(json.loads(r.stdout)["restored"], ["web1_report", folder.name], "its script comes back too")
        self.assertEqual(self.cli("run", "hosts").returncode, 0)

    def test_a_task_with_a_main_of_its_own_runs_as_before(self) -> None:
        self.reader()
        body = (
            "import os\nimport subprocess\nimport sys\n\n"
            'child = os.environ["OPSQUIRE_GENERAL"] + "/web1_report/main.py"\n'
            'sys.exit(subprocess.run([sys.executable, child, "--host", "web1"], check=False).returncode)\n'
        )
        folder = self.new("wrapper", body, "--uses", "web1_report")
        meta = json.loads((folder / "meta.json").read_text())
        self.assertEqual(
            {"script", "args", "runnable"} & meta.keys(),
            set(),
            "what is not set is not written: no new keys in old meta",
        )
        lint = self.cli("lint", "wrapper")
        self.assertEqual(lint.returncode, 0, lint.stdout)
        r = self.cli("run", "wrapper", "--", "--verbose")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rec = self.last("wrapper")
        self.assertEqual(
            (rec["status"], rec["entry"], rec["script"], rec["argv"]), ("ok", "main.py", None, ["--verbose"])
        )
        self.assertIn("['--host', 'web1']", Path(rec["paths"]["output"]).read_text())
        r = self.cli("run", "web1_report")
        self.assertEqual(r.returncode, 2)
        self.assertIn(
            "general scripts are not run directly; create a task that runs it: "
            '`opsquire new <area> <name> --purpose "..." --script web1_report -- <arguments>`',
            r.stderr,
        )

        old = "20261101-1000_web1_old-report"
        self.fixture(old, "report what web1 runs", "web1_report")
        self.fixture_run(old, "2026-11-01T10:00:00.000Z", "ok", 3.0, "--host", "web1")
        self.assertEqual(json.loads(self.cli("runs", old, "--json").stdout)[0]["argv"], ["--host", "web1"])
        found = json.loads(self.cli("find", "report", "host", "--json").stdout)
        example = next(h for h in found["reuse"] if h["id"] == "web1_report")["example"]
        self.assertEqual((example["task"], example["argv"]), (folder.name, ["--verbose"]), "a record with no script")
