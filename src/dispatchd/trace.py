"""Runner-agnostic execution trace tree, O(1) change summary, and 120ms coalescer."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

logger = logging.getLogger("dispatchd.trace")

TRACE_SCHEMA_VERSION = 1
TRACE_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_trace (
  task_id TEXT NOT NULL, node_id TEXT NOT NULL, seq INTEGER NOT NULL,
  parent_id TEXT, plan_step TEXT, round INTEGER, kind TEXT NOT NULL, status TEXT NOT NULL,
  started_at REAL, ended_at REAL,
  body TEXT NOT NULL CHECK (json_valid(body)),
  PRIMARY KEY (task_id, node_id)
);
CREATE INDEX IF NOT EXISTS task_trace_seq ON task_trace(task_id, seq);
CREATE TABLE IF NOT EXISTS task_trace_blob (
  task_id TEXT NOT NULL, node_id TEXT NOT NULL, part TEXT NOT NULL, text TEXT NOT NULL, at REAL NOT NULL,
  PRIMARY KEY (task_id, node_id, part)
);
CREATE TABLE IF NOT EXISTS task_cold_payload (
  task_id TEXT PRIMARY KEY,
  steps TEXT,
  run_input TEXT,
  updated_at REAL NOT NULL
);
"""

KINDS = ("tool", "subagent", "assistant", "approval", "question", "steer", "dialog", "note")
CLASSES = ("read", "search", "edit", "write", "exec", "web", "agent", "skill", "todo", "report", "mcp", "other")
STATUSES = ("running", "done", "failed", "denied", "interrupted")
HIDDEN_CLS = frozenset({"report", "todo"})
EDIT_CLS = frozenset({"edit", "write"})
BAD_STATUSES = frozenset({"failed", "denied"})
IMMEDIATE_TRACE_KINDS = frozenset({"approval", "question", "dialog"})
IMMEDIATE_TRACE_STATUSES = frozenset({"failed", "denied", "interrupted"})
TERMINAL_TASK_EVENT_KINDS = frozenset({
    "completed",
    "failed",
    "cancelled",
    "interrupted",
    "needs_approval",
    "needs_answer",
})
TRACE_COALESCE_WINDOW_S = 0.120
TRACE_COALESCE_MAX_BATCH = 128
TRACE_COALESCE_MAX_BYTES = 48_000
TRACE_FRAME_HEADER_RESERVE = 640
TRACE_LAST_SEQ_CAP = 256
NODE_DROP = ("full",)
ARGS_PREVIEW = 300
RESULT_PREVIEW = 500
BLOB_ITEM_MAX = 256 * 1024
BLOB_TASK_MAX = 20 * 1024 * 1024


def new_node_id() -> str:
    return "n-" + uuid.uuid4().hex[:10]


def clip(text: Any, n: int) -> str:
    s = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False, default=str)
    return s if len(s) <= n else s[: n - 1] + "..."


def slim_node(node: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in node.items() if k not in NODE_DROP}


def is_immediate_trace_node(node: dict[str, Any]) -> bool:
    kind = str(node.get("kind") or "")
    status = str(node.get("status") or "")
    return (
        kind in IMMEDIATE_TRACE_KINDS
        or status in IMMEDIATE_TRACE_STATUSES
        or bool(node.get("terminal"))
    )


def _node_edited_files(node: dict[str, Any]) -> tuple[str, ...]:
    fs = [str(f) for f in (node.get("files") or []) if f]
    if not fs:
        return (f"<{node.get('id')}>",)
    return tuple(dict.fromkeys(fs))


def _node_changes_contrib(node: dict[str, Any]) -> tuple[tuple[str, ...], bool, bool, bool, bool]:
    if node.get("cls") in HIDDEN_CLS:
        return ((), False, False, False, False)
    kind = str(node.get("kind") or "")
    status = str(node.get("status") or "")
    cls = str(node.get("cls") or "")
    is_bad = status in BAD_STATUSES
    is_edit_call = kind == "tool" and cls in EDIT_CLS and not is_bad
    edited_files = _node_edited_files(node) if is_edit_call else ()
    is_failure = kind in ("tool", "subagent") and is_bad
    is_waiting = kind in ("approval", "question") and status == "running"
    return (edited_files, is_edit_call, is_failure, is_waiting, True)


