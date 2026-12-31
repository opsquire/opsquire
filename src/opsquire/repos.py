"""Code and config changes as GitHub PRs, without touching the operator's own checkouts. Opsquire keeps one bare
clone per registered repo under the home's `.repos/.clones/` (made on first use or by `opsquire repo clone`, fetched
before each checkout); `checkout` adds a detached git worktree of the base branch from it as a copy under `.repos/`;
the agent edits and tests the copy, with git history to read; `pr` compares it with the base tree and turns the
differences into one GitHub-signed commit (createCommitOnBranch) on a branch, then opens the PR or updates it.
Nothing is ever merged or deployed."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import time
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import handover, homegit
from .ledger import signals_held
from .model import (
    OpsquireError,
    author_key,
    group_mode,
    home_dir,
    iso,
    main_home,
    now,
    read_json,
    shared_home,
    write_json,
)

REPOS_FILE = "repos.json"
COPIES = homegit.REPO_COPIES
STATE = ".opsquire-pr.json"
CHAT = "chat"
CLONES = ".clones"
PATCHES = "patches"
# Hooks never run in opsquire's own clones, and Git LFS never downloads content into a copy.
CLONE_GIT = ["-c", "core.hooksPath=/dev/null"]
NO_LFS = {"GIT_LFS_SKIP_SMUDGE": "1"}


@dataclass
class Repo:
    name: str
    path: Path
    github: str
    base: str
    branch_prefix: str
    auto_deploy: frozenset[str] = frozenset()
    remote: str = ""

    @property
    def clone(self) -> Path:
        """Opsquire's own bare clone of the repo (in the main home, shared by every ask and piece)."""
        return main_home() / COPIES / CLONES / f"{self.name}.git"


def registry() -> dict[str, Repo]:
    """Repos agents may change, from the home's repos.json: {"repos": {"app": {"path": "~/app", "github": "owner/app",
    "base": "main", "auto_deploy": ["release"]}, ...}, "branch_prefix": "opsquire/"} (branch_prefix optional, default
    "opsquire/"). `path` is the operator's own checkout, only ever read (`repo list` says where it stands). `remote`
    (optional, default `https://github.com/<github>.git`) is what opsquire's clone fetches from. `auto_deploy` names
    branches whose merge deploys; a PR into one gets a warning."""
    path = home_dir() / REPOS_FILE
    if not path.is_file():
        return {}
    raw: dict[str, Any] = read_json(path)
    prefix = str(raw.get("branch_prefix", "opsquire/"))
    repos = {}
    for name, cfg in (raw.get("repos") or {}).items():
        auto = frozenset(str(b) for b in cfg.get("auto_deploy") or [])
        remote = str(cfg.get("remote") or f"https://github.com/{cfg['github']}.git")
        path = Path(cfg["path"]).expanduser()
        repos[name] = Repo(name, path, cfg["github"], cfg.get("base", "main"), prefix, auto, remote)
    return repos


def get_repo(name: str) -> Repo:
    repos = registry()
    if name not in repos:
        known = ", ".join(repos) or f"none (add them to {home_dir() / REPOS_FILE})"
        raise OpsquireError(f"unknown repo {name!r}; registered: {known}")
    return repos[name]


def git(repo: Path, *args: str, env: dict[str, str] | None = None, stdin: str | None = None) -> str:
    exe = shutil.which("git")
    if not exe:
        raise OpsquireError("git is not installed")
    r = subprocess.run([exe, "-C", str(repo), *args], capture_output=True, text=True, env=env, input=stdin)
    if r.returncode != 0:
        raise OpsquireError(f"git {' '.join(args[:2])} in {repo}: {r.stderr.strip()[:300]}")
    return r.stdout


def gh(*args: str, stdin: str | None = None) -> str:
    exe = shutil.which("gh")
    if not exe:
        raise OpsquireError("the GitHub CLI (gh) is not installed or not on PATH")
    r = subprocess.run([exe, *args], capture_output=True, text=True, input=stdin)
    if r.returncode != 0:
        raise OpsquireError(f"gh {' '.join(args[:2])}: {(r.stderr or r.stdout).strip()[:400]}")
    return r.stdout


def clone_git(repo: Repo, *args: str) -> str:
    return git(repo.clone, *CLONE_GIT, *args, env=os.environ | NO_LFS)


