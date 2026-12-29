"""Pure headless CoreTaskService — L1 multi-agent task scheduling kernel.

Zero static or runtime coupling to any host-specific application. All external
behaviors are inverted behind the five Protocol interfaces:
ExecutorAdapter, ApprovalPolicy, NotifySink, CredentialProvider, StateStore.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import math
import os
import secrets
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import dependencies
from .bus import EventBus
from .common import DEFAULT_OWNER, TaskError
from .defaults import (
    CoreExecutorRouter,
    DefaultApprovalPolicy,
    NullCredentialProvider,
    NullNotifySink,
)
from .limits import (
    MAX_ACTIVE_RANGE,
    MAX_SCHEDULED_RANGE,
    QUESTION_TIMEOUT_DEFAULT,
    QUESTION_TIMEOUT_RANGE,
    REASONING_EFFORTS,
    valid_max_active,
    valid_max_scheduled,
    valid_question_timeout,
)
from .models import (
    ACTIVE,
    PAUSABLE,
    REPORT_MAX_BYTES,
    RETRYABLE,
    RUNNING,
    STEERABLE,
    TERMINAL,
    Task,
    first_sentences,
    is_hidden,
    new_steer,
    new_task_id,
    truncate_preserving_tail,
)
from .protocols import (
    ApprovalDecision,
    ApprovalPolicy,
    CoreSettings,
    CredentialProvider,
    ExecutorAdapter,
    ExecutorAdapterFactory,
    ExecutorRouter,
    NotifySink,
    SessionExecutorAdapter,
    StateStore,
)
from .queue import TaskQueue
from .state_store import CoreSqliteStateStore, CoreTaskExists, _valid_segment, atomic_write_text
from .trace import TERMINAL_TASK_EVENT_KINDS, TRACE_COALESCE_WINDOW_S, TraceBook, TraceStreamCoalescer

logger = logging.getLogger("dispatchd.service")

CORE_TEXT_EXTS = frozenset({
    ".md", ".markdown", ".txt", ".csv", ".tsv", ".json", ".jsonl", ".py", ".tex", ".bib",
    ".yaml", ".yml", ".toml", ".log", ".html", ".htm", ".xml", ".js", ".ts", ".sh",
    ".r", ".do", ".sql", ".ini", ".cfg", ".rst", ".swift", ".c", ".h", ".cpp", ".java",
    ".go", ".rs", ".css", ".ipynb",
})
CORE_FILE_MAX_BYTES = 256 * 1024
CORE_RESULT_MAX_BYTES = 4096
CORE_TITLE_MAX = 40
CORE_PERMISSION_MODES = ("default", "acceptEdits", "plan", "auto", "bypassPermissions")
CORE_OUTCOMES: tuple[str, ...] = ("completed", "partial_metric", "blocked_external", "infeasible_proven")
_INTERNAL_CONTROL_FILES: frozenset[str] = frozenset({
    "cli_auth.json",
    "task.json",
    "prefs.json",
    "audit.jsonl",
    "meta.json",
    "mcp_config.json",
    "restart-request",
    "restart-pending",
    "dispatchd-restart-request",
    "dispatchd-restart-pending",
    "events.jsonl",
    "seq",
})


def _is_internal_control_file(resolved: Path) -> bool:
    name = resolved.name.lower()
    return (
        name in _INTERNAL_CONTROL_FILES
        or name.startswith(("dispatchd.db", "dispatchd-restart-pending."))
        or name.endswith((".db", ".db-wal", ".db-shm"))
    )


def _safe_open_under_roots(path: str | Path, roots: tuple[Path, ...]) -> bytes:
    """Read up to CORE_FILE_MAX_BYTES + 1 bytes if *path* is a regular file under *roots*."""
    raw_p = Path(path).expanduser()
    if raw_p.is_symlink():
        raise TaskError("task_not_found", f"refusing symlink: {raw_p.name}")
    if _is_internal_control_file(raw_p):
        raise TaskError("task_forbidden", f"internal control file cannot be read: {raw_p.name}")
    try:
        resolved = raw_p.resolve(strict=True)
    except OSError as exc:
        raise TaskError("task_not_found", f"file not found: {raw_p.name}") from exc
    if not resolved.is_file():
        raise TaskError("task_not_found", f"not a regular file: {raw_p.name}")
    if _is_internal_control_file(resolved):
        raise TaskError("task_forbidden", f"internal control file cannot be read: {raw_p.name}")
    allowed = False
    for r in roots:
        try:
            if resolved.is_relative_to(Path(r).expanduser().resolve()):
                allowed = True
                break
        except OSError:
            continue
    if not allowed:
        raise TaskError("task_forbidden", f"path outside allowed work roots: {raw_p.name}")
    try:
        with resolved.open("rb") as fh:
            return fh.read(CORE_FILE_MAX_BYTES + 1)
    except OSError as exc:
        raise TaskError("task_not_found", f"unable to read file: {raw_p.name}") from exc


class CoreTaskService(TaskQueue):
    """Pure headless task scheduler kernel driven by five inverted plugin Protocols.

    Can run standalone as a minimal multi-agent control plane (dispatchd) or be
    subclassed by host applications.
    """

    def __init__(
        self,
        settings: CoreSettings | Any | None = None,
        *,
        store: StateStore | None = None,
        approval_policy: ApprovalPolicy | None = None,
        notify_sink: NotifySink | None = None,
        credential_provider: CredentialProvider | None = None,
        executor_adapters: Mapping[str, ExecutorAdapterFactory] | None = None,
        executor_router: ExecutorRouter | None = None,
        owner_label: str | None = None,
        bus: EventBus | None = None,
        trace: TraceBook | None = None,
    ) -> None:
        self.settings: Any = settings if settings is not None else CoreSettings()
        if store is not None:
            self.store: StateStore = store
        else:
            data_dir = (
                self.settings.resolved_data_dir()
                if hasattr(self.settings, "resolved_data_dir")
                else getattr(self.settings, "data_dir", None)
            )
            self.store = CoreSqliteStateStore(data_dir)
        self._atomic: dict[str, list[Callable[[], Any]]] | None = None
        self.tasks: dict[str, Task] = {}
        self.prefs: dict[str, Any] = self.store.load_prefs()
        self.owner_label: str = str(
            owner_label
            if owner_label is not None
            else getattr(self.settings, "owner_label", "owner") or "owner"
        )
        self.bus: EventBus = bus if bus is not None else EventBus(self.snapshot)
        self.approval_policy: ApprovalPolicy = (
            approval_policy if approval_policy is not None else DefaultApprovalPolicy()
        )
        self.notify_sink: NotifySink = (
            notify_sink if notify_sink is not None else NullNotifySink(bus=self.bus)
        )
        if hasattr(self.notify_sink, "bus") and getattr(self.notify_sink, "bus", None) is None:
            self.notify_sink.bus = self.bus  # type: ignore[attr-defined]
        self.credential_provider: CredentialProvider = (
            credential_provider if credential_provider is not None else NullCredentialProvider()
        )
        self.executor_adapters: dict[str, ExecutorAdapterFactory] = dict(executor_adapters or {})
        self.executor_router: ExecutorRouter = (
            executor_router
            if executor_router is not None
            else CoreExecutorRouter(
                project_roots=getattr(self.settings, "project_roots", ()),
                excluded_roots=getattr(self.settings, "excluded_roots", ()),
            )
        )
        self.executors: Any = None
        self._monitors: dict[str, asyncio.Task[Any]] = {}
        self._active_adapters: dict[str, ExecutorAdapter] = {}
        self._ready_adapters: set[str] = set()
        self._steer_locks: dict[str, asyncio.Lock] = {}
        self._finish_locks: dict[str, asyncio.Lock] = {}
        self._q_timers: dict[str, asyncio.Task[Any]] = {}
        self._q_events: dict[str, asyncio.Event] = {}
        self._q_waiters: dict[str, int] = {}
        self._approval_futures: dict[tuple[str, str], asyncio.Future[tuple[str, str]]] = {}
        self._approval_versions: dict[str, int] = {}
        self._terminal_hooks: dict[str, dict[str, Any]] = {}
        self._full_reports: dict[tuple[str, int], str] = {}
        self._cli_tokens: dict[str, str] = {}  # task_id -> secret bearer token
        self.hold_schedule: bool = False
        self.planned_restart: bool = False
        self._started: bool = False
        self._recovering: bool = False
        self._closing: bool = False
        self.wait_answer_max: float = 50.0
        self.question_tick: float = 2.0
        self.question_delivery_grace: float = 600.0
        self.question_timeout_override_s: float | None = None
        self._trace_coalescer = TraceStreamCoalescer(
            on_flush=self._publish_trace_frame,
            window_s=TRACE_COALESCE_WINDOW_S,
        )
        trace_conn = getattr(self.store, "conn", None)
        self.trace: TraceBook = trace if trace is not None else TraceBook(trace_conn, on_node=self._on_trace_node)

    # ── Runtime Per-Task CLI Tokens ──
    def issue_cli_token(self, task_id: str, *, base_url: str | None = None) -> tuple[str, Path]:
        """Issue a scoped 0600 runtime auth file for ``dispatchd-cli`` bound to *task_id*."""
        self._get(task_id)
        token = secrets.token_urlsafe(32)
        self._cli_tokens[task_id] = token
        port = int(getattr(self.settings, "port", 8420) or 8420)
        url = (base_url or f"http://127.0.0.1:{port}/v1/cli/exec").rstrip("/")
        auth_path = self.store.task_dir(task_id) / "cli_auth.json"
        atomic_write_text(
            auth_path,
            json.dumps({"task_id": task_id, "token": token, "url": url}, ensure_ascii=False),
        )
        return token, auth_path

    def verify_cli_token(self, auth_header: str) -> str | None:
        """Resolve a ``Bearer <token>`` header to its bound active task_id, or None."""
        raw = str(auth_header or "").strip()
        if not raw.startswith("Bearer "):
            return None
        supplied = raw[len("Bearer ") :].strip()
        if not supplied:
            return None
        for tid, expected in list(self._cli_tokens.items()):
            if hmac.compare_digest(supplied, expected):
                t = self.tasks.get(tid)
                if t is not None and t.status in ACTIVE:
                    return tid
                return None
        return None

    def revoke_cli_token(self, task_id: str) -> None:
        self._cli_tokens.pop(task_id, None)
        with contextlib.suppress(OSError, ValueError):
            auth_path = self.store.task_dir(task_id) / "cli_auth.json"
            if auth_path.is_file():
                auth_path.unlink()

    # ── Plugin Registration & Host Hooks ──
    def _owner_label(self) -> str:
        return self.owner_label or "owner"

    def register_executor_adapter(self, kind: str, factory: ExecutorAdapterFactory) -> None:
        key = str(kind or "").strip()
        if not key:
            raise ValueError("executor adapter kind cannot be empty")
        self.executor_adapters[key] = factory

    def get_executor_adapter(self, kind: str) -> ExecutorAdapterFactory | None:
        return self.executor_adapters.get(str(kind or "").strip())

    def register_terminal_hook(
        self,
        key: str,
        fn: Callable[[Task, str], Any],
        *,
        quiet: bool = False,
        silent: bool = False,
        pool: str | None = None,
    ) -> None:
        self._terminal_hooks[str(key)] = {
            "fn": fn,
            "quiet": bool(quiet),
            "silent": bool(silent),
            "pool": pool,
        }

    def scrub_text(self, text: str) -> str:
        if not text:
            return text
        try:
            return self.credential_provider.scrub_text(text)
        except Exception:  # noqa: BLE001
            logger.exception("credential_provider.scrub_text failed; withholding content")
            return "[scrub failed: content withheld]"

    # ── Transactions ──
    @property
    def transactional(self) -> bool:
        return bool(getattr(self.store, "transactional", False))

    @contextlib.contextmanager
    def atomic(self) -> Any:
        parent = self._atomic
        state: dict[str, list[Callable[[], Any]]] = {"after": [], "undo": []}
        self._atomic = state
        try:
            with self.store.transaction():
                yield
        except BaseException:
            self._atomic = parent
            for fn in reversed(state["undo"]):
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    logger.exception("rollback callback failed")
            raise
        self._atomic = parent
        if parent is not None:
            parent["undo"].extend(state["undo"])
            parent["after"].extend(state["after"])
            return
        for fn in state["after"]:
            try:
                fn()
            except Exception:  # noqa: BLE001
                logger.exception("after_commit callback failed")

    def after_commit(self, fn: Callable[[], Any]) -> None:
        if self._atomic is not None:
            self._atomic["after"].append(fn)
        else:
            fn()

    def on_rollback(self, fn: Callable[[], Any]) -> None:
        if self._atomic is not None:
            self._atomic["undo"].append(fn)

    # ── Lifecycle ──
    def _seed_approval_version(self, t: Task) -> None:
        max_ver = self._approval_versions.get(t.task_id, 0)
        if isinstance(t.native, dict):
            with contextlib.suppress(TypeError, ValueError):
                max_ver = max(max_ver, int(t.native.get("gate_version") or 0))
        if isinstance(t.pending_approval, dict):
            with contextlib.suppress(TypeError, ValueError):
                max_ver = max(max_ver, int(t.pending_approval.get("gate_version") or 0))
        for q in t.questions or ():
            if isinstance(q, dict):
                with contextlib.suppress(TypeError, ValueError):
                    max_ver = max(max_ver, int(q.get("gate_version") or 0))
        if max_ver > 0:
            self._approval_versions[t.task_id] = max_ver

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        for t in self.store.load_all():
            self.tasks[t.task_id] = t
            self._seed_approval_version(t)
        if not getattr(self.settings, "tasks_enabled", True):
            return
        self._recovering = True
        self.trace._ensure()
        for t in sorted(self.tasks.values(), key=lambda x: x.seq):
            if t.status not in ACTIVE:
                continue
            if t.status == "cancelling":
                await self._finish(t, "cancelled", schedule=False)
                continue
            if t.status == "pausing":
                t.status = "paused"
                t.pending_approval = None
                t.approval_request_id = None
                self._save(t)
                continue
            if t.status in ("waiting_approval", "waiting_answer"):
                t.pending_approval = None
                t.approval_request_id = None
                for q in t.questions or ():
                    if isinstance(q, dict) and q.get("status") == "pending":
                        q["status"] = "interrupted"
                await self._finish(
                    t,
                    "interrupted",
                    error="scheduler restarted during pending interaction",
                    schedule=False,
                )
                continue
            adapter_kind = self._resolve_adapter_kind(t)
            if adapter_kind and self.get_executor_adapter(adapter_kind) is not None:
                self._spawn(t, self._run_task(t))
            else:
                await self._finish(
                    t,
                    "interrupted",
                    error="scheduler restarted without an active executor adapter",
                    schedule=False,
                )
        dependencies.reconcile(self)
        self._recovering = False
        self._schedule()

    async def aclose(self) -> None:
        self._closing = True
        self.hold_schedule = True
        tasks_to_cancel = list(self._monitors.values()) + list(self._q_timers.values())
        self._monitors.clear()
        self._q_timers.clear()
        for m in tasks_to_cancel:
            m.cancel()
        for m in tasks_to_cancel:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await m
        for adapter in list(self._active_adapters.values()):
            with contextlib.suppress(Exception):
                await adapter.close(interrupt=False)
        self._active_adapters.clear()
        for tid in list(self._cli_tokens):
            self.revoke_cli_token(tid)
        sink_close = getattr(self.notify_sink, "aclose", None)
        if callable(sink_close):
            with contextlib.suppress(Exception):
                res = sink_close()
                if asyncio.iscoroutine(res):
                    await res
        self._trace_coalescer.close()
        self.trace.close()
        await self.bus.aclose()
        self.store.close()

    def _spawn(self, t: Task, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro, name=f"task-{t.task_id}")
        self._monitors[t.task_id] = task

        def _done(fut: asyncio.Task[Any], tid: str = t.task_id) -> None:
            if self._monitors.get(tid) is fut:
                self._monitors.pop(tid, None)
            if not fut.cancelled() and fut.exception() is not None:
                logger.error("background coroutine failed for task %s", tid, exc_info=fut.exception())

        task.add_done_callback(_done)

    def _confirming(self, t: Task) -> bool:
        mon = self._monitors.get(t.task_id)
        return mon is not None and not mon.done()

    # ── Trace / Events / Notifications ──
    def _on_trace_node(self, task_id: str, node: dict[str, Any], summary: dict[str, int]) -> None:
        if getattr(self, "_closing", False):
            return
        self._trace_coalescer.enqueue(task_id, node, changes_summary=summary)

    def _publish_trace_frame(self, frame: dict[str, Any]) -> None:
        if getattr(self, "_closing", False):
            return
        self.notify_sink.emit_event("task.trace", frame)

    def _silent(self, t: Task) -> bool:
        return any((self._terminal_hooks.get(k) or {}).get("silent") for k in (t.links or {}))

    def _save(self, t: Task) -> None:
        t.touch()
        self.store.save(t)
        self.bus.mark_dirty()

    def _emit(self, t: Task, kind: str, *, wire_kind: str | None = None) -> None:
        if kind in TERMINAL_TASK_EVENT_KINDS or (wire_kind or kind) in TERMINAL_TASK_EVENT_KINDS:
            self._trace_coalescer.flush(t.task_id, immediate=True)
            if kind in ("completed", "failed", "cancelled", "interrupted"):
                self._trace_coalescer.clear_task(t.task_id)
        if self._silent(t):
            return
        payload: dict[str, Any] = {
            "task_id": t.task_id,
            "seq": t.seq,
            "title": t.title,
            "kind": wire_kind or kind,
            "status": t.status,
            "conversation_id": t.conversation_id,
            "butler_id": t.butler_id,
            "ts": time.time(),
        }
        if kind == "needs_approval" and t.pending_approval:
            self.bus.publish("tasks", self.snapshot())
            payload["approval_id"] = str(t.pending_approval.get("approval_id") or "")
        self.notify_sink.emit_event("task.event", payload)

    def _notify(self, t: Task, kind: str, *, on_result: Any = None) -> str:
        del on_result
        if self._silent(t):
            return "off"
        if kind in TERMINAL:
            return str(self.notify_sink.notify_terminal(t, kind, summary=t.summary or "", error=t.error) or "bus")
        if kind == "needs_approval" and isinstance(t.pending_approval, dict):
            return str(self.notify_sink.notify_gate(t, t.pending_approval) or "bus")
        if kind == "needs_answer":
            pq = self._pending_q(t)
            if pq is not None:
                return str(self.notify_sink.notify_question(t, pq) or "bus")
        return "bus"

    def _add_notice(self, t: Task, kind: str, *, hint: str | None = None) -> dict[str, Any] | None:
        del t, kind, hint
        return None

    # ── Lookup & Summaries ──
    def _get(self, task_id: str) -> Task:
        t = self.tasks.get(task_id)
        if t is None:
            raise TaskError("task_not_found", f"task not found: {task_id}")
        return t

    def resolve(self, ref: str | int) -> str:
        s = str(ref or "").strip()
        if not s:
            raise TaskError("task_bad_request", "missing task reference")
        if s in self.tasks:
            return s
        stripped = s.lstrip("#")
        if stripped.isdecimal():
            seq = int(stripped)
            for t in self.tasks.values():
                if t.seq == seq:
                    return t.task_id
        matches = [t for t in self.tasks.values() if s.lower() in (t.title or "").lower()]
        if len(matches) == 1:
            return matches[0].task_id
        if len(matches) > 1:
            raise TaskError(
                "task_ambiguous",
                f"multiple tasks match {s!r}",
                candidates=[{"task_id": m.task_id, "seq": m.seq, "title": m.title} for m in matches[:10]],
            )
        raise TaskError("task_not_found", f"task not found: {s}")

    def _summary(self, t: Task, positions: dict[str, int] | None = None) -> dict[str, Any]:
        pos = self.queue_positions() if positions is None else positions
        d = t.summary_dict(queue_position=pos.get(t.task_id))
        dep_view = dependencies.view(t, self.tasks)
        if dep_view:
            d.update(dep_view)
        if isinstance(t.pending_approval, dict):
            d["pending_approval"] = dict(t.pending_approval)
        pq = self._pending_q(t)
        if isinstance(pq, dict):
            d["pending_question"] = dict(pq)
        return d

    def _list_sync(self, *, include_finished: bool = True, finished_limit: int = 50) -> list[dict[str, Any]]:
        pos = self.queue_positions()
        visible = [t for t in self.tasks.values() if not is_hidden(t)]
        active = sorted((t for t in visible if t.status not in TERMINAL), key=lambda x: -x.seq)
        finished = (
            sorted((t for t in visible if t.status in TERMINAL), key=lambda x: -(x.finished_at or x.updated_at))[
                :finished_limit
            ]
            if include_finished
            else []
        )
        return [self._summary(t, pos) for t in (*active, *finished)]

    def list(self, *, include_finished: bool = True, finished_limit: int = 50) -> dict[str, Any]:
        return {
            "items": self._list_sync(include_finished=include_finished, finished_limit=finished_limit),
            "limit": self.max_active,
        }

    def snapshot(self) -> dict[str, Any]:
        return {
            "items": self._list_sync(include_finished=True, finished_limit=100),
            "limit": self.max_active,
            "scheduled_limit": self.max_scheduled,
        }

    async def detail(self, task_id: str) -> dict[str, Any]:
        t = self._get(task_id)
        d = t.detail_dict(queue_position=self.queue_positions().get(t.task_id))
        dep_view = dependencies.view(t, self.tasks)
        if dep_view:
            d.update(dep_view)
        return d

    def executor_options(self) -> list[dict[str, Any]]:
        if self.executors is not None:
            return [{"id": e.id, "name": e.name, "kind": getattr(e, "kind", "default")} for e in self.executors.all()]
        return [{"id": k, "name": k, "kind": k} for k in sorted(self.executor_adapters)]

    # ── Task Creation & Dispatch ──
    async def dispatch(
        self,
        *,
        title: str,
        brief: str,
        eta_minutes: float | None = None,
        preauth: list[str] | None = None,
        workdir: str | None = None,
        conversation_id: str | None = None,
        conversation_title: str | None = None,
        model: str | None = None,
        executor: str | None = None,
        reasoning_effort: str | None = None,
        links: dict[str, Any] | None = None,
        task_id: str | None = None,
        if_absent: bool = False,
        depends_on: list[str | int] | None = None,
        report_mode: str | None = None,
        replaces_task_id: str | None = None,
        category: str | None = None,
    ) -> dict[str, Any]:
        del replaces_task_id, category
        return await self.create_task(
            title=title,
            brief=brief,
            eta_minutes=eta_minutes,
            preauth=preauth,
            workdir=workdir,
            conversation_id=conversation_id,
            conversation_title=conversation_title,
            model=model,
            executor=executor,
            reasoning_effort=reasoning_effort,
            links=links,
            task_id=task_id,
            if_absent=if_absent,
            depends_on=depends_on,
            report_mode=report_mode,
        )

    async def create_task(
        self,
        *,
        title: str,
        brief: str,
        eta_minutes: float | None = None,
        preauth: list[str] | None = None,
        workdir: str | None = None,
        conversation_id: str | None = None,
        conversation_title: str | None = None,
        model: str | None = None,
        executor: str | None = None,
        reasoning_effort: str | None = None,
        links: dict[str, Any] | None = None,
        task_id: str | None = None,
        if_absent: bool = False,
        depends_on: list[str | int] | None = None,
        report_mode: str | None = None,
    ) -> dict[str, Any]:
        clean_title = str(title or "").strip()[:CORE_TITLE_MAX]
        clean_brief = str(brief or "").strip()
        if not clean_title:
            raise TaskError("task_bad_request", "title is required")
        if not clean_brief:
            raise TaskError("task_bad_request", "brief is required")
        if task_id is not None:
            if not isinstance(task_id, str) or not _valid_segment(task_id):
                raise TaskError("task_bad_request", "invalid task_id")
            if task_id in self.tasks:
                if if_absent:
                    return self._summary(self.tasks[task_id])
                raise TaskError("task_conflict", f"task already exists: {task_id}")
        if eta_minutes is not None:
            if (
                isinstance(eta_minutes, bool)
                or not isinstance(eta_minutes, (int, float))
                or not math.isfinite(float(eta_minutes))
                or float(eta_minutes) < 0
            ):
                raise TaskError("task_bad_request", "eta_minutes must be a non-negative finite number")
            eta_minutes = float(eta_minutes)
        if reasoning_effort is not None and str(reasoning_effort).strip() != "":
            eff_norm = str(reasoning_effort).strip().lower()
            if eff_norm not in REASONING_EFFORTS:
                raise TaskError("task_bad_request", f"invalid reasoning_effort: {reasoning_effort!r}")
            reasoning_effort = eff_norm
        else:
            reasoning_effort = None
        clean_links: dict[str, Any] = {}
        if links is not None:
            if not isinstance(links, Mapping):
                raise TaskError("task_bad_request", "links must be a mapping")
            for k, v in links.items():
                if not isinstance(k, str) or not k.strip():
                    raise TaskError("task_bad_request", "links keys must be non-empty strings")
                clean_links[k.strip()] = v
        chosen_exec = str(executor or getattr(self.settings, "default_executor", "default") or "default").strip()
        if executor is not None and self.executor_adapters and self.get_executor_adapter(chosen_exec) is None:
            if self.executors is None or self.executors.get(chosen_exec) is None:
                raise TaskError("task_bad_request", f"unknown executor: {chosen_exec!r}")
        clean_workdir: str | None = None
        if workdir is not None and str(workdir).strip() != "":
            if not isinstance(workdir, str):
                raise TaskError("task_bad_request", "workdir must be a string path")
            clean_workdir = workdir.strip()
            self._validate_workdir(clean_workdir)
        self.executor_router.require_workdir(chosen_exec, clean_workdir, service=self)
        tid = task_id or new_task_id()
        dep_ids = dependencies.validate(self, depends_on, child_id=tid) if depends_on else []
        try:
            with self.atomic():
                seq = self.store.next_seq()
                t = Task(
                    task_id=tid,
                    seq=seq,
                    title=clean_title,
                    brief=clean_brief,
                    status="queued",
                    eta_minutes=eta_minutes,
                    preauth=list(preauth or []),
                    workdir=clean_workdir,
                    conversation_id=conversation_id,
                    conversation_title=conversation_title,
                    butler_id=getattr(self.settings, "user", None) or DEFAULT_OWNER,
                    model=model,
                    executor=chosen_exec,
                    reasoning_effort=reasoning_effort,
                    links=clean_links,
                    report_mode=report_mode,
                )
                if dep_ids:
                    dependencies.prepare(self, t, dep_ids)
                self.tasks[t.task_id] = t
                self.on_rollback(lambda: self.tasks.pop(t.task_id, None))
                self.store.insert_new(t)
        except CoreTaskExists as exc:
            raise TaskError("task_conflict", f"task already exists: {tid}") from exc
        self._schedule()
        return self._summary(t)

    def _validate_workdir(self, workdir: str) -> None:
        try:
            wd_real = Path(workdir).expanduser().resolve(strict=False)
        except OSError as exc:
            raise TaskError("task_bad_request", f"invalid workdir: {workdir}") from exc
        if wd_real == wd_real.parent:
            raise TaskError("task_bad_request", "workdir cannot be filesystem root")
        roots = getattr(self.settings, "work_roots", ()) or ()
        if roots:
            allowed = False
            for r in roots:
                try:
                    if wd_real.is_relative_to(Path(r).expanduser().resolve(strict=False)):
                        allowed = True
                        break
                except OSError:
                    continue
            if not allowed:
                raise TaskError("task_forbidden", f"workdir outside configured work_roots: {workdir}")

    @staticmethod
    def _validate_reasoning_effort(reasoning_effort: str | None) -> str | None:
        if reasoning_effort is None or str(reasoning_effort).strip() == "":
            return None
        eff_norm = str(reasoning_effort).strip().lower()
        if eff_norm not in REASONING_EFFORTS:
            raise TaskError("task_bad_request", f"invalid reasoning_effort: {reasoning_effort!r}")
        return eff_norm

    def _record_adapter_trace(self, t: Task, ev: Mapping[str, Any]) -> None:
        ev_kind = str(ev.get("type") or ev.get("kind") or "")
        if ev_kind == "acp":
            upd = ev.get("update")
            if not isinstance(upd, Mapping):
                return
            su = str(upd.get("sessionUpdate") or "")
            if su not in ("tool_call", "tool_call_update"):
                return
            tc_id = str(upd.get("toolCallId") or "")
            if not tc_id:
                return
            nid = f"acp-{tc_id}"
            existing = self.trace.get(t.task_id, nid) or {}
            raw_status = str(upd.get("status") or existing.get("status") or "running").lower()
            status = {
                "completed": "done",
                "done": "done",
                "failed": "failed",
                "error": "failed",
                "cancelled": "interrupted",
                "denied": "denied",
            }.get(raw_status, "running")
            cls_map = {
                "execute": "exec",
                "read": "read",
                "search": "search",
                "edit": "edit",
                "delete": "exec",
                "move": "exec",
                "fetch": "web",
            }
            raw_kind = str(upd.get("kind") or "").lower()
            cls_val = cls_map.get(raw_kind) or str(existing.get("cls") or "other")
            raw_tool = str(upd.get("name") or (upd.get("_meta") or {}).get("toolName") or "").strip()
            tool_name = (raw_tool or str(existing.get("tool") or raw_kind or "tool"))[:64]
            raw_title = str(upd.get("title") or "").strip()
            title = (raw_title or str(existing.get("title") or tool_name))[:200]
            node: dict[str, Any] = {
                "id": nid,
                "kind": "tool",
                "tool": tool_name,
                "cls": cls_val,
                "title": title,
                "status": status,
                "round": t.round_no,
            }
            if existing.get("started_at") is not None:
                node["started_at"] = existing["started_at"]
            if status != "running":
                node["ended_at"] = time.time()
            self.trace.put(t.task_id, node)
        elif ev_kind == "codex":
            meth = str(ev.get("method") or "")
            if meth not in ("item/started", "item/completed"):
                return
            params = ev.get("params") if isinstance(ev.get("params"), Mapping) else {}
            item = params.get("item") if isinstance(params.get("item"), Mapping) else {}
            iid = str(item.get("id") or "")
            itype = str(item.get("type") or "")
            if not iid or itype == "agentMessage":
                return
            status = "done" if meth == "item/completed" else "running"
            node = {
                "id": f"cdx-{iid}",
                "kind": "tool",
                "tool": itype[:64] or "tool",
                "cls": "exec" if "command" in itype.lower() else ("edit" if "file" in itype.lower() else "other"),
                "title": str(item.get("command") or itype)[:200],
                "status": status,
                "round": t.round_no,
            }
            if status != "running":
                node["ended_at"] = time.time()
            self.trace.put(t.task_id, node)

    # ── Execution via ExecutorAdapter ──
    def _resolve_adapter_kind(self, t: Task) -> str:
        if t.executor and t.executor in self.executor_adapters:
            return t.executor
        if self.executors is not None and t.executor:
            ex = self.executors.get(t.executor)
            if ex is not None:
                kind = str(getattr(ex, "kind", "") or "")
                if kind in self.executor_adapters:
                    return kind
        return t.executor or getattr(self.settings, "default_executor", "default") or "default"

    async def _run_task(self, t: Task) -> None:
        kind = self._resolve_adapter_kind(t)
        factory = self.get_executor_adapter(kind)
        if factory is None:
            await self._finish(t, "failed", error=f"no executor adapter registered for {kind!r}")
            return
        raw_adapter = factory(t)
        adapter: ExecutorAdapter = (
            raw_adapter
            if isinstance(raw_adapter, ExecutorAdapter)
            else SessionExecutorAdapter(raw_adapter, kind=kind)
        )
        self._active_adapters[t.task_id] = adapter
        last_text = ""
        saw_result = False
        try:
            await adapter.connect()
            await adapter.send(t.brief)
            self._ready_adapters.add(t.task_id)
            if t.rounds and not t.rounds[-1].get("input_sent"):
                t.rounds[-1]["input_sent"] = True
                self._save(t)
            await self._flush_steers(t)
            async for ev in adapter.raw_events():
                if self._closing:
                    return
                if isinstance(ev, Mapping):
                    self._record_adapter_trace(t, ev)
                    ev_kind = str(ev.get("type") or ev.get("kind") or "")
                    if ev_kind == "approval_request":
                        decision = await self.evaluate_command_approval(
                            t,
                            str(ev.get("command") or ""),
                            cwd=ev.get("cwd"),
                            metadata=ev,
                        )
                        cb = ev.get("respond")
                        if callable(cb):
                            res = cb(decision)
                            if asyncio.iscoroutine(res):
                                await res
                    elif ev_kind == "result":
                        if ev.get("is_error"):
                            errs = ev.get("errors")
                            if isinstance(errs, list) and errs:
                                err_msg = "; ".join(str(x) for x in errs if str(x).strip())
                            else:
                                err_msg = str(ev.get("error") or f"executor turn failed ({ev.get('subtype') or 'error'})")
                            raise RuntimeError(err_msg)
                        saw_result = True
                        txt = str(ev.get("text") or ev.get("result") or ev.get("content") or "")
                        if txt:
                            last_text = txt
                        if t.steer_queue and t.status not in ("cancelling", "pausing"):
                            await self._flush_steers(t)
                            continue
                        break
                    elif ev_kind in ("text", "assistant"):
                        txt = str(ev.get("text") or ev.get("content") or "")
                        if txt:
                            last_text = txt
                    elif ev_kind == "error":
                        raise RuntimeError(str(ev.get("message") or ev.get("error") or "executor error"))
                elif isinstance(ev, str) and ev:
                    last_text = ev
                if t.status in ("cancelling", "pausing"):
                    break
            if self._closing:
                return
            if not saw_result and t.status not in ("cancelling", "pausing"):
                proc = getattr(adapter, "proc", None)
                rc = getattr(proc, "returncode", None) if proc is not None else None
                if rc is not None and rc != 0:
                    raise RuntimeError(f"executor subprocess exited abnormally (exit={rc})")
            if t.status == "cancelling":
                await self._finish(t, "cancelled")
            elif t.status == "pausing":
                t.status = "paused"
                self._save(t)
                self._emit(t, "paused")
                self._schedule()
            elif t.status not in TERMINAL:
                if not t.summary and last_text:
                    t.summary = first_sentences(self.scrub_text(last_text), 2)
                await self._finish(t, "completed")
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await adapter.close(interrupt=not self._closing)
            raise
        except Exception as exc:  # noqa: BLE001
            if self._closing:
                return
            if t.status == "cancelling":
                await self._finish(t, "cancelled")
            elif t.status == "pausing":
                t.status = "paused"
                self._save(t)
                self._emit(t, "paused")
                self._schedule()
            elif t.status not in TERMINAL:
                await self._finish(t, "failed", error=self.scrub_text(str(exc))[:500])
        finally:
            self._ready_adapters.discard(t.task_id)
            if self._active_adapters.get(t.task_id) is adapter:
                self._active_adapters.pop(t.task_id, None)
            with contextlib.suppress(Exception):
                await adapter.close(interrupt=False)

    # ── Approvals via ApprovalPolicy ──
    async def evaluate_command_approval(
        self,
        t: Task,
        command: str,
        *,
        mode: str | None = None,
        cwd: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> ApprovalDecision:
        eff_mode = mode or str((t.native or {}).get("permission_mode") or "default")
        dec = self.approval_policy.decide_command(
            t, command, mode=eff_mode, workdir=t.workdir, cwd=cwd, metadata=metadata
        )
        self.store.append_audit({
            "ts": time.time(),
            "task_id": t.task_id,
            "kind": "command",
            "command": self.scrub_text(command)[:400],
            "action": dec.action,
            "reason": dec.reason,
            "tier": dec.tier,
        })
        if dec.action != "ask":
            return dec
        return await self._wait_for_approval(t, command, dec)

    async def evaluate_write_approval(
        self,
        t: Task,
        path: str,
        *,
        mode: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> ApprovalDecision:
        eff_mode = mode or str((t.native or {}).get("permission_mode") or "default")
        dec = self.approval_policy.decide_write(
            t, path, mode=eff_mode, workdir=t.workdir, metadata=metadata
        )
        self.store.append_audit({
            "ts": time.time(),
            "task_id": t.task_id,
            "kind": "write",
            "path": path,
            "action": dec.action,
            "reason": dec.reason,
            "tier": dec.tier,
        })
        if dec.action != "ask":
            return dec
        return await self._wait_for_approval(t, f"<write to {path}>", dec)

    async def _wait_for_approval(self, t: Task, command: str, dec: ApprovalDecision) -> ApprovalDecision:
        aid = f"ap-{uuid.uuid4().hex[:10]}"
        ver = self._approval_versions.get(t.task_id, 0) + 1
        self._approval_versions[t.task_id] = ver
        if not isinstance(t.native, dict):
            t.native = {}
        t.native["gate_version"] = ver
        scrubbed_cmd = self.scrub_text(command)
        req = {
            "approval_id": aid,
            "command": scrubbed_cmd[:500],
            "command_truncated": len(scrubbed_cmd) > 500,
            "command_length": len(scrubbed_cmd),
            "reason": dec.reason,
            "must_escalate": dec.must_escalate,
            "gate_version": ver,
            "created_at": time.time(),
        }
        fut: asyncio.Future[tuple[str, str]] = asyncio.get_running_loop().create_future()
        self._approval_futures[(t.task_id, aid)] = fut
        try:
            t.pending_approval = req
            t.approval_request_id = aid
            t.status = "waiting_approval"
            self._save(t)
            self._emit(t, "needs_approval")
            self._notify(t, "needs_approval")
            try:
                hook_res = self.approval_policy.on_pending(t, req)
                if asyncio.iscoroutine(hook_res):
                    await hook_res
            except Exception:  # noqa: BLE001
                logger.exception("approval_policy.on_pending failed for task %s", t.task_id)
            choice, reason = await fut
        finally:
            self._approval_futures.pop((t.task_id, aid), None)
        return ApprovalDecision(
            action="allow" if choice == "once" else "deny",
            reason=reason or ("approved" if choice == "once" else "denied"),
            tier="human",
        )

    async def answer_approval(
        self,
        task_id: str,
        choice: str,
        approval_id: str | None = None,
        *,
        via: str = "api",
        version: int | None = None,
        actor: str | None = None,
    ) -> dict[str, Any]:
        t = self._get(task_id)
        if choice not in ("once", "deny"):
            raise TaskError("task_bad_request", "choice must be 'once' or 'deny'")
        pa = t.pending_approval
        if not isinstance(pa, dict):
            raise TaskError("task_conflict", "no pending approval for this task")
        cur_aid = str(pa.get("approval_id") or t.approval_request_id or "")
        if approval_id and cur_aid and approval_id != cur_aid:
            raise TaskError("task_conflict", "approval_id does not match current pending approval")
        cur_ver = pa.get("gate_version")
        if version is not None and cur_ver is not None and int(version) != int(cur_ver):
            raise TaskError("task_conflict", "stale gate_version for approval")
        fut = self._approval_futures.get((t.task_id, cur_aid))
        if fut is None or fut.done():
            raise TaskError("task_conflict", "no active approval waiter for this task")
        t.pending_approval = None
        t.approval_request_id = None
        if t.status == "waiting_approval":
            t.status = "running"
        self._save(t)
        resolved_actor = str(actor or "").strip()[:120] or self._owner_label()
        self.store.append_audit({
            "ts": time.time(),
            "task_id": t.task_id,
            "kind": "approval_resolution",
            "approval_id": cur_aid,
            "gate_version": cur_ver,
            "choice": choice,
            "via": str(via or "api"),
            "actor": resolved_actor,
        })
        fut.set_result((choice, f"resolved by {resolved_actor}"))
        self._emit(t, "approval_resolved")
        return {"ok": True, "task_id": t.task_id, "approval_id": cur_aid, "choice": choice}

    def _resolve_pending_interactions(self, t: Task, reason: str) -> None:
        for (tid, aid), fut in list(self._approval_futures.items()):
            if tid == t.task_id:
                self._approval_futures.pop((tid, aid), None)
                if not fut.done():
                    fut.set_result(("deny", reason))
        t.pending_approval = None
        t.approval_request_id = None
        for q in t.questions or ():
            if isinstance(q, dict) and q.get("status") == "pending":
                qid = str(q.get("question_id") or "")
                q["status"] = reason
                q["answered_at"] = time.time()
                timer = self._q_timers.pop(qid, None)
                if timer is not None and not timer.done():
                    timer.cancel()
                ev = self._q_events.pop(qid, None)
                if ev is not None:
                    ev.set()

    # ── Questions & Steering ──
    def _pending_q(self, t: Task) -> dict[str, Any] | None:
        return next((q for q in reversed(t.questions) if q.get("status") == "pending"), None)

    def _resume_question_clock(self, t: Task) -> None:
        del t

    def question_timeout_minutes(self) -> int:
        v = valid_question_timeout(self.prefs.get("question_timeout_minutes"))
        return v if v is not None else int(getattr(self.settings, "question_timeout_minutes", QUESTION_TIMEOUT_DEFAULT))

    def _schedule_question_timeout(self, t: Task, q: dict[str, Any]) -> None:
        qid = str(q["question_id"])
        delay = (
            float(self.question_timeout_override_s)
            if self.question_timeout_override_s is not None
            else float(q.get("timeout_minutes") or self.question_timeout_minutes()) * 60.0
        )

        async def _timeout_worker() -> None:
            try:
                await asyncio.sleep(max(0.0, delay))
                if q.get("status") != "pending" or self._closing:
                    return
                q["status"] = "timeout"
                q["answer"] = q.get("default")
                q["answered_at"] = time.time()
                if t.status == "waiting_answer":
                    t.status = "running"
                self._save(t)
                ev = self._q_events.get(qid)
                if ev is not None:
                    ev.set()
                if self._q_waiters.get(qid, 0) <= 0:
                    self._q_events.pop(qid, None)
                self._emit(t, "answer_timeout")
            finally:
                self._q_timers.pop(qid, None)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._q_timers[qid] = loop.create_task(_timeout_worker(), name=f"q-timeout-{qid}")

    async def ask_user(
        self,
        task_id: str,
        *,
        question: str,
        default: str,
        options: list[str] | None = None,
    ) -> dict[str, Any]:
        t = self._get(task_id)
        if t.status not in ACTIVE:
            raise TaskError("task_conflict", f"task {t.task_id} is not active")
        q_text = str(question or "").strip()
        d_text = str(default or "").strip()
        if not q_text:
            raise TaskError("task_bad_request", "question cannot be empty")
        if not d_text:
            raise TaskError("task_bad_request", "default answer is required")
        if self._pending_q(t) is not None:
            raise TaskError("task_conflict", "task already has a pending question")
        qid = f"q-{uuid.uuid4().hex[:10]}"
        ver = self._approval_versions.get(t.task_id, 0) + 1
        self._approval_versions[t.task_id] = ver
        if not isinstance(t.native, dict):
            t.native = {}
        t.native["gate_version"] = ver
        q = {
            "question_id": qid,
            "question": q_text,
            "default": d_text,
            "options": [str(o) for o in (options or [])],
            "status": "pending",
            "timeout_minutes": self.question_timeout_minutes(),
            "gate_version": ver,
            "asked_at": time.time(),
        }
        t.questions.append(q)
        t.status = "waiting_answer"
        self._q_events[qid] = asyncio.Event()
        self._save(t)
        self._schedule_question_timeout(t, q)
        self._emit(t, "needs_answer")
        self._notify(t, "needs_answer")
        return {"ok": True, "question_id": qid, "status": "pending", "timeout_minutes": q["timeout_minutes"]}

    async def wait_answer(self, task_id: str, *, timeout_seconds: int | None = None) -> dict[str, Any]:
        t = self._get(task_id)
        q = t.questions[-1] if t.questions else None
        if q is None:
            raise TaskError("task_not_found", "no question recorded for task")
        qid = str(q["question_id"])
        if q.get("status") != "pending":
            self._q_events.pop(qid, None)
            return {"status": q.get("status"), "question_id": qid, "answer": q.get("answer")}
        ev = self._q_events.setdefault(qid, asyncio.Event())
        wait_s = min(
            float(self.wait_answer_max),
            max(0.0, float(timeout_seconds if timeout_seconds is not None else self.wait_answer_max)),
        )
        self._q_waiters[qid] = self._q_waiters.get(qid, 0) + 1
        try:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(ev.wait(), timeout=wait_s)
        finally:
            rem = max(0, self._q_waiters.get(qid, 1) - 1)
            if rem == 0:
                self._q_waiters.pop(qid, None)
            else:
                self._q_waiters[qid] = rem
            if q.get("status") != "pending" and rem == 0:
                self._q_events.pop(qid, None)
        if q.get("status") == "pending":
            return {"status": "waiting", "question_id": qid}
        return {"status": q.get("status"), "question_id": qid, "answer": q.get("answer")}

    async def answer_question(
        self,
        task_id: str,
        answer: str,
        question_id: str | None = None,
        via: str | None = None,
        *,
        version: int | None = None,
        actor: str | None = None,
    ) -> dict[str, Any]:
        t = self._get(task_id)
        ans = str(answer or "").strip()
        if not ans:
            raise TaskError("task_bad_request", "answer cannot be empty")
        q = (
            next((x for x in reversed(t.questions) if x.get("question_id") == question_id), None)
            if question_id
            else self._pending_q(t)
        )
        if q is None:
            raise TaskError("task_conflict", "no matching pending question")
        if q.get("status") != "pending":
            raise TaskError("task_conflict", f"question is already closed ({q.get('status')})")
        if version is not None and q.get("gate_version") is not None and int(version) != int(q["gate_version"]):
            raise TaskError("task_conflict", "stale gate_version for question")
        qid = str(q["question_id"])
        timer = self._q_timers.pop(qid, None)
        if timer is not None and not timer.done():
            timer.cancel()
        resolved_actor = str(actor or "").strip()[:120] or self._owner_label()
        resolved_via = str(via or "api").strip()[:40] or "api"
        q["answer"] = ans
        q["status"] = "answered"
        q["answered_at"] = time.time()
        q["answered_by"] = resolved_actor
        q["via"] = resolved_via
        if t.status == "waiting_answer":
            t.status = "running"
        self._save(t)
        self.store.append_audit({
            "ts": time.time(),
            "task_id": t.task_id,
            "kind": "question_resolution",
            "question_id": qid,
            "gate_version": q.get("gate_version"),
            "via": resolved_via,
            "actor": resolved_actor,
        })
        ev = self._q_events.get(qid)
        if ev is not None:
            ev.set()
        if self._q_waiters.get(qid, 0) <= 0:
            self._q_events.pop(qid, None)
        self._emit(t, "answer_received")
        return {"ok": True, "task_id": t.task_id, "question_id": qid, "answer": ans}

    async def _flush_steers(self, t: Task) -> None:
        adapter = self._active_adapters.get(t.task_id)
        if adapter is None or t.task_id not in self._ready_adapters or not t.steer_queue:
            return
        lock = self._steer_locks.setdefault(t.task_id, asyncio.Lock())
        async with lock:
            while t.steer_queue:
                if t.task_id not in self._ready_adapters:
                    break
                item = t.steer_queue[0]
                await adapter.steer(str(item.get("text") or ""))
                t.steer_queue.pop(0)
                self._save(t)

    async def steer(self, task_id: str, message: str) -> dict[str, Any]:
        t = self._get(task_id)
        msg = str(message or "").strip()
        if not msg:
            raise TaskError("task_bad_request", "steer message cannot be empty")
        if t.status not in STEERABLE and t.status not in ("queued", "waiting_deps", "paused"):
            raise TaskError("task_conflict", f"cannot steer task in state {t.status}")
        t.steer_queue.append(new_steer(msg))
        self._save(t)
        if t.task_id in self._ready_adapters:
            await self._flush_steers(t)
            return {"ok": True, "task_id": t.task_id, "delivered": True}
        return {"ok": True, "task_id": t.task_id, "queued": True}

    async def pause(self, task_id: str) -> dict[str, Any]:
        t = self._get(task_id)
        if t.status == "queued":
            t.status = "paused"
            self._save(t)
            self._emit(t, "paused")
            return self._summary(t)
        if t.status not in PAUSABLE:
            raise TaskError("task_conflict", f"cannot pause task in state {t.status}")
        t.status = "pausing"
        self._resolve_pending_interactions(t, "paused")
        self._save(t)
        adapter = self._active_adapters.get(t.task_id)
        if adapter is not None:
            with contextlib.suppress(Exception):
                await adapter.interrupt()
        return self._summary(t)

    async def resume(
        self,
        task_id: str,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        t = self._get(task_id)
        if t.status != "paused":
            raise TaskError("task_conflict", f"cannot resume task in state {t.status}")
        eff = self._validate_reasoning_effort(reasoning_effort)
        if model is not None:
            t.model = model
        if reasoning_effort is not None:
            t.reasoning_effort = eff
        self._queue_resume(t)
        self._schedule()
        return self._summary(t)

    async def cancel(self, task_id: str) -> dict[str, Any]:
        t = self._get(task_id)
        if t.status in TERMINAL:
            return self._summary(t)
        if t.status in ("queued", "waiting_deps", "paused"):
            await self._finish(t, "cancelled")
            return self._summary(t)
        t.status = "cancelling"
        self._resolve_pending_interactions(t, "cancelled")
        self._save(t)
        adapter = self._active_adapters.get(t.task_id)
        if adapter is not None:
            with contextlib.suppress(Exception):
                await adapter.interrupt()
            with contextlib.suppress(Exception):
                await adapter.close(interrupt=True)
        mon = self._monitors.get(t.task_id)
        if mon is not None and not mon.done():
            mon.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await mon
        if t.status not in TERMINAL:
            await self._finish(t, "cancelled")
        return self._summary(t)

    async def retry(self, task_id: str, reasoning_effort: str | None = None) -> dict[str, Any]:
        t = self._get(task_id)
        if t.status not in RETRYABLE:
            raise TaskError("task_conflict", f"cannot retry task in state {t.status}")
        eff = self._validate_reasoning_effort(reasoning_effort)
        if reasoning_effort is not None:
            t.reasoning_effort = eff
        t.status = "queued"
        t.summary = None
        t.report_markdown = ""
        t.result = None
        t.error = None
        t.finished_at = None
        self._save(t)
        self._schedule()
        return self._summary(t)

    async def set_model(
        self,
        task_id: str,
        model: str | None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        t = self._get(task_id)
        eff = self._validate_reasoning_effort(reasoning_effort)
        t.model = model
        if reasoning_effort is not None:
            t.reasoning_effort = eff
        adapter = self._active_adapters.get(t.task_id)
        if adapter is not None:
            await adapter.set_model(model)
        self._save(t)
        return self._summary(t)

    async def set_executor(self, task_id: str, executor: str | None) -> dict[str, Any]:
        t = self._get(task_id)
        if t.status not in ("queued", "waiting_deps"):
            raise TaskError("task_conflict", "can only change executor for queued or waiting_deps tasks")
        if not executor or not str(executor).strip():
            raise TaskError("task_bad_request", "executor is required")
        chosen = str(executor).strip()
        if self.executor_adapters and self.get_executor_adapter(chosen) is None:
            if self.executors is None or self.executors.get(chosen) is None:
                raise TaskError("task_bad_request", f"unknown executor: {chosen!r}")
        t.executor = chosen
        self._save(t)
        return self._summary(t)

    async def set_permission_mode(self, task_id: str, mode: str) -> dict[str, Any]:
        t = self._get(task_id)
        if mode not in CORE_PERMISSION_MODES:
            raise TaskError("task_bad_request", f"unknown permission mode: {mode}")
        if not isinstance(t.native, dict):
            t.native = {}
        t.native["permission_mode"] = mode
        applied = False
        adapter = self._active_adapters.get(t.task_id)
        if adapter is not None:
            await adapter.set_permission_mode(mode)
            applied = True
        self._save(t)
        return {"task_id": t.task_id, "permission_mode": mode, "applied": applied}

    async def followup(
        self,
        task_id: str,
        message: str,
        model: str | None = None,
        *,
        via: str = "api",
        request_id: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        del via, request_id
        t = self._get(task_id)
        if t.status not in TERMINAL:
            raise TaskError("task_conflict", f"followup requires a terminal task, got {t.status}")
        msg = str(message or "").strip()
        if not msg:
            raise TaskError("task_bad_request", "followup message cannot be empty")
        eff = self._validate_reasoning_effort(reasoning_effort)
        if not t.rounds:
            t.rounds.append({
                "round": 1,
                "status": t.status,
                "summary": t.summary,
                "error": t.error,
                "finished_at": t.finished_at,
                "input_sent": True,
            })
        next_round = len(t.rounds) + 1
        t.rounds.append({"round": next_round, "message": msg, "requested_at": time.time(), "input_sent": False})
        t.brief = f"{t.brief}\n\n[Follow-up round {next_round}]\n{msg}"
        if model is not None:
            t.model = model
        if reasoning_effort is not None:
            t.reasoning_effort = eff
        t.status = "queued"
        t.summary = None
        t.report_markdown = ""
        t.result = None
        t.error = None
        t.finished_at = None
        self._save(t)
        self._schedule()
        return self._summary(t)

    async def release_dependencies(self, task_id: str, refs: Any) -> dict[str, Any]:
        return await dependencies.release(self, task_id, refs)

    async def hide(self, task_id: str) -> dict[str, Any]:
        t = self._get(task_id)
        if t.status not in TERMINAL:
            raise TaskError("task_conflict", "only terminal tasks can be hidden")
        t.hidden_at = time.time()
        self._save(t)
        return self._summary(t)

    # ── Progress, Files, Reports ──
    async def report_progress(
        self,
        task_id: str,
        *,
        done: int,
        total: int,
        current: str | None = None,
        plan: list[str] | None = None,
        note: str | None = None,
        remaining_minutes: float | None = None,
    ) -> dict[str, Any]:
        t = self._get(task_id)
        prog = dict(t.progress or {})
        prog["done"] = max(0, int(done))
        prog["total"] = max(0, int(total))
        if current is not None:
            prog["current"] = str(current)
        if note is not None:
            prog["note"] = self.scrub_text(str(note))
        if remaining_minutes is not None:
            prog["remaining_minutes"] = float(remaining_minutes)
            prog["remaining_at"] = time.time()
        t.progress = prog
        if plan is not None:
            t.plan = [{"title": str(s), "status": "pending"} for s in plan]
        self._save(t)
        return {"ok": True, "progress": prog}

    async def report_file(
        self,
        task_id: str,
        *,
        path: str,
        description: str | None = None,
        deliverable: bool | None = None,
    ) -> dict[str, Any]:
        t = self._get(task_id)
        p = Path(str(path or "")).expanduser()
        if not p.is_absolute() or p.is_symlink() or not p.is_file():
            raise TaskError("task_bad_request", f"file does not exist or is symlink: {path}")
        if _is_internal_control_file(p):
            raise TaskError("task_forbidden", f"internal control file cannot be registered: {p.name}")
        resolved = p.resolve(strict=True)
        if _is_internal_control_file(resolved):
            raise TaskError("task_forbidden", f"internal control file cannot be registered: {p.name}")
        roots = self._file_roots(t)
        allowed = False
        for r in roots:
            try:
                if resolved.is_relative_to(Path(r).expanduser().resolve()):
                    allowed = True
                    break
            except OSError:
                continue
        if not allowed:
            raise TaskError("task_forbidden", f"file path outside allowed work roots: {p.name}")
        entry: dict[str, Any] = {
            "path": str(resolved),
            "name": p.name,
            "size": resolved.stat().st_size,
            "description": self.scrub_text(str(description or "")),
            "reported_at": time.time(),
        }
        if deliverable is not None:
            entry["deliverable"] = bool(deliverable)
        t.files = [f for f in t.files if f.get("path") != entry["path"]] + [entry]
        self._save(t)
        return {"ok": True, "file": entry}

    async def submit_report(
        self,
        task_id: str,
        *,
        summary: str,
        report_markdown: str = "",
        result: dict[str, Any] | None = None,
        outcome: str = "completed",
        **kwargs: Any,
    ) -> dict[str, Any]:
        del kwargs
        t = self._get(task_id)
        if t.status in TERMINAL:
            raise TaskError("task_conflict", f"cannot submit report for terminal task {t.task_id} ({t.status})")
        clean_summary = self.scrub_text(str(summary or "").strip())
        if not clean_summary:
            raise TaskError("task_bad_request", "summary is required")
        clean_md = self.scrub_text(str(report_markdown or ""))
        clean_outcome = str(outcome or "completed").strip()
        if clean_outcome not in CORE_OUTCOMES:
            raise TaskError("task_bad_request", f"invalid outcome: {clean_outcome!r}")
        if result is not None:
            if not isinstance(result, Mapping):
                raise TaskError("task_bad_request", "result must be a JSON object")
            try:
                raw_res = json.dumps(result, ensure_ascii=False).encode("utf-8")
            except (TypeError, ValueError) as exc:
                raise TaskError("task_bad_request", f"result must be JSON-serializable: {exc}") from exc
            if len(raw_res) > CORE_RESULT_MAX_BYTES:
                raise TaskError("task_bad_request", f"result exceeds {CORE_RESULT_MAX_BYTES} bytes")
            t.result = dict(result)
        t.summary = clean_summary
        t.report_markdown = truncate_preserving_tail(clean_md, REPORT_MAX_BYTES) if clean_md else ""
        t.outcome = clean_outcome
        rno = int(t.round_no or 1)
        self._full_reports[(t.task_id, rno)] = clean_md
        if clean_md:
            self.store.write_report(t.task_id, clean_md)
            atomic_write_text(self.store.task_dir(t.task_id) / "rounds" / f"r{rno}.md", clean_md)
        self._save(t)
        return {"ok": True, "task_id": t.task_id, "result_saved": result is not None}

    def get_report(self, task_id: str, *, round_no: int | None = None) -> dict[str, Any]:
        t = self._get(task_id)
        if round_no is not None:
            cached = self._full_reports.get((t.task_id, int(round_no)))
            if cached:
                return {
                    "task_id": t.task_id,
                    "round": int(round_no),
                    "format": "markdown",
                    "content": cached,
                    "summary": t.summary,
                }
            rfile = self.store.task_dir(t.task_id) / "rounds" / f"r{int(round_no)}.md"
            if rfile.is_file():
                content = rfile.read_text(encoding="utf-8", errors="replace")
                return {
                    "task_id": t.task_id,
                    "round": int(round_no),
                    "format": "markdown",
                    "content": content,
                    "summary": t.summary,
                }
            if int(round_no) != int(t.round_no or 1):
                raise TaskError("report_not_found", f"no report found for task {t.task_id} round {round_no}")
        report_file = self.store.task_dir(t.task_id) / "report.md"
        if report_file.is_file():
            content = report_file.read_text(encoding="utf-8", errors="replace")
            return {"task_id": t.task_id, "format": "markdown", "content": content, "summary": t.summary}
        if t.report_markdown:
            return {"task_id": t.task_id, "format": "markdown", "content": t.report_markdown, "summary": t.summary}
        raise TaskError("report_not_found", f"no report found for task {t.task_id}")

    async def get_report_async(self, task_id: str, *, round_no: int | None = None) -> dict[str, Any]:
        return self.get_report(task_id, round_no=round_no)

    def trace_view(
        self,
        task_id: str,
        *,
        since_seq: int = 0,
        plan_step: str | None = None,
        filt: str | None = None,
    ) -> dict[str, Any]:
        t = self._get(task_id)
        nodes = self.trace.nodes(t.task_id, since_seq=since_seq)
        if plan_step:
            nodes = [n for n in nodes if str(n.get("plan_step") or "") == plan_step]
        if filt:
            f_low = filt.strip().lower()
            nodes = [
                n
                for n in nodes
                if f_low in str(n.get("kind") or "").lower()
                or f_low in str(n.get("cls") or "").lower()
                or f_low in str(n.get("status") or "").lower()
                or f_low in str(n.get("tool") or "").lower()
                or f_low in str(n.get("title") or "").lower()
            ]
        return {"task_id": t.task_id, "nodes": nodes}

    def trace_call(self, task_id: str, node_id: str) -> dict[str, Any]:
        t = self._get(task_id)
        return {"task_id": t.task_id, "node_id": node_id, **self.trace.blob(t.task_id, node_id)}

    def _file_roots(self, task: Task) -> tuple[Path, ...]:
        roots = getattr(self.settings, "work_roots", ()) or ()
        if roots:
            return tuple(Path(r) for r in roots)
        scoped: list[Path] = []
        if task.workdir:
            scoped.append(Path(task.workdir))
        scoped.append(self.store.task_dir(task.task_id))
        return tuple(scoped)

    def read_file(self, task_id: str, path: str) -> dict[str, Any]:
        t = self._get(task_id)
        entry = next((f for f in t.files if f.get("path") == path), None)
        if entry is None:
            want_norm: str | None = None
            try:
                want_norm = os.path.normcase(str(Path(path).expanduser().resolve(strict=False)))
            except (OSError, RuntimeError, ValueError):
                want_norm = None
            if want_norm is not None:
                for f in t.files:
                    fp = f.get("path")
                    if not fp:
                        continue
                    try:
                        cand_norm = os.path.normcase(str(Path(str(fp)).expanduser().resolve(strict=False)))
                    except (OSError, RuntimeError, ValueError):
                        continue
                    if cand_norm == want_norm:
                        entry = f
                        break
        if entry is None:
            raise TaskError("task_bad_request", "file is not registered on this task")
        reg_path = str(entry["path"])
        p = Path(reg_path)
        if p.suffix.lower() not in CORE_TEXT_EXTS:
            raise TaskError("task_bad_request", f"unsupported non-text file: {p.suffix or 'none'}")
        raw = _safe_open_under_roots(reg_path, self._file_roots(t))
        truncated = len(raw) > CORE_FILE_MAX_BYTES
        content = raw[:CORE_FILE_MAX_BYTES].decode("utf-8", errors="ignore" if truncated else "replace")
        return {"task_id": t.task_id, "path": reg_path, "name": p.name, "content": content, "truncated": truncated}

    # ── Terminal State Transition ──
    async def _finish(
        self,
        t: Task,
        final: str,
        *,
        error: str | None = None,
        schedule: bool = True,
    ) -> None:
        lock = self._finish_locks.setdefault(t.task_id, asyncio.Lock())
        transitioned = False
        try:
            async with lock:
                transitioned = await self._finish_locked(t, final, error=error)
        finally:
            if not lock.locked() and self._finish_locks.get(t.task_id) is lock:
                self._finish_locks.pop(t.task_id, None)
        if not transitioned:
            return
        for key, hook in list(self._terminal_hooks.items()):
            if key in (t.links or {}) and callable(hook.get("fn")):
                try:
                    res = hook["fn"](t, final)
                    if asyncio.iscoroutine(res):
                        await res
                except Exception:  # noqa: BLE001
                    logger.exception("terminal hook %s failed for task %s", key, t.task_id)
        dependencies.reconcile(self, parent_id=t.task_id)
        if schedule:
            self._schedule()

    async def _finish_locked(
        self,
        t: Task,
        final: str,
        *,
        error: str | None = None,
    ) -> bool:
        if t.status in TERMINAL:
            return False
        t.status = final
        t.finished_at = time.time()
        self._resolve_pending_interactions(t, final)
        self.revoke_cli_token(t.task_id)
        self._steer_locks.pop(t.task_id, None)
        if error is not None:
            t.error = self.scrub_text(error)
        rno = int(t.round_no or 1)
        if t.rounds and int(t.rounds[-1].get("round") or 0) == rno:
            t.rounds[-1]["status"] = final
            t.rounds[-1]["summary"] = t.summary
            t.rounds[-1]["error"] = t.error
            t.rounds[-1]["finished_at"] = t.finished_at
        full_md = self._full_reports.pop((t.task_id, rno), None)
        if full_md:
            self.store.write_report(t.task_id, full_md)
            atomic_write_text(self.store.task_dir(t.task_id) / "rounds" / f"r{rno}.md", full_md)
        self._save(t)
        self._emit(t, final)
        if final != "cancelled":
            self._notify(t, final)
        return True

    # ── Preferences & Health ──
    def get_prefs(self) -> dict[str, Any]:
        return {
            **self.prefs,
            "max_active": self.max_active,
            "max_active_range": list(MAX_ACTIVE_RANGE),
            "max_scheduled": self.max_scheduled,
            "max_scheduled_range": list(MAX_SCHEDULED_RANGE),
            "question_timeout_minutes": self.question_timeout_minutes(),
            "question_timeout_range": list(QUESTION_TIMEOUT_RANGE),
        }

    def set_prefs(self, body: Mapping[str, Any]) -> dict[str, Any]:
        new = dict(self.prefs)
        if "max_active" in body and body["max_active"] is not None:
            n = valid_max_active(body["max_active"])
            if n is None:
                raise TaskError("task_bad_request", f"max_active must be in {MAX_ACTIVE_RANGE}")
            new["max_active"] = n
        if "max_scheduled" in body and body["max_scheduled"] is not None:
            n = valid_max_scheduled(body["max_scheduled"])
            if n is None:
                raise TaskError("task_bad_request", f"max_scheduled must be in {MAX_SCHEDULED_RANGE}")
            new["max_scheduled"] = n
        if "question_timeout_minutes" in body and body["question_timeout_minutes"] is not None:
            n = valid_question_timeout(body["question_timeout_minutes"])
            if n is None:
                raise TaskError("task_bad_request", f"question_timeout_minutes must be in {QUESTION_TIMEOUT_RANGE}")
            new["question_timeout_minutes"] = n
        self.store.save_prefs(new)
        self.prefs = new
        self._schedule()
        out = self.get_prefs()
        self.notify_sink.emit_event("prefs", out)
        return out

    def health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "pid": os.getpid(),
            "active": self.active_count(),
            "queued": sum(1 for t in self.tasks.values() if t.status == "queued"),
            "store_mode": getattr(self.store, "mode", "unknown"),
        }
