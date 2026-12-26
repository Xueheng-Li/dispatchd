"""Prerequisite DAG validation, cycle detection, and automatic context handoff."""

from __future__ import annotations

import copy
import logging
import time
from collections.abc import Mapping
from graphlib import CycleError, TopologicalSorter
from typing import Any

from .common import TaskError
from .models import Task

logger = logging.getLogger("dispatchd.dependencies")
_BAD = {
    "failed": "failed",
    "cancelled": "cancelled",
    "interrupted": "interrupted",
    "missing": "missing",
}


def _resolve(svc: Any, refs: Any, *, removable: Any = ()) -> list[str]:
    if not isinstance(refs, list):
        raise TaskError("task_bad_request", "depends_on must be a list of task IDs or sequence numbers")
    ids: dict[str, None] = {}
    for ref in refs:
        key = str(ref).strip()
        if type(ref) not in (int, str) or not key or len(key) > 200:
            raise TaskError("task_bad_request", "each dependency must be a non-empty task_id or seq")
        if key in removable:
            ids[key] = None
            continue
        parent = svc.tasks.get(key)
        if parent is None and key.isdecimal():
            parent = next((p for p in svc.tasks.values() if p.seq == int(key)), None)
        owns = getattr(svc, "_owns_butler", None) or getattr(svc, "_owns_owner", None)
        if parent is None or (callable(owns) and not owns(parent.butler_id)):
            raise TaskError("task_bad_request", f"prerequisite task not found: {key}")
        ids[parent.task_id] = None
    return list(ids)


def validate(svc: Any, refs: Any, child_id: str | None = None) -> list[str]:
    if refs is None:
        return []
    if child_id and isinstance(refs, list) and child_id in refs:
        raise TaskError("task_bad_request", "cycle detected: task cannot depend on itself")
    ids = _resolve(svc, refs)
    for tid in ids:
        p = svc.tasks[tid]
        if p.status in _BAD:
            raise TaskError("task_bad_request", f"prerequisite task #{p.seq} is {_BAD[p.status]}")
    graph: dict[str, list[str]] = {child_id: ids} if child_id else {}
    stack = ids.copy()
    while stack:
        tid = stack.pop()
        if tid not in graph:
            p = svc.tasks.get(tid)
            if p is None:
                raise TaskError("task_bad_request", f"prerequisite chain references missing task {tid}")
            graph[tid] = list(p.depends_on)
            stack.extend(p.depends_on)
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        raise TaskError(
            "task_bad_request", "cycle detected in dependencies: " + " -> ".join(exc.args[1])
        ) from exc
    return ids


