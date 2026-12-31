from __future__ import annotations

import functools
import json
import re
from typing import Any

from .model import OpsquireError, config_path, creds_path, read_json

MIN_SECRET_LEN = 6
MASK_KEY = "mask_patterns"
PRIVATE_KEY = "private_key"
KEY_BLOCK = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:(?P<end>-----END [A-Z0-9 ]*PRIVATE KEY-----)|\Z)", re.DOTALL
)
KEY_END = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----")
TOKENS = [
    (
        "authorization",
        re.compile(r"(?P<keep>(?i:authorization)['\"]?[ \t]*:[ \t]*['\"]?(?i:bearer|basic)[ \t]+)[A-Za-z0-9._~+/=-]+"),
    ),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})\b")),
    ("slack_token", re.compile(r"\bxox[abpors]-[A-Za-z0-9-]{10,}")),
    ("api_key", re.compile(r"(?<![\w-])sk-[A-Za-z0-9_-]{29,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")),
]


def _load(required: bool) -> tuple[Any, str]:
    """The credentials file and a note. A task that declares no credentials runs even where the file cannot be read
    (an agent sandbox denies it): nothing is passed to it, only the redaction of known values is lost, and the note
    goes into the run record."""
    path = creds_path()
    try:
        with path.open() as f:
            return json.load(f), ""
    except FileNotFoundError:
        return None, ""
    except (OSError, json.JSONDecodeError) as e:
        if required or isinstance(e, json.JSONDecodeError):
            raise OpsquireError(f"cannot read {path}: {type(e).__name__}") from None
        return None, f"{path} not readable ({type(e).__name__}); no credentials needed, output not redacted"


def _leaves(node: Any, prefix: str = "") -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(node, dict):
        for k, v in node.items():
            out.update(_leaves(v, f"{prefix}.{k}" if prefix else str(k)))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            out.update(_leaves(v, f"{prefix}.{i}"))
    elif isinstance(node, (str, int, float)) and not isinstance(node, bool):
        out[prefix] = str(node)
    return out


class Secrets:
    def __init__(self, required: bool = True) -> None:
        data, self.note = _load(required)
        self.leaves = _leaves(data)

    def resolve(self, wanted: dict[str, str]) -> tuple[dict[str, str], list[str]]:
        env: dict[str, str] = {}
        missing: list[str] = []
        for name, key in wanted.items():
            if key in self.leaves:
                env[name] = self.leaves[key]
            else:
                missing.append(key)
        return env, missing

    def redactor(self) -> Redactor:
        pairs = sorted(
            ((v, k) for k, v in self.leaves.items() if len(v) >= MIN_SECRET_LEN),
            key=lambda p: -len(p[0]),
        )
        return Redactor(pairs, mask_patterns()[0])


def mask_patterns() -> tuple[list[re.Pattern[str]], list[str]]:
    """The operator's own patterns (`mask_patterns` in the config file), and what is wrong with each entry that is
    not a valid regular expression, by its index: such an entry masks nothing and `opsquire doctor` fails on it."""
    try:
        raw = read_json(config_path()).get(MASK_KEY, [])
    except (OSError, ValueError, AttributeError):
        return [], []
    if not isinstance(raw, list):
        return [], [f"{MASK_KEY} is not a list of regular expressions"]
    good, bad = [], []
    for i, pattern in enumerate(raw):
        try:
            if not isinstance(pattern, str):
                raise re.error("not a string")
            good.append(re.compile(pattern))
        except re.error as e:
            bad.append(f"{MASK_KEY}[{i}] {json.dumps(pattern)}: {e}")
    return good, bad


class Redactor:
    """Known credential values first, then token-shaped strings, each replaced by `[masked:<kind>]`. A private key
    printed line by line stays masked on its stream until its END line."""

    def __init__(self, pairs: list[tuple[str, str]], custom: list[re.Pattern[str]] | None = None) -> None:
        self.pairs = pairs
        self.patterns = [(PRIVATE_KEY, KEY_BLOCK), *TOKENS, *(("custom", p) for p in custom or [])]
        self.count = 0
        self.open_keys: set[str] = set()

    def __call__(self, text: str, stream: str = "") -> str:
        for value, key in self.pairs:
            if value in text:
                self.count += text.count(value)
                text = text.replace(value, f"[REDACTED:{key}]")
        if stream in self.open_keys:
            end = KEY_END.search(text)
            if not end:
                return f"[masked:{PRIVATE_KEY}]"
            self.open_keys.discard(stream)
            text = f"[masked:{PRIVATE_KEY}]" + text[end.end() :]
        for kind, pattern in self.patterns:
            text = pattern.sub(functools.partial(self.masked, kind, stream), text)
        return text

    def masked(self, kind: str, stream: str, m: re.Match[str]) -> str:
        self.count += 1
        if kind == PRIVATE_KEY and stream and m.group("end") is None:
            self.open_keys.add(stream)
        return (m.groupdict().get("keep") or "") + f"[masked:{kind}]"