class _ChangesTracker:
    """O(1) incremental summary tracker per task."""

    __slots__ = ("node_contrib", "node_seq", "file_refcounts", "edit_calls", "failures", "waiting", "total_nodes")

    def __init__(self) -> None:
        self.node_contrib: dict[str, tuple[tuple[str, ...], bool, bool, bool, bool]] = {}
        self.node_seq: dict[str, int] = {}
        self.file_refcounts: dict[str, int] = {}
        self.edit_calls = 0
        self.failures = 0
        self.waiting = 0
        self.total_nodes = 0

    def apply(self, node: dict[str, Any]) -> None:
        nid = str(node.get("id") or "")
        if not nid:
            return
        seq = int(node.get("seq") or 0)
        if seq < self.node_seq.get(nid, -1):
            return
        self.node_seq[nid] = seq
        old = self.node_contrib.get(nid)
        new = _node_changes_contrib(node)
        if old == new:
            return
        if old is not None:
            old_files, old_edit, old_fail, old_wait, old_vis = old
            for path in old_files:
                left = self.file_refcounts.get(path, 0) - 1
                if left <= 0:
                    self.file_refcounts.pop(path, None)
                else:
                    self.file_refcounts[path] = left
            if old_edit:
                self.edit_calls -= 1
            if old_fail:
                self.failures -= 1
            if old_wait:
                self.waiting -= 1
            if old_vis:
                self.total_nodes -= 1
        new_files, new_edit, new_fail, new_wait, new_vis = new
        for path in new_files:
            self.file_refcounts[path] = self.file_refcounts.get(path, 0) + 1
        if new_edit:
            self.edit_calls += 1
        if new_fail:
            self.failures += 1
        if new_wait:
            self.waiting += 1
        if new_vis:
            self.total_nodes += 1
        self.node_contrib[nid] = new

    def snapshot(self) -> dict[str, int]:
        return {
            "edits": len(self.file_refcounts),
            "edit_calls": self.edit_calls,
            "failures": self.failures,
            "waiting": self.waiting,
            "total_nodes": self.total_nodes,
        }


def compute_changes_summary(nodes: list[dict[str, Any]]) -> dict[str, int]:
    tracker = _ChangesTracker()
    for n in sorted(nodes, key=lambda x: int(x.get("seq") or 0)):
        tracker.apply(n)
    return tracker.snapshot()