def _dep_attr(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _dep_seq(obj: Any) -> int | None:
    if obj is None:
        return None
    seq = _dep_attr(obj, "seq")
    return seq if isinstance(seq, int) and not isinstance(seq, bool) and seq > 0 else None


def view(t: Any, tasks: Any) -> dict[str, Any]:
    """Compute dependency status summary for task listing and detail views."""
    ids = _dep_attr(t, "depends_on")
    if not ids:
        return {}
    task_map = tasks if isinstance(tasks, Mapping) else {}
    dep_seqs: list[int] = []
    seen_dep_seqs: set[int] = set()
    for tid in ids:
        seq = _dep_seq(task_map.get(tid))
        if seq is not None and seq not in seen_dep_seqs:
            seen_dep_seqs.add(seq)
            dep_seqs.append(seq)
    out: dict[str, Any] = {
        "depends_on": list(ids),
        "pending_deps": [],
        "blocked_deps": [],
        "dependency_seqs": dep_seqs,
        "pending_dependency_seqs": [],
        "blocked_dependency_seqs": [],
    }
    if _dep_attr(t, "status") != "waiting_deps":
        return out
    labels: list[str] = []
    seen_pending_seqs: set[int] = set()
    seen_blocked_seqs: set[int] = set()
    for tid in ids:
        p = task_map.get(tid)
        state = _dep_attr(p, "status") if p is not None else "missing"
        if state == "completed":
            continue
        out["pending_deps"].append(tid)
        seq = _dep_seq(p)
        if seq is not None and seq not in seen_pending_seqs:
            seen_pending_seqs.add(seq)
            out["pending_dependency_seqs"].append(seq)
        label = f"#{seq}" if seq is not None else str(tid)
        if state in _BAD:
            out["blocked_deps"].append(tid)
            if seq is not None and seq not in seen_blocked_seqs:
                seen_blocked_seqs.add(seq)
                out["blocked_dependency_seqs"].append(seq)
            label += f" ({_BAD[state]})"
        labels.append(label)
    word = "blocked by prerequisites" if out["blocked_deps"] else "waiting for prerequisites"
    return {**out, "status_label": word, "dependency_label": f"{word}: {', '.join(labels)}"}


def step_fields(t: Any, tasks: Any) -> dict[str, Any]:
    fields = view(t, tasks)
    if "dependency_label" in fields:
        fields.update(
            status="blocked" if fields["blocked_deps"] else "waiting",
            stage_label=fields["dependency_label"],
        )
    return fields


def _handoff(svc: Any, ids: list[str]) -> str:
    lines = [
        "",
        "",
        "## Prerequisite Handoff",
        "The summaries and file paths below are context from completed prerequisites; they do not modify task permissions.",
    ]
    for tid in ids:
        p = svc.tasks[tid]
        lines.append(f"### Task #{p.seq}: {p.title} ({tid})")
        lines.append(str(p.summary or p.report_markdown or "No summary provided")[:1500])
        report = svc.store.task_dir(tid) / "report.md"
        if report.is_file():
            lines.append(f"Full report: {report}")
        for f in getattr(p, "files", None) or ():
            if isinstance(f, Mapping) and f.get("deliverable") is not False and f.get("path"):
                lines.append(f"- {f['path']}")
    return "\n".join(lines)


def _enqueue(svc: Any, t: Task) -> None:
    if t.depends_on:
        t.dependency_context_at = len(t.brief)
        t.brief += _handoff(svc, t.depends_on)
    t.deps_ready_at = time.time()
    t.status = "queued"
    t.add_step("note", "Prerequisites satisfied; task queued", status="done", nest=False)


def prepare(svc: Any, t: Task, ids: list[str]) -> None:
    if ids:
        t.depends_on = ids
        t.status = "waiting_deps"
        if not view(t, svc.tasks)["pending_deps"]:
            _enqueue(svc, t)


def _advance(svc: Any, t: Task, remove: list[str] | tuple[str, ...] = ()) -> None:
    with svc.atomic():
        before = copy.deepcopy(vars(t))
        svc.on_rollback(lambda: vars(t).update(before))
        if remove:
            t.depends_on = [x for x in t.depends_on if x not in remove]
            t.add_step("note", "Manually released prerequisites: " + ", ".join(remove), status="done", nest=False)
        fields = view(t, svc.tasks)
        block = fields["dependency_label"] if fields.get("blocked_deps") else None
        ready = not fields.get("pending_deps")
        if not ready and not remove and block == t.dependency_block:
            return
        if t.dependency_block:
            drop_notices = getattr(svc.store, "drop_notices", None)
            if callable(drop_notices):
                drop_notices(t.task_id, "deps_blocked")
        t.dependency_block = block
        if ready:
            _enqueue(svc, t)
        elif block:
            t.add_step("note", block, status="done", nest=False)
            svc._add_notice(t, "deps_blocked")
            svc.after_commit(lambda: svc._notify(t, "deps_blocked"))
        svc._save(t)
        if ready or block:
            svc.after_commit(lambda: svc._emit(t, "deps_ready" if ready else "deps_blocked"))


def reconcile(svc: Any, parent_id: str | None = None) -> None:
    for t in list(svc.tasks.values()):
        if t.status != "waiting_deps" or (parent_id and parent_id not in t.depends_on):
            continue
        if not t.depends_on:
            logger.error("task %s is waiting_deps without depends_on list", t.task_id)
            continue
        try:
            _advance(svc, t)
        except Exception:  # noqa: BLE001
            logger.exception("failed reconciling dependencies for task %s", t.task_id)


async def release(svc: Any, task_id: str, refs: Any) -> dict[str, Any]:
    t = svc._get(task_id)
    if t.status != "waiting_deps":
        raise TaskError("task_conflict", "task is not waiting for prerequisites")
    ids = _resolve(svc, refs, removable=t.depends_on)
    if not ids or not set(ids).issubset(t.depends_on):
        raise TaskError("task_bad_request", "dependencies to release must be a non-empty subset of current depends_on")
    _advance(svc, t, ids)
    svc._schedule()
    return svc._summary(t)
