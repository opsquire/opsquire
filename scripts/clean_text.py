"""Words that never belong in this repository: names of companies, people and machines, and the jargon of the field
opsquire was first used in, so that it stays a generic tool. The list is secret and never leaves the maintainer's
machine: not in the repository, not in a CI secret. It is read from .private/banned-words.txt in the checkout, which git
ignores (one word or phrase per line or comma), or from OPSQUIRE_BANNED_WORDS; where neither is there, nothing is
checked, so every check runs locally.

A listed word matches with digits after it (`node` matches `node2`), never inside a longer word, and not inside a
context the maintainer allows: .private/allowed-contexts.txt (or OPSQUIRE_ALLOWED_CONTEXTS) holds one regular
expression per line, matched without case, and a word that lies wholly inside a match of one is not a hit. That file is
as secret as the list, since its patterns name listed words. The test suite checks
every file in the repository, signed_commit.py refuses a commit whose message or files hold one, export.py refuses a
release that would publish one (or that goes to a repository whose history holds one), and this script checks
everything already on a GitHub repository: its whole git history (every version of every file, every path, commit and
tag message) and its issues and pull requests with their comments, review comments and releases. Commit authors are
not checked: GitHub sets them from the account that commits.

    python3 scripts/clean_text.py OWNER/NAME"""

from __future__ import annotations

import functools
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

LIST_ENV = "OPSQUIRE_BANNED_WORDS"
ROOT = Path(__file__).resolve().parent.parent
LIST_FILE = ROOT / ".private" / "banned-words.txt"
CONTEXTS_ENV = "OPSQUIRE_ALLOWED_CONTEXTS"
CONTEXTS_FILE = ROOT / ".private" / "allowed-contexts.txt"
FETCHED = "refs/clean-text"


@functools.cache
def words() -> tuple[str, ...]:
    """The listed words, lowercased: from the environment, else the private file; none when neither is there."""
    raw = os.environ.get(LIST_ENV) or (LIST_FILE.read_text() if LIST_FILE.is_file() else "")
    return tuple(sorted({w.strip().lower() for w in re.split(r"[\n,]", raw) if w.strip()}))


@functools.cache
def contexts() -> re.Pattern[str] | None:
    """The allowed contexts as one pattern: from the environment, else the private file; blank and # lines skipped."""
    raw = os.environ.get(CONTEXTS_ENV) or (CONTEXTS_FILE.read_text() if CONTEXTS_FILE.is_file() else "")
    lines = [line.strip() for line in raw.splitlines() if line.strip() and not line.strip().startswith("#")]
    return re.compile("|".join(f"(?:{line})" for line in lines), re.IGNORECASE) if lines else None


def hits(text: str) -> list[str]:
    """The listed words in the text, each once, except where they lie inside an allowed context."""
    if not words():
        return []
    low = text.lower()
    pattern = re.compile(r"(?<![a-z0-9])(" + "|".join(map(re.escape, words())) + r")(?![a-z])")
    allowed = [m.span() for m in c.finditer(low)] if (c := contexts()) else []
    found = (m for m in pattern.finditer(low) if not any(a <= m.start() and m.end() <= b for a, b in allowed))
    return sorted({m.group(1) for m in found})


def git(cwd: Path, *args: str, stdin: str | None = None) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], input=stdin, capture_output=True, text=True, errors="replace", check=True
    ).stdout


def history_texts(refs: list[str], cwd: Path = ROOT) -> list[tuple[str, str]]:
    """(where, text) for everything in the history of `refs`: every commit message, every path and every version of
    every file."""
    log = git(cwd, "log", "--format=%h%x00%B%x01", *refs)
    commits = (e.strip("\n").split("\0", 1) for e in log.split("\x01") if e.strip())
    out = [(f"commit {sha}", msg) for sha, msg in commits]
    paths = dict(line.split(" ", 1) for line in git(cwd, "rev-list", "--objects", *refs).splitlines() if " " in line)
    out += [(f"path {path}", path) for path in paths.values()]
    kinds = git(cwd, "cat-file", "--batch-check=%(objectname) %(objecttype)", stdin="\n".join(paths) + "\n")
    for sha in (k.split()[0] for k in kinds.splitlines() if k.endswith(" blob")):
        out.append((f"file {paths[sha]} ({sha[:10]})", git(cwd, "cat-file", "blob", sha)))
    return out


def public_history(repo: str, cwd: Path = ROOT) -> list[tuple[str, str]]:
    """history_texts of every branch and tag of a GitHub repository, and its tag messages."""
    url = f"https://github.com/{repo}.git"
    git(cwd, "fetch", "-q", "--no-tags", url, f"+refs/heads/*:{FETCHED}/heads/*", f"+refs/tags/*:{FETCHED}/tags/*")
    try:
        refs = git(cwd, "for-each-ref", "--format=%(refname)%00%(objecttype)%00%(contents)%01", FETCHED)
        entries = [e.strip("\n").split("\0", 2) for e in refs.split("\x01") if e.strip()]
        tags = [(f"tag {name}", text) for name, kind, text in entries if kind == "tag"]
        return tags + (history_texts([name for name, _, _ in entries], cwd) if entries else [])
    finally:
        for name in git(cwd, "for-each-ref", "--format=%(refname)", FETCHED).split():
            git(cwd, "update-ref", "-d", name)


def gh_items(path: str) -> list[dict[str, Any]]:
    """Every item of a paginated GitHub list, through `gh api`."""
    out = subprocess.run(["gh", "api", "--paginate", path, "--jq", ".[]"], capture_output=True, text=True, check=True)
    return [json.loads(line) for line in out.stdout.splitlines() if line.strip()]


def repo_texts(repo: str) -> list[tuple[str, str]]:
    """(where, text) for the words on a GitHub repository that are not in its files: issues, pull requests,
    comments, review comments and releases."""
    out = []
    for item in gh_items(f"repos/{repo}/issues?state=all&per_page=100"):
        kind = "pull_request" if "pull_request" in item else "issue"
        out += [(f"{kind} #{item.get('number')} {part}", str(item.get(part) or "")) for part in ("title", "body")]
    for path in ("issues/comments", "pulls/comments"):
        out += [(f"comment {c.get('html_url')}", str(c.get("body") or "")) for c in gh_items(f"repos/{repo}/{path}")]
    for rel in gh_items(f"repos/{repo}/releases?per_page=100"):
        out.append((f"release {rel.get('tag_name')}", f"{rel.get('name') or ''}\n{rel.get('body') or ''}"))
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: clean_text.py OWNER/NAME", file=sys.stderr)
        return 2
    if not words():
        print(f"no word list ({LIST_FILE} or {LIST_ENV}): nothing checked", file=sys.stderr)
        return 2
    texts = public_history(argv[0]) + repo_texts(argv[0])
    bad = [f"{where}: {', '.join(listed)}" for where, text in texts if (listed := hits(text))]
    for line in bad:
        print(f"does not belong in this repository: {line}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
