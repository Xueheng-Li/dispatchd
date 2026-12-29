"""Live Feishu dynamic progress card bridge orchestrating SSE, throttling, and updates."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import stat
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .._platform import atomic_write_private_text
from .cards import (
    extract_pending_question,
    filter_deliverable_files,
    filter_visible_trace_nodes,
    overview_priority,
    render_overview_card,
    render_task_card,
    safe_int,
    serialize_card_json,
)
from .client import DispatchdApiClient, DispatchdControlClient
from .config import FeishuBridgeConfig
from .constants import (
    DEFAULT_MAX_IGNORED_TERMINAL,
    DEFAULT_MAX_OVERVIEW_ITEMS,
    DEFAULT_MAX_TRACE_NODES_PER_TASK,
    DEFAULT_RECENT_TRACE_LINES,
    MIN_CARD_BYTES,
    TERMINAL_STATUSES,
    WAITING_GATE_STATUSES,
)
from .transport import FeishuCardTransport, LarkSdkTransport
from .ws_listener import CardActionDispatcher, LarkWsCardListener

logger = logging.getLogger("dispatchd.feishu.bridge")

_STATE_FILE_VERSION = 2
_MAX_TRACE_HYDRATE_PAGES = 10
_MAX_TERMINAL_HYDRATE_ATTEMPTS = 2


@dataclass
class TaskCardState:
    """Per-task dynamic card state, revision tracking, and throttle bookkeeping."""

    task_id: str
    summary: dict[str, Any]
    detail: dict[str, Any] | None = None
    trace_nodes: dict[str, dict[str, Any]] = field(default_factory=dict)
    changes_summary: dict[str, int] = field(default_factory=dict)
    message_id: str | None = None
    last_sent_json: str | None = None
    last_fingerprint: str | None = None
    last_patch_mono: float = 0.0
    last_status: str | None = None
    revision: int = 0
    last_trace_seq: int = 0
    terminal_observed_at: float | None = None
    terminal_flushed: bool = False
    terminal_hydrated: bool = False
    terminal_hydrate_attempts: int = 0
    hydrated_trace: bool = False
    permanent_gone: bool = False
    reopened_needs_save: bool = False
    patch_count: int = 0
    send_count: int = 0
    # Sleeping timer task only (never holds self.lock or runs transport I/O)
    timer_task: asyncio.Task[Any] | None = None
    flush_in_flight: bool = False
    resync_needed: bool = False
    resync_force: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class FeishuProgressBridge:
    """Consumes ``dispatchd`` SSE + REST APIs and maintains live Feishu Card JSON 2.0 cards."""

    def __init__(
        self,
        config: FeishuBridgeConfig,
        *,
        api_client: DispatchdApiClient | None = None,
        control_client: DispatchdControlClient | None = None,
        transport: FeishuCardTransport | None = None,
        ws_listener_factory: Callable[[FeishuBridgeConfig, CardActionDispatcher], Any] | None = None,
        clock: Callable[[], float] | None = None,
        wall_clock: Callable[[], float] | None = None,
    ) -> None:
        config.validate(require_credentials=(transport is None), require_target=True)
        self.config = config
        self._mono = clock or time.monotonic
        self._wall = wall_clock or time.time
        self._started_wall = self._wall()

        self.api_client = api_client or DispatchdApiClient(
            config.dispatchd_url,
            config.dispatchd_server_key,
            timeout=config.api_timeout_seconds,
            reconnect_min=config.sse_reconnect_min,
            reconnect_max=config.sse_reconnect_max,
        )
        self.control_client = control_client or DispatchdControlClient(
            config.dispatchd_url,
            config.dispatchd_server_key,
            timeout=config.control_timeout_seconds,
        )
        self.transport: FeishuCardTransport = transport or LarkSdkTransport(
            config.app_id,
            config.app_secret,
            domain=config.resolved_domain(),
        )
        self._ws_listener_factory = ws_listener_factory
        self._ws_listener: Any = None
        self.action_dispatcher: CardActionDispatcher | None = None

        self._states: dict[str, TaskCardState] = {}
        self._ignored_terminal: OrderedDict[str, float] = OrderedDict()
        self._startup_excluded: OrderedDict[str, float] = OrderedDict()
        self._initial_snapshot_seen: bool = False
        self._stop_event = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._semaphore = asyncio.Semaphore(config.max_concurrent_updates)
        self._heartbeat_task: asyncio.Task[Any] | None = None
        self._ws_watch_task: asyncio.Task[Any] | None = None
        self._ws_watch_interval: float = 1.0
        self._ws_max_restarts: int = 3
        self._ws_restart_backoff: float = 1.5
        self._bg_tasks: set[asyncio.Task[Any]] = set()

        # Overview card mode state (sleeping timer separated from serialized lock-held I/O)
        self._overview_tasks: dict[str, dict[str, Any]] = {}
        self._overview_message_id: str | None = None
        self._overview_last_json: str | None = None
        self._overview_last_fingerprint: str | None = None
        self._overview_last_mono: float = 0.0
        self._overview_timer_task: asyncio.Task[Any] | None = None
        self._overview_in_flight: bool = False
        self._overview_resync_needed: bool = False
        self._overview_lock = asyncio.Lock()

        # Observability counters
        self.cards_sent: int = 0
        self.cards_patched: int = 0
        self.patches_skipped_dedupe: int = 0
        self.pruned_mappings: int = 0
        self.ws_started: bool = False
        self.ws_restarts: int = 0
        self.ws_error: BaseException | None = None
        self.auth_halted: bool = False

        self._scope_fingerprint = self._compute_scope_fingerprint()
        self._load_state_file()

    def _compute_scope_fingerprint(self) -> str:
        """Stable destination/instance fingerprint preventing cross-chat card leakage on state reload."""
        target = self.config.target
        scope_obj = {
            "app_id": self.config.app_id,
            "domain": self.config.resolved_domain(),
            "receive_id_type": target.receive_id_type if target is not None else "",
            "receive_id": target.receive_id if target is not None else "",
            "dispatchd_url": self.config.dispatchd_url.rstrip("/"),
            "card_mode": self.config.card_mode,
        }
        raw = json.dumps(scope_obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    @property
    def stats(self) -> dict[str, Any]:
        return {
            "mode": self.config.mode,
            "card_mode": self.config.card_mode,
            "ws_started": self.ws_started,
            "auth_halted": self.auth_halted,
            "cards_sent": self.cards_sent,
            "cards_patched": self.cards_patched,
            "patches_skipped_dedupe": self.patches_skipped_dedupe,
            "sse_reconnects": self.api_client.sse_reconnects,
            "tracked_tasks": len(self._states),
            "pruned_mappings": self.pruned_mappings,
            "message_ids": {
                tid: st.message_id for tid, st in self._states.items() if st.message_id is not None
            },
            "overview_message_id": self._overview_message_id,
        }

    # ── Optional Destination-Scoped Message-ID Mapping Persistence ──
    def _load_state_file(self) -> None:
        sf = self.config.state_file
        if sf is None:
            return
        if sf.is_symlink() or sf.parent.is_symlink():
            logger.warning("refusing to load symlink Feishu bridge state file %s", sf)
            return
        if not sf.exists():
            return
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(sf, flags)
            try:
                st_info = os.fstat(fd)
                if not stat.S_ISREG(st_info.st_mode):
                    logger.warning("refusing non-regular Feishu bridge state file %s", sf)
                    return
                with os.fdopen(fd, "r", encoding="utf-8") as fh:
                    fd = -1
                    raw = json.loads(fh.read())
            finally:
                if fd >= 0:
                    with contextlib.suppress(OSError):
                        os.close(fd)
        except (OSError, ValueError) as exc:
            logger.warning("ignoring unreadable Feishu bridge state file %s: %s", sf, exc)
            return
        if not isinstance(raw, dict):
            return
        if raw.get("version") != _STATE_FILE_VERSION or raw.get("scope_fingerprint") != self._scope_fingerprint:
            logger.warning(
                "ignoring Feishu bridge state file %s because destination/app/dispatchd scope changed or is unscoped",
                sf,
            )
            return
        ov_mid = raw.get("overview_message_id")
        if isinstance(ov_mid, str) and ov_mid.strip():
            self._overview_message_id = ov_mid.strip()
        raw_cards = raw.get("task_cards")
        if isinstance(raw_cards, dict):
            for tid, mid in raw_cards.items():
                if isinstance(tid, str) and isinstance(mid, str) and tid.strip() and mid.strip():
                    self._states[tid] = TaskCardState(
                        task_id=tid,
                        summary={"task_id": tid, "status": "running"},
                        message_id=mid.strip(),
                    )

    def _save_state_file(self) -> None:
        sf = self.config.state_file
        if sf is None:
            return
        if sf.is_symlink() or sf.parent.is_symlink():
            logger.warning("refusing to persist Feishu bridge state file through symlink %s", sf)
            return
        payload = {
            "version": _STATE_FILE_VERSION,
            "scope_fingerprint": self._scope_fingerprint,
            "overview_message_id": self._overview_message_id,
            "task_cards": {
                tid: st.message_id
                for tid, st in self._states.items()
                if st.message_id and not st.permanent_gone and st.terminal_observed_at is None
            },
            "updated_at": self._wall(),
        }
        try:
            atomic_write_private_text(
                sf,
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                reject_symlink=True,
            )
        except OSError as exc:
            logger.warning("failed persisting Feishu bridge state file %s: %s", sf, exc)

    # ── Lifecycle ──
    def _schedule_bg(self, coro: Any, *, name: str) -> asyncio.Task[Any]:
        task = asyncio.get_running_loop().create_task(coro, name=name)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _on_ws_action_applied(self, task_id: str) -> None:
        """Thread-safe hook invoked by WebSocket callback thread after a button action."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(self._schedule_immediate_refresh_from_api, task_id)

    def _schedule_immediate_refresh_from_api(self, task_id: str) -> None:
        if self._stop_event.is_set() or self.auth_halted:
            return
        self._schedule_bg(self._refresh_task_from_api(task_id), name=f"feishu-refresh-{task_id}")

    async def _refresh_task_from_api(self, task_id: str) -> None:
        st_before = self._states.get(task_id)
        start_rev = st_before.revision if st_before is not None else -1
        if st_before is not None and st_before.terminal_observed_at is not None and st_before.terminal_hydrated:
            return
        try:
            detail = await self.api_client.get_task(task_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("failed fetching refreshed detail for %s: %s", task_id, exc)
            return
        if not detail:
            return
        if self.config.card_mode == "overview":
            if task_id not in self._startup_excluded:
                self._overview_tasks[task_id] = detail
                await self._trigger_overview_flush(immediate=True)
            return

        if task_id in self._startup_excluded:
            return
        st = self._states.get(task_id)
        rest_status = str(detail.get("status") or "")
        if st is None:
            if start_rev != -1:
                # Task was pruned while REST request was in flight
                return
            st = TaskCardState(task_id=task_id, summary=dict(detail), detail=dict(detail))
            if rest_status in TERMINAL_STATUSES:
                st.terminal_observed_at = self._mono()
                st.terminal_hydrated = True
            self._states[task_id] = st
        else:
            # Discard stale REST snapshot if newer SSE events arrived or terminal state was already observed
            if st.revision != start_rev:
                return
            if st.terminal_observed_at is not None and rest_status not in TERMINAL_STATUSES:
                return
            st.summary = dict(detail)
            st.detail = dict(detail)
            if rest_status in TERMINAL_STATUSES:
                st.terminal_observed_at = st.terminal_observed_at or self._mono()
                st.terminal_hydrated = True
        await self._trigger_task_flush(st, force=True)

    def _start_ws_if_interactive(self) -> None:
        if self.config.mode != "interactive":
            return
        if not self.config.allowed_feishu_users:
            logger.warning(
                "Feishu bridge started in interactive mode with empty ALLOWED_FEISHU_USERS; "
                "all card button clicks will be rejected fail-closed until ALLOWED_FEISHU_USERS is configured."
            )
        if self.action_dispatcher is None:
            self.action_dispatcher = CardActionDispatcher(
                self.config,
                self.control_client,
                on_action_applied=self._on_ws_action_applied,
            )
        self._launch_ws_listener()

    def _launch_ws_listener(self) -> None:
        assert self.action_dispatcher is not None
        if self._ws_listener is not None:
            with contextlib.suppress(Exception):
                self._ws_listener.stop()
            self._ws_listener = None
        if self._ws_listener_factory is not None:
            self._ws_listener = self._ws_listener_factory(self.config, self.action_dispatcher)
        else:
            self._ws_listener = LarkWsCardListener(self.config, self.action_dispatcher)
        self._ws_listener.start()
        wait_fn = getattr(self._ws_listener, "wait_ready", None)
        if callable(wait_fn):
            ok = wait_fn(timeout=2.0)
            start_err = getattr(self._ws_listener, "start_error", None)
            if not ok or start_err is not None:
                with contextlib.suppress(Exception):
                    self._ws_listener.stop()
                self._ws_listener = None
                self.ws_started = False
                raise RuntimeError(f"Feishu WebSocket listener failed to start: {start_err or 'timeout'}")
        self.ws_error = None
        self.ws_started = True

    async def _ws_watchdog_loop(self) -> None:
        """Monitor interactive WS listener thread health and attempt bounded recovery on exit."""
        interval = max(0.05, float(self._ws_watch_interval))
        while not self._stop_event.is_set() and not self.auth_halted:
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
                return
            except asyncio.TimeoutError:
                pass
            ws = self._ws_listener
            if ws is None or not hasattr(ws, "is_alive"):
                continue
            if ws.is_alive:
                continue
            err = getattr(ws, "start_error", None) or RuntimeError("Feishu WebSocket listener exited unexpectedly")
            logger.error("Feishu WebSocket listener exited unexpectedly (%s); attempting bounded recovery", err)
            recovered = False
            for attempt in range(1, max(0, int(self._ws_max_restarts)) + 1):
                if self._stop_event.is_set() or self.auth_halted:
                    return
                delay = max(0.05, float(self._ws_restart_backoff) * (2 ** (attempt - 1)))
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                    return
                except asyncio.TimeoutError:
                    pass
                try:
                    await asyncio.to_thread(self._launch_ws_listener)
                    self.ws_restarts += 1
                    logger.info("Feishu WebSocket listener recovered on attempt %d", attempt)
                    recovered = True
                    break
                except Exception as exc:  # noqa: BLE001
                    err = exc
                    logger.error("Feishu WebSocket listener recovery attempt %d failed: %s", attempt, exc)
            if not recovered:
                self.ws_error = err if isinstance(err, BaseException) else RuntimeError(str(err))
                self.ws_started = False
                self._stop_event.set()
                return

    def _on_sse_connected(self) -> None:
        if self.api_client.sse_reconnects > 0:
            for st in self._states.values():
                if st.terminal_observed_at is None and not st.permanent_gone:
                    st.hydrated_trace = False

    async def run(self) -> None:
        """Run the SSE consumer, heartbeat loop, and (in interactive mode) WS listener until stopped."""
        self._loop = asyncio.get_running_loop()
        self._stop_event.clear()
        self.ws_error = None
        self._start_ws_if_interactive()
        if self.config.heartbeat_seconds > 0:
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(), name="feishu-heartbeat")
        if self.config.mode == "interactive" and self._ws_listener is not None:
            self._ws_watch_task = asyncio.create_task(self._ws_watchdog_loop(), name="feishu-ws-watchdog")
        try:
            async for ev_name, payload in self.api_client.iter_events(
                stop_event=self._stop_event,
                on_connected=self._on_sse_connected,
            ):
                if self._stop_event.is_set() or self.auth_halted:
                    break
                await self.handle_sse_event(ev_name, payload)
                if self.auth_halted:
                    break
        finally:
            await self.aclose()
        if self.ws_error is not None:
            raise RuntimeError(f"Feishu WebSocket listener stopped unexpectedly: {self.ws_error}") from self.ws_error

    def request_stop(self) -> None:
        self._stop_event.set()

    async def aclose(self) -> None:
        self._stop_event.set()
        if self._ws_watch_task is not None and not self._ws_watch_task.done():
            self._ws_watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._ws_watch_task
        self._ws_watch_task = None
        if self._heartbeat_task is not None and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._heartbeat_task
        self._heartbeat_task = None

        timers: list[asyncio.Task[Any]] = []
        for st in self._states.values():
            if st.timer_task is not None and not st.timer_task.done():
                st.timer_task.cancel()
                timers.append(st.timer_task)
            st.timer_task = None
        if self._overview_timer_task is not None and not self._overview_timer_task.done():
            self._overview_timer_task.cancel()
            timers.append(self._overview_timer_task)
        self._overview_timer_task = None
        for t in timers:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t

        bg = list(self._bg_tasks)
        self._bg_tasks.clear()
        for t in bg:
            if not t.done():
                t.cancel()
        for t in bg:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t

        if self._ws_listener is not None:
            with contextlib.suppress(Exception):
                self._ws_listener.stop()
            self._ws_listener = None
        self.ws_started = False
        self._save_state_file()
        await self.api_client.aclose()

    # ── Heartbeat & Bounded Memory Cleanup ──
    async def _heartbeat_loop(self) -> None:
        interval = max(1.0, float(self.config.heartbeat_seconds))
        while not self._stop_event.is_set() and not self.auth_halted:
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
                return
            except asyncio.TimeoutError:
                pass
            self.prune_completed()
            if self.config.card_mode == "overview":
                if any(str(t.get("status") or "") not in TERMINAL_STATUSES for t in self._overview_tasks.values()):
                    await self._trigger_overview_flush(immediate=False, allow_elapsed_tick=True)
                continue
            for st in list(self._states.values()):
                if st.permanent_gone or st.terminal_observed_at is not None or st.message_id is None:
                    continue
                if str(st.summary.get("status") or "") == "running":
                    if (self._mono() - st.last_patch_mono) >= interval * 0.9:
                        await self._trigger_task_flush(st, force=False, allow_elapsed_tick=True)

    def _evict_state(self, tid: str, st: TaskCardState) -> None:
        if st.timer_task is not None and not st.timer_task.done():
            st.timer_task.cancel()
        st.timer_task = None
        st.detail = None
        st.trace_nodes.clear()
        self._states.pop(tid, None)
        self._record_ignored_terminal(tid)

    def prune_completed(self) -> int:
        """Evict expired or excess terminal/abandoned mappings so memory stays strictly bounded."""
        now = self._mono()
        removed = 0
        ttl = float(self.config.completed_ttl_seconds)
        cap = int(self.config.max_retained_completed)

        terminal_items: list[tuple[float, str, TaskCardState]] = []
        for tid, st in list(self._states.items()):
            if st.flush_in_flight:
                continue
            if st.terminal_observed_at is not None:
                if ttl == 0 or (now - st.terminal_observed_at) >= ttl:
                    self._evict_state(tid, st)
                    removed += 1
                else:
                    terminal_items.append((st.terminal_observed_at, tid, st))

        if len(terminal_items) > cap:
            terminal_items.sort(key=lambda x: x[0])
            excess = len(terminal_items) - cap
            for _ts, tid, st in terminal_items[:excess]:
                self._evict_state(tid, st)
                removed += 1

        if removed:
            self.pruned_mappings += removed
        return removed

    def _record_ignored_terminal(self, task_id: str) -> None:
        self._ignored_terminal.pop(task_id, None)
        self._ignored_terminal[task_id] = self._mono()
        while len(self._ignored_terminal) > DEFAULT_MAX_IGNORED_TERMINAL:
            self._ignored_terminal.popitem(last=False)

    def _record_startup_excluded(self, task_id: str) -> None:
        self._startup_excluded.pop(task_id, None)
        self._startup_excluded[task_id] = self._mono()
        while len(self._startup_excluded) > DEFAULT_MAX_IGNORED_TERMINAL:
            self._startup_excluded.popitem(last=False)

    # ── SSE Event Handling ──
    async def handle_sse_event(self, event_name: str, payload: Mapping[str, Any]) -> None:
        """Process one decoded SSE event from ``GET /v1/events``."""
        if self.auth_halted:
            return
        if event_name == "tasks":
            await self._on_tasks_snapshot(payload)
        elif event_name == "task.event":
            await self._on_task_event(payload)
        elif event_name == "task.trace":
            await self._on_task_trace(payload)

    async def _on_tasks_snapshot(self, payload: Mapping[str, Any]) -> None:
        raw_items = payload.get("items")
        if not isinstance(raw_items, list):
            return
        items = [dict(item) for item in raw_items if isinstance(item, Mapping) and item.get("task_id")]
        first_snapshot = not self._initial_snapshot_seen
        self._initial_snapshot_seen = True

        if self.config.card_mode == "overview":
            await self._handle_overview_snapshot(items, first_snapshot=first_snapshot)
            return

        flush_coros: list[Any] = []
        for item in items:
            tid = str(item["task_id"])
            status = str(item.get("status") or "queued")
            existing = self._states.get(tid)

            # Never spam Feishu with historical finished tasks (or active tasks when --no-attach-existing)
            if first_snapshot and existing is None:
                if status in TERMINAL_STATUSES:
                    self._record_ignored_terminal(tid)
                    continue
                if not self.config.attach_existing_active:
                    self._record_startup_excluded(tid)
                    continue

            if tid in self._startup_excluded:
                if status in TERMINAL_STATUSES:
                    self._startup_excluded.pop(tid, None)
                    self._record_ignored_terminal(tid)
                continue

            if tid in self._ignored_terminal:
                if status in TERMINAL_STATUSES:
                    continue
                self._ignored_terminal.pop(tid, None)

            if existing is None:
                if status in TERMINAL_STATUSES:
                    created_at = item.get("created_at")
                    is_recent = (
                        isinstance(created_at, (int, float))
                        and not isinstance(created_at, bool)
                        and float(created_at) >= self._started_wall - 2.0
                    )
                    if not is_recent:
                        self._record_ignored_terminal(tid)
                        continue
                st = TaskCardState(task_id=tid, summary=item, revision=1)
                if status in TERMINAL_STATUSES:
                    st.terminal_observed_at = self._mono()
                self._states[tid] = st
                flush_coros.append(self._schedule_or_flush(st, immediate=True))
                continue

            prev_status = existing.last_status or str(existing.summary.get("status") or "")
            status_changed = prev_status != status
            reopened = existing.terminal_observed_at is not None and status not in TERMINAL_STATUSES
            terminal_updated = (
                status in TERMINAL_STATUSES
                and existing.terminal_observed_at is not None
                and (
                    (item.get("round") is not None and item.get("round") != existing.summary.get("round"))
                    or (item.get("finished_at") is not None and item.get("finished_at") != existing.summary.get("finished_at"))
                    or (item.get("summary") is not None and item.get("summary") != existing.summary.get("summary"))
                    or (item.get("error") is not None and item.get("error") != existing.summary.get("error"))
                )
            )
            if reopened or terminal_updated:
                existing.terminal_observed_at = self._mono() if status in TERMINAL_STATUSES else None
                existing.terminal_flushed = False
                existing.terminal_hydrated = False
                existing.terminal_hydrate_attempts = 0
                existing.detail = None
                if reopened:
                    existing.reopened_needs_save = True

            if existing.terminal_flushed and existing.terminal_hydrated and not status_changed and not terminal_updated:
                continue

            existing.summary = item
            existing.revision += 1
            if status in TERMINAL_STATUSES:
                existing.terminal_observed_at = existing.terminal_observed_at or self._mono()
            immediate = (
                status_changed
                or reopened
                or terminal_updated
                or existing.message_id is None
                or (status in TERMINAL_STATUSES and (not existing.terminal_flushed or not existing.terminal_hydrated))
            )
            flush_coros.append(self._schedule_or_flush(existing, immediate=immediate))

        if flush_coros:
            await asyncio.gather(*flush_coros)
        if first_snapshot:
            present_ids = {str(item["task_id"]) for item in items}
            stale_reloaded = [
                tid
                for tid, st in self._states.items()
                if st.last_status is None and tid not in present_ids
            ]
            for tid in stale_reloaded:
                self._states.pop(tid, None)
            if stale_reloaded:
                self._save_state_file()
        self.prune_completed()

    async def _on_task_event(self, payload: Mapping[str, Any]) -> None:
        tid = str(payload.get("task_id") or "").strip()
        if not tid:
            return
        status = str(payload.get("status") or "").strip()
        kind = str(payload.get("kind") or "").strip()
        if not status and kind in ("completed", "failed", "cancelled", "interrupted", "paused"):
            status = kind

        if tid in self._startup_excluded:
            if status in TERMINAL_STATUSES:
                self._startup_excluded.pop(tid, None)
                self._record_ignored_terminal(tid)
            return

        if self.config.card_mode == "overview":
            cur = dict(self._overview_tasks.get(tid) or {"task_id": tid})
            if payload.get("seq") is not None:
                cur["seq"] = payload.get("seq")
            if payload.get("title"):
                cur["title"] = payload.get("title")
            if status:
                cur["status"] = status
            self._overview_tasks[tid] = cur
            await self._schedule_overview_flush(immediate=True)
            return

        if tid in self._ignored_terminal and status in TERMINAL_STATUSES:
            return
        if tid in self._ignored_terminal and status and status not in TERMINAL_STATUSES:
            self._ignored_terminal.pop(tid, None)

        st = self._states.get(tid)
        if st is None:
            summary: dict[str, Any] = {
                "task_id": tid,
                "seq": payload.get("seq"),
                "title": payload.get("title") or tid,
                "status": status or "running",
            }
            st = TaskCardState(task_id=tid, summary=summary, revision=1)
            if (status or "") in TERMINAL_STATUSES:
                st.terminal_observed_at = self._mono()
            self._states[tid] = st
        else:
            if status:
                st.summary["status"] = status
            if payload.get("title"):
                st.summary["title"] = payload.get("title")
            if payload.get("seq") is not None:
                st.summary["seq"] = payload.get("seq")
            if st.terminal_observed_at is not None and status and status not in TERMINAL_STATUSES:
                st.terminal_observed_at = None
                st.terminal_flushed = False
                st.terminal_hydrated = False
                st.terminal_hydrate_attempts = 0
                st.detail = None
                st.reopened_needs_save = True
            elif status in TERMINAL_STATUSES:
                st.terminal_observed_at = st.terminal_observed_at or self._mono()
            st.revision += 1

        await self._schedule_or_flush(st, immediate=True)

    async def _on_task_trace(self, payload: Mapping[str, Any]) -> None:
        tid = str(payload.get("task_id") or "").strip()
        if not tid or self.config.card_mode == "overview":
            return
        if tid in self._startup_excluded or tid in self._ignored_terminal:
            return

        st = self._states.get(tid)
        if st is None:
            st = TaskCardState(task_id=tid, summary={"task_id": tid, "status": "running"}, revision=1)
            self._states[tid] = st
        if st.terminal_observed_at is not None:
            return

        nodes = payload.get("nodes")
        changed = False
        if isinstance(nodes, list):
            for raw_node in nodes:
                if not isinstance(raw_node, Mapping) or not raw_node.get("id"):
                    continue
                nid = str(raw_node["id"])
                seq_val = safe_int(raw_node.get("seq"), 0)
                prev = st.trace_nodes.get(nid)
                if prev is not None and safe_int(prev.get("seq"), 0) > seq_val:
                    continue
                st.trace_nodes[nid] = dict(raw_node)
                if seq_val > st.last_trace_seq:
                    st.last_trace_seq = seq_val
                changed = True
            self._trim_trace_nodes(st)

        cs = payload.get("changes_summary")
        if isinstance(cs, Mapping):
            st.changes_summary = {str(k): int(v) for k, v in cs.items() if isinstance(v, int)}
            changed = True

        if not changed:
            return
        st.revision += 1
        immediate = bool(payload.get("immediate")) or st.message_id is None
        await self._schedule_or_flush(st, immediate=immediate)

    @staticmethod
    def _trim_trace_nodes(st: TaskCardState) -> None:
        if len(st.trace_nodes) <= DEFAULT_MAX_TRACE_NODES_PER_TASK:
            return
        ordered = sorted(st.trace_nodes.items(), key=lambda kv: safe_int(kv[1].get("seq"), 0))
        st.trace_nodes = dict(ordered[-DEFAULT_MAX_TRACE_NODES_PER_TASK:])

    # ── Serialized Throttling & Flushing (Never Cancels Active Transport I/O) ──
    def _cancel_sleep_timer(self, st: TaskCardState) -> None:
        if st.timer_task is not None and not st.timer_task.done():
            st.timer_task.cancel()
        st.timer_task = None

    def _arm_trailing_timer(self, st: TaskCardState, wait_s: float) -> None:
        if st.timer_task is not None and not st.timer_task.done():
            return

        async def _sleep_then_flush() -> None:
            try:
                await asyncio.sleep(max(0.01, wait_s))
            except asyncio.CancelledError:
                return
            finally:
                if st.timer_task is asyncio.current_task():
                    st.timer_task = None
            if not self._stop_event.is_set() and not st.permanent_gone and not self.auth_halted:
                await self._trigger_task_flush(st, force=False)

        st.timer_task = asyncio.create_task(_sleep_then_flush(), name=f"feishu-timer-{st.task_id}")

    async def _schedule_or_flush(self, st: TaskCardState, *, immediate: bool) -> None:
        if st.permanent_gone or self.auth_halted:
            return
        if st.message_id is not None and not immediate and self._fingerprint(st) == st.last_fingerprint:
            self.patches_skipped_dedupe += 1
            return

        # If a flush is currently executing transport I/O, never cancel it: mark resync so
        # the serialized loop flushes the newest state immediately after I/O finishes.
        if st.flush_in_flight:
            self._cancel_sleep_timer(st)
            st.resync_needed = True
            if immediate:
                st.resync_force = True
            return

        now = self._mono()
        elapsed = now - st.last_patch_mono
        if immediate or st.message_id is None or elapsed >= self.config.throttle_seconds:
            self._cancel_sleep_timer(st)
            await self._trigger_task_flush(st, force=immediate)
            return

        self._arm_trailing_timer(st, self.config.throttle_seconds - elapsed)

    async def _trigger_task_flush(
        self,
        st: TaskCardState,
        *,
        force: bool,
        allow_elapsed_tick: bool = False,
    ) -> None:
        if st.flush_in_flight:
            st.resync_needed = True
            if force:
                st.resync_force = True
            return
        async with st.lock:
            st.flush_in_flight = True
            cur_force = force
            cur_tick = allow_elapsed_tick
            try:
                while True:
                    st.resync_needed = False
                    st.resync_force = False
                    await self._flush_task_locked(st, force=cur_force, allow_elapsed_tick=cur_tick)
                    if not st.resync_needed or self._stop_event.is_set() or st.permanent_gone or self.auth_halted:
                        break
                    cur_force = st.resync_force
                    cur_tick = False
            finally:
                st.flush_in_flight = False

    async def _hydrate_if_needed(self, st: TaskCardState, status: str) -> None:
        pa_raw = st.summary.get("pending_approval")
        approval_incomplete = not isinstance(pa_raw, Mapping) or not str(pa_raw.get("command") or "").strip()
        need_detail = (
            (status in TERMINAL_STATUSES and not st.terminal_hydrated and st.terminal_hydrate_attempts < _MAX_TERMINAL_HYDRATE_ATTEMPTS)
            or status == "waiting_answer"
            or (status == "waiting_approval" and approval_incomplete)
            or st.summary.get("seq") is None
        )
        if need_detail:
            if status in TERMINAL_STATUSES:
                st.terminal_hydrate_attempts += 1
            start_rev = st.revision
            try:
                detail = await self.api_client.get_task(st.task_id)
                if detail and st.revision == start_rev:
                    st.detail = detail
                    for key in (
                        "seq",
                        "title",
                        "status",
                        "round",
                        "executor",
                        "model",
                        "eta_minutes",
                        "started_at",
                        "finished_at",
                        "progress",
                        "pending_approval",
                        "pending_question",
                        "summary",
                        "error",
                        "queue_position",
                    ):
                        if key in detail and detail[key] is not None:
                            st.summary[key] = detail[key]
                    if str(st.summary.get("status") or "") in TERMINAL_STATUSES:
                        st.terminal_hydrated = True
            except Exception as exc:  # noqa: BLE001
                logger.debug("detail hydration skipped for %s: %s", st.task_id, exc)

        if not st.hydrated_trace and status not in ("queued", "waiting_deps"):
            try:
                since = st.last_trace_seq
                for _page in range(_MAX_TRACE_HYDRATE_PAGES):
                    nodes = await self.api_client.get_trace(st.task_id, since_seq=since)
                    if not nodes:
                        break
                    max_seq = since
                    for n in nodes:
                        if n.get("id"):
                            n_seq = safe_int(n.get("seq"), 0)
                            st.trace_nodes[str(n["id"])] = n
                            if n_seq > max_seq:
                                max_seq = n_seq
                    st.last_trace_seq = max_seq
                    self._trim_trace_nodes(st)
                    if len(nodes) < 300 or max_seq <= since:
                        break
                    since = max_seq
                st.hydrated_trace = True
            except Exception as exc:  # noqa: BLE001
                logger.debug("trace hydration skipped for %s: %s", st.task_id, exc)

    @staticmethod
    def _fingerprint(st: TaskCardState) -> str:
        s = st.summary
        visible_trace = filter_visible_trace_nodes(list(st.trace_nodes.values()))
        trace_cap = max(10, DEFAULT_RECENT_TRACE_LINES)
        trace_sig = [
            (
                str(n.get("id") or ""),
                safe_int(n.get("seq"), 0),
                str(n.get("status") or ""),
                str(n.get("tool") or n.get("cls") or n.get("kind") or ""),
                str(n.get("title") or n.get("args") or "")[:120],
                n.get("started_at"),
                n.get("ended_at"),
            )
            for n in visible_trace[-trace_cap:]
        ]
        steps_sig: list[tuple[Any, ...]] = []
        if not visible_trace and isinstance(st.detail, Mapping):
            raw_steps = st.detail.get("steps")
            if isinstance(raw_steps, list):
                flat_steps: list[Mapping[str, Any]] = []
                for step in raw_steps:
                    if not isinstance(step, Mapping):
                        continue
                    flat_steps.append(step)
                    ch_list = step.get("children")
                    if isinstance(ch_list, list):
                        flat_steps.extend(ch for ch in ch_list if isinstance(ch, Mapping))
                steps_sig = [
                    (
                        str(step.get("name") or step.get("kind") or ""),
                        str(step.get("status") or ""),
                        str(step.get("detail") or "")[:80],
                        step.get("duration"),
                    )
                    for step in flat_steps[-trace_cap:]
                ]
        deliverables = filter_deliverable_files(st.detail)
        detail_files_sig = {
            "count": len(deliverables),
            "items": [
                (str(f.get("name") or ""), str(f.get("description") or ""))
                for f in deliverables[:16]
            ],
        }
        pq = extract_pending_question(s, st.detail)
        key_obj = {
            "seq": s.get("seq"),
            "status": s.get("status"),
            "round": s.get("round"),
            "started_at": s.get("started_at"),
            "finished_at": s.get("finished_at"),
            "title": s.get("title"),
            "executor": s.get("executor"),
            "model": s.get("model"),
            "eta_minutes": s.get("eta_minutes"),
            "queue_position": s.get("queue_position"),
            "progress": s.get("progress"),
            "pending_approval": s.get("pending_approval"),
            "pending_question": pq,
            "summary": s.get("summary"),
            "error": s.get("error"),
            "trace_total": len(visible_trace),
            "trace": trace_sig,
            "steps": steps_sig,
            "changes": st.changes_summary,
            "files": detail_files_sig,
        }
        return json.dumps(key_obj, ensure_ascii=False, sort_keys=True, default=str)

    def _render_for_state(self, st: TaskCardState, *, max_bytes: int) -> dict[str, Any]:
        return render_task_card(
            st.summary,
            detail=st.detail,
            trace_nodes=list(st.trace_nodes.values()),
            changes_summary=st.changes_summary,
            mode=self.config.mode,
            brand_name=self.config.brand_name,
            now=self._wall(),
            max_trace_lines=self.config.max_trace_lines,
            max_card_bytes=max_bytes,
        )

    async def _flush_task_locked(
        self,
        st: TaskCardState,
        *,
        force: bool,
        allow_elapsed_tick: bool = False,
    ) -> None:
        if st.permanent_gone or self.auth_halted:
            return
        status = str(st.summary.get("status") or "queued")
        if st.terminal_flushed and st.terminal_hydrated and status in TERMINAL_STATUSES:
            return
        if (
            st.message_id is not None
            and not force
            and not allow_elapsed_tick
            and status not in TERMINAL_STATUSES
        ):
            elapsed = self._mono() - st.last_patch_mono
            if elapsed < self.config.throttle_seconds:
                self._arm_trailing_timer(st, self.config.throttle_seconds - elapsed)
                return

        await self._hydrate_if_needed(st, status)
        status = str(st.summary.get("status") or status)
        fp = self._fingerprint(st)

        if st.message_id is not None and not allow_elapsed_tick and fp == st.last_fingerprint:
            self.patches_skipped_dedupe += 1
            if status in TERMINAL_STATUSES:
                st.terminal_observed_at = st.terminal_observed_at or self._mono()
                st.terminal_flushed = True
            return

        card = self._render_for_state(st, max_bytes=self.config.max_card_bytes)
        rendered_json = serialize_card_json(card)

        if st.message_id is not None and rendered_json == st.last_sent_json:
            self.patches_skipped_dedupe += 1
            st.last_fingerprint = fp
            if status in TERMINAL_STATUSES:
                st.terminal_observed_at = st.terminal_observed_at or self._mono()
                st.terminal_flushed = True
            return

        assert self.config.target is not None
        async with self._semaphore:
            # Re-check auth_halted immediately after acquiring semaphore so queued requests halt cleanly
            if self.auth_halted or st.permanent_gone:
                return
            if st.message_id is None:
                idem = f"{self._scope_fingerprint[:16]}:{st.task_id}:r{st.summary.get('round', 1)}:s{st.send_count}"
                res = await self.transport.send_card(self.config.target, card, idempotency_key=idem)
                if not res.ok and res.oversized:
                    compact_budget = max(MIN_CARD_BYTES, min(self.config.max_card_bytes // 2, 8_192))
                    card = self._render_for_state(st, max_bytes=compact_budget)
                    rendered_json = serialize_card_json(card)
                    res = await self.transport.send_card(self.config.target, card, idempotency_key=idem)
                if res.ok and res.message_id:
                    st.message_id = res.message_id
                    st.send_count += 1
                    st.last_sent_json = rendered_json
                    st.last_fingerprint = fp
                    st.last_patch_mono = self._mono()
                    st.last_status = status
                    st.reopened_needs_save = False
                    self.cards_sent += 1
                    if status in TERMINAL_STATUSES:
                        st.terminal_observed_at = st.terminal_observed_at or self._mono()
                        st.terminal_flushed = True
                    self._save_state_file()
                else:
                    logger.warning(
                        "Feishu send_card failed for %s (status=%s code=%s msg=%s)",
                        st.task_id,
                        res.status_code,
                        res.code,
                        res.msg,
                    )
                    if res.auth_error:
                        self.auth_halted = True
                        logger.error("Feishu auth/scope error detected; halting outbound card updates")
                return

            pres = await self.transport.patch_card(st.message_id, card)
            if not pres.ok and pres.oversized:
                compact_budget = max(MIN_CARD_BYTES, min(self.config.max_card_bytes // 2, 8_192))
                card = self._render_for_state(st, max_bytes=compact_budget)
                rendered_json = serialize_card_json(card)
                pres = await self.transport.patch_card(st.message_id, card)
            if pres.ok:
                st.patch_count += 1
                st.last_sent_json = rendered_json
                st.last_fingerprint = fp
                st.last_patch_mono = self._mono()
                st.last_status = status
                self.cards_patched += 1
                if status in TERMINAL_STATUSES:
                    st.terminal_observed_at = st.terminal_observed_at or self._mono()
                    st.terminal_flushed = True
                    st.reopened_needs_save = False
                    self._save_state_file()
                elif st.reopened_needs_save:
                    st.reopened_needs_save = False
                    self._save_state_file()
            else:
                logger.warning(
                    "Feishu patch_card failed for %s (mid=%s status=%s code=%s msg=%s)",
                    st.task_id,
                    st.message_id,
                    pres.status_code,
                    pres.code,
                    pres.msg,
                )
                if pres.permanent_gone:
                    st.permanent_gone = True
                    st.detail = None
                    st.trace_nodes.clear()
                    if status in TERMINAL_STATUSES:
                        st.terminal_observed_at = st.terminal_observed_at or self._mono()
                    self._save_state_file()
                if pres.auth_error:
                    self.auth_halted = True
                    logger.error("Feishu auth/scope error detected; halting outbound card updates")

    # ── Overview Card Mode ──
    @staticmethod
    def _overview_sort_key(item: Mapping[str, Any]) -> tuple[int, int]:
        return (overview_priority(item), -safe_int(item.get("seq"), 0))

    def _overview_fingerprint(self, ordered: list[dict[str, Any]]) -> str:
        active_cnt = sum(1 for t in ordered if str(t.get("status") or "") not in TERMINAL_STATUSES)
        waiting_cnt = sum(1 for t in ordered if str(t.get("status") or "") in WAITING_GATE_STATUSES)
        finished_cnt = len(ordered) - active_cnt
        cap = max(20, DEFAULT_MAX_OVERVIEW_ITEMS)
        compact = {
            "counts": [len(ordered), active_cnt, waiting_cnt, finished_cnt],
            "items": [
                {
                    "task_id": t.get("task_id"),
                    "seq": t.get("seq"),
                    "title": t.get("title"),
                    "status": t.get("status"),
                    "executor": t.get("executor"),
                    "model": t.get("model"),
                    "queue_position": t.get("queue_position"),
                    "started_at": t.get("started_at"),
                    "finished_at": t.get("finished_at"),
                    "progress": t.get("progress"),
                    "pending_approval": t.get("pending_approval"),
                    "pending_question": extract_pending_question(t, None),
                    "summary": t.get("summary"),
                    "error": t.get("error"),
                }
                for t in ordered[:cap]
            ],
        }
        return json.dumps(compact, ensure_ascii=False, sort_keys=True, default=str)

    async def _handle_overview_snapshot(self, items: list[dict[str, Any]], *, first_snapshot: bool) -> None:
        prev_statuses = {tid: str(t.get("status") or "") for tid, t in self._overview_tasks.items()}
        new_map: dict[str, dict[str, Any]] = {}
        for item in items:
            tid = str(item["task_id"])
            status = str(item.get("status") or "queued")
            if first_snapshot and not self.config.attach_existing_active:
                if status in TERMINAL_STATUSES:
                    self._record_ignored_terminal(tid)
                else:
                    self._record_startup_excluded(tid)
                continue
            if tid in self._startup_excluded:
                if status in TERMINAL_STATUSES:
                    self._startup_excluded.pop(tid, None)
                    self._record_ignored_terminal(tid)
                continue
            if tid in self._ignored_terminal and status in TERMINAL_STATUSES:
                continue
            if tid in self._ignored_terminal and status not in TERMINAL_STATUSES:
                self._ignored_terminal.pop(tid, None)
            new_map[tid] = item
        self._overview_tasks = new_map
        if not new_map and self._overview_message_id is None:
            return
        status_changed = any(
            prev_statuses.get(tid) != str(t.get("status") or "") for tid, t in new_map.items()
        )
        await self._schedule_overview_flush(immediate=(self._overview_message_id is None or status_changed))

    def _cancel_overview_timer(self) -> None:
        if self._overview_timer_task is not None and not self._overview_timer_task.done():
            self._overview_timer_task.cancel()
        self._overview_timer_task = None

    async def _schedule_overview_flush(self, *, immediate: bool) -> None:
        if self.auth_halted:
            return
        if self._overview_message_id is not None and not immediate:
            ordered = sorted(self._overview_tasks.values(), key=self._overview_sort_key)
            if self._overview_fingerprint(ordered) == self._overview_last_fingerprint:
                self.patches_skipped_dedupe += 1
                return
        if self._overview_in_flight:
            self._cancel_overview_timer()
            self._overview_resync_needed = True
            return
        elapsed = self._mono() - self._overview_last_mono
        if immediate or self._overview_message_id is None or elapsed >= self.config.throttle_seconds:
            self._cancel_overview_timer()
            await self._trigger_overview_flush(immediate=immediate)
            return

        if self._overview_timer_task is not None and not self._overview_timer_task.done():
            return
        wait_s = max(0.01, self.config.throttle_seconds - elapsed)

        async def _sleep_then_flush() -> None:
            try:
                await asyncio.sleep(wait_s)
            except asyncio.CancelledError:
                return
            finally:
                if self._overview_timer_task is asyncio.current_task():
                    self._overview_timer_task = None
            if not self._stop_event.is_set() and not self.auth_halted:
                await self._trigger_overview_flush(immediate=False)

        self._overview_timer_task = asyncio.create_task(_sleep_then_flush(), name="feishu-overview-timer")

    async def _trigger_overview_flush(
        self,
        *,
        immediate: bool,
        allow_elapsed_tick: bool = False,
    ) -> None:
        del immediate
        if self._overview_in_flight:
            self._overview_resync_needed = True
            return
        async with self._overview_lock:
            self._overview_in_flight = True
            cur_tick = allow_elapsed_tick
            try:
                while True:
                    self._overview_resync_needed = False
                    await self._flush_overview_locked(allow_elapsed_tick=cur_tick)
                    if not self._overview_resync_needed or self._stop_event.is_set() or self.auth_halted:
                        break
                    cur_tick = False
            finally:
                self._overview_in_flight = False

    async def _flush_overview(self, *, allow_elapsed_tick: bool = False) -> None:
        await self._trigger_overview_flush(immediate=False, allow_elapsed_tick=allow_elapsed_tick)

    async def _hydrate_overview_questions(self, ordered: list[dict[str, Any]]) -> None:
        """Populate pending_question for waiting_answer tasks when connected to legacy servers."""
        hydrated = 0
        for item in ordered[:DEFAULT_MAX_OVERVIEW_ITEMS]:
            if hydrated >= 3:
                break
            if str(item.get("status") or "") != "waiting_answer":
                continue
            if extract_pending_question(item, None) is not None:
                continue
            tid = str(item.get("task_id") or "").strip()
            if not tid:
                continue
            hydrated += 1
            try:
                detail = await self.api_client.get_task(tid)
            except Exception as exc:  # noqa: BLE001
                logger.debug("overview question hydration skipped for %s: %s", tid, exc)
                continue
            if detail:
                pq = extract_pending_question(item, detail)
                if pq is not None:
                    item["pending_question"] = pq
                    if tid in self._overview_tasks:
                        self._overview_tasks[tid]["pending_question"] = pq

    async def _flush_overview_locked(self, *, allow_elapsed_tick: bool = False) -> None:
        if self.auth_halted:
            return
        ordered = sorted(self._overview_tasks.values(), key=self._overview_sort_key)
        await self._hydrate_overview_questions(ordered)
        fp = self._overview_fingerprint(ordered)
        if self._overview_message_id is not None and not allow_elapsed_tick and fp == self._overview_last_fingerprint:
            self.patches_skipped_dedupe += 1
            return

        card = render_overview_card(
            ordered,
            mode=self.config.mode,
            brand_name=self.config.brand_name,
            now=self._wall(),
            max_card_bytes=self.config.max_card_bytes,
        )
        rendered = serialize_card_json(card)
        if self._overview_message_id is not None and rendered == self._overview_last_json:
            self.patches_skipped_dedupe += 1
            self._overview_last_fingerprint = fp
            return

        assert self.config.target is not None
        async with self._semaphore:
            if self.auth_halted:
                return
            if self._overview_message_id is None:
                idem = f"{self._scope_fingerprint[:16]}:overview:{int(self._started_wall)}"
                res = await self.transport.send_card(
                    self.config.target,
                    card,
                    idempotency_key=idem,
                )
                if not res.ok and res.oversized:
                    compact_budget = max(MIN_CARD_BYTES, min(self.config.max_card_bytes // 2, 8_192))
                    card = render_overview_card(
                        ordered,
                        mode=self.config.mode,
                        brand_name=self.config.brand_name,
                        now=self._wall(),
                        max_card_bytes=compact_budget,
                    )
                    rendered = serialize_card_json(card)
                    res = await self.transport.send_card(
                        self.config.target,
                        card,
                        idempotency_key=idem,
                    )
                if res.ok and res.message_id:
                    self._overview_message_id = res.message_id
                    self._overview_last_json = rendered
                    self._overview_last_fingerprint = fp
                    self._overview_last_mono = self._mono()
                    self.cards_sent += 1
                    self._save_state_file()
                elif res.auth_error:
                    self.auth_halted = True
            else:
                pres = await self.transport.patch_card(self._overview_message_id, card)
                if not pres.ok and pres.oversized:
                    compact_budget = max(MIN_CARD_BYTES, min(self.config.max_card_bytes // 2, 8_192))
                    card = render_overview_card(
                        ordered,
                        mode=self.config.mode,
                        brand_name=self.config.brand_name,
                        now=self._wall(),
                        max_card_bytes=compact_budget,
                    )
                    rendered = serialize_card_json(card)
                    pres = await self.transport.patch_card(self._overview_message_id, card)
                if pres.ok:
                    self._overview_last_json = rendered
                    self._overview_last_fingerprint = fp
                    self._overview_last_mono = self._mono()
                    self.cards_patched += 1
                elif pres.permanent_gone:
                    self._overview_message_id = None
                    self._overview_last_json = None
                    self._overview_last_fingerprint = None
                    self._save_state_file()
                elif pres.auth_error:
                    self.auth_halted = True
