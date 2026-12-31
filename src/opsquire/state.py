"""The home as one picture: every task, run, ask and close folded into threads (the stories work belongs to), with
per-task suggestions (stale, awaiting close, possibly superseded) and the targets and general scripts they touch.
`opsquire ui` serves it; `opsquire threads` prints it. Threads come from the `thread` field in meta.json or, failing
that, are inferred from the session that created the tasks, the asks that produced them, plans, supersession, shared
PR or Slack links, and task ids mentioned in purposes and close notes."""

from __future__ import annotations

import datetime as dt
import re
import shlex
from pathlib import Path
from typing import Any

from . import chatread, handover, locks, policy, repos, schedule
from .docs import final_mode, run_stats
from .lint import asks_first, last_lint
from .model import (
    NOT_STARTED,
    Meta,
    OpsquireError,
    Task,
    all_task_folders,
    author_key,
    by_file,
    code_version,
    home_dir,
    is_last_stage,
    iso,
    load_task,
    next_stage,
    now,
    offboarded_folders,
    parse_iso,
    read_json,
    validate_outcome,
    var_dir,
)
from .query import all_runs, runs_for, task_status, used_by

TASK_ID_RE = re.compile(r"\b\d{8}-\d{4}_[a-z0-9-]+_[a-z0-9-]+\b")
CLOSED = {"done", "partial", "abandoned", "superseded", "archived"}
HANDOVER_CLOSED = {"draft", "abandoned", "superseded", "archived"}
STALE_NEVER_RUN_DAYS = 7
INBOX_STALE_DAYS = 3.0
STALE_AFTER_FAILURE_DAYS = 3
RERUN_HEAVY = 3.0
READ_VERSIONS_HEAVY = 3