def ensure_clone(repo: Repo) -> Path:
    """Opsquire's bare clone of the repo, made once from `repo.remote` (built aside and renamed into place, so an
    interrupted clone never looks like a real one). Remote branches land under refs/remotes/origin/."""
    if (repo.clone / "HEAD").is_file():
        return repo.clone
    exe = shutil.which("git")
    if not exe:
        raise OpsquireError("git is not installed")
    staging = repo.clone.with_name(f".{repo.clone.name}.{os.getpid()}.tmp")
    try:
        staging.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(
            [exe, *CLONE_GIT, "clone", "-q", "--bare", repo.remote, str(staging)],
            capture_output=True,
            text=True,
            env=os.environ | NO_LFS,
        )
        if r.returncode != 0:
            raise OpsquireError(
                f"could not clone {repo.remote}: {r.stderr.strip()[-300:]}; an agent's sandbox may refuse to create "
                f"repositories, so run `opsquire repo clone {repo.name}` in your own terminal"
            )
        for key, value in (
            ("remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*"),
            ("core.sharedRepository", "group" if shared_home() else "false"),
        ):
            git(staging, "config", key, value)
        git(staging, *CLONE_GIT, "fetch", "-q", "origin")
        try:
            staging.rename(repo.clone)
        except OSError:
            if not (repo.clone / "HEAD").is_file():
                raise
            shutil.rmtree(staging, ignore_errors=True)  # another checkout made the clone first
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return repo.clone


def fetch(repo: Repo, base: str) -> bool:
    """Best effort: make the clone if needed and refresh its origin/<base>; False when that cannot be done here (no
    network, or a sandbox that may not create the clone). Asks run it for every registered repo before the agent
    starts."""
    try:
        ensure_clone(repo)
        clone_git(repo, "fetch", "-q", "origin", f"+refs/heads/{base}:refs/remotes/origin/{base}")
    except OpsquireError:
        return False
    return True


def copies_dir(owner: str) -> Path:
    """Copies live in the main home (not a parallel piece's worktree), so they outlive a parked piece."""
    return main_home() / COPIES / owner


def owner_id() -> str:
    """The ask this copy belongs to (or "chat" for agents outside an ask)."""
    return re.sub(r"[^A-Za-z0-9_.-]", "-", os.environ.get("OPSQUIRE_ASK_ID", CHAT))


def session_key() -> str:
    """What tells the calling chat session from every other (its id in the author), or "" when the author names
    only a tool or nobody."""
    return author_key(handover.author())


def session_copy(name: str, base: str, session: str) -> Path | None:
    """The newest chat copy of the repo and base that this session checked out."""
    root = copies_dir(CHAT)
    found = []
    for copy in root.iterdir() if root.is_dir() else ():
        if copy.name.startswith(".") or not (copy / STATE).is_file():
            continue
        state = copy_state(copy)
        if (state.get("session"), state.get("repo"), state.get("base")) == (session, name, base):
            found.append((float(state.get("extracted") or 0), copy))
    return max(found)[1] if found else None


def pr_state(url: str) -> str:
    """How GitHub has the PR now, from one call: "open", "merged" or "closed"; "" when it cannot be asked."""
    try:
        return gh("pr", "view", url, "--json", "state", "--jq", ".state").strip().lower()
    except OpsquireError:
        return ""


def checkout(name: str, base: str | None = None, reuse: bool = False) -> tuple[Path, str]:
    """Export the repo's base branch (or `base`, e.g. a colleague's PR branch) into a copy; returns its path and
    what the caller should know about it ("" for nothing). An ask reuses its one copy per repo and base; outside an
    ask every checkout is a new copy, so chat sessions, and the subagents of one, never share (and push) each
    other's edits. `reuse` asks for the newest copy the calling session made instead, to go on with its own change;
    once that copy's PR is merged or closed it gets a new copy at the current base all the same, so no second
    change is built on the old one."""
    repo = get_repo(name)
    base = base or repo.base
    if (
        base.startswith("-")
        or subprocess.run(["git", "check-ref-format", "--branch", base], capture_output=True).returncode
    ):
        raise OpsquireError(f"not a branch name: {base!r}")
    owner = owner_id()
    label = name if base == repo.base else f"{name}-{slug(base)}"
    session = session_key() if owner == CHAT else ""
    mine = session_copy(name, base, session) if session else None
    note = ""
    if mine and reuse:
        pr = str(copy_state(mine).get("pr") or "")
        landed = pr_state(pr) if pr else ""
        if landed not in ("merged", "closed"):
            has = f"; its PR {pr} is {landed or 'not readable right now'}" if pr else ""
            return mine, f"this session's copy, reused{has}"
        note = f"new copy; this session's earlier one {mine} has its PR {landed} ({pr})"
    elif mine:
        again = f"opsquire repo checkout {name}" + ("" if base == repo.base else f" --base {base}")
        note = f"new copy; this session already has {mine}, and `{again} --reuse` goes on in that one"
    elif reuse and owner == CHAT:
        why = "this session has none yet" if session else "the session is not known (set OPSQUIRE_AUTHOR)"
        note = f"new copy; nothing to reuse, {why}"
    dest = copies_dir(owner) / (label if owner != CHAT else f"{label}-{secrets.token_hex(4)}")
    if (dest / STATE).is_file():
        return dest, ""
    fetch(repo, base)
    ensure_clone(repo)
    sha = clone_git(repo, "rev-parse", f"origin/{base}").strip()
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        clone_git(repo, "worktree", "add", "-q", "--detach", str(dest), sha)
        exclude = repo.clone / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        if f"/{STATE}" not in (exclude.read_text().split() if exclude.is_file() else []):
            with exclude.open("a") as f:
                f.write(f"/{STATE}\n")
        if shared_home():
            share_tree(dest)
        state = {"repo": name, "base": base, "base_sha": sha, "extracted": time.time()}
        write_json(dest / STATE, state | ({"session": session} if session else {}))
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        prune_worktrees(repo)
        raise
    return dest, note