class TraceStreamCoalescer:
    """Coalesces high-frequency trace updates into bounded frames over a 120ms window."""

    def __init__(
        self,
        on_flush: Callable[[dict[str, Any]], None],
        *,
        window_s: float = TRACE_COALESCE_WINDOW_S,
        max_batch: int = TRACE_COALESCE_MAX_BATCH,
        max_bytes: int = TRACE_COALESCE_MAX_BYTES,
        clock: Callable[[], float] | None = None,
        schedule: Callable[[float, Callable[[], None]], Any] | None = None,
        cancel: Callable[[Any], None] | None = None,
    ) -> None:
        self._on_flush = on_flush
        self.window_s = max(0.0, float(window_s))
        self.max_batch = max(1, int(max_batch))
        self.max_bytes = max(1024, int(max_bytes))
        self._clock = clock or time.monotonic
        self._schedule = schedule
        self._cancel = cancel
        self._lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pending: dict[str, dict[str, dict[str, Any]]] = {}
        self._pending_bytes: dict[str, int] = {}
        self._pending_since: dict[str, int] = {}
        self._pending_summary: dict[str, dict[str, int]] = {}
        self._last_flushed_seq: dict[str, int] = {}
        self._timers: dict[str, Any] = {}
        self._closed = False
        self.enqueued_nodes = 0
        self.flushed_frames = 0
        self.immediate_flushes = 0
        self.coalesced_nodes = 0

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            if self._loop is loop:
                return
            for tid in list(self._timers.keys()):
                self._cancel_timer_locked(tid)
            self._loop = loop
            if not self._closed and not loop.is_closed():
                for tid in list(self._pending.keys()):
                    if self._pending.get(tid):
                        self._arm_timer_locked(tid)

    def has_pending(self, task_id: str) -> bool:
        with self._lock:
            return bool(self._pending.get(task_id))

    def enqueue(
        self,
        task_id: str,
        node: dict[str, Any],
        *,
        changes_summary: dict[str, int] | None = None,
        immediate: bool | None = None,
    ) -> bool:
        if not task_id or not isinstance(node, dict) or not node.get("id"):
            return False
        return self.enqueue_many(task_id, [node], changes_summary=changes_summary, immediate=immediate)

    def _fit_row_bytes(self, row: dict[str, Any], max_payload_bytes: int) -> tuple[dict[str, Any], int]:
        sz = self._row_bytes(row)
        if sz <= max_payload_bytes:
            return row, sz
        trimmed = dict(row)
        for cap in (2000, 500, 120, 40):
            for field in ("result", "args", "title"):
                val = trimmed.get(field)
                if isinstance(val, str) and len(val) > cap:
                    trimmed[field] = val[:cap] + "..."
            sz = self._row_bytes(trimmed)
            if sz <= max_payload_bytes:
                return trimmed, sz
        minimal = {
            k: trimmed[k]
            for k in ("id", "seq", "parent", "plan_step", "round", "kind", "tool", "cls", "status", "started_at", "ended_at")
            if k in trimmed
        }
        minimal["title"] = clip(trimmed.get("title") or "", 40)
        return minimal, self._row_bytes(minimal)

    def enqueue_many(
        self,
        task_id: str,
        nodes: list[dict[str, Any]],
        *,
        changes_summary: dict[str, int] | None = None,
        immediate: bool | None = None,
        upstream_since_seq: int | None = None,
    ) -> bool:
        if not task_id or not nodes:
            return False
        to_emit: list[dict[str, Any]] = []
        max_payload = max(512, self.max_bytes - TRACE_FRAME_HEADER_RESERVE)
        with self._lock:
            if self._closed:
                return False
            if upstream_since_seq is not None and task_id in self._pending and self._pending[task_id]:
                prev_max = max(int(n.get("seq") or 0) for n in self._pending[task_id].values())
                if upstream_since_seq > prev_max:
                    f = self._pop_frame_locked(task_id, immediate=False)
                    if f is not None:
                        to_emit.append(f)

            force_immediate = bool(immediate)
            for raw in nodes:
                if not isinstance(raw, dict) or not raw.get("id"):
                    continue
                row, row_bytes = self._fit_row_bytes(slim_node(raw), max_payload)
                nid = str(row["id"])
                seq = int(row.get("seq") or 0)
                self.enqueued_nodes += 1
                if is_immediate_trace_node(row):
                    force_immediate = True

                bucket = self._pending.setdefault(task_id, {})
                cur_bytes = self._pending_bytes.get(task_id, 0)
                prev = bucket.get(nid)
                if prev is not None:
                    if int(prev.get("seq") or 0) > seq:
                        continue
                    prev_bytes = self._row_bytes(prev)
                    projected_bytes = max(0, cur_bytes - prev_bytes) + row_bytes
                    if projected_bytes > max_payload and len(bucket) > 1:
                        f = self._pop_frame_locked(task_id, immediate=False)
                        if f is not None:
                            to_emit.append(f)
                        bucket = self._pending.setdefault(task_id, {})
                        cur_bytes = 0
                        prev = None
                    else:
                        self.coalesced_nodes += 1
                        cur_bytes = max(0, cur_bytes - prev_bytes)
                if prev is None and bucket and (len(bucket) + 1 > self.max_batch or cur_bytes + row_bytes > max_payload):
                    f = self._pop_frame_locked(task_id, immediate=False)
                    if f is not None:
                        to_emit.append(f)
                    bucket = self._pending.setdefault(task_id, {})
                    cur_bytes = 0

                if task_id not in self._pending_since:
                    if upstream_since_seq is not None:
                        self._pending_since[task_id] = max(0, int(upstream_since_seq))
                    else:
                        prev_flushed = self._last_flushed_seq.get(task_id)
                        self._pending_since[task_id] = prev_flushed if prev_flushed is not None else max(0, seq - 1)
                bucket[nid] = row
                self._pending_bytes[task_id] = cur_bytes + row_bytes
                if changes_summary is not None:
                    self._pending_summary[task_id] = dict(changes_summary)

            bucket = self._pending.get(task_id)
            if bucket:
                if force_immediate or self.window_s <= 0.0:
                    f = self._pop_frame_locked(task_id, immediate=force_immediate)
                    if f is not None:
                        to_emit.append(f)
                else:
                    self._arm_timer_locked(task_id)

        for frame in to_emit:
            self._emit(frame)
        return bool(to_emit)

    def flush(self, task_id: str, *, immediate: bool = True) -> bool:
        with self._lock:
            frame = self._pop_frame_locked(task_id, immediate=immediate)
        if frame is None:
            return False
        self._emit(frame)
        return True

    def flush_all(self) -> int:
        with self._lock:
            tids = list(self._pending.keys())
        count = 0
        for tid in tids:
            if self.flush(tid, immediate=True):
                count += 1
        return count

    def clear_task(self, task_id: str) -> None:
        with self._lock:
            self._cancel_timer_locked(task_id)
            self._pending.pop(task_id, None)
            self._pending_bytes.pop(task_id, None)
            self._pending_since.pop(task_id, None)
            self._pending_summary.pop(task_id, None)
            self._last_flushed_seq.pop(task_id, None)

    def clear_all(self) -> None:
        with self._lock:
            for tid in list(self._timers.keys()):
                self._cancel_timer_locked(tid)
            self._pending.clear()
            self._pending_bytes.clear()
            self._pending_since.clear()
            self._pending_summary.clear()
            self._last_flushed_seq.clear()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            for tid in list(self._timers.keys()):
                self._cancel_timer_locked(tid)
            self._pending.clear()
            self._pending_bytes.clear()
            self._pending_since.clear()
            self._pending_summary.clear()
            self._last_flushed_seq.clear()

    @staticmethod
    def _row_bytes(row: dict[str, Any]) -> int:
        return len(json.dumps(row, ensure_ascii=False, default=str).encode("utf-8")) + 2

    def _cancel_timer_locked(self, task_id: str) -> None:
        handle = self._timers.pop(task_id, None)
        if handle is None:
            return
        if self._cancel is not None:
            self._cancel(handle)
        elif hasattr(handle, "cancel"):
            handle.cancel()

    def _arm_timer_locked(self, task_id: str) -> None:
        if task_id in self._timers:
            return

        def _fire() -> None:
            with self._lock:
                self._timers.pop(task_id, None)
                if self._closed:
                    return
                frame = self._pop_frame_locked(task_id, immediate=False)
            if frame is not None:
                self._emit(frame)

        if self._schedule is not None:
            self._timers[task_id] = self._schedule(self.window_s, _fire)
            return
        loop: asyncio.AbstractEventLoop | None = None
        try:
            loop = asyncio.get_running_loop()
            if self._loop is not None and self._loop is not loop:
                for tid in list(self._timers.keys()):
                    self._cancel_timer_locked(tid)
            self._loop = loop
        except RuntimeError:
            loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._timers[task_id] = loop.call_later(self.window_s, _fire)
        else:
            def _arm_on_loop() -> None:
                with self._lock:
                    if self._closed or self._loop is not loop or task_id in self._timers or task_id not in self._pending:
                        return
                    self._timers[task_id] = loop.call_later(self.window_s, _fire)

            loop.call_soon_threadsafe(_arm_on_loop)

    def _record_flushed_seq_locked(self, task_id: str, seq: int) -> None:
        prev = self._last_flushed_seq.pop(task_id, 0)
        self._last_flushed_seq[task_id] = max(prev, seq)
        while len(self._last_flushed_seq) > TRACE_LAST_SEQ_CAP:
            oldest = next(iter(self._last_flushed_seq))
            if oldest == task_id:
                break
            self._last_flushed_seq.pop(oldest, None)

    def _pop_frame_locked(self, task_id: str, *, immediate: bool) -> dict[str, Any] | None:
        self._cancel_timer_locked(task_id)
        bucket = self._pending.pop(task_id, None)
        self._pending_bytes.pop(task_id, None)
        pending_since = self._pending_since.pop(task_id, None)
        summary = self._pending_summary.pop(task_id, None)
        if not bucket:
            return None
        ordered = sorted(bucket.values(), key=lambda n: int(n.get("seq") or 0))
        first_seq = int(ordered[0].get("seq") or 0)
        last_seq = int(ordered[-1].get("seq") or 0)
        since_seq = pending_since if pending_since is not None else max(0, first_seq - 1)
        self._record_flushed_seq_locked(task_id, last_seq)
        self.flushed_frames += 1
        if immediate:
            self.immediate_flushes += 1
        frame: dict[str, Any] = {
            "task_id": task_id,
            "nodes": ordered,
            "since_seq": since_seq,
            "last_seq": last_seq,
            "more": False,
            "push": True,
            "coalesced": True,
            "immediate": immediate,
        }
        if summary is not None:
            frame["changes_summary"] = summary
        return frame

    def _emit(self, frame: dict[str, Any]) -> None:
        if self._schedule is None:
            with self._lock:
                loop = self._loop
            if loop is not None and not loop.is_closed():
                try:
                    running = asyncio.get_running_loop()
                except RuntimeError:
                    running = None
                if running is not loop:
                    loop.call_soon_threadsafe(self._emit_now, frame)
                    return
        self._emit_now(frame)

    def _emit_now(self, frame: dict[str, Any]) -> None:
        try:
            self._on_flush(frame)
        except Exception:  # noqa: BLE001
            logger.exception("failed flushing trace frame for task %s", frame.get("task_id"))


