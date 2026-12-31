"""Repo copies and GitHub-signed PRs."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

from support import LINUX_ONLY, OpsTestCase

from opsquire.model import parse_iso


class RepoTest(OpsTestCase):
    def test_state_gives_the_console_each_repos_github_slug_for_links(self) -> None:
        self.code_repo()
        code = "import json; from opsquire.state import repo_slugs; print(json.dumps(repo_slugs()))"
        r = subprocess.run([sys.executable, "-c", code], env=self.env, capture_output=True, text=True, check=False)
        self.assertEqual(json.loads(r.stdout), {"shop": "acme/shop"}, r.stderr)

    def test_repo_pr_pushes_a_copy_as_signed_commits_and_updates_the_pr(self) -> None:
        repo = self.code_repo()
        base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout
        self.env["OPSQUIRE_ASK_ID"] = "ask-1"
        r = self.cli("repo", "checkout", "shop")
        self.assertEqual(r.returncode, 0, r.stderr)
        copy = Path(r.stdout.strip())
        self.assertEqual(copy, self.home / ".repos/ask-1/shop")
        self.assertEqual(self.cli("repo", "checkout", "shop").stdout.strip(), str(copy))
        (copy / "src/app.py").write_text("x = 2\n")
        (copy / "src/new.py").write_text("y = 1\n")
        (copy / "old.txt").unlink()
        (copy / "src/__pycache__").mkdir()
        (copy / "src/__pycache__/app.cpython-310.pyc").write_bytes(b"junk")
        body = self.tmp / "body.md"
        body.write_text("Why: because\n")
        r = self.cli("repo", "pr", str(copy), "--title", "Fix the app", "--body-file", str(body))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("PR: https://github.com/acme/shop/pull/1", r.stdout)
        state = self.gh_state()
        self.assertEqual(state["prs"][0]["head"], "dev/fix-the-app")
        first = state["commits"][0]
        self.assertEqual(first["added"], {"src/app.py": "x = 2\n", "src/new.py": "y = 1\n"})
        self.assertEqual(first["deleted"], ["old.txt"])
        calls = [json.loads(x) for x in (self.tmp / "gh.log").read_text().splitlines()]
        refs = [c for c in calls if c[:3] == ["api", "-X", "POST"]]
        self.assertIn(f"sha={base.strip()}", refs[0])
        (copy / "README.md").write_text("better\n")
        r = self.cli("repo", "pr", str(copy), "--title", "Fix the app")
        self.assertEqual(r.returncode, 0, r.stderr)
        state = self.gh_state()
        self.assertEqual(state["commits"][1]["added"], {"README.md": "better\n"})
        self.assertEqual(state["commits"][1]["deleted"], [])
        self.assertEqual(len(state["prs"]), 1)
        self.assertEqual((repo / "src/app.py").read_text(), "x = 1\n")
        self.assertEqual(self.cli("repo", "pr", str(copy), "--title", "Fix the app").returncode, 0)
        self.assertEqual(len(self.gh_state()["commits"]), 2)
        (copy / "src/new.py").unlink()
        r = self.cli("repo", "pr", str(copy), "--title", "Fix the app")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.gh_state()["commits"][2]["deleted"], ["src/new.py"], "a pushed new file can go again")

    def test_repo_pr_sends_only_what_git_would_commit_and_drops_its_new_branch_when_the_commit_fails(self) -> None:
        self.code_repo()
        copy = self.checkout_copy()
        (copy / ".gitignore").write_text("target/\n")
        (copy / "target/debug").mkdir(parents=True)
        (copy / "target/debug/handler").write_bytes(b"build output")
        (copy / "README.md").write_text("changed\n")
        self.env["FAKE_GH_GRAPHQL_FAIL"] = "1"
        r = self.cli("repo", "pr", str(copy), "--title", "Change readme", "--leave-out", "target/")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("HTTP 499", r.stderr)
        self.assertEqual(self.gh_state()["refs"], {}, "the branch made for the failed commit is gone again")
        del self.env["FAKE_GH_GRAPHQL_FAIL"]
        r = self.cli("repo", "pr", str(copy), "--title", "Change readme", "--leave-out", "target/")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.gh_state()["commits"][0]["added"], {".gitignore": "target/\n", "README.md": "changed\n"})
        r = self.cli("repo", "prune", "--days", "0", "--dry", "--json")
        self.assertEqual([c["path"] for c in json.loads(r.stdout)["removed"]], [str(copy)], "build output is no edit")

    def test_repo_pr_refuses_new_ignored_files_until_force_added_or_named_as_left_out(self) -> None:
        repo = self.code_repo()
        (repo / ".gitignore").write_text("config\n")
        (repo / "book/config").mkdir(parents=True)
        (repo / "book/config/md_3.json5").write_text("3\n")
        for cmd in (["add", "-A"], ["add", "-f", "book/config"], ["commit", "-q", "-m", "configs"]):
            subprocess.run(["git", "-C", str(repo), *cmd], env=self.env, check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", "HEAD"], env=self.env)
        copy = self.checkout_copy()
        for name in ("md_4", "md_5"):
            (copy / f"book/config/{name}.json5").write_text(f"{name}\n")
        (copy / "new_book/config").mkdir(parents=True)
        (copy / "new_book/config/md.json5").write_text("md\n")
        (copy / "README.md").write_text("changed\n")
        r = self.cli("repo", "pr", str(copy), "--title", "Add configs")
        self.assertNotEqual(r.returncode, 0)
        for path in ("book/config/md_4.json5", "book/config/md_5.json5", "new_book/"):
            self.assertIn(f"\n  {path}\n", r.stderr)
        self.assertNotIn("md_3", r.stderr)
        self.assertFalse((self.tmp / "gh.json").exists(), "nothing reached GitHub")
        subprocess.run(["git", "-C", str(copy), "add", "-f", "book/config/md_4.json5"], env=self.env, check=True)
        r = self.cli("repo", "pr", str(copy), "--title", "Add configs", "--leave-out", "book/config/md_5.json5")
        self.assertNotEqual(r.returncode, 0, "new_book/ is still neither added nor left out")
        self.assertNotIn("md_5", r.stderr)
        r = self.cli(
            "repo", "pr", str(copy), "--title", "Add configs",
            "--leave-out", "book/config/md_5.json5", "--leave-out", "new_book",
        )  # fmt: skip
        self.assertEqual(r.returncode, 0, r.stderr)
        added = {"README.md": "changed\n", "book/config/md_4.json5": "md_4\n"}
        self.assertEqual(self.gh_state()["commits"][0]["added"], added)
        self.assertIn("left out: book/config/md_5.json5", r.stderr)

    def test_repo_checkout_of_another_branch_commits_onto_it_only_while_it_is_unmoved(self) -> None:
        repo = self.code_repo()

        def git(*args: str) -> str:
            out = subprocess.run(["git", "-C", str(repo), *args], env=self.env, check=True, capture_output=True)
            return out.stdout.decode().strip()

        git("checkout", "-q", "-b", "peer/review")
        (repo / "src/app.py").write_text("x = 1\npeer = True\n")
        git("commit", "-qam", "peer")
        head = git("rev-parse", "HEAD")
        state_path = self.tmp / "gh.json"
        state_path.write_text(
            json.dumps(
                {
                    "refs": {"peer/review": head},
                    "commits": [],
                    "prs": [{"url": "https://github.com/acme/shop/pull/7", "head": "peer/review", "base": "main"}],
                }
            )
        )
        self.env["OPSQUIRE_ASK_ID"] = "ask-1"
        copy = Path(self.cli("repo", "checkout", "shop", "--base", "peer/review").stdout.strip())
        self.assertEqual(copy, self.home / ".repos/ask-1/shop-peer-review")
        self.assertEqual((copy / "src/app.py").read_text(), "x = 1\npeer = True\n")
        (copy / "src/app.py").write_text("x = 1\npeer = True\nmine = True\n")
        body = self.tmp / "body.md"
        body.write_text("No PR is opened, so this explains the commit.\n")
        r = self.cli(
            "repo", "pr", str(copy), "--title", "Add mine", "--branch", "peer/review", "--body-file", str(body)
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("PR: https://github.com/acme/shop/pull/7", r.stdout)
        self.assertEqual(self.gh_state()["commits"][0]["body"], "No PR is opened, so this explains the commit.")
        gh = self.gh_state()
        self.assertEqual(gh["commits"][0]["branch"], "peer/review")
        self.assertEqual(gh["commits"][0]["added"], {"src/app.py": "x = 1\npeer = True\nmine = True\n"})
        self.assertEqual(len(gh["prs"]), 1)
        gh["refs"]["peer/review"] = "f" * 40
        state_path.write_text(json.dumps(gh))
        (copy / "README.md").write_text("later\n")
        r = self.cli("repo", "pr", str(copy), "--title", "Add mine", "--branch", "peer/review")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("expectedHeadOid mismatch", r.stderr)
        other = Path(self.cli("repo", "checkout", "shop", "--base", "peer/review").stdout.strip())
        self.assertEqual(other, copy)
        main_copy = Path(self.cli("repo", "checkout", "shop").stdout.strip())
        (main_copy / "README.md").write_text("direct\n")
        r = self.cli("repo", "pr", str(main_copy), "--title", "Direct", "--branch", "main")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("refusing to commit straight onto main", r.stderr)

    def test_repo_checkout_refuses_a_base_that_is_not_a_branch_name(self) -> None:
        self.code_repo()
        for bad in ("--upload-pack=touch pwned", "a..b", "x y"):
            r = self.cli("repo", "checkout", "shop", f"--base={bad}")
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("not a branch name", r.stderr)
        self.assertFalse((self.home / ".repos").exists())

    def test_repo_pr_onto_a_branch_without_a_pr_does_not_repeat_the_commit(self) -> None:
        repo = self.code_repo()
        head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout
        subprocess.run(["git", "-C", str(repo), "branch", "peer/review", head.strip()], env=self.env, check=True)
        (self.tmp / "gh.json").write_text(json.dumps({"refs": {"peer/review": head.strip()}, "commits": [], "prs": []}))
        copy = Path(self.cli("repo", "checkout", "shop", "--base", "peer/review").stdout.strip())
        (copy / "README.md").write_text("on top\n")
        for _ in range(2):
            r = self.cli("repo", "pr", str(copy), "--title", "On top", "--branch", "peer/review")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("Pushed to peer/review (no open PR)", r.stdout)
        self.assertEqual(len(self.gh_state()["commits"]), 1)
        self.assertEqual(self.gh_state()["prs"], [])

    def test_repo_pr_into_a_branch_the_home_marks_auto_deploy_warns(self) -> None:
        self.code_repo()
        cfg = json.loads((self.home / "repos.json").read_text())
        cfg["repos"]["shop"]["auto_deploy"] = ["main"]
        (self.home / "repos.json").write_text(json.dumps(cfg))
        copy = Path(self.cli("repo", "checkout", "shop").stdout.strip())
        (copy / "README.md").write_text("ship it\n")
        r = self.cli("repo", "pr", str(copy), "--title", "Ship it")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("WARNING: main auto-deploys", r.stderr)

    def test_repo_pr_from_another_base_opens_the_pr_against_that_base(self) -> None:
        repo = self.code_repo()
        head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout
        subprocess.run(["git", "-C", str(repo), "branch", "peer/review", head.strip()], env=self.env, check=True)
        copy = Path(self.cli("repo", "checkout", "shop", "--base", "peer/review").stdout.strip())
        (copy / "README.md").write_text("on top\n")
        r = self.cli("repo", "pr", str(copy), "--title", "On top")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("dev/on-top -> peer/review", r.stdout)
        self.assertEqual(self.gh_state()["prs"][0]["base"], "peer/review")

    def test_chat_checkouts_never_share_a_copy(self) -> None:
        self.code_repo()
        first = self.cli("repo", "checkout", "shop")
        second = self.cli("repo", "checkout", "shop")
        self.assertEqual(first.returncode, 0, first.stderr)
        a, b = Path(first.stdout.strip()), Path(second.stdout.strip())
        self.assertNotEqual(a, b)
        self.assertEqual({a.parent, b.parent}, {self.home / ".repos/chat"})
        (a / "README.md").write_text("from session a\n")
        self.assertEqual((b / "README.md").read_text(), "hello\n")

    def test_checkout_reuse_goes_on_in_the_sessions_copy_until_its_pr_is_merged_or_closed(self) -> None:
        repo = self.code_repo()
        nothing = self.cli("repo", "checkout", "shop", "--reuse")
        self.assertIn("new copy; nothing to reuse, the session is not known (set OPSQUIRE_AUTHOR)", nothing.stderr)
        self.env["OPSQUIRE_AUTHOR"] = "agent 1a2b3c4d"
        first = self.cli("repo", "checkout", "shop", "--reuse")
        self.assertEqual(first.stderr, "opsquire: new copy; nothing to reuse, this session has none yet\n")
        copy = Path(first.stdout.strip())
        self.assertEqual(copy.parent, self.home / ".repos/chat", "where prune looks")
        again = self.cli("repo", "checkout", "shop", "--reuse")
        self.assertEqual((again.stdout, again.stderr), (f"{copy}\n", "opsquire: this session's copy, reused\n"))
        subprocess.run(["git", "-C", str(repo), "branch", "peer/review"], env=self.env, check=True)
        other_base = self.cli("repo", "checkout", "shop", "--base", "peer/review", "--reuse").stdout
        self.assertNotEqual(other_base, again.stdout)
        self.assertEqual(self.cli("repo", "checkout", "shop", "--base", "peer/review", "--reuse").stdout, other_base)
        self.env["OPSQUIRE_AUTHOR"] = "agent 99999999"
        self.assertNotEqual(self.cli("repo", "checkout", "shop", "--reuse").stdout, again.stdout, "another session")
        self.env["OPSQUIRE_AUTHOR"] = "agent 1a2b3c4d"

        (copy / "README.md").write_text("first\n")
        self.assertEqual(self.cli("repo", "pr", str(copy), "--title", "First change").returncode, 0)
        still = self.cli("repo", "checkout", "shop", "--reuse")
        self.assertEqual(still.stdout, f"{copy}\n", "an open PR may get follow-ups")
        self.assertIn("this session's copy, reused; its PR https://github.com/acme/shop/pull/1 is open", still.stderr)
        self.env["FAKE_GH_OFFLINE"] = "1"
        offline = self.cli("repo", "checkout", "shop", "--reuse")
        self.assertEqual(offline.stdout, f"{copy}\n")
        self.assertIn("pull/1 is not readable right now", offline.stderr)
        del self.env["FAKE_GH_OFFLINE"]

        self.advance_main(repo, "moved.txt", "x\n")
        fresh = copy
        for n, state in enumerate(("MERGED", "CLOSED"), 1):
            self.set_pr(n, state=state)
            r = self.cli("repo", "checkout", "shop", "--reuse")
            stale, fresh = fresh, Path(r.stdout.strip())
            self.assertNotEqual(fresh, stale)
            self.assertIn(f"new copy; this session's earlier one {stale} has its PR {state.lower()}", r.stderr)
            self.assertTrue((stale / ".opsquire-pr.json").is_file(), "the old copy is left for prune")
            self.assertTrue((fresh / "moved.txt").is_file(), "the new one is at the current base")
            self.assertEqual(self.cli("repo", "checkout", "shop", "--reuse").stdout, f"{fresh}\n", "the newest one")
            (fresh / "README.md").write_text(f"change {n + 1}\n")
            self.assertEqual(self.cli("repo", "pr", str(fresh), "--title", f"Change {n + 1}").returncode, 0)

    def test_a_checkout_without_reuse_is_always_a_new_copy_and_names_the_one_the_session_has(self) -> None:
        self.code_repo()
        self.env["OPSQUIRE_AUTHOR"] = "agent 1a2b3c4d"
        first = self.cli("repo", "checkout", "shop")
        self.assertEqual(first.stderr, "", "nothing worth saying")
        copy = Path(first.stdout.strip())
        (copy / "README.md").write_text("first\n")
        self.assertEqual(self.cli("repo", "pr", str(copy), "--title", "First change").returncode, 0)
        self.pr_views()
        second = self.cli("repo", "checkout", "shop")
        self.assertNotEqual(second.stdout, first.stdout, "subagents of one session never share a copy unasked")
        hint = f"opsquire: new copy; this session already has {copy}, and `opsquire repo checkout shop --reuse` goes on"
        self.assertIn(hint, second.stderr)
        self.assertEqual(self.pr_views(), [], "the hint costs GitHub nothing")
        self.assertEqual(self.cli("repo", "checkout", "shop", "--reuse").stdout, second.stdout, "the newest")
        self.env["OPSQUIRE_ASK_ID"] = "ask-1"
        in_ask = self.cli("repo", "checkout", "shop")
        again = self.cli("repo", "checkout", "shop", "--reuse")
        self.assertEqual((again.stdout, again.stderr), (in_ask.stdout, ""), "an ask has its one copy either way")
        self.assertNotIn("session", (Path(in_ask.stdout.strip()) / ".opsquire-pr.json").read_text())

    def advance_main(self, repo: Path, name: str, text: str) -> str:
        """One more commit on the remote's main that writes `name`; returns it."""
        (repo / name).write_text(text)
        for cmd in (["add", "-A"], ["commit", "-q", "-m", f"upstream {name}"]):
            subprocess.run(["git", "-C", str(repo), *cmd], env=self.env, check=True, capture_output=True)
        head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True)
        return head.stdout.strip()

    def set_pr(self, number: int, **fields: str) -> None:
        gh = self.gh_state()
        gh["prs"][number - 1] |= fields
        (self.tmp / "gh.json").write_text(json.dumps(gh))

    def pr_views(self) -> list[str]:
        """The PRs whose state was asked of GitHub since the last call."""
        log = self.tmp / "gh.log"
        calls = [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
        log.write_text("")
        return [c[2] for c in calls if c[:2] == ["pr", "view"]]

    def test_prune_settles_idle_chat_copies_and_saves_edits_that_never_landed_as_a_patch(self) -> None:
        repo = self.code_repo()
        base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout
        untouched = self.checkout_copy()
        pushed = self.checkout_copy()
        (pushed / "README.md").write_text("pushed\n")
        (pushed / "old.txt").unlink()
        self.assertEqual(self.cli("repo", "pr", str(pushed), "--title", "Pushed").returncode, 0)
        (pushed / "c/__pycache__/k.pyc").write_text("rebuilt")
        with_pr = {}
        for n, name in enumerate(("open", "merged", "closed", "unreadable"), 2):
            with_pr[name] = self.checkout_copy()
            (with_pr[name] / "README.md").write_text("pushed\n")
            self.assertEqual(self.cli("repo", "pr", str(with_pr[name]), "--title", f"Is {name}").returncode, 0)
            (with_pr[name] / "src/app.py").write_text("x = 2\n")
            self.set_pr(n, state=name.upper())
        state = json.loads((with_pr["unreadable"] / ".opsquire-pr.json").read_text())
        state["pr"] = "https://github.com/acme/shop/pull/404"
        (with_pr["unreadable"] / ".opsquire-pr.json").write_text(json.dumps(state))
        touched_back = self.checkout_copy()
        mtime = (touched_back / "src/app.py").stat().st_mtime
        (touched_back / "src/app.py").write_text("x = 9\n")
        os.utime(touched_back / "src/app.py", (mtime, mtime))
        deleted = self.checkout_copy()
        (deleted / "old.txt").unlink()
        legacy = self.checkout_copy()
        state = json.loads((legacy / ".opsquire-pr.json").read_text())
        del state["extracted"]
        (legacy / ".opsquire-pr.json").write_text(json.dumps(state))
        (legacy / "README.md").write_text("legacy edit\n")
        exported = self.home / ".repos/chat/shop-exported"
        shutil.copytree(repo, exported, symlinks=True, ignore=shutil.ignore_patterns(".git"))
        only_there = ["commit-tree", "-m", "never fetched into the clone", "HEAD^{tree}"]
        side = subprocess.run(["git", "-C", str(repo), *only_there], env=self.env, capture_output=True, text=True)
        state = {"repo": "shop", "base": "main", "base_sha": side.stdout.strip(), "extracted": time.time()}
        (exported / ".opsquire-pr.json").write_text(json.dumps(state))
        (exported / "README.md").write_text("from before copies were worktrees\n")
        objects = subprocess.run(["git", "-C", str(repo), "count-objects"], capture_output=True, text=True).stdout
        self.env["OPSQUIRE_ASK_ID"] = "ask-1"
        in_ask = self.checkout_copy()
        (in_ask / "README.md").write_text("the ask's own\n")
        del self.env["OPSQUIRE_ASK_ID"]
        leftover = self.home / ".repos/chat/.shop.123.tmp"
        leftover.mkdir()
        os.utime(leftover, (time.time() - 2 * 86400,) * 2)
        kept = [with_pr["open"], with_pr["unreadable"]]
        saved = [with_pr["merged"], with_pr["closed"], touched_back, deleted, legacy, exported]
        patches = {c: self.home / f".repos/patches/{c.name}.patch" for c in saved}
        would_go = {str(c): None for c in (untouched, pushed, leftover)} | {str(c): str(p) for c, p in patches.items()}
        self.pr_views()

        r = self.cli("repo", "prune", "--days", "0", "--dry", "--json")
        out = json.loads(r.stdout)
        cases = {c["path"]: c.get("case") for c in out["removed"] + out["kept"]}
        self.assertEqual(
            cases,
            {
                str(untouched): "no-edits",
                str(pushed): "no-edits",
                str(with_pr["open"]): "pr-open",
                str(with_pr["unreadable"]): "pr-unreadable",
                str(with_pr["merged"]): "pr-merged",
                str(with_pr["closed"]): "pr-closed",
                str(touched_back): "pr-none",
                str(deleted): "pr-none",
                str(legacy): "pr-none",
                str(exported): "pr-none",
                str(leftover): None,
            },
        )
        self.assertEqual({c["path"]: c["unpushed"] for c in out["kept"]}, {str(c): ["src/app.py"] for c in kept})
        self.assertEqual({c["path"]: c.get("patch") for c in out["removed"]}, would_go)
        self.assertEqual(
            sorted(self.pr_views()),
            [f"https://github.com/acme/shop/pull/{n}" for n in (2, 3, 4, 404)],
            "GitHub is asked once, and only about idle copies with edits that never landed",
        )
        self.assertTrue(untouched.is_dir() and leftover.is_dir() and not (self.home / ".repos/patches").exists())
        r = self.cli("repo", "prune", "--days", "0", "--dry")
        self.assertIn(f"would save the edits of {deleted} (no PR) in {patches[deleted]}", r.stdout)
        self.pr_views()
        r = self.cli("repo", "prune", "--days", "1")
        self.assertEqual((r.returncode, r.stdout), (0, "removed 0 chat repo copies idle 1+ days (0 B)\n"), r.stderr)
        self.assertEqual(self.pr_views(), [], "a copy in use costs GitHub nothing")
        self.assertFalse(leftover.exists(), "an interrupted checkout's leftover goes after a day, whatever --days says")

        r = self.cli("repo", "prune", "--days", "0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("removed 8 chat repo copies idle 0+ days", r.stdout)
        self.assertIn(f"saved the edits of {with_pr['merged']} (PR merged) in {patches[with_pr['merged']]}", r.stdout)
        self.assertIn(f"saved the edits of {with_pr['closed']} (PR closed) in {patches[with_pr['closed']]}", r.stdout)
        self.assertIn(f"saved the edits of {legacy} (no PR) in {patches[legacy]}", r.stdout)
        self.assertIn(f"kept {with_pr['open']} (PR open, unpushed: src/app.py)", r.stdout)
        self.assertIn(f"kept {with_pr['unreadable']} (PR state not readable, unpushed: src/app.py)", r.stdout)
        self.assertEqual(sorted(p.name for p in (self.home / ".repos/chat").iterdir()), sorted(c.name for c in kept))
        self.assertEqual(sorted(self.worktrees()), sorted(map(str, [*kept, in_ask])), "an ask's copy stays")
        self.assertEqual(
            sorted(p.name for p in (self.home / ".repos/patches").iterdir()), sorted(p.name for p in patches.values())
        )
        header, _, diff = patches[with_pr["merged"]].read_text().partition("\n\n")
        fields = dict(line.split(": ", 1) for line in header.splitlines())
        self.assertEqual(
            {k: fields[k] for k in ("copy", "repo", "base", "base_sha", "pr")},
            {
                "copy": str(with_pr["merged"]),
                "repo": "shop",
                "base": "main",
                "base_sha": base.strip(),
                "pr": "https://github.com/acme/shop/pull/3 (merged)",
            },
        )
        self.assertLess(abs(time.time() - parse_iso(fields["when"]).timestamp()), 120)
        self.assertEqual([x[6:] for x in diff.splitlines() if x.startswith("+++ b/")], ["README.md", "src/app.py"])
        self.assertIn("+from before copies were worktrees", patches[exported].read_text())
        after = subprocess.run(["git", "-C", str(repo), "count-objects"], capture_output=True, text=True).stdout
        self.assertEqual(
            after, objects, "a base commit only the operator's checkout has is read there, nothing written"
        )
        self.assertIn("pr: none\n", patches[deleted].read_text())

        restore = f"run `opsquire repo checkout shop`, then `git -C <the new copy> apply --3way {patches[deleted]}`"
        for cmd in (["pr", str(deleted), "--title", "Late"], ["overlap", str(deleted)], ["sync", str(deleted)]):
            r = self.cli("repo", *cmd)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn(f"{deleted} was removed by `opsquire repo prune`", r.stderr)
            self.assertIn(f"saved in {patches[deleted]}. To go on with them: {restore}", r.stderr)

    def test_a_pruned_copys_patch_restores_everything_git_would_commit(self) -> None:
        self.code_repo()
        copy = self.checkout_copy()
        binary = bytes(range(256)) * 4
        (copy / ".gitignore").write_text("target/\n*.cfg\n")
        (copy / "target/debug").mkdir(parents=True)
        (copy / "target/debug/handler").write_bytes(b"build output")
        (copy / "local.cfg").write_text("left out\n")
        (copy / "conf").mkdir()
        (copy / "conf/prod.cfg").write_text("force-added\n")
        subprocess.run(["git", "-C", str(copy), "add", "-f", "conf/prod.cfg"], env=self.env, check=True)
        (copy / "src/app.py").write_text("x = 2\n")
        (copy / "src/new dir").mkdir()
        (copy / "src/new dir/new.py").write_text("y = 1\n")
        (copy / "blob.bin").write_bytes(binary)
        (copy / "old.txt").unlink()
        (copy / "c/__pycache__/k.pyc").write_text("rebuilt")
        r = self.cli("repo", "prune", "--days", "0", "--json")
        patch = Path(json.loads(r.stdout)["removed"][0]["patch"])
        self.assertFalse(copy.exists())
        restored = self.checkout_copy()
        r = subprocess.run(
            ["git", "-C", str(restored), "apply", "--3way", str(patch)], env=self.env, capture_output=True, text=True
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((restored / "blob.bin").read_bytes(), binary)
        self.assertEqual((restored / "src/new dir/new.py").read_text(), "y = 1\n")
        self.assertEqual((restored / "c/__pycache__/k.pyc").read_text(), "o", "a rebuilt cache file is no edit")
        self.assertFalse((restored / "target").exists() or (restored / "local.cfg").exists())
        r = self.cli("repo", "pr", str(restored), "--title", "Restored")
        self.assertEqual(r.returncode, 0, r.stderr)
        commit = self.gh_state()["commits"][0]
        self.assertEqual(
            sorted(commit["added"]), [".gitignore", "blob.bin", "conf/prod.cfg", "src/app.py", "src/new dir/new.py"]
        )
        self.assertEqual(commit["deleted"], ["old.txt"])
        self.assertEqual(json.loads(self.cli("repo", "prune", "--days", "999", "--json").stdout)["expired"], [])
        old = time.time() - 91 * 86400
        os.utime(patch, (old, old))
        said = self.cli("repo", "prune", "--days", "999", "--dry").stdout
        self.assertIn(f"would remove 1 saved patches older than 90 days: {patch.name}", said)
        self.assertTrue(patch.is_file())
        self.assertIn(f"removed 1 saved patches older than 90 days: {patch.name}", self.cli("repo", "prune").stdout)
        self.assertFalse(patch.exists())

    def test_prune_keeps_a_copy_whose_patch_is_not_written_whole(self) -> None:
        self.code_repo()
        copy = self.checkout_copy()
        (copy / "README.md").write_text("never landed\n")
        with mock.patch.dict(os.environ, self.env):
            from opsquire import repos

            with mock.patch.object(repos, "write_diff", lambda out, *_: out.write_bytes(b"")):
                kept = repos.prune_chat_copies(0)["kept"]
        self.assertEqual([(c["path"], c["case"]) for c in kept], [(str(copy), "patch-failed")])
        self.assertIn("no difference", kept[0]["error"])
        self.assertEqual(list((self.home / ".repos/patches").iterdir()), [], "an empty patch never gets its name")
        (self.home / ".repos/patches").rmdir()
        (self.home / ".repos/patches").write_text("in the way\n")
        r = self.cli("repo", "prune", "--days", "0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("removed 0 chat repo copies", r.stdout)
        self.assertIn(f"kept {copy} (its edits could not be saved: ", r.stdout)
        self.assertEqual((copy / "README.md").read_text(), "never landed\n")

    def test_the_daily_sweep_prunes_idle_chat_copies(self) -> None:
        self.offboard_env(offboard_after_days=1 / 86400)
        self.code_repo()
        copy = self.checkout_copy()
        edited = self.checkout_copy()
        (edited / "README.md").write_text("unpushed\n")
        open_pr = self.checkout_copy()
        (open_pr / "README.md").write_text("pushed\n")
        self.assertEqual(self.cli("repo", "pr", str(open_pr), "--title", "Open").returncode, 0)
        (open_pr / "src/app.py").write_text("x = 2\n")
        time.sleep(1.5)
        r = self.cli("new", "web1", "tidy", "--purpose", "rides the daily sweep")
        self.assertIn("opsquire: removed 2 chat repo copies", r.stderr)
        self.assertIn(
            f"saved the edits of {edited} (no PR) in {self.home}/.repos/patches/{edited.name}.patch", r.stderr
        )
        self.assertIn(f"kept {open_pr} (PR open, unpushed: src/app.py)", r.stderr)
        self.assertFalse(copy.exists() or edited.exists())

    def test_repo_sync_moves_a_copy_to_the_base_tip_and_carries_its_edits(self) -> None:
        repo = self.code_repo()
        copy = self.checkout_copy()
        by_hand = self.checkout_copy()
        (copy / ".gitignore").write_text("*.cfg\ntarget/\n")
        (copy / "prod.cfg").write_text("force-added\n")
        subprocess.run(["git", "-C", str(copy), "add", "-f", "prod.cfg"], env=self.env, check=True)
        (copy / "target").mkdir()
        (copy / "target/out").write_text("build output\n")
        (copy / "README.md").write_text("mine\n")
        (copy / "src/new.py").write_text("y = 1\n")
        (copy / "old.txt").unlink()
        self.advance_main(repo, "src/app.py", "x = 1\nupstream = True\n")
        tip = self.advance_main(repo, "moved.txt", "x\n")

        r = self.cli("repo", "sync", str(copy))
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stdout)
        self.assertRegex(r.stdout, rf"^{copy} moved from \w{{10}} to the tip of main \({tip[:10]}\)\n$")
        self.assertEqual((copy / "src/app.py").read_text(), "x = 1\nupstream = True\n")
        self.assertEqual((copy / "moved.txt").read_text(), "x\n")
        self.assertEqual((copy / "README.md").read_text(), "mine\n")
        self.assertEqual((copy / "target/out").read_text(), "build output\n", "ignored files stay where they are")
        self.assertFalse((copy / "old.txt").exists())
        self.assertEqual(json.loads((copy / ".opsquire-pr.json").read_text())["base_sha"], tip)
        status = subprocess.run(["git", "-C", str(copy), "status", "--porcelain"], capture_output=True, text=True)
        self.assertEqual(
            sorted(status.stdout.splitlines()),
            [" A .gitignore", " A prod.cfg", " A src/new.py", " D old.txt", " M README.md"],
            "the copy stands on the tip with its edits unstaged, as before",
        )
        r = self.cli("repo", "sync", str(copy), "--json")
        self.assertEqual(
            json.loads(r.stdout), {"copy": str(copy), "base": "main", "from": tip, "to": tip, "conflicts": []}
        )
        self.assertIn(f"already at the tip of main ({tip[:10]})", self.cli("repo", "sync", str(copy)).stdout)
        r = self.cli("repo", "pr", str(copy), "--title", "Mine", "--leave-out", "target")
        self.assertEqual(r.returncode, 0, r.stderr)
        commit = self.gh_state()["commits"][0]
        self.assertEqual(sorted(commit["added"]), [".gitignore", "README.md", "prod.cfg", "src/new.py"])
        self.assertEqual(commit["deleted"], ["old.txt"])
        calls = [json.loads(x) for x in (self.tmp / "gh.log").read_text().splitlines()]
        self.assertIn(
            f"sha={tip}", next(c for c in calls if c[:3] == ["api", "-X", "POST"]), "the branch starts at the tip"
        )

        subprocess.run(["git", "-C", str(by_hand), "checkout", "-q", "--detach", tip], env=self.env, check=True)
        (by_hand / "README.md").write_text("after a checkout by hand\n")
        self.assertEqual(self.cli("repo", "sync", str(by_hand)).returncode, 0)
        r = self.cli("repo", "pr", str(by_hand), "--title", "By hand")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.gh_state()["commits"][1]["added"], {"README.md": "after a checkout by hand\n"})
        self.assertEqual(self.gh_state()["commits"][1]["deleted"], [], "nothing the base gained is added again")

        exported = self.home / ".repos/chat/shop-exported"
        exported.mkdir()
        (exported / ".opsquire-pr.json").write_text(json.dumps({"repo": "shop", "base": "main", "base_sha": tip}))
        r = self.cli("repo", "sync", str(exported))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("run `opsquire repo checkout shop` and redo its edits there", r.stderr)
        self.assertNotEqual(self.cli("repo", "sync").returncode, 0)

    def test_repo_sync_leaves_conflicts_that_repo_pr_refuses_until_they_are_resolved(self) -> None:
        repo = self.code_repo()
        copy = self.checkout_copy()
        (copy / "README.md").write_text("mine\n")
        (copy / "src/app.py").write_text("x = 1\ny = 2\n")
        (copy / "old.txt").write_text("kept and changed\n")
        self.advance_main(repo, "README.md", "theirs\n")
        (repo / "old.txt").unlink()
        tip = self.advance_main(repo, "moved.txt", "x\n")
        r = self.cli("repo", "sync", str(copy), "--json")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout)["conflicts"], ["README.md", "old.txt"])
        self.assertIn(f"{copy} has conflicts from `opsquire repo sync` that are not resolved yet:", r.stderr)
        self.assertIn("\n  README.md\n  old.txt\n", r.stderr)
        self.assertIn(f"`git -C {copy} add <path>`", r.stderr)
        self.assertEqual(
            (copy / "README.md").read_text(), "<<<<<<< this copy\nmine\n=======\ntheirs\n>>>>>>> origin/main\n"
        )
        self.assertEqual((copy / "src/app.py").read_text(), "x = 1\ny = 2\n")
        self.assertEqual(json.loads((copy / ".opsquire-pr.json").read_text())["base_sha"], tip)
        for cmd in (["pr", str(copy), "--title", "Mine"], ["sync", str(copy)]):
            r = self.cli("repo", *cmd)
            self.assertEqual(r.returncode, 2)
            self.assertIn("\n  README.md\n  old.txt\n", r.stderr)
        self.assertFalse((self.tmp / "gh.json").exists(), "nothing reached GitHub")
        (copy / "README.md").write_text("mine and theirs\n")
        subprocess.run(["git", "-C", str(copy), "add", "README.md", "old.txt"], env=self.env, check=True)
        r = self.cli("repo", "pr", str(copy), "--title", "Mine")
        self.assertEqual(r.returncode, 0, r.stderr)
        added = {"README.md": "mine and theirs\n", "old.txt": "kept and changed\n", "src/app.py": "x = 1\ny = 2\n"}
        self.assertEqual(self.gh_state()["commits"][0]["added"], added)

    def test_repo_sync_then_pr_rebuilds_the_open_prs_branch_on_the_new_base(self) -> None:
        repo = self.code_repo()
        copy = self.checkout_copy()
        (copy / "README.md").write_text("mine\n")
        (copy / "old.txt").unlink()
        self.assertEqual(self.cli("repo", "pr", str(copy), "--title", "Mine").returncode, 0)
        tip = self.advance_main(repo, "README.md", "theirs\n")
        (copy / "src/new.py").write_text("y = 1\n")
        self.assertEqual(self.cli("repo", "sync", str(copy)).returncode, 1)
        (copy / "README.md").write_text("mine and theirs\n")
        subprocess.run(["git", "-C", str(copy), "add", "README.md"], env=self.env, check=True)
        (self.tmp / "gh.log").write_text("")
        r = self.cli("repo", "pr", str(copy), "--title", "Mine")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("PR: https://github.com/acme/shop/pull/1", r.stdout)
        gh = self.gh_state()
        rebuilt = gh["commits"][1]
        self.assertRegex(rebuilt["branch"], r"^dev/mine-[0-9a-f]{8}$")
        self.assertEqual(rebuilt["added"], {"README.md": "mine and theirs\n", "src/new.py": "y = 1\n"})
        self.assertEqual(rebuilt["deleted"], ["old.txt"], "the one commit holds every change against the new base")
        self.assertEqual(gh["refs"], {"dev/mine": f"c{2:039d}"}, "the PR's branch is that commit; the helper is gone")
        self.assertEqual(len(gh["prs"]), 1)
        calls = [json.loads(x) for x in (self.tmp / "gh.log").read_text().splitlines()]
        made = next(c for c in calls if c[:3] == ["api", "-X", "POST"])
        self.assertEqual(made[-3:], [f"ref=refs/heads/{rebuilt['branch']}", "-f", f"sha={tip}"], "made at the new base")
        moved = next(c for c in calls if c[:3] == ["api", "-X", "PATCH"])
        self.assertEqual(
            moved[3:], ["repos/acme/shop/git/refs/heads/dev/mine", "-f", f"sha=c{2:039d}", "-F", "force=true"]
        )
        (copy / "src/app.py").write_text("x = 3\n")
        self.assertEqual(self.cli("repo", "pr", str(copy), "--title", "Mine").returncode, 0)
        gh = self.gh_state()
        self.assertEqual(
            (gh["commits"][2]["branch"], gh["commits"][2]["added"]), ("dev/mine", {"src/app.py": "x = 3\n"})
        )

        self.advance_main(repo, "moved.txt", "x\n")
        self.assertEqual(self.cli("repo", "sync", str(copy)).returncode, 0)
        gh["refs"]["dev/mine"] = "f" * 40
        (self.tmp / "gh.json").write_text(json.dumps(gh))
        r = self.cli("repo", "pr", str(copy), "--title", "Mine")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("branch dev/mine on acme/shop has commits this copy did not push", r.stderr)
        self.assertIn("pass --branch <new-name>", r.stderr)
        self.assertEqual(len(self.gh_state()["commits"]), 3)
        r = self.cli("repo", "pr", str(copy), "--title", "Mine", "--branch", "dev/mine-again")
        self.assertEqual(r.returncode, 0, r.stderr)
        gh = self.gh_state()
        self.assertEqual(gh["commits"][3]["branch"], "dev/mine-again")
        self.assertEqual(sorted(gh["commits"][3]["added"]), ["README.md", "src/app.py", "src/new.py"])
        (copy / "src/app.py").write_text("x = 4\n")
        self.assertEqual(self.cli("repo", "pr", str(copy), "--title", "Mine").returncode, 0)
        self.assertEqual(self.gh_state()["commits"][4]["branch"], "dev/mine-again", "no second rebuild")

    def test_repo_sync_lets_a_copy_of_a_branch_that_moved_commit_onto_it_again(self) -> None:
        repo = self.code_repo()

        def git(*args: str) -> str:
            out = subprocess.run(["git", "-C", str(repo), *args], env=self.env, check=True, capture_output=True)
            return out.stdout.decode().strip()

        git("branch", "peer/review")
        head = git("rev-parse", "HEAD")
        (self.tmp / "gh.json").write_text(json.dumps({"refs": {"peer/review": head}, "commits": [], "prs": []}))
        copy = Path(self.cli("repo", "checkout", "shop", "--base", "peer/review").stdout.strip())
        (copy / "README.md").write_text("on top\n")
        self.assertEqual(
            self.cli("repo", "pr", str(copy), "--title", "On top", "--branch", "peer/review").returncode, 0
        )
        git("checkout", "-q", "peer/review")
        (repo / "README.md").write_text("on top\n")
        (repo / "src/app.py").write_text("x = 1\npeer = True\n")
        git("commit", "-qam", "the copy's commit and then the peer's")
        tip = git("rev-parse", "HEAD")
        gh = self.gh_state()
        gh["refs"]["peer/review"] = tip
        (self.tmp / "gh.json").write_text(json.dumps(gh))
        (copy / "old.txt").write_text("later\n")
        r = self.cli("repo", "pr", str(copy), "--title", "On top", "--branch", "peer/review")
        self.assertIn("expectedHeadOid mismatch", r.stderr)
        self.assertEqual(self.cli("repo", "sync", str(copy)).returncode, 0)
        self.assertEqual((copy / "src/app.py").read_text(), "x = 1\npeer = True\n")
        r = self.cli("repo", "pr", str(copy), "--title", "On top", "--branch", "peer/review")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.gh_state()["commits"][1]["added"], {"old.txt": "later\n"}, "only what the branch lacks")

    def test_repo_sync_is_whole_or_not_at_all(self) -> None:
        repo = self.code_repo()
        copy = self.checkout_copy()
        (copy / "README.md").write_text("mine\n")
        (copy / "src/new.py").write_text("y = 1\n")
        before = (copy / ".opsquire-pr.json").read_text()
        tip = self.advance_main(repo, "moved.txt", "x\n")
        with mock.patch.dict(os.environ, self.env):
            from opsquire import repos

            with mock.patch.object(repos, "write_json", side_effect=OSError("disk full")), self.assertRaises(OSError):
                repos.sync(copy)
        self.assertEqual((copy / ".opsquire-pr.json").read_text(), before)
        self.assertFalse((copy / "moved.txt").exists(), "a sync that fails puts the copy back on its old base")
        self.assertEqual((copy / "README.md").read_text(), "mine\n")
        status = subprocess.run(["git", "-C", str(copy), "status", "--porcelain"], capture_output=True, text=True)
        self.assertEqual(sorted(status.stdout.splitlines()), [" A src/new.py", " M README.md"])

        real = shutil.which("git", path=self.env["PATH"])
        (self.tmp / "git-bin").mkdir()
        wrapper = self.tmp / "git-bin/git"
        wrapper.write_text(
            f'#!/bin/sh\ncase " $* " in *" merge-recursive "*) kill -INT $PPID ;; esac\nexec {real} "$@"\n'
        )
        wrapper.chmod(0o755)
        self.env["PATH"] = f"{wrapper.parent}:{self.env['PATH']}"
        r = self.cli("repo", "sync", str(copy))
        self.assertEqual(r.returncode, 130, "Ctrl-C during the merge ends the command")
        self.assertIn("interrupted", r.stderr)
        self.assertEqual(
            json.loads((copy / ".opsquire-pr.json").read_text())["base_sha"], tip, "after the merge is whole"
        )
        self.assertEqual(((copy / "moved.txt").read_text(), (copy / "README.md").read_text()), ("x\n", "mine\n"))

    def test_repo_pr_refuses_a_new_title_on_a_copy_with_an_earlier_branch(self) -> None:
        self.code_repo()
        copy = Path(self.cli("repo", "checkout", "shop").stdout.strip())
        (copy / "README.md").write_text("first\n")
        self.assertEqual(self.cli("repo", "pr", str(copy), "--title", "First change").returncode, 0)
        (copy / "src/app.py").write_text("x = 3\n")
        r = self.cli("repo", "pr", str(copy), "--title", "Unrelated change")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("already pushed to branch dev/first-change", r.stderr)
        self.assertIn("--branch dev/first-change", r.stderr)
        self.assertEqual(len(self.gh_state()["commits"]), 1)
        state = json.loads((copy / ".opsquire-pr.json").read_text())
        del state["title"]
        (copy / ".opsquire-pr.json").write_text(json.dumps(state))
        r = self.cli("repo", "pr", str(copy), "--title", "First change")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("an earlier PR", r.stderr)
        r = self.cli("repo", "pr", str(copy), "--title", "Unrelated change", "--branch", "dev/first-change")
        self.assertEqual(r.returncode, 0, r.stderr)
        gh = self.gh_state()
        self.assertEqual([c["branch"] for c in gh["commits"]], ["dev/first-change"] * 2)
        self.assertEqual(gh["commits"][1]["added"], {"src/app.py": "x = 3\n"})
        r = self.cli("repo", "pr", str(copy), "--title", "Split out", "--branch", "dev/split-out")
        self.assertEqual(r.returncode, 0, r.stderr)
        gh = self.gh_state()
        self.assertEqual(gh["commits"][2]["branch"], "dev/split-out")
        self.assertEqual(gh["commits"][2]["added"], {"README.md": "first\n", "src/app.py": "x = 3\n"})
        self.assertEqual(len(gh["prs"]), 2)

    def test_ask_hands_over_its_pr_and_drops_its_repo_copy(self) -> None:
        self.code_repo()
        self.agents_file()
        self.env |= {"FAKE_REPO": "shop", "FAKE_STATE": str(self.tmp / "fake-state.json")}
        r = self.cli("ask", "--no-split", "change", "the", "readme")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("PR: https://github.com/acme/shop/pull/1", r.stdout)
        rec = json.loads(next((self.home / "var/asks").glob("*.json")).read_text())
        self.assertEqual([a["kind"] for a in rec["actions"]], ["RUN", "RUN", "PR"])
        self.assertEqual(self.gh_state()["commits"][0]["added"], {"README.md": "changed by the agent\n"})
        self.assertEqual([p.name for p in (self.home / ".repos").iterdir()], [".clones"], "only the clone stays")
        self.assertEqual(len(self.worktrees()), 0, "the ask's worktree is unregistered from the clone")

    def test_home_commits_never_include_repo_copies(self) -> None:
        self.git_home()
        self.code_repo()
        self.assertEqual(self.cli("repo", "checkout", "shop").returncode, 0)
        self.new("tidy", "print(1)\n")
        self.assertEqual(self.cli("lint", "tidy").returncode, 0)
        r = self.cli("run", "tidy")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([f for f in self.git("ls-files").splitlines() if f.startswith(".repos")], [])

    def test_repo_warns_about_a_stale_copy_and_open_prs_on_the_same_files(self) -> None:
        repo = self.code_repo()
        origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], env=self.env, check=True)
        for cmd in (["remote", "add", "origin", str(origin)], ["push", "-q", "origin", "HEAD:refs/heads/main"]):
            subprocess.run(["git", "-C", str(repo), *cmd], env=self.env, check=True, capture_output=True)
        cfg = json.loads((self.home / "repos.json").read_text())
        cfg["repos"]["shop"]["remote"] = str(origin)
        (self.home / "repos.json").write_text(json.dumps(cfg))
        listed = json.loads(self.cli("repo", "list", "--json").stdout)[0]
        self.assertIn("up to date", listed["local"])
        fresh = self.cli("repo", "checkout", "shop")
        self.assertEqual(fresh.stderr, "", "origin matches")
        copy = Path(fresh.stdout.strip())

        (repo / "moved.txt").write_text("x\n")
        for cmd in (["add", "-A"], ["commit", "-q", "-m", "moved"], ["push", "-q", "origin", "HEAD:refs/heads/main"]):
            subprocess.run(["git", "-C", str(repo), *cmd], env=self.env, check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "reset", "-q", "--hard", "HEAD~1"], env=self.env, check=True)
        listed = json.loads(self.cli("repo", "list", "--json").stdout)[0]
        self.assertRegex(listed["local"], r"1 behind origin/main")
        with mock.patch.dict(os.environ, {"OPSQUIRE_HOME": str(self.home)}):
            from opsquire import repos

            note = repos.stale_copy_note(copy)
        self.assertIn("so its code is old", note)
        self.assertIn(f"opsquire repo sync {copy}", note)
        newer = Path(self.cli("repo", "checkout", "shop").stdout.strip())
        self.assertTrue((newer / "moved.txt").is_file(), "the next checkout fetches the clone first")

        (copy / "src/app.py").write_text("x = 3\n")
        (self.tmp / "gh.json").write_text(
            json.dumps(
                {
                    "refs": {},
                    "commits": [],
                    "prs": [],
                    "open_prs": [
                        {
                            "url": "https://github.com/acme/shop/pull/9",
                            "author": {"login": "colleague"},
                            "headRefName": "their-fix",
                            "files": [{"path": "src/app.py"}, {"path": "unrelated.py"}],
                        },
                        {
                            "url": "https://github.com/acme/shop/pull/10",
                            "author": {"login": "other"},
                            "headRefName": "elsewhere",
                            "files": [{"path": "unrelated.py"}],
                        },
                    ],
                }
            )
        )
        found = json.loads(self.cli("repo", "overlap", str(copy), "--json").stdout)
        self.assertEqual(
            found,
            [
                {
                    "url": "https://github.com/acme/shop/pull/9",
                    "author": "colleague",
                    "branch": "their-fix",
                    "files": ["src/app.py"],
                }
            ],
        )
        body = self.tmp / "body.md"
        body.write_text("why\n")
        opened = self.cli("repo", "pr", str(copy), "--title", "fix app", "--body-file", str(body))
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertIn("pull/9 (colleague) also changes src/app.py", opened.stderr)

    @LINUX_ONLY
    def test_a_shared_homes_repo_copies_keep_the_groups_access(self) -> None:
        self.assertEqual(self.cli("share", self.own_group()).returncode, 0)
        repo = self.code_repo()
        (repo / "pkg").mkdir()
        (repo / "pkg/run.sh").write_text("echo\n")
        (repo / "pkg/run.sh").chmod(0o755)
        for cmd in (["add", "-A"], ["commit", "-q", "-m", "script"]):
            subprocess.run(["git", "-C", str(repo), *cmd], env=self.env, check=True, capture_output=True)
        copy = self.checkout_copy()
        self.assertEqual(stat.S_IMODE((copy / "pkg").stat().st_mode), 0o2775)
        self.assertEqual(stat.S_IMODE((copy / "pkg/run.sh").stat().st_mode), 0o775)
        self.assertEqual(stat.S_IMODE((copy / "README.md").stat().st_mode) & 0o060, 0o060)

    def worktrees(self) -> list[str]:
        """The clone's worktrees (copies), its bare entry left out."""
        out = subprocess.run(
            ["git", "-C", str(self.home / ".repos/.clones/shop.git"), "worktree", "list", "--porcelain"],
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        return [line.split(" ", 1)[1] for line in out.splitlines() if line.startswith("worktree ")][1:]

    def test_checkouts_are_worktrees_of_one_clone_and_leave_the_operators_checkout_alone(self) -> None:
        repo = self.code_repo()

        def refs() -> str:
            cmd = ["git", "-C", str(repo), "for-each-ref"]
            return subprocess.run(cmd, env=self.env, capture_output=True, text=True, check=True).stdout

        before = refs()
        first, second = self.checkout_copy(), self.checkout_copy()
        clone = self.home / ".repos/.clones/shop.git"
        self.assertTrue((clone / "HEAD").is_file())
        (clone / "marker").write_text("same clone\n")
        third = self.checkout_copy()
        self.assertTrue((clone / "marker").is_file(), "later checkouts reuse the clone")
        self.assertEqual(sorted(self.worktrees()), sorted(map(str, (first, second, third))))
        excluded = (clone / "info/exclude").read_text().splitlines().count("/.opsquire-pr.json")
        self.assertEqual(excluded, 1, "every checkout finds the clone's exclude line, none adds another")
        log = subprocess.run(["git", "-C", str(first), "log", "--format=%s"], capture_output=True, text=True)
        self.assertEqual(log.stdout.strip(), "base", "a copy has the repo's history")
        status = subprocess.run(["git", "-C", str(first), "status", "--porcelain"], capture_output=True, text=True)
        self.assertEqual(status.stdout, "", "the copy's opsquire state file is excluded")
        self.assertEqual(refs(), before, "nothing is fetched into the operator's checkout")
        wt = subprocess.run(["git", "-C", str(repo), "worktree", "list"], capture_output=True, text=True)
        self.assertEqual(len(wt.stdout.splitlines()), 1)

    def test_repo_clone_makes_the_clone_then_fetches_it(self) -> None:
        repo = self.code_repo()
        r = self.cli("repo", "clone", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([d["action"] for d in json.loads(r.stdout)], ["cloned"])
        (repo / "README.md").write_text("newer\n")
        subprocess.run(["git", "-C", str(repo), "commit", "-qam", "newer"], env=self.env, check=True)
        r = self.cli("repo", "clone", "shop", "--json")
        self.assertEqual([d["action"] for d in json.loads(r.stdout)], ["fetched"], r.stderr)
        self.assertEqual((self.checkout_copy() / "README.md").read_text(), "newer\n")
        self.assertNotEqual(self.cli("repo", "clone", "nope").returncode, 0)

    def test_a_clone_that_cannot_be_made_says_how_and_leaves_nothing_behind(self) -> None:
        self.code_repo()
        cfg = json.loads((self.home / "repos.json").read_text())
        cfg["repos"]["shop"]["remote"] = str(self.tmp / "missing")
        (self.home / "repos.json").write_text(json.dumps(cfg))
        r = self.cli("repo", "checkout", "shop")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("opsquire repo clone shop", r.stderr)
        clones = self.home / ".repos/.clones"
        self.assertEqual(list(clones.iterdir()) if clones.is_dir() else [], [])