def share_tree(root: Path) -> None:
    """For a shared home: the group gets the owner's access, and directories keep the setgid that makes what is
    created in them the group's."""
    for folder, _, names in os.walk(root):
        os.chmod(folder, group_mode(stat.S_IMODE(os.lstat(folder).st_mode)) | 0o070 | stat.S_ISGID)
        for n in names:
            p = Path(folder) / n
            if not p.is_symlink():
                p.chmod(group_mode(stat.S_IMODE(p.lstat().st_mode)))


def prune_worktrees(repo: Repo) -> None:
    """Forget worktrees of the clone whose folders are gone (removed copies)."""
    if (repo.clone / "HEAD").is_file():
        clone_git(repo, "worktree", "prune")


def copy_state(copy: Path) -> dict[str, Any]:
    state = copy / STATE
    if not state.is_file():
        patch = patch_path(copy)
        if patch.is_file():
            with patch.open(errors="replace") as f:
                restore = next((line[len(RESTORE) :].strip() for line in f if line.startswith(RESTORE)), str(patch))
            raise OpsquireError(
                f"{copy} was removed by `opsquire repo prune`; the edits in it that never landed are saved in "
                f"{patch}. To go on with them: {restore}"
            )
        raise OpsquireError(f"{copy} is not a repo copy made by `opsquire repo checkout`")
    data: dict[str, Any] = read_json(state)
    return data


def changes(copy: Path) -> tuple[list[str], list[str]]:
    """(changed or added paths, deleted paths) of a copy against its base commit, by git blob hash."""
    base = base_blobs(copy_state(copy))
    files = [f for f in candidates(copy) if not ignored(f)]
    hashes = {f: blob_sha(copy / f) for f in files}
    changed = [f for f in files if base.get(f) != hashes[f]]
    deleted = sorted(f for f in base if not os.path.lexists(copy / f))
    return changed, deleted