def ensure_trace_schema(conn: Any) -> None:
    if conn.in_transaction:
        raise RuntimeError("ensure_trace_schema cannot be called inside a transaction")
    conn.executescript(
        f"BEGIN IMMEDIATE;\n"
        f"CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);\n"
        f"{TRACE_SCHEMA}\n"
        f"INSERT INTO meta (key, value) VALUES ('trace.schema', '{TRACE_SCHEMA_VERSION}') "
        f"ON CONFLICT (key) DO UPDATE SET value = excluded.value;\nCOMMIT;"
    )


class TraceBook:
    """In-memory or SQLite-backed task trace repository."""

    def __init__(
        self,
        conn: Any = None,
        *,
        fallback_conn: Any = None,
        owns_conn: bool = False,
        on_node: Callable[[str, dict[str, Any], dict[str, int]], None] | None = None,
    ) -> None:
        self.conn = conn
        self._fallback = fallback_conn
        self._owns_conn = bool(owns_conn)
        self.on_node = on_node
        self._lock = threading.RLock()
        self._ready = conn is None
        self._seq: dict[str, int] = {}
        self._mem: dict[str, dict[str, dict[str, Any]]] = {}
        self._mem_blob: dict[tuple[str, str, str], str] = {}
        self._blob_bytes: dict[str, int] = {}
        self._has_tree: dict[str, bool] = {}
        self._tree_gen: dict[str, int] = {}
        self._counts_state: dict[str, _ChangesTracker] = {}
        self._counts_cap = 256
        self.db_full_scans = 0

    def close(self) -> None:
        if not self._owns_conn or self.conn is None:
            return
        conn, self.conn = self.conn, None
        self._ready = True
        try:
            raw = getattr(conn, "_conn", conn)
            raw.close()
        except Exception:  # noqa: BLE001
            pass

    def _fallback_has_table(self, name: str) -> bool:
        fb = self._fallback
        if fb is None or fb is self.conn:
            return False
        try:
            return fb.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None
        except Exception:  # noqa: BLE001
            return False

    def _ensure(self) -> bool:
        if self._ready:
            return True
        conn = self.conn
        try:
            with conn.lock:
                if conn.in_transaction:
                    return False
                ensure_trace_schema(conn)
            self._ready = True
        except Exception:  # noqa: BLE001
            logger.exception("failed initializing trace schema; falling back to memory")
            self.conn = None
            self._ready = True
        return True

    def _db(self) -> Any:
        return self.conn if self._ensure() and self.conn is not None else None

    def _next_seq(self, task_id: str) -> int:
        with self._lock:
            cur = self._seq.get(task_id)
            if cur is None:
                cur = 0
                db = self._db()
                if db is not None:
                    row = db.execute("SELECT MAX(seq) FROM task_trace WHERE task_id = ?", (task_id,)).fetchone()
                    cur = int(row[0] or 0) if row else 0
                    if cur == 0 and self._fallback_has_table("task_trace"):
                        fb_row = self._fallback.execute(
                            "SELECT MAX(seq) FROM task_trace WHERE task_id = ?", (task_id,)
                        ).fetchone()
                        cur = int(fb_row[0] or 0) if fb_row else 0
            cur += 1
            self._seq[task_id] = cur
            return cur

    def _all_nodes_for_warm(self, task_id: str) -> list[dict[str, Any]]:
        db = self._db()
        if db is None:
            with self._lock:
                return sorted(
                    (dict(n) for n in (self._mem.get(task_id) or {}).values()),
                    key=lambda n: int(n.get("seq") or 0),
                )
        by_id: dict[str, dict[str, Any]] = {}
        sources = []
        if self._fallback_has_table("task_trace"):
            sources.append(self._fallback)
        sources.append(db)
        page_size = 10_000
        for src in sources:
            cursor = -1
            while True:
                rows = src.execute(
                    "SELECT seq, body FROM task_trace WHERE task_id = ? AND seq > ? ORDER BY seq LIMIT ?",
                    (task_id, cursor, page_size),
                ).fetchall()
                if not rows:
                    break
                for seq_val, raw_body in rows:
                    item = json.loads(raw_body)
                    nid = str(item.get("id") or "")
                    if nid:
                        prev = by_id.get(nid)
                        if prev is None or int(prev.get("seq") or 0) <= int(item.get("seq") or 0):
                            by_id[nid] = item
                    cursor = max(cursor, int(seq_val or 0))
                if len(rows) < page_size:
                    break
        return sorted(by_id.values(), key=lambda n: int(n.get("seq") or 0))

    def _tracker_for_locked(self, task_id: str, *, allow_fresh: bool = False) -> _ChangesTracker:
        tracker = self._counts_state.get(task_id)
        if tracker is not None:
            return tracker
        if allow_fresh:
            tracker = _ChangesTracker()
            self._store_tracker_locked(task_id, tracker)
            return tracker
        existing = self._all_nodes_for_warm(task_id)
        self.db_full_scans += 1
        tracker = _ChangesTracker()
        for item in existing:
            tracker.apply(item)
        self._store_tracker_locked(task_id, tracker)
        return tracker

    def _store_tracker_locked(self, task_id: str, tracker: _ChangesTracker) -> None:
        self._counts_state[task_id] = tracker
        while len(self._counts_state) > self._counts_cap:
            oldest = next(iter(self._counts_state))
            if oldest == task_id:
                break
            self._counts_state.pop(oldest, None)

    def changes_summary(self, task_id: str) -> dict[str, int]:
        with self._lock:
            tracker = self._tracker_for_locked(task_id, allow_fresh=False)
            return tracker.snapshot()

    def put(self, task_id: str, node: dict[str, Any]) -> dict[str, Any]:
        node = dict(node)
        node.setdefault("id", new_node_id())
        node.setdefault("status", "running")
        node.setdefault("started_at", time.time())
        is_tree = str(node.get("kind") or "note") not in ("dialog", "steer")
        db = self._db()
        if db is None:
            with self._lock:
                node["seq"] = self._next_seq(task_id)
                self._mem.setdefault(task_id, {})[node["id"]] = node
                if is_tree:
                    self._has_tree[task_id] = True
                    self._tree_gen[task_id] = self._tree_gen.get(task_id, 0) + 1
                tracker = self._counts_state.get(task_id)
                if tracker is None:
                    tracker = _ChangesTracker()
                    for existing in sorted(
                        (self._mem.get(task_id) or {}).values(),
                        key=lambda x: int(x.get("seq") or 0),
                    ):
                        tracker.apply(existing)
                    self._store_tracker_locked(task_id, tracker)
                else:
                    tracker.apply(node)
                summary = tracker.snapshot()
                self._notify_node(task_id, node, summary)
            return node
        with self._lock:
            node["seq"] = self._next_seq(task_id)
            try:
                db.execute(
                    "INSERT INTO task_trace (task_id, node_id, seq, parent_id, plan_step, round, kind, status, started_at, "
                    "ended_at, body) VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT (task_id, node_id) DO UPDATE SET "
                    "seq = excluded.seq, parent_id = excluded.parent_id, plan_step = excluded.plan_step, "
                    "round = excluded.round, kind = excluded.kind, status = excluded.status, "
                    "started_at = excluded.started_at, ended_at = excluded.ended_at, body = excluded.body",
                    (
                        task_id,
                        node["id"],
                        node["seq"],
                        node.get("parent"),
                        node.get("plan_step"),
                        node.get("round"),
                        str(node.get("kind") or "note"),
                        str(node.get("status")),
                        node.get("started_at"),
                        node.get("ended_at"),
                        json.dumps(node, ensure_ascii=False, default=str),
                    ),
                )
            except Exception:  # noqa: BLE001
                logger.exception("failed persisting trace node for task %s", task_id)
                return node
            if is_tree:
                self._has_tree[task_id] = True
                self._tree_gen[task_id] = self._tree_gen.get(task_id, 0) + 1
            tracker = self._tracker_for_locked(task_id, allow_fresh=(int(node["seq"]) == 1))
            tracker.apply(node)
            summary = tracker.snapshot()
            self._notify_node(task_id, node, summary)
        return node

    def _notify_node(self, task_id: str, node: dict[str, Any], summary: dict[str, int]) -> None:
        cb = self.on_node
        if cb is None or node.get("cls") in HIDDEN_CLS:
            return
        try:
            cb(task_id, slim_node(node), summary)
        except Exception:  # noqa: BLE001
            logger.exception("trace on_node callback failed for task %s", task_id)

    def update(self, task_id: str, node_id: str, **fields: Any) -> dict[str, Any] | None:
        cur = self.get(task_id, node_id)
        if cur is None:
            return None
        cur.update(fields)
        return self.put(task_id, cur)

    def put_blob(self, task_id: str, node_id: str, part: str, text: Any) -> None:
        s = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False, default=str, indent=1)
        raw = s.encode("utf-8")
        if len(raw) > BLOB_ITEM_MAX:
            s = raw[:BLOB_ITEM_MAX].decode("utf-8", "ignore") + "\n... [truncated at 256 KB]"
        db = self._db()
        if db is None:
            with self._lock:
                self._mem_blob[(task_id, node_id, part)] = s
            return
        try:
            total = self._blob_bytes.get(task_id)
            if total is None:
                row = db.execute(
                    "SELECT COALESCE(SUM(LENGTH(text)), 0) FROM task_trace_blob WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                total = int(row[0] or 0)
            prev_row = db.execute(
                "SELECT LENGTH(text) FROM task_trace_blob WHERE task_id = ? AND node_id = ? AND part = ?",
                (task_id, node_id, part),
            ).fetchone()
            prev_len = int(prev_row[0] or 0) if prev_row else 0
            total = max(0, total - prev_len) + len(s)
            while total > BLOB_TASK_MAX:
                old = db.execute(
                    "SELECT node_id, part, LENGTH(text) FROM task_trace_blob "
                    "WHERE task_id = ? AND NOT (node_id = ? AND part = ?) ORDER BY at LIMIT 1",
                    (task_id, node_id, part),
                ).fetchone()
                if old is None:
                    break
                db.execute(
                    "DELETE FROM task_trace_blob WHERE task_id = ? AND node_id = ? AND part = ?",
                    (task_id, old[0], old[1]),
                )
                total = max(0, total - int(old[2] or 0))
            self._blob_bytes[task_id] = total
            db.execute(
                "INSERT INTO task_trace_blob (task_id, node_id, part, text, at) VALUES (?,?,?,?,?) "
                "ON CONFLICT (task_id, node_id, part) DO UPDATE SET text = excluded.text, at = excluded.at",
                (task_id, node_id, part, s, time.time()),
            )
        except Exception:  # noqa: BLE001
            logger.exception("failed persisting trace blob for task %s", task_id)

    def get(self, task_id: str, node_id: str) -> dict[str, Any] | None:
        db = self._db()
        if db is None:
            with self._lock:
                n = (self._mem.get(task_id) or {}).get(node_id)
                return dict(n) if n else None
        row = db.execute(
            "SELECT body FROM task_trace WHERE task_id = ? AND node_id = ?",
            (task_id, node_id),
        ).fetchone()
        if row:
            return json.loads(row[0])
        if self._fallback_has_table("task_trace"):
            row = self._fallback.execute(
                "SELECT body FROM task_trace WHERE task_id = ? AND node_id = ?",
                (task_id, node_id),
            ).fetchone()
            return json.loads(row[0]) if row else None
        return None

    def nodes(self, task_id: str, since_seq: int = 0, limit: int = 300) -> list[dict[str, Any]]:
        db = self._db()
        if db is None:
            with self._lock:
                items = sorted(
                    (dict(n) for n in (self._mem.get(task_id) or {}).values() if n["seq"] > since_seq),
                    key=lambda n: n["seq"],
                )
            return items[:limit]
        rows = db.execute(
            "SELECT body FROM task_trace WHERE task_id = ? AND seq > ? ORDER BY seq LIMIT ?",
            (task_id, int(since_seq), int(limit)),
        ).fetchall()
        if rows or not self._fallback_has_table("task_trace"):
            return [json.loads(r[0]) for r in rows]
        fb_rows = self._fallback.execute(
            "SELECT body FROM task_trace WHERE task_id = ? AND seq > ? ORDER BY seq LIMIT ?",
            (task_id, int(since_seq), int(limit)),
        ).fetchall()
        return [json.loads(r[0]) for r in fb_rows]

    def blob(self, task_id: str, node_id: str) -> dict[str, str]:
        db = self._db()
        if db is None:
            with self._lock:
                return {p: t for (tid, nid, p), t in self._mem_blob.items() if tid == task_id and nid == node_id}
        rows = db.execute(
            "SELECT part, text FROM task_trace_blob WHERE task_id = ? AND node_id = ?",
            (task_id, node_id),
        ).fetchall()
        if rows or not self._fallback_has_table("task_trace_blob"):
            return {r[0]: r[1] for r in rows}
        fb_rows = self._fallback.execute(
            "SELECT part, text FROM task_trace_blob WHERE task_id = ? AND node_id = ?",
            (task_id, node_id),
        ).fetchall()
        return {r[0]: r[1] for r in fb_rows}

    def has(self, task_id: str) -> bool:
        return bool(self.nodes(task_id, 0, 1))

    def has_non_dialog(self, task_id: str) -> bool:
        with self._lock:
            cached = self._has_tree.get(task_id)
            if cached is not None:
                return cached
            gen = self._tree_gen.get(task_id, 0)
        db = self._db()
        if db is None:
            with self._lock:
                found = any(
                    n.get("kind") not in ("dialog", "steer")
                    for n in (self._mem.get(task_id) or {}).values()
                )
                if found or self._tree_gen.get(task_id, 0) == gen:
                    self._has_tree[task_id] = found
            return found
        row = db.execute(
            "SELECT 1 FROM task_trace WHERE task_id = ? AND kind NOT IN ('dialog', 'steer') LIMIT 1",
            (task_id,),
        ).fetchone()
        found = row is not None
        if not found and self._fallback_has_table("task_trace"):
            fb_row = self._fallback.execute(
                "SELECT 1 FROM task_trace WHERE task_id = ? AND kind NOT IN ('dialog', 'steer') LIMIT 1",
                (task_id,),
            ).fetchone()
            found = fb_row is not None
        with self._lock:
            if found or (self._tree_gen.get(task_id, 0) == gen and not self._has_tree.get(task_id)):
                self._has_tree[task_id] = found
            return bool(self._has_tree.get(task_id, found))

    def put_cold_payload(
        self,
        task_id: str,
        *,
        steps: list[dict[str, Any]] | None = None,
        run_input: str | None = None,
    ) -> None:
        db = self._db()
        if db is None:
            return
        try:
            db.execute(
                "INSERT INTO task_cold_payload (task_id, steps, run_input, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (task_id) DO UPDATE SET steps = COALESCE(excluded.steps, steps), "
                "run_input = COALESCE(excluded.run_input, run_input), updated_at = excluded.updated_at",
                (
                    task_id,
                    json.dumps(steps, ensure_ascii=False, default=str) if steps is not None else None,
                    run_input,
                    time.time(),
                ),
            )
        except Exception:  # noqa: BLE001
            logger.exception("failed persisting cold payload for task %s", task_id)

    def get_cold_payload(self, task_id: str) -> dict[str, Any] | None:
        db = self._db()
        if db is None:
            return None
        try:
            row = db.execute(
                "SELECT steps, run_input FROM task_cold_payload WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if not row:
                return None
            return {
                "steps": json.loads(row[0]) if row[0] else None,
                "run_input": row[1],
            }
        except Exception:  # noqa: BLE001
            return None
