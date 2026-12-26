"""Dual-pool task queue and scheduling mixin (L1 core).

Two pools: interactive (max_active) and background/scheduled (max_scheduled),
ordered by enqueue timestamp and task sequence while preventing concurrent runs
on the same (executor, session_id) key.
"""

from __future__ import annotations

import asyncio
import time

from .limits import MAX_SCHEDULED_DEFAULT, valid_max_active, valid_max_scheduled
from .models import ACTIVE, Task


class TaskQueue:
    """Concurrency pool accounting, queue ordering, and slot scheduling."""

    @staticmethod
    def _queue_key(t: Task) -> tuple[float, int]:
        at = t.deps_ready_at or t.created_at or 0.0
        if t.rounds and not t.rounds[-1].get("input_sent"):
            at = float(t.rounds[-1].get("requested_at") or at)
        return (at, t.seq)

    def queue_positions(self) -> dict[str, int]:
        out: dict[str, int] = {}
        counts = {False: 0, True: 0}
        for t in sorted((t for t in self.tasks.values() if t.status == "queued"), key=self._queue_key):
            pool = self._in_sched_pool(t)
            counts[pool] += 1
            out[t.task_id] = counts[pool]
        return out

    def active_count(self) -> int:
        return sum(1 for t in self.tasks.values() if t.status in ACTIVE)

    def pool_active(self, scheduled: bool) -> int:
        return sum(1 for t in self.tasks.values() if t.status in ACTIVE and self._in_sched_pool(t) == scheduled)

    def _in_sched_pool(self, t: Task) -> bool:
        if t.pool == "background":
            return True
        if t.pool == "interactive":
            return False
        if t.schedule_id:
            return True
        if self._internal_task(t):
            return True
        hooks = self._terminal_hooks
        return any((hooks.get(k) or {}).get("pool") == "scheduled" for k in (t.links or {}))

    def _internal_task(self, t: Task) -> bool:
        return self._internal_executor(t.executor)

    def _internal_executor(self, executor: str | None) -> bool:
        reg = getattr(self, "executors", None)
        e = reg.get(executor) if reg is not None and executor else None
        return bool(e is not None and getattr(e, "internal", False))

    def pool_limit(self, scheduled: bool) -> int:
        return self.max_scheduled if scheduled else self.max_active

    @property
    def max_scheduled(self) -> int:
        v = valid_max_scheduled(self.prefs.get("max_scheduled"))
        if v is not None:
            return v
        sv = valid_max_scheduled(getattr(self.settings, "max_scheduled", None))
        return sv if sv is not None else MAX_SCHEDULED_DEFAULT

    @property
    def max_active(self) -> int:
        v = valid_max_active(self.prefs.get("max_active"))
        return v if v is not None else self.settings.max_active

    def _schedule(self) -> None:
        if not self.settings.tasks_enabled or self.hold_schedule:
            return
        if getattr(self, "_recovering", False):
            return
        for scheduled in (False, True):
            while self.pool_active(scheduled) < self.pool_limit(scheduled):
                busy = self._busy_sessions()
                queued = sorted(
                    (
                        t
                        for t in self.tasks.values()
                        if t.status == "queued"
                        and self._in_sched_pool(t) == scheduled
                        and self.session_key(t) not in busy
                    ),
                    key=self._queue_key,
                )
                if not queued:
                    break
                t = queued[0]
                if isinstance(t.native, dict) and t.native.get("queue_note"):
                    t.native.pop("queue_note", None)
                t.status = "running"
                t.started_at = t.started_at or time.time()
                if t.prev_run_ids:
                    self._resume_question_clock(t)
                self._save(t)
                self._spawn(t, self._run_task(t))
                fn = getattr(self, "_schedule_sim_start_cap", None)
                if callable(fn):
                    fn(t)
        self.bus.mark_dirty()

    @staticmethod
    def session_key(t: Task) -> tuple[str, str]:
        return (t.executor or "", t.session_id or f"task-{t.task_id}")

    def _busy_sessions(self) -> set[tuple[str, str]]:
        return {self.session_key(t) for t in self.tasks.values() if t.status in ACTIVE}

    def session_holder(self, t: Task) -> Task | None:
        key = self.session_key(t)
        return next(
            (
                o
                for o in self.tasks.values()
                if o.task_id != t.task_id and o.status in ACTIVE and self.session_key(o) == key
            ),
            None,
        )

    def _schedule_soon(self) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._started:
            self._schedule()

    def _queue_resume(self, t: Task) -> None:
        t.status = "queued"
        t.error = None
        if isinstance(t.quota_wait, dict) and t.quota_wait.get("state") == "waiting":
            t.quota_wait["state"] = "resumed"
        self._save(t)