class Union:
    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def join(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


def load_asks() -> list[dict[str, Any]]:
    folder = var_dir() / "asks"
    out: list[dict[str, Any]] = []
    for p in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            rec = read_json(p)
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def infer_threads(tasks: list[Task], asks: list[dict[str, Any]]) -> dict[str, str]:
    """Task id -> thread id. Explicit threads are never merged with a different explicit thread; inferred groups are
    named after their earliest task."""
    by_id = {t.id: t for t in tasks}
    explicit = {t.id: t.meta.thread for t in tasks if t.meta and t.meta.thread}
    u = Union()
    edges: list[tuple[str, str]] = []
    by_author: dict[str, list[str]] = {}
    for t in tasks:
        if t.kind == "general" or not t.meta:
            continue
        key = author_key(t.meta.author)
        if key:
            by_author.setdefault(key, []).append(t.id)
        for step in t.meta.steps or []:
            for other in (step.get("task"), step.get("on_failure")):
                if other in by_id:
                    edges.append((t.id, str(other)))
        if t.meta.superseded_by in by_id:
            edges.append((t.id, str(t.meta.superseded_by)))
        mentioned = set(TASK_ID_RE.findall(t.meta.purpose))
        if t.meta.outcome:
            mentioned |= set(TASK_ID_RE.findall(str(t.meta.outcome.get("note", ""))))
        if t.meta.abandoned_reason:
            mentioned |= set(TASK_ID_RE.findall(t.meta.abandoned_reason))
        edges += [(t.id, m) for m in mentioned if m in by_id and m != t.id]
    for group in by_author.values():
        edges += [(group[0], other) for other in group[1:]]
    by_link: dict[str, list[str]] = {}
    for t in tasks:
        for link in t.meta.links if t.meta else []:
            by_link.setdefault(link.rstrip("/"), []).append(t.id)
    for group in by_link.values():
        edges += [(group[0], other) for other in group[1:]]
    by_session: dict[str, list[str]] = {}
    for ask in asks:
        ids = [x for x in ask.get("task_ids") or [] if x in by_id and created_during(by_id[x], ask)]
        key = str(ask.get("session") or ask.get("ask_id"))
        by_session.setdefault(key, []).extend(ids)
        if ask.get("copies"):
            by_session.setdefault(str(ask["copies"]), []).extend(ids)
    for group in by_session.values():
        edges += [(group[0], other) for other in group[1:]]
    for a, b in edges:
        ea, eb = explicit.get(a), explicit.get(b)
        if ea and eb and ea != eb:
            continue
        u.join(a, b)
    groups: dict[str, list[str]] = {}
    for t in tasks:
        if t.kind != "general":
            groups.setdefault(u.find(t.id), []).append(t.id)
    out: dict[str, str] = {}
    for members in groups.values():
        names = sorted({explicit[m] for m in members if m in explicit})
        thread = names[0] if names else min(members)
        for m in members:
            out[m] = explicit.get(m, thread)
    return out


def created_during(task: Task, ask: dict[str, Any]) -> bool:
    """An ask's record lists every task id its agent mentioned; only the ones it created belong to its thread."""
    created = task.meta.created if task.meta else ""
    return bool(created) and str(ask.get("started", "")) <= created <= str(ask.get("ended") or "9")


def thread_title(thread_id: str, members: list[Task]) -> str:
    if not TASK_ID_RE.match(thread_id):
        return thread_id.replace("-", " ")
    first = min(members, key=lambda t: t.id)
    name = first.id.split("_", 2)[-1].replace("-", " ")
    areas = sorted({t.meta.area for t in members if t.meta})
    return f"{name} ({', '.join(areas)})" if areas else name


def days_since(stamp: str | None, at: dt.datetime) -> float:
    if not stamp:
        return 0.0
    try:
        return (at - parse_iso(stamp)).total_seconds() / 86400
    except ValueError:
        return 0.0


def has_result(folder: Path) -> bool:
    path = folder / "design.md"
    try:
        return by_file(
            "result", path, lambda: any(line.startswith("## Result") for line in path.read_text().splitlines())
        )
    except OSError:
        return False


def read_or_none(path: Path) -> str | None:
    try:
        return path.read_text()
    except OSError:
        return None


def changed_since_lint(task: Task, status: str) -> bool:
    """A handed-over task (its lint passed once) whose files changed since, often a general script it uses edited
    for another task. It stays in the inbox: the runner lints the exact files again before it runs anything."""
    return status == "draft" and task.meta is not None and bool((last_lint(task) or {}).get("ok"))


def suggestions(
    task: Task, status: str, runs: list[dict[str, Any]], tasks: list[Task], at: dt.datetime, stats: dict[str, Any]
) -> list[dict[str, str]]:
    """What a task's record suggests about it; the UI shows these with their evidence, nothing acts on them."""
    out: list[dict[str, str]] = []
    m = task.meta
    if task.kind == "general" or task.raw.get("archived"):
        return out
    if m is None:
        if status == "draft" and (last_lint(task) or {}).get("ok"):
            out.append({"kind": "broken", "text": f"was ready, now its meta.json is invalid: {'; '.join(task.errors)}"})
        return out
    last = runs[-1] if runs else None
    final = final_mode(task)
    ok_final = [r for r in runs if r.get("status") == "ok" and r.get("mode") == final]
    if m.changes_prod and status == "done" and not m.outcome:
        out.append(
            {
                "kind": "awaiting-close",
                "text": "an apply run finished ok; record how it really ended with `opsquire close`",
            }
        )
    if m.outcome and m.outcome.get("state") != "abandoned" and m.changes_prod and not has_result(task.folder):
        out.append({"kind": "no-result", "text": "design.md has no `## Result` section saying what ended up live"})
    if status in ("ready", "draft") and not runs:
        age = days_since(m.created, at)
        if age >= STALE_NEVER_RUN_DAYS:
            out.append(
                {"kind": "stale", "text": f"never run, created {age:.0f} days ago; close it abandoned or run it"}
            )
    if (
        status not in CLOSED
        and m.changes_prod
        and last
        and last.get("status") in ("failed", "partial", "timed_out", "interrupted")
    ):
        age = days_since(str(last.get("ended") or last.get("started")), at)
        if age >= STALE_AFTER_FAILURE_DAYS:
            out.append(
                {
                    "kind": "stale",
                    "text": f"last run {last.get('status')} {age:.0f} days ago and nothing since; close or fix it",
                }
            )
    if status not in CLOSED and not ok_final and m.uses:
        newer = [
            t.id
            for t in tasks
            if t.meta
            and t.id > task.id
            and t.kind == task.kind
            and t.meta.area == m.area
            and set(t.meta.uses) == set(m.uses)
        ]
        if newer:
            out.append(
                {
                    "kind": "superseded",
                    "text": f"a newer task in the same area uses the same scripts: {newer[-1]}; superseded?",
                }
            )
    if stats["ok"] and len(runs) / stats["ok"] > RERUN_HEAVY:
        out.append(
            {
                "kind": "rerun-heavy",
                "text": f"{len(runs)} runs for {stats['ok']} ok {final}: debugged by rerunning; fix the task",
            }
        )
    elif not stats["ok"] and len(runs) >= RERUN_HEAVY:
        out.append({"kind": "rerun-heavy", "text": f"{len(runs)} runs, none ok in {final} mode"})
    elif not m.changes_prod and stats["versions"] >= READ_VERSIONS_HEAVY:
        out.append(
            {
                "kind": "rerun-heavy",
                "text": f"{len(runs)} runs over {stats['versions']} script versions: a read task should gather "
                "everything in one run",
            }
        )
    return out


def agent_work(tasks: list[Task], asks: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per task: how many asks produced it, how many parallel pieces, and what the agents cost (an ask's cost is
    shared evenly between the tasks it created)."""
    out: dict[str, dict[str, Any]] = {}
    by_id = {t.id: t for t in tasks}
    for a in asks:
        made = [x for x in a.get("task_ids") or [] if x in by_id and created_during(by_id[x], a)]
        if not made:
            continue
        share = float(a.get("cost_usd") or 0) / len(made)
        pieces = len(a.get("pieces") or [])
        for tid in made:
            rec = out.setdefault(tid, {"asks": 0, "pieces": 0, "cost_usd": 0.0, "operator_s": 0.0})
            rec["asks"] += 1
            rec["pieces"] += pieces
            rec["cost_usd"] = round(rec["cost_usd"] + share, 2)
    for t in tasks:
        if t.meta and " piece " in t.meta.author:
            rec = out.setdefault(t.id, {"asks": 0, "pieces": 0, "cost_usd": 0.0, "operator_s": 0.0})
            rec["pieces"] = max(rec["pieces"], 1)
    return out


def is_settled(view: dict[str, Any], last_run: dict[str, Any] | None) -> bool:
    """A task is settled when its end is recorded: closed, retired, or a read-only task that ran ok. A changing task
    whose apply ran ok still waits for `opsquire close` to say what really ended up live, and a done task that failed
    since is open again."""
    status = str(view["status"])
    if status not in CLOSED or failed_since_settled(view, last_run):
        return False
    return bool(view["outcome"]) or not view["changes_prod"] or status in ("superseded", "archived")


def failed_since_settled(view: dict[str, Any], last_run: dict[str, Any] | None) -> bool:
    """A done task run again after it settled (a read task reused for a new request, say) whose last run did not end
    ok. Closing the task again, or a later run that ends ok, settles it again."""
    if view["status"] not in ("done", "partial") or last_run is None or last_run.get("status") in ("ok", "running"):
        return False
    return str(last_run.get("started") or "") > str((view["outcome"] or {}).get("closed") or "")


def needs_decision(view: dict[str, Any], last_run: dict[str, Any] | None, busy: set[str]) -> bool:
    """Whether a task waits on a decision about how it ended (the console's "Needs a decision", what `opsquire judge
    --due` judges): open, not a general script, not archived, not waiting in the inbox or in a schedule, nothing of
    it running (`busy`), and either a suggestion about it or a last run that did not end ok."""
    if view["settled"] or view["kind"] == "general" or view["archived"] or view["in_schedule"] or view["id"] in busy:
        return False
    if view["suggestions"]:
        return True
    return last_run is not None and last_run.get("status") not in ("ok", "running")


def argv_of(run: dict[str, Any]) -> list[str]:
    return [str(x) for x in run.get("argv") or []]


def walked_every_stage(meta: Meta, run: dict[str, Any]) -> bool:
    return run.get("mode") == "apply" and run.get("status") == "ok" and is_last_stage(meta, argv_of(run))


def next_mode(task: Task, runs: list[dict[str, Any]], status: str) -> str | None:
    """The run the operator owes a task: its first read or dry run when it is ready and never ran, a read again when
    the last one did not end ok and its scripts changed since, the apply after a dry run of its current scripts that
    ended ok, the verify check after an apply that did not close the task (or when the judge asked for it), else a
    fresh dry run. A staged task owes its check only after an ok apply of its last stage: before that it owes the
    stage walk, and a verify run early changes nothing. None when nothing waits: a run still in progress (an apply runs
    its own verify check when it ends ok), a read that ended ok or was not fixed since, a dry run or apply that failed
    or ended partial and was not fixed since (unless the apply owes its verify check), a verify check that ran last
    (it needs a decision), drafts and closed tasks."""
    m = task.meta
    if m is None or task.kind == "general" or status in CLOSED or status == "draft":
        return None
    runs = [r for r in runs if r.get("status") != "blocked"]
    if m.stages:
        kept = len(runs)
        while kept and runs[kept - 1].get("mode") == "verify":
            kept -= 1
        if not (kept and walked_every_stage(m, runs[kept - 1])):
            runs = runs[:kept]
    if not runs:
        return "dry" if m.changes_prod else "read"
    last = runs[-1]
    if last.get("status") == "running":
        return None
    same_scripts = code_version(last.get("files") or {}) == code_version(task.file_hashes())
    if not m.changes_prod:
        return "read" if last.get("status") != "ok" and not same_scripts else None
    judged = task.raw.get("judged") or {}
    if m.verify and judged.get("decision") == "verify":
        return "verify"
    if last.get("mode") == "dry" and last.get("status") == "ok":
        return "apply" if same_scripts else "dry"
    if last.get("mode") == "verify":
        return None
    if last.get("mode") == "apply" and last.get("status") == "ok" and not is_last_stage(m, argv_of(last)):
        return "dry"
    if last.get("mode") == "apply" and last.get("status") != "aborted" and m.verify:
        if not m.stages or walked_every_stage(m, last):
            return "verify"
    if last.get("status") in ("failed", "partial", "timed_out") and same_scripts:
        return None
    return "dry"


def same_target(a: str, b: str) -> bool:
    """Areas are kebab-case and hosts often are not: db-2 and db_2 are one machine, and db_2/nginx is on it."""
    return a.split("/")[0].replace("_", "-") == b.split("/")[0].replace("_", "-")


def waiting_run(task: Task, runs: list[dict[str, Any]], status: str) -> tuple[str | None, dict[str, Any] | None]:
    """The run this task has waiting in the inbox, and the handover that put it there if one did."""
    handed = handover.pending(task, runs) if status not in HANDOVER_CLOSED else None
    return (str(handed["mode"]), handed) if handed else (next_mode(task, runs, status), None)


def waiting_since(task: Task, runs: list[dict[str, Any]], handed: dict[str, Any] | None) -> str:
    """When the inbox item began to wait: its handover, else the last run that started something, else the day the
    task was created."""
    if handed:
        return str(handed.get("at") or "")
    started = [r for r in runs if r.get("status") != "blocked"]
    if started:
        return str(started[-1].get("ended") or started[-1].get("started") or "")
    return str(task.raw.get("created") or "")


def stale_text(task_id: str, days: float) -> str | None:
    """What an inbox item that waited too long asks of the operator; None while it is fresh."""
    if days < INBOX_STALE_DAYS:
        return None
    return (
        f"waiting {days:.0f} days. Decide: run it, `opsquire supersede {task_id} --by <newer task>`, or "
        f'`opsquire close {task_id} --outcome abandoned --note "why"`'
    )


def waiting_on(targets: list[str], exclude: str = "") -> list[dict[str, Any]]:
    """What else waits for these targets in the inbox: related runs on one machine belong in one plan or task."""
    out = []
    for folder in all_task_folders():
        task = load_task(folder)
        if task.id == exclude or task.meta is None or task.kind == "general":
            continue
        shared = [t for t in task.meta.targets if any(same_target(t, want) for want in targets)]
        if not shared:
            continue
        runs = runs_for(task.id)
        status = task_status(task, runs)
        relint = changed_since_lint(task, status)
        nxt, handed = waiting_run(task, runs, "ready" if relint else status)
        if nxt:
            why = str(handed.get("why") or "") if handed else ""
            out.append({"task_id": task.id, "next": nxt, "targets": shared, "why": why})
    return sorted(out, key=lambda it: str(it["task_id"]))


def note_shared_inbox(item: dict[str, Any], items: list[dict[str, Any]]) -> list[str]:
    """The other inbox items that touch one of this item's targets (a plan's own steps do not count)."""
    own = {str(item["task_id"]), *(str(s["task_id"]) for s in item.get("steps") or [])}
    return [
        str(other["task_id"])
        for other in items
        if str(other["task_id"]) not in own
        and any(same_target(a, b) for a in item["targets"] for b in other["targets"])
    ]


def nest_steps(inbox: list[dict[str, Any]], tasks: dict[str, Task]) -> list[dict[str, Any]]:
    """A plan in the inbox carries its waiting steps under it (in plan order, as `steps`): the operator runs the
    plan once, so its steps are not separate items. A step whose plan is not waiting stays an item of its own."""
    by_id = {str(it["task_id"]): it for it in inbox}
    nested: set[str] = set()
    for it in inbox:
        plan = tasks.get(str(it["task_id"]))
        if plan is None or plan.meta is None or plan.kind != "plan" or it.get("schedule"):
            continue
        steps = [by_id[sid] for step in plan.meta.steps or [] if (sid := str(step.get("task"))) in by_id]
        it["steps"] = [dict(st, steps=[]) for st in steps if st["task_id"] not in nested]
        nested.update(st["task_id"] for st in it["steps"])
    return [dict(it, steps=it.get("steps") or []) for it in inbox if it["task_id"] not in nested]


def schedule_members(tasks: list[Task], views: dict[str, dict[str, Any]]) -> dict[str, str]:
    """{step task: its plan} for every open plan that changes production: such a step is never an inbox item of its
    own while its schedule is open, whether the schedule waits, runs or stopped; it runs as part of the group."""
    out: dict[str, str] = {}
    for t in sorted(tasks, key=lambda t: t.id):
        if t.kind != "plan" or not t.meta or not t.meta.changes_prod:
            continue
        if views[t.id]["status"] in CLOSED:
            continue
        for spec in t.meta.steps or []:
            out[str(spec.get("task"))] = t.id
    return out


def schedule_item(
    plan: Task,
    tasks: dict[str, Task],
    by_task: dict[str, list[dict[str, Any]]],
    views: dict[str, dict[str, Any]],
    at: dt.datetime,
) -> dict[str, Any] | None:
    """A schedule's one inbox item. Whatever its steps would owe alone, the group owes one run: the pre-run (the
    plan's dry run of every step left) or the apply confirmed from that pre-run; each step's verify check runs inside
    the apply. Nothing while it runs or once it is done or closed. A step edited since the plan's lint keeps the group
    in the inbox: the pre-run lints again and the apply runs the pre-run's copy. A stopped apply leaves its finished
    steps done, and the next run resumes after them."""
    assert plan.meta
    v = views[plan.id]
    runs = by_task.get(plan.id, [])
    if v["status"] in CLOSED or any(r.get("status") == "running" for r in runs):
        return None
    done = schedule.done_steps(plan, runs)
    stop = schedule.stopped(plan, runs)
    pre = schedule.prerun(plan, runs, set(done))
    specs = schedule.specs(plan)
    nxt = "apply" if pre else "dry"
    resume_at = min(set(range(len(specs))) - set(done), default=None) if done else None
    changed = schedule.changed_since(pre["steps"]) if pre else []
    step_views = []
    for i, spec in enumerate(specs):
        sid = str(spec.get("task"))
        st, sv = tasks.get(sid), views.get(sid) or {}
        state = "done" if i in done else "stopped" if stop and stop.get("at") == i else "ready"
        if pre and i in pre["steps"]:
            state = "pre-ran" if state == "ready" else state
        step_views.append(
            {
                "i": i + 1,
                "task_id": sid,
                "purpose": sv.get("purpose") or "",
                "changes_prod": bool(sv.get("changes_prod")),
                "verify": bool(st and st.meta and st.meta.verify),
                "targets": sv.get("targets") or [],
                "args": shlex.join(str(x) for x in spec.get("args", [])),
                "state": state,
                "locked_in": plan.id,
                "next": None,
                "command": "",
                "waiting_days": None,
                "steps": [],
            }
        )
    handed = handover.pending(plan, runs)
    since = waiting_since(plan, runs, handed)
    waited = days_since(since, at)
    flag = " --apply" if nxt == "apply" else ""
    return {
        "task_id": plan.id,
        "next": nxt,
        "command": f"opsquire run {plan.id}{flag}",
        "args": "",
        "created": v["created"],
        "stages": [],
        "stage_at": None,
        "waiting_since": since,
        "waiting_days": round(waited, 1),
        "stale": stale_text(plan.id, waited),
        "author": v["author"],
        "purpose": v["purpose"],
        "changes_prod": True,
        "thread": v["thread"],
        "changed_since_lint": v["status"] == "draft",
        "targets": v["targets"],
        "applied_already": None,
        "handed": {"at": handed.get("at"), "by": handed.get("by"), "why": handed.get("why")} if handed else None,
        "steps": step_views,
        "schedule": {
            "total": len(specs),
            "done": sorted(i + 1 for i in done),
            "resume_at": resume_at + 1 if resume_at is not None else None,
            "stopped": {**stop, "at": stop["at"] + 1 if stop.get("at") is not None else None} if stop else None,
            "prerun": {"run_id": pre["run_id"], "started": pre["started"]} if pre else None,
            "changed_since_prerun": changed,
            "blocked": {"run_id": last.get("run_id"), "mode": last.get("mode"), "reason": last.get("last_error")}
            if (last := runs[-1] if runs else {}).get("status") == "blocked"
            else None,
        },
    }


def applied_already(task: Task, runs: list[dict[str, Any]]) -> str | None:
    if task.meta is None or not task.meta.changes_prod or task.kind == "general":
        return None
    same = handover.same_apply(task, runs, [])
    return handover.applied_text(same) if same else None


def with_shared_targets(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [dict(it, same_target=note_shared_inbox(it, items)) for it in items]


def agents() -> list[dict[str, Any]]:
    """The console's agent picker; a broken retinue.json leaves it empty rather than the whole page."""
    from .ask import retinue_view

    try:
        return retinue_view()
    except (OpsquireError, OSError, ValueError):
        return []


def run_view(r: dict[str, Any]) -> dict[str, Any]:
    targets = r.get("targets") or {}
    return {
        "run_id": r.get("run_id"),
        "task_id": r.get("task_id"),
        "status": r.get("status"),
        "mode": r.get("mode"),
        "argv": argv_of(r),
        "started": r.get("started"),
        "ended": r.get("ended"),
        "duration_s": r.get("duration_s"),
        "targets": {t: (v.get("status") if isinstance(v, dict) else v) for t, v in targets.items()},
        "last_error": r.get("last_error"),
        "results": r.get("results") or [],
        "usage": r.get("usage"),
        "waiting": r.get("waiting") if r.get("status") == "running" else None,
        "in_line_for": (r.get("lock") or {}).get("waiting_for") if r.get("status") == "running" else None,
        "in_line_since": (r.get("lock") or {}).get("waiting_since") if r.get("status") == "running" else None,
        "warnings": r.get("warnings") or [],
        "plan_run": r.get("plan_run"),
        "steps": [
            {k: st.get(k) for k in ("i", "task", "status", "mode", "run_id", "done_in", "last_error", "verify")}
            for st in r.get("steps") or []
        ]
        if r.get("steps") is not None
        else None,
        "total": r.get("total"),
        "current": r.get("current"),
        "prerun": r.get("prerun"),
        "frozen": (r.get("frozen") or {}).get("run_id"),
        "user": r.get("user"),
        "origin": r.get("origin"),
        "dir": (r.get("paths") or {}).get("dir"),
    }


def live_view(r: dict[str, Any], tasks: dict[str, Task], by_task: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """A run as the console shows it; a running plan also carries what its progress bar shows."""
    view = run_view(r)
    plan = tasks.get(str(r.get("task_id")))
    if r.get("status") == "running" and r.get("total") and plan is not None and plan.kind == "plan":
        view["live"] = schedule.live(plan, r, by_task)
    if r.get("status") == "running" and r.get("progress"):
        view["progress"] = r.get("progress")
    return view


def repo_slugs() -> dict[str, str]:
    """{name: owner/repo} for the home's repos, so the console can link `name#123`; {} when repos.json is unreadable."""
    try:
        return {name: r.github for name, r in repos.registry().items()}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def ask_view(a: dict[str, Any]) -> dict[str, Any]:
    return {
        "ask_id": a.get("ask_id"),
        "conversation": a.get("copies") or a.get("ask_id"),
        "status": a.get("status"),
        "started": a.get("started"),
        "ended": a.get("ended"),
        "prompt": a.get("prompt"),
        "task_ids": a.get("task_ids") or [],
        "cost_usd": a.get("cost_usd"),
        "billing": a.get("billing"),
        "model": a.get("model"),
        "agent": a.get("agent"),
        "pieces": [{"name": p.get("name"), "status": p.get("status")} for p in a.get("pieces") or []],
        "rounds": a.get("rounds") or [],
        "waiting_on": a.get("waiting_on"),
        "resets_at": a.get("resets_at"),
        "actions": a.get("actions") or [],
    }


PREPARING_DRAFT_HOURS = 24


def last_edit(task: Task) -> dt.datetime | None:
    """When a file in the task's own folders last changed."""
    stamps = [p.stat().st_mtime for p in task.files() if p.is_relative_to(task.folder)]
    return dt.datetime.fromtimestamp(max(stamps), dt.UTC) if stamps else None


def draft_window_end(task: Task) -> dt.datetime | None:
    edited = last_edit(task)
    return edited + dt.timedelta(hours=PREPARING_DRAFT_HOURS) if edited else None


def shared_edits_window_end(files: list[str]) -> dt.datetime | None:
    stamps = [p.stat().st_mtime for n in files if (p := home_dir() / n).is_file()]
    edited = dt.datetime.fromtimestamp(max(stamps), dt.UTC) if stamps else None
    return edited + dt.timedelta(hours=PREPARING_DRAFT_HOURS) if edited else None


def preparing_item(task: Task, view: dict[str, Any], ready: dict[str, Any]) -> dict[str, Any]:
    """A task its author is still writing: not handed over yet, or edited since it was handed over or ran."""
    edited = last_edit(task)
    return {
        "task_id": task.id,
        "purpose": view["purpose"],
        "author": view["author"],
        "status": view["status"],
        "edited": iso(edited) if edited else view["created"],
        "since": ready["by"],
        "own_changed": ready["own"] or ready["shared"],
    }


def stopped(runs: list[dict[str, Any]]) -> bool:
    """The operator stopped its last run before the script started, so nothing ran: run it again or abandon it."""
    return bool(runs) and runs[-1].get("status") == "interrupted" and runs[-1].get("last_error") == NOT_STARTED


def change_note(task: Task, runs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """What changed in the task's code since its last run: the handover's words when one was given since that run,
    and the files. None when it never ran or nothing changed."""
    files = handover.changed_since_run(task, runs)
    if not files:
        return None
    h = task.raw.get("handover")
    ran = [r for r in runs if r.get("status") != "blocked"]
    said = (
        str(h.get("changed") or "")
        if isinstance(h, dict) and ran and str(h.get("at") or "") > str(ran[-1].get("started") or "")
        else ""
    )
    return {"text": said, "files": files}


def with_tiers(items: list[dict[str, Any]], rules: dict[str, Any], nested: bool = False) -> list[dict[str, Any]]:
    """Each item's tier (the strictest of its targets') and whether the console starts its next run by itself; a
    step under its plan runs with the plan, never alone."""
    for item in items:
        item["tier"] = policy.task_tier([str(t) for t in item.get("targets") or []], rules)
        nxt = item.get("next")
        item["auto"] = (
            not nested
            and bool(nxt)
            and not item.get("shared_changed")
            and policy.auto_allowed(item["tier"], str(nxt), rules)
        )
        with_tiers(item.get("steps") or [], rules, nested=True)
    return items


def state(at: dt.datetime | None = None, with_offboarded: bool = False) -> dict[str, Any]:
    """Everything the UI shows, computed fresh from the home; the console builds it once per change of the home
    (snapshots.py). Offboarded tasks still shape the threads (a thread says how many of its tasks left) and count as
    users of a general script; they get a view of their own only with_offboarded, for readers of history such as
    milestones."""
    at = at or now()
    home = home_dir()
    active = [load_task(f) for f in all_task_folders()]
    gone = [load_task(f) for f in offboarded_folders()]
    gone_ids = {t.id for t in gone}
    everything = active + gone
    tasks = everything if with_offboarded else active
    runs = all_runs()
    by_task: dict[str, list[dict[str, Any]]] = {}
    for r in runs:
        by_task.setdefault(str(r.get("task_id")), []).append(r)
    asks = load_asks()
    threads_of = infer_threads(everything, asks)
    final = {t.id: final_mode(t) for t in everything}
    agents_of = agent_work(tasks, asks)
    task_views: dict[str, dict[str, Any]] = {}
    for t in tasks:
        m = t.meta
        trs = by_task.get(t.id, [])
        status = task_status(t, trs)
        stats = run_stats(trs, final)
        raw = t.raw
        task_views[t.id] = {
            "id": t.id,
            "kind": t.kind,
            "status": status,
            "area": m.area if m else raw.get("area"),
            "purpose": m.purpose if m else raw.get("purpose", ""),
            "created": m.created if m else raw.get("created"),
            "author": m.author if m else raw.get("author"),
            "changes_prod": m.changes_prod if m else bool(raw.get("changes_prod")),
            "stages": (m.stages or []) if m else [],
            "entry": m.entry if m else raw.get("entry"),
            "script": m.script if m else raw.get("script"),
            "script_args": shlex.join(m.args or []) if m else "",
            "verify": m.verify if m else raw.get("verify"),
            "targets": m.targets if m else list(raw.get("targets") or []),
            "uses": m.uses if m else [u for u in raw.get("uses") or [] if isinstance(u, str)],
            "links": m.links if m else [],
            "limits": m.limits if m else {},
            "steps": [s.get("task") for s in (m.steps or [])] if m else [],
            "outcome": raw.get("outcome") if not validate_outcome(raw.get("outcome")) else None,
            "judged": raw.get("judged"),
            "superseded_by": raw.get("superseded_by"),
            "abandoned_reason": raw.get("abandoned_reason"),
            "archived": bool(raw.get("archived")),
            "offboarded": t.id in gone_ids,
            "thread": threads_of.get(t.id),
            "thread_explicit": bool(m and m.thread),
            "runs": [str(r.get("run_id")) for r in trs],
            "stats": stats if t.kind != "general" else None,
            "meta_errors": t.errors,
            "has_design": (t.folder / "design.md").is_file(),
            "has_result": has_result(t.folder),
            "suggestions": suggestions(t, status, trs, tasks, at, stats),
            "applied_already": applied_already(t, trs),
            "asks_first": bool(m and m.changes_prod and asks_first(t)),
            "settled": False,
            "agents": agents_of.get(t.id, {"asks": 0, "pieces": 0, "cost_usd": 0.0, "operator_s": 0.0}),
            "path": str(t.folder),
            "in_schedule": None,
        }
        task_views[t.id]["settled"] = is_settled(task_views[t.id], trs[-1] if trs else None)
        task_views[t.id]["agents"]["operator_s"] = round(sum(float(r.get("duration_s") or 0) for r in trs), 1)
    by_id = {t.id: t for t in tasks}
    threads: dict[str, dict[str, Any]] = {}
    for t in tasks:
        tid = threads_of.get(t.id)
        if tid:
            threads.setdefault(tid, {"id": tid, "tasks": []})["tasks"].append(t.id)
    left: dict[str, int] = {}
    for t in gone:
        if t.id in threads_of and not with_offboarded:
            left[threads_of[t.id]] = left.get(threads_of[t.id], 0) + 1
    for tid, th in threads.items():
        members = [by_id[m] for m in th["tasks"]]
        settled = [task_views[m]["settled"] for m in th["tasks"]]
        stamps = [task_views[m]["created"] or "" for m in th["tasks"]]
        stamps += [str(r.get("ended") or r.get("started") or "") for m in th["tasks"] for r in by_task.get(m, [])]
        stamps += [str(task_views[m]["outcome"]["closed"]) for m in th["tasks"] if task_views[m]["outcome"]]
        th.update(
            {
                "title": thread_title(tid, members),
                "explicit": not TASK_ID_RE.match(tid),
                "state": "done" if all(settled) else "open",
                "started": min(stamps) if stamps else None,
                "updated": max(stamps) if stamps else None,
                "areas": sorted({task_views[m]["area"] for m in th["tasks"] if task_views[m]["area"]}),
                "targets": sorted({x for m in th["tasks"] for x in task_views[m]["targets"]}),
                "links": sorted({x for m in th["tasks"] for x in task_views[m]["links"]}),
                "result": read_or_none(home / "threads" / f"{tid}.md"),
                "suggestions": sum(len(task_views[m]["suggestions"]) for m in th["tasks"]),
                "offboarded": left.get(tid, 0),
            }
        )
    scripts = {}
    for t in tasks:
        if t.kind != "general":
            continue
        users = used_by(t.id, tasks)
        past = [u for u in used_by(t.id, gone) if u not in users]
        srun = [r for tid in [t.id, *users, *past] for r in by_task.get(tid, [])]
        scripts[t.id] = {
            "id": t.id,
            "purpose": task_views[t.id]["purpose"],
            "used_by": users,
            "used_by_offboarded": len(past),
            "lint": task_views[t.id]["status"],
            "stats": run_stats(srun, final),
        }
    held = []
    for target, hs in locks.holders().items():
        for h in hs:
            held.append(
                {
                    "target": target,
                    "run_id": h.run_id,
                    "task_id": h.task_id,
                    "mode": h.mode,
                    "token": h.token,
                    "user": h.user,
                    "since": h.since,
                    "alive": h.alive(),
                }
            )
    holds = {t.id: kept for t in tasks if (kept := handover.held(t, at))}
    wakes = [str(h["until"]) for h in holds.values() if isinstance(h.get("until"), str)]
    for t in tasks:
        if t.id in holds and task_views[t.id]["status"] not in CLOSED:
            for step in t.meta.steps or [] if t.meta else []:
                sid = str(step.get("task"))
                if sid in by_id and not handover.handed_since(by_id[sid], holds[t.id]["at"]):
                    holds.setdefault(sid, {**holds[t.id], "plan": t.id})
    for tid, kept in holds.items():
        if tid in task_views:
            task_views[tid]["held"] = kept
    in_schedule = schedule_members(tasks, task_views)
    for sid, pid in in_schedule.items():
        if sid in task_views:
            task_views[sid]["in_schedule"] = pid
    plan_of = {
        str(step.get("task")): t.id
        for t in tasks
        if t.kind == "plan" and t.meta and str(task_views[t.id]["status"]) not in CLOSED
        for step in t.meta.steps or []
    }
    known: dict[str, dict[str, Any]] = {}

    def readiness(t: Task) -> dict[str, Any]:
        """Computed only for tasks that would wait: hashing every task's files on each state build costs seconds.
        A step of a ready plan is ready with it. A general script it uses that changed since, within the draft
        window, means someone is still working on it."""
        if t.id not in known:
            known[t.id] = handover.readiness(t, by_task.get(t.id, []))
            ends = shared_edits_window_end(known[t.id]["shared"]) if known[t.id]["ready"] else None
            if ends and ends > at:
                wakes.append(iso(ends))
                known[t.id] = {**known[t.id], "ready": False}
            plan = by_id.get(plan_of.get(t.id, ""))
            if not known[t.id]["ready"] and plan is not None and readiness(plan)["ready"]:
                known[t.id] = {**known[plan.id], "by": "plan"}
        return known[t.id]

    inbox, preparing = [], []
    for t in sorted(tasks, key=lambda t: t.id, reverse=True):
        if t.id in holds or t.id in in_schedule:
            continue
        v = task_views[t.id]
        if t.kind == "plan" and t.meta and t.meta.changes_prod:
            item = schedule_item(t, by_id, by_task, task_views, at)
            if item is None:
                continue
            rd = readiness(t)
            if rd["ready"] or (item["next"] == "apply" and rd["by"] is not None):
                inbox.append({**item, "shared_changed": rd["shared"]})
            else:
                preparing.append(preparing_item(t, v, rd))
            continue
        relint = changed_since_lint(t, str(v["status"]))
        status = "ready" if relint else str(v["status"])
        task_runs = by_task.get(t.id, [])
        nxt, handed = waiting_run(t, task_runs, status)
        ends = draft_window_end(t) if status == "draft" and t.meta is not None and t.kind != "general" else None
        drafting = ends is not None and ends > at
        if ends is not None and drafting:
            wakes.append(iso(ends))
        if (nxt or drafting) and not readiness(t)["ready"]:
            preparing.append(preparing_item(t, v, readiness(t)))
            continue
        stages = t.meta.stages if t.meta else None
        if nxt in ("dry", "apply") and stages and not (handed and handed.get("args")):
            nxt = "apply"
        if nxt:
            args = handover.args_for(t, task_runs, nxt)
            same = handover.same_apply(t, task_runs, args) if nxt == "apply" else None
            since = waiting_since(t, task_runs, handed)
            waited = days_since(since, at)
            inbox.append(
                {
                    "task_id": t.id,
                    "next": nxt,
                    "command": handover.command(t.id, nxt, args),
                    "args": shlex.join(args),
                    "created": v["created"],
                    "stages": stages or [],
                    "stage_at": next_stage(t.meta, task_runs) if t.meta and stages else None,
                    "waiting_since": since,
                    "waiting_days": round(waited, 1),
                    "stale": stale_text(t.id, waited),
                    "author": v["author"],
                    "purpose": v["purpose"],
                    "changes_prod": v["changes_prod"],
                    "thread": v["thread"],
                    "changed_since_lint": relint,
                    "targets": v["targets"],
                    "applied_already": handover.applied_text(same) if same else None,
                    "handed": {"at": handed.get("at"), "by": handed.get("by"), "why": handed.get("why")}
                    if handed
                    else None,
                    "changed_note": change_note(t, task_runs),
                    "stopped": stopped(task_runs),
                    "shared_changed": readiness(t)["shared"],
                }
            )
    shown = with_tiers(with_shared_targets(nest_steps(inbox, by_id)), policy.settings())
    busy = {str(i["task_id"]) for item in shown for i in [item, *item["steps"]]}
    busy |= {str(r.get("task_id")) for r in runs if r.get("status") == "running"}
    for tid, v in task_views.items():
        mine = by_task.get(tid, [])
        v["decide"] = needs_decision(v, mine[-1] if mine else None, busy)
    return {
        "generated": iso(at),
        "wakes_at": min(wakes, default=None),
        "home": str(home),
        "inbox": shown,
        "preparing": sorted(preparing, key=lambda p: str(p["edited"]), reverse=True),
        "threads": sorted(threads.values(), key=lambda th: str(th["updated"] or ""), reverse=True),
        "tasks": task_views,
        "offboarded": len([t for t in gone if t.kind != "general"]),
        "runs": {str(r.get("run_id")): live_view(r, by_id, by_task) for r in runs},
        "asks": [ask_view(a) for a in asks],
        "unread_chats": chatread.unread(asks, chatread.load()),
        "scripts": scripts,
        "locks": held,
        "running": [str(r.get("run_id")) for r in runs if r.get("status") == "running"],
        "repos": repo_slugs(),
        "retinue": agents(),
    }
