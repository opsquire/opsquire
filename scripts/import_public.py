"""Bring the pull requests merged on the public repository into this private one, so the next export carries them.

    python3 scripts/import_public.py [--from opsquire/opsquire] [--dry]

It fetches the public main and takes, oldest first, every commit after the newest export that no commit here names
yet. Each one's change is applied onto this repository's main and sent as a GitHub-signed commit with the same
message, its author as co-author, and a last line naming the public commit, which is how scripts/export.py knows it
came in. It refuses when the checkout is not a clean origin/main or when a change does not apply cleanly; then
apply that change by hand in a copy, resolve it, and commit it with scripts/signed_commit.py, ending the message with
the same last line. --dry shows what would come in and changes nothing."""

from __future__ import annotations

import argparse
import base64
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import export
import signed_commit

ROOT = Path(__file__).resolve().parent.parent


def git(*args: str, env: dict[str, str] | None = None) -> str:
    r = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, env=env)
    if r.returncode:
        raise export.ExportError(f"git {' '.join(args[:2])} failed: {(r.stderr or r.stdout).strip()}")
    return r.stdout


def message(source: str, sha: str) -> list[str]:
    subject, author, body = git("log", "-1", "--format=%s%x00%an <%ae>%x00%b", sha).split("\x00", 2)
    trailer = f"Co-authored-by: {author}"
    lines = [body.strip()] if body.strip() else []
    lines.append("\n".join(([] if trailer in body else [trailer]) + [f"Imported from {source}@{sha}"]))
    return [subject.strip(), *lines]


def tree_changes(before: str, after: str) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    additions, deletions = [], []
    fields = git("diff-tree", "-r", "-z", "--no-renames", "--name-status", before, after).split("\0")
    for code, path in zip(fields[::2], fields[1::2], strict=False):
        if not path:
            continue
        if code.startswith("D"):
            deletions.append({"path": path})
        else:
            additions.append({"path": path, "contents": base64.b64encode(blob(f"{after}:{path}")).decode()})
    return additions, deletions


def blob(spec: str) -> bytes:
    return subprocess.run(["git", "-C", str(ROOT), "show", spec], capture_output=True, check=True).stdout


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("--from", dest="source", default=export.PUBLIC, help=f"the public repository ({export.PUBLIC})")
    p.add_argument("--dry", action="store_true", help="show what would come in and change nothing")
    a = p.parse_args(argv)
    try:
        if git("status", "--porcelain", "--untracked-files=no").strip():
            raise export.ExportError("the checkout has uncommitted changes: commit or drop them first")
        git("fetch", "-q", "origin", "main")
        head = git("rev-parse", "HEAD").strip()
        if head != git("rev-parse", "origin/main").strip():
            raise export.ExportError("HEAD is not origin/main: bring the checkout up to date first")
        todo = export.pending(a.source)
        if not todo:
            print(f"nothing to import: every change on {a.source} main came from an export or is already here")
            return 0
        slug = signed_commit.repo_slug(ROOT)
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
            git("read-tree", head, env=env)
            tree, oid = git("rev-parse", f"{head}^{{tree}}").strip(), head
            for sha in todo:
                patch = git("diff", "--binary", "--full-index", f"{sha}^", sha)
                applied = subprocess.run(
                    ["git", "-C", str(ROOT), "apply", "--cached", "--3way"],
                    input=patch,
                    capture_output=True,
                    text=True,
                    env=env,
                )
                conflicts = sorted({rec.split("\t", 1)[1] for rec in git("ls-files", "-u", env=env).splitlines()})
                if applied.returncode or conflicts:
                    raise export.ExportError(
                        f"{sha[:10]} does not apply cleanly here ({', '.join(conflicts) or applied.stderr.strip()}): "
                        f"apply it by hand and end the commit message with 'Imported from {a.source}@{sha}'"
                    )
                after = git("write-tree", env=env).strip()
                additions, deletions = tree_changes(tree, after)
                lines = message(a.source, sha)
                bad = signed_commit.unclean(lines, additions)
                if bad:
                    raise export.ExportError("words that never belong in this repository: " + "; ".join(bad))
                print(f"{sha[:10]} {lines[0]}: {len(additions)} files to write, {len(deletions)} to delete")
                if not a.dry:
                    oid = signed_commit.create_commit(
                        slug, "main", oid, lines[0], "\n\n".join(lines[1:]), additions, deletions
                    )
                    print(f"  committed {oid[:10]}")
                tree = after
        if a.dry:
            print(f"(--dry: {len(todo)} commit(s) would come in, nothing was sent)")
            return 0
        git("fetch", "-q", "origin", "main")
        git("merge", "-q", "--ff-only", "origin/main")
        print(f"\n{len(todo)} commit(s) imported; this checkout is at {oid[:10]}. The next export carries them.")
    except (export.ExportError, signed_commit.SignedCommitError) as e:
        print(f"import: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