def candidates(copy: Path) -> list[str]:
    """The files a commit of the copy may hold: what git tracks plus untracked files its ignore rules let in, so build
    output such as a cargo target/ never reaches a PR. Copies exported before they were worktrees (2026-11-29) have no
    git of their own, so every file of theirs counts."""
    if not (copy / ".git").exists():
        return walk(copy)
    out = git(copy, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    return sorted({f for f in out.split("\0") if f and os.path.lexists(copy / f)})


def ignored_new(copy: Path) -> list[str]:
    """New files the repo's ignore rules keep out of the commit (a wholly ignored new folder is one `dir/` entry).
    Force-adding one (`git add -f`) puts it in the index, so it counts as a change instead."""
    if not (copy / ".git").exists():
        return []
    flags = ["--others", "--ignored", "--exclude-standard", "--directory", "--no-empty-directory"]
    out = git(copy, "ls-files", "-z", *flags)
    return sorted(f for f in out.split("\0") if f and f != STATE and not ignored(f))


def unmerged(copy: Path) -> list[str]:
    """Paths a `sync` left in conflict: unmerged in the copy's index until `git add` settles each."""
    if not (copy / ".git").exists():
        return []
    return sorted({rec.split("\t", 1)[1] for rec in git(copy, "ls-files", "-z", "--unmerged").split("\0") if rec})


def conflict_note(copy: Path, files: list[str]) -> str:
    return (
        f"{copy} has conflicts from `opsquire repo sync` that are not resolved yet:\n"
        + "".join(f"  {f}\n" for f in files)
        + f"edit each file (the markers show both sides), then run `git -C {copy} add <path>` for it"
    )


def walk(copy: Path) -> list[str]:
    """Every file and symlink in a copy (symlinked folders are entries, never followed), relative and sorted."""
    out = []
    for root, dirs, names in os.walk(copy):
        rel = Path(root).relative_to(copy)
        for d in dirs[:]:
            if (Path(root) / d).is_symlink():
                dirs.remove(d)
                names.append(d)
        out += [str(rel / n) for n in names if not (rel == Path(".") and n in (STATE, ".git"))]
    return sorted(out)


def blob_sha(path: Path) -> str:
    """Git's blob id: a symlink is stored as its target text, never followed."""
    data = os.readlink(path).encode() if path.is_symlink() else path.read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def ignored(path: str) -> bool:
    """Build and test leftovers that never belong in a PR."""
    parts = Path(path).parts
    caches = {"__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache"}
    return any(p in caches for p in parts) or path.endswith((".pyc", ".pyo"))


def slug(text: str) -> str:
    words = re.findall(r"[a-z0-9]+", text.lower())
    out = ""
    for w in words:
        if len(out) + len(w) + 1 > 40:
            break
        out = f"{out}-{w}" if out else w
    return out or "change"


def open_pr(
    copy: Path, title: str, body: str, branch: str | None = None, leave_out: Collection[str] = ()
) -> dict[str, Any]:
    """Commit the copy's changes (GitHub-signed) to a branch and open its PR, or add a commit to an existing one. New
    files the repo's .gitignore hides must be force-added or named in `leave_out`, never dropped silently."""
    state = copy_state(copy)
    repo = get_repo(state["repo"])
    base = state.get("base", repo.base)
    conflicts = unmerged(copy)
    if conflicts:
        raise OpsquireError(conflict_note(copy, conflicts))
    named = {p.rstrip("/") for p in leave_out}
    hidden = ignored_new(copy)
    left_out = [f for f in hidden if f.rstrip("/") in named]
    unnamed = [f for f in hidden if f not in left_out]
    if unnamed:
        raise OpsquireError(
            f"{copy} has new files its .gitignore keeps out of the commit:\n"
            + "".join(f"  {f}\n" for f in unnamed)
            + f"add each one the PR needs with `git -C {copy} add -f <path>`, or pass --leave-out <path> for each "
            "one it does not"
        )
    changed, deleted = changes(copy)
    if not changed and not deleted and not state.get("pushed"):
        raise OpsquireError(f"{copy} has no changes against {base}")
    links = [f for f in changed if (copy / f).is_symlink()]
    if links:
        raise OpsquireError(f"symlinks cannot be changed through a PR from here: {', '.join(links)}")
    explicit = branch is not None
    earlier = state.get("branch")
    if earlier and not explicit and state.get("title") != title:
        before = repr(state["title"]) if state.get("title") else "an earlier PR"
        raise OpsquireError(
            f"{copy} already pushed to branch {earlier} ({state.get('pr')}) for {before}; "
            f"for a new PR run `opsquire repo checkout {repo.name}` and edit the new copy, "
            f"or pass --branch {earlier} to add these changes to that PR"
        )
    branch = branch or earlier or f"{repo.branch_prefix}{slug(title)}"
    if earlier and branch != earlier:
        state["pushed"] = {}
    onto_base = branch == base
    if onto_base and base == repo.base:
        raise OpsquireError(f"refusing to commit straight onto {base}; open a PR from a new branch")
    head = branch_head(repo, branch)
    created = False
    # After a `sync` the PR's branch still stands on the old base, where whole files from the new one would show the
    # base's own changes as this PR's and keep GitHub's conflicts. GitHub only signs a commit it adds to a branch's
    # tip, so the changes go as one commit onto a helper branch at the new base, and the PR's branch then moves to
    # that commit in one step: it is never without the change.
    rebuilt = bool(state.get("rebase")) and branch == earlier and head is not None
    target = f"{branch}-{secrets.token_hex(4)}" if rebuilt else branch
    if onto_base:
        # The copy holds whole files from base_sha; if the branch moved since, pushing them would revert those
        # commits, so GitHub must refuse unless the head is still what this copy last saw.
        head = state.get("commit") or state["base_sha"]
    elif rebuilt and head != state.get("commit"):
        raise OpsquireError(
            f"branch {branch} on {repo.github} has commits this copy did not push, and moving it to the new base "
            f"would drop them; pass --branch <new-name> to open a new PR from this copy"
        )
    elif head is None or rebuilt:
        gh(
            "api",
            "-X",
            "POST",
            f"repos/{repo.github}/git/refs",
            "-f",
            f"ref=refs/heads/{target}",
            "-f",
            f"sha={state['base_sha']}",
        )
        head = state["base_sha"]
        created = True
    elif not earlier and not explicit:
        raise OpsquireError(f"branch {branch} already exists on {repo.github}; pass --branch with a new name")
    pushed: dict[str, str] = state.get("pushed") or {}
    current = {f: blob_digest(copy / f) for f in changed} | {f: "deleted" for f in deleted}
    current |= {f: blob_digest(copy / f) if (copy / f).is_file() else "deleted" for f in pushed if f not in current}
    send = {f: d for f, d in current.items() if pushed.get(f) != d}
    if not send and state.get("commit"):
        return summary(repo, state, changed, deleted, left_out)
    additions = [
        {"path": f, "contents": base64.b64encode((copy / f).read_bytes()).decode()}
        for f, d in send.items()
        if d != "deleted"
    ]
    removals = [{"path": f} for f, d in send.items() if d == "deleted"]
    mutation = "mutation($input: CreateCommitOnBranchInput!) { createCommitOnBranch(input: $input) { commit { oid } } }"
    headline, _, rest = title.partition("\n")
    payload = {
        "query": mutation,
        "variables": {
            "input": {
                "branch": {"repositoryNameWithOwner": repo.github, "branchName": target},
                "expectedHeadOid": head,
                "message": {
                    "headline": headline,
                    "body": (rest.strip() or body.strip()) if onto_base else rest.strip(),
                },
                "fileChanges": {"additions": additions, "deletions": removals},
            }
        },
    }
    try:
        out = json.loads(gh("api", "graphql", "--input", "-", stdin=json.dumps(payload)))
        oid = ((out.get("data") or {}).get("createCommitOnBranch") or {}).get("commit", {}).get("oid")
        if not oid:
            raise OpsquireError(f"GitHub refused the commit: {json.dumps(out.get('errors') or out)[:400]}")
        if rebuilt:
            ref = f"repos/{repo.github}/git/refs/heads/{branch}"
            gh("api", "-X", "PATCH", ref, "-f", f"sha={oid}", "-F", "force=true")
    except BaseException:
        if created:
            # The branch was made for this commit only; left behind it would block the next try under the same name.
            with contextlib.suppress(OpsquireError):
                gh("api", "-X", "DELETE", f"repos/{repo.github}/git/refs/heads/{target}")
        raise
    if rebuilt:
        with contextlib.suppress(OpsquireError):
            gh("api", "-X", "DELETE", f"repos/{repo.github}/git/refs/heads/{target}")
    state.pop("rebase", None)
    existing = gh("pr", "list", "--repo", repo.github, "--head", branch, "--state", "open", "--json", "url")
    urls = [p["url"] for p in json.loads(existing or "[]")]
    if urls or onto_base:
        url = urls[0] if urls else ""
    else:
        create = ["pr", "create", "--repo", repo.github, "--base", base, "--head", branch]
        url = gh(*create, "--title", headline, "--body", body).strip().splitlines()[-1]
    state |= {"branch": branch, "title": title, "pr": url, "commit": oid, "pushed": pushed | send}
    write_json(copy / STATE, state)
    return summary(repo, state, changed, deleted, left_out)


def summary(
    repo: Repo, state: dict[str, Any], changed: list[str], deleted: list[str], left_out: list[str]
) -> dict[str, Any]:
    base = state.get("base", repo.base)
    return {
        "repo": repo.name,
        "branch": state["branch"],
        "base": base,
        "commit": state["commit"],
        "url": state["pr"],
        "changed": changed,
        "deleted": deleted,
        "left_out": left_out,
        "auto_deploy_base": base in repo.auto_deploy or state["branch"] in repo.auto_deploy,
    }


def blob_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def branch_head(repo: Repo, branch: str) -> str | None:
    exe = shutil.which("gh")
    if not exe:
        raise OpsquireError("the GitHub CLI (gh) is not installed or not on PATH")
    r = subprocess.run(
        [exe, "api", f"repos/{repo.github}/git/ref/heads/{branch}", "--jq", ".object.sha"],
        capture_output=True,
        text=True,
    )
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def remote_tip(repo: Repo, base: str, where: Path | None = None) -> str | None:
    """The branch's commit on the remote right now, read without writing anything; None when it cannot be reached.
    `where` is a repository whose `origin` to ask (the operator's checkout); by default `repo.remote` itself."""
    exe = shutil.which("git")
    if not exe:
        return None
    cmd = [exe, "-C", str(where), "ls-remote", "origin"] if where else [exe, "ls-remote", repo.remote]
    if where and not where.is_dir():
        return None
    r = subprocess.run([*cmd, f"refs/heads/{base}"], capture_output=True, text=True)
    return r.stdout.split()[0] if r.returncode == 0 and r.stdout.strip() else None


def stale_copy_note(copy: Path) -> str:
    """`checkout` fetches the clone first, but quietly goes on from the last fetch when it cannot reach the remote,
    and a reused copy stays at the commit it was made from."""
    state = copy_state(copy)
    repo = get_repo(state["repo"])
    tip = remote_tip(repo, state["base"])
    if not tip or tip == state["base_sha"]:
        return ""
    return (
        f"{copy} is {state['base']} at {state['base_sha'][:10]} but the remote is at {tip[:10]}, so its code is old. "
        f"Run `opsquire repo sync {copy}` to move it and its edits to the newer {state['base']}"
    )


def sync(copy: Path) -> dict[str, Any]:
    """Move a copy to the tip of its base branch and make that the base `pr` compares with. The copy's edits (staged
    first, so new files count) are merged three-way onto the tip from the commit the copy was made from, whatever
    its HEAD is by now; a conflict stays in its file as markers and in the index as an unmerged path, which `pr`
    refuses. What `pr` pushed was against the old base, so nothing counts as pushed afterwards and a PR branch of
    this copy's own is rebuilt on the new base by the next `pr`. Ctrl-C waits for the merge, and a merge that fails
    puts the copy back as it was."""
    state = copy_state(copy)
    repo = get_repo(state["repo"])
    base = state.get("base", repo.base)
    if not (copy / ".git").exists():
        raise OpsquireError(
            f"{copy} was made before copies had git of their own and cannot be moved; run `opsquire repo checkout "
            f"{repo.name}` and redo its edits there"
        )
    conflicts = unmerged(copy)
    if conflicts:
        raise OpsquireError(conflict_note(copy, conflicts))
    if not fetch(repo, base):
        raise OpsquireError(
            f"could not fetch {base} of {repo.name}; run `opsquire repo clone {repo.name}` in your own terminal (it "
            f"fetches), then `opsquire repo sync {copy}` again"
        )
    old, tip = state["base_sha"], clone_git(repo, "rev-parse", f"origin/{base}").strip()
    result: dict[str, Any] = {"copy": str(copy), "base": base, "from": old, "to": tip, "conflicts": []}
    if tip == old:
        return result
    env = os.environ | NO_LFS
    head = git(copy, "rev-parse", "HEAD").strip()
    git(copy, *CLONE_GIT, "add", "-A", env=env)
    edits = git(copy, "write-tree").strip()
    sides = {f"GITHEAD_{edits}": "this copy", f"GITHEAD_{tip}": f"origin/{base}"}
    with signals_held():
        try:
            try:
                git(copy, *CLONE_GIT, "merge-recursive", old, "--", edits, tip, env=env | sides)
            except OpsquireError:
                result["conflicts"] = unmerged(copy)
                if not result["conflicts"]:
                    raise
            git(copy, "update-ref", "--no-deref", "HEAD", tip)
            if not result["conflicts"]:
                git(copy, "reset", "-q", "--intent-to-add")
            state["base_sha"] = tip
            if state.get("commit"):
                state["pushed"] = {}
                if state.get("branch") == base:
                    del state["commit"]
                else:
                    state["rebase"] = True
            write_json(copy / STATE, state)
        except BaseException:
            with contextlib.suppress(OpsquireError):
                git(copy, "read-tree", "--reset", "-u", edits, env=env)
                git(copy, "update-ref", "--no-deref", "HEAD", head)
                git(copy, "reset", "-q", "--intent-to-add")
            raise
    return result


def freshness(repo: Repo) -> str:
    """Where the operator's own checkout stands against origin, for anyone tempted to read code from it."""
    try:
        branch = git(repo.path, "rev-parse", "--abbrev-ref", "HEAD").strip()
    except OpsquireError:
        return "unknown"
    tip = remote_tip(repo, repo.base, repo.path)
    if not tip:
        return f"{branch}, origin not reachable"
    if git(repo.path, "rev-parse", "HEAD").strip() == tip:
        return f"{branch}, up to date"
    try:
        behind = git(repo.path, "rev-list", "--count", f"HEAD..{tip}").strip()
    except OpsquireError:
        return f"{branch}, behind origin/{repo.base}: not fetched"
    return f"{branch}, {behind} behind origin/{repo.base}"


def overlapping_prs(copy: Path, mine: set[str] | None = None) -> list[dict[str, Any]]:
    """Open PRs of others that change a file this copy changes (`mine`, when the caller already has them): read them
    before building on the same code. Advice only; if GitHub cannot be asked, nothing is reported."""
    state = copy_state(copy)
    repo = get_repo(state["repo"])
    if mine is None:
        changed, deleted = changes(copy)
        mine = {*changed, *deleted}
    if not mine:
        return []
    fields = "number,url,author,headRefName,files"
    try:
        prs = json.loads(gh("pr", "list", "--repo", repo.github, "--state", "open", "--limit", "200", "--json", fields))
    except (OpsquireError, ValueError):
        return []
    out = []
    for pr in prs:
        shared = sorted(mine & {str(f.get("path")) for f in pr.get("files") or []})
        if shared and pr.get("headRefName") != state.get("branch"):
            author = (pr.get("author") or {}).get("login", "")
            out.append({"url": pr.get("url"), "author": author, "branch": pr.get("headRefName"), "files": shared})
    return out


def drop(owner: str) -> None:
    """Remove every repo copy of an ask (when the ask is finished); the clones stay for the next checkout."""
    shutil.rmtree(copies_dir(owner), ignore_errors=True)
    for repo in registry().values():
        prune_worktrees(repo)
    parent = main_home() / COPIES
    if parent.is_dir() and not any(parent.iterdir()):
        parent.rmdir()


LEFTOVER_KEEP_S = 86400.0
PATCH_KEEP_DAYS = 90
EXPORT_GAP_S = 2.0
CTIME_SLACK_S = 1.0


@dataclass
class CopyScan:
    last_written: float
    size: int
    unpushed: list[str] | None


def scan_copy(copy: Path) -> CopyScan:
    """When a copy was last written, its size, and the edits in it that never reached GitHub (None when its base
    commit cannot be read). Only files that may have been edited are hashed: written after the export, or with an
    mtime other than the archive's (so `cp -p` and touch-backs still count). The kernel stamps ctime from a coarse
    clock that can lag time.time() by milliseconds, so anything changed within CTIME_SLACK_S of the export is hashed
    too; hashing only confirms, it never makes a file count as edited."""
    state = copy_state(copy)
    files: list[tuple[str, os.stat_result]] = []
    last = (copy / STATE).lstat().st_mtime
    size = 0
    for root, dirs, names in os.walk(copy):
        st = Path(root).lstat()
        last = max(last, st.st_mtime, st.st_ctime)
        rel = Path(root).relative_to(copy)
        for n in [*names, *(d for d in dirs if (Path(root) / d).is_symlink())]:
            if rel == Path(".") and n == STATE:
                continue
            if rel == Path(".") and n == ".git":
                continue
            st = (Path(root) / n).lstat()
            last = max(last, st.st_mtime, st.st_ctime)
            size += st.st_size
            files.append((str(rel / n), st))
    exported = state.get("extracted")
    if not isinstance(exported, (int, float)):
        exported = export_end(sorted(st.st_ctime for _, st in files))
    archive_mtime = Counter(int(st.st_mtime) for _, st in files).most_common(1)[0][0] if files else 0
    try:
        base = base_blobs(state)
        keep = {f for f in candidates(copy) if not ignored(f)}
    except OpsquireError:
        return CopyScan(last, size, None)
    maybe = [
        f
        for f, st in files
        if f in keep and (st.st_ctime > exported - CTIME_SLACK_S or int(st.st_mtime) != archive_mtime)
    ]
    pushed: dict[str, str] = state.get("pushed") or {}
    unpushed = [
        f
        for f in maybe
        if base.get(f) != blob_sha(copy / f) and ((copy / f).is_symlink() or pushed.get(f) != blob_digest(copy / f))
    ]
    unpushed += sorted(f for f in base if not os.path.lexists(copy / f) and pushed.get(f) != "deleted")
    return CopyScan(last, size, unpushed)


def written_since(copy: Path, cutoff: float) -> bool:
    """Stops at the first write after `cutoff`, so a copy in use costs a few stats, not a walk."""
    for root, _, names in os.walk(copy):
        for p in (Path(root), *(Path(root) / n for n in names)):
            st = p.lstat()
            if max(st.st_mtime, st.st_ctime) >= cutoff:
                return True
    return False


def export_end(ctimes: list[float]) -> float:
    """For copies made before checkout recorded the time: the end of the burst of writes that unpacked them."""
    if not ctimes:
        return 0.0
    end = ctimes[0]
    for c in ctimes:
        if c - end > EXPORT_GAP_S:
            break
        end = c
    return end


def base_blobs(state: dict[str, Any]) -> dict[str, str]:
    """Path -> blob id of the copy's base commit, from opsquire's clone; copies exported before the clone existed
    (2026-11-29) were made from the operator's checkout, so that is where their commit is when the clone lacks it."""
    repo = get_repo(state["repo"])
    try:
        listing = clone_git(repo, "ls-tree", "-r", "-z", state["base_sha"])
    except OpsquireError:
        listing = git(repo.path, "ls-tree", "-r", "-z", state["base_sha"])
    out = {}
    for line in listing.split("\0"):
        if line:
            meta, path = line.split("\t", 1)
            if meta.split()[1] == "blob":
                out[path] = meta.split()[2]
    return out


def remove_copy(copy: Path) -> None:
    """Renamed out of the way first, so an interrupted removal leaves a leftover the next prune clears, never a
    half copy that looks real."""
    gone = copy.with_name(f".{copy.name}.prune.tmp")
    copy.rename(gone)
    shutil.rmtree(gone, ignore_errors=True)


RESTORE = "restore: "


def patch_path(copy: Path) -> Path:
    return main_home() / COPIES / PATCHES / f"{copy.name}.patch"


def write_diff(out: Path, copy: Path, sha: str, paths: list[str], where: Path) -> None:
    """The copy's `paths` against commit `sha` of the repository at `where`, as a patch. The index and the new
    objects are scratch ones, so `where` (the clone, or the operator's checkout) is only read."""
    with tempfile.TemporaryDirectory() as scratch:
        (Path(scratch) / "objects").mkdir()
        env = os.environ | {
            "GIT_INDEX_FILE": f"{scratch}/index",
            "GIT_OBJECT_DIRECTORY": f"{scratch}/objects",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(where / git(where, "rev-parse", "--git-path", "objects").strip()),
        }
        tree = f"--work-tree={copy}"
        git(where, tree, "read-tree", sha, env=env)
        index = ["update-index", "--add", "--remove", "--replace", "-z", "--stdin"]
        git(where, tree, *index, env=env, stdin="\0".join(paths))
        diff = ["diff-index", "--cached", "--binary", "--full-index", "--no-renames", f"--output={out}", sha]
        git(where, tree, *diff, env=env)


def save_patch(copy: Path, state: dict[str, Any], landed: str) -> Path:
    """Everything `pr` would commit from the copy (new, deleted, binary and force-added files; never ignored build
    output) as one patch `git apply` takes, under a header that says where it came from and how to restore it. It
    gets its name only once it is whole and not empty; anything less raises, and the caller keeps the copy."""
    repo = get_repo(state["repo"])
    base, sha = state.get("base", repo.base), state["base_sha"]
    changed, deleted = changes(copy)
    patch = patch_path(copy)
    patch.parent.mkdir(parents=True, exist_ok=True)
    tmp = patch.with_name(f".{patch.name}.{os.getpid()}.tmp")
    try:
        try:
            clone_git(repo, "cat-file", "-e", f"{sha}^{{commit}}")
            where = repo.clone
        except OpsquireError:
            where = repo.path
        write_diff(tmp, copy, sha, changed + deleted, where)
        if not tmp.stat().st_size:
            raise OpsquireError(f"git finds no difference between {copy} and its base commit")
        again = f"opsquire repo checkout {repo.name}" + ("" if base == repo.base else f" --base {base}")
        header = [
            f"copy: {copy}",
            f"repo: {repo.name}",
            f"base: {base}",
            f"base_sha: {sha}",
            f"pr: {state['pr']} ({landed})" if state.get("pr") else "pr: none",
            f"when: {iso(now())}",
            f"{RESTORE}run `{again}`, then `git -C <the new copy> apply --3way {patch}`",
        ]
        tmp.write_bytes("\n".join(header).encode() + b"\n\n" + tmp.read_bytes())
        tmp.replace(patch)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return patch


def prune_chat_copies(days: float, dry: bool = False) -> dict[str, list[dict[str, Any]]]:
    """Chat copies idle `days` or more. Deleted when every edit is on GitHub (or there never was one). With edits
    that are not: kept and reported while their PR is open (the chat may push follow-ups) or cannot be asked about;
    once the PR is merged or closed, or with no PR at all, the edits are saved as a patch under `.repos/patches/`
    and the copy is deleted, never before the patch is written. Kept and reported too when the base commit cannot
    be read to tell. An ask's copies are its own and stay; leftovers of an interrupted checkout or prune go after a
    day. A saved patch goes PATCH_KEEP_DAYS after it was written."""
    at = time.time()
    removed: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []
    patches = sorted((main_home() / COPIES / PATCHES).glob("*.patch"))
    expired = [p for p in patches if at - p.stat().st_mtime > PATCH_KEEP_DAYS * 86400]
    for patch in [] if dry else expired:
        patch.unlink()
    out = {"removed": removed, "kept": kept, "expired": [{"path": str(p)} for p in expired]}
    root = copies_dir(CHAT)
    if not root.is_dir():
        return out
    for copy in sorted(root.iterdir()):
        if copy.name.startswith("."):
            if copy.name.endswith(".tmp") and copy.is_dir() and at - copy.lstat().st_mtime > LEFTOVER_KEEP_S:
                if not dry:
                    shutil.rmtree(copy, ignore_errors=True)
                removed.append({"path": str(copy), "leftover": True})
            continue
        if not (copy / STATE).is_file():
            continue
        if written_since(copy, at - days * 86400):
            continue
        scan = scan_copy(copy)
        idle = (at - scan.last_written) / 86400
        if idle < days:
            continue
        state = copy_state(copy)
        info = {"path": str(copy), "idle_days": round(idle, 1), "pr": state.get("pr") or "", "bytes": scan.size}
        if scan.unpushed is None:
            kept.append(info | {"unpushed": None, "case": "base-unreadable"})
            continue
        if scan.unpushed:
            landed = pr_state(state["pr"]) if state.get("pr") else "none"
            info |= {"unpushed": scan.unpushed, "case": f"pr-{landed or 'unreadable'}"}
            if landed in ("open", ""):
                kept.append(info)
                continue
            try:
                info["patch"] = str(patch_path(copy) if dry else save_patch(copy, state, landed))
            except (OpsquireError, OSError) as e:
                kept.append(info | {"case": "patch-failed", "error": str(e).splitlines()[0]})
                continue
        if not dry:
            remove_copy(copy)
        removed.append({"case": "no-edits"} | info)
    if removed and not dry:
        for repo in registry().values():
            prune_worktrees(repo)
    return out


def clone(names: list[str]) -> list[dict[str, str]]:
    """Make (or fetch) opsquire's clone of each named repo, or of every registered one; for the operator's terminal,
    where creating a repository is allowed."""
    found = registry()
    for n in names:
        get_repo(n)
    out = []
    for repo in [found[n] for n in names] if names else list(found.values()):
        made = not (repo.clone / "HEAD").is_file()
        ensure_clone(repo)
        if not made:
            clone_git(repo, "fetch", "-q", "--prune", "origin")
        out.append({"repo": repo.name, "clone": str(repo.clone), "action": "cloned" if made else "fetched"})
    return out


def size_text(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"
