"""Feishu WebSocket long-connection listener and fail-closed card action dispatcher.

IMPORTANT: ``LarkWsCardListener`` is ONLY instantiated when ``mode == "interactive"``.
In ``mode == "push"`` (the default), no WebSocket connection is opened so a shared
Hermes Feishu App ID never suffers long-connection event competition.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from .client import DispatchdControlClient
from .config import FeishuBridgeConfig
from .constants import CALLBACK_DEDUPE_MAX_ENTRIES, CALLBACK_DEDUPE_TTL_SECONDS
from .transport import import_lark_oapi

logger = logging.getLogger("dispatchd.feishu.ws")

_WS_OWNER_LOCK = threading.Lock()
_ACTIVE_WS_OWNER: int | None = None


def _toast_dict(toast_type: str, content: str) -> dict[str, Any]:
    return {"toast": {"type": toast_type, "content": content}}


def _extract_error_message(res: Mapping[str, Any]) -> str:
    err = res.get("error")
    if isinstance(err, Mapping) and err.get("message"):
        return str(err["message"])[:120]
    if isinstance(err, str) and err:
        return err[:120]
    if res.get("text"):
        return str(res["text"])[:120]
    return "请求失败"


def _as_positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


class CardActionDispatcher:
    """Fail-closed processor for Feishu ``card.action.trigger`` callbacks."""

    def __init__(
        self,
        config: FeishuBridgeConfig,
        control_client: DispatchdControlClient,
        *,
        on_action_applied: Callable[[str], None] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.config = config
        self.control_client = control_client
        self.on_action_applied = on_action_applied
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        # event_id -> (timestamp, state: "in_flight" | "done")
        self._seen_events: dict[str, tuple[float, str]] = {}

    def _prune_seen_locked(self, now: float) -> None:
        cutoff = now - CALLBACK_DEDUPE_TTL_SECONDS
        stale = [k for k, (ts, st) in self._seen_events.items() if st != "in_flight" and ts < cutoff]
        for k in stale:
            self._seen_events.pop(k, None)
        while len(self._seen_events) > CALLBACK_DEDUPE_MAX_ENTRIES:
            evict_key = next((k for k, (_ts, st) in self._seen_events.items() if st != "in_flight"), None)
            if evict_key is None:
                break
            self._seen_events.pop(evict_key, None)

    def _try_reserve_event(self, event_id: str) -> bool:
        """Atomically reserve ``event_id`` as in-flight. Return False if duplicate/in-flight."""
        if not event_id:
            return True
        now = self._clock()
        with self._lock:
            self._prune_seen_locked(now)
            if event_id in self._seen_events:
                return False
            self._seen_events[event_id] = (now, "in_flight")
            return True

    def _finalize_event(self, event_id: str, *, commit: bool) -> None:
        if not event_id:
            return
        now = self._clock()
        with self._lock:
            if commit:
                self._seen_events[event_id] = (now, "done")
            else:
                self._seen_events.pop(event_id, None)

    @staticmethod
    def _extract_fields(event_obj: Any) -> dict[str, Any]:
        """Normalize either a ``lark_oapi`` ``P2CardActionTrigger`` object or a raw dict."""
        if isinstance(event_obj, Mapping):
            hdr = event_obj.get("header") if isinstance(event_obj.get("header"), Mapping) else {}
            ev = event_obj.get("event") if isinstance(event_obj.get("event"), Mapping) else event_obj
            op = ev.get("operator") if isinstance(ev.get("operator"), Mapping) else {}
            act = ev.get("action") if isinstance(ev.get("action"), Mapping) else {}
            ctx = ev.get("context") if isinstance(ev.get("context"), Mapping) else {}
            return {
                "event_id": str(hdr.get("event_id") or event_obj.get("event_id") or "").strip(),
                "tenant_key": str(op.get("tenant_key") or hdr.get("tenant_key") or "").strip(),
                "open_id": str(op.get("open_id") or "").strip(),
                "user_id": str(op.get("user_id") or "").strip(),
                "union_id": str(op.get("union_id") or "").strip(),
                "value": act.get("value"),
                "open_message_id": str(ctx.get("open_message_id") or "").strip(),
            }

        hdr = getattr(event_obj, "header", None)
        ev = getattr(event_obj, "event", None)
        op = getattr(ev, "operator", None) if ev is not None else None
        act = getattr(ev, "action", None) if ev is not None else None
        ctx = getattr(ev, "context", None) if ev is not None else None
        return {
            "event_id": str(getattr(hdr, "event_id", "") or "").strip(),
            "tenant_key": str(
                getattr(op, "tenant_key", None) or getattr(hdr, "tenant_key", None) or ""
            ).strip(),
            "open_id": str(getattr(op, "open_id", "") or "").strip(),
            "user_id": str(getattr(op, "user_id", "") or "").strip(),
            "union_id": str(getattr(op, "union_id", "") or "").strip(),
            "value": getattr(act, "value", None),
            "open_message_id": str(getattr(ctx, "open_message_id", "") or "").strip(),
        }

    def _notify_refresh(self, task_id: str) -> None:
        cb = self.on_action_applied
        if callable(cb) and task_id:
            try:
                cb(task_id)
            except Exception:  # noqa: BLE001
                logger.exception("on_action_applied callback failed for task %s", task_id)

    def handle_raw(self, event_obj: Any) -> dict[str, Any]:
        """Validate operator allowlist, atomically deduplicate, execute control call, and return toast dict."""
        fields = self._extract_fields(event_obj)

        # 1. Fail-closed operator allowlist check (empty allowlist denies everything)
        allowed_users = self.config.allowed_feishu_users
        if not allowed_users:
            logger.warning("card action rejected fail-closed: ALLOWED_FEISHU_USERS is empty")
            return _toast_dict("warning", "操作已拒绝：未配置 ALLOWED_FEISHU_USERS 操作白名单")

        actor_ids = {cid for cid in (fields["open_id"], fields["user_id"], fields["union_id"]) if cid}
        if not actor_ids or not (actor_ids & allowed_users):
            logger.warning("card action rejected: unauthorized Feishu operator")
            return _toast_dict("error", "操作已拒绝：当前用户不在操作白名单内")

        # 2. Optional tenant allowlist check
        allowed_tenants = self.config.allowed_feishu_tenants
        if allowed_tenants and fields["tenant_key"] not in allowed_tenants:
            logger.warning("card action rejected: unauthorized Feishu tenant")
            return _toast_dict("error", "操作已拒绝：当前企业租户不在允许列表内")

        val = fields["value"]
        if not isinstance(val, Mapping):
            return _toast_dict("error", "无效的卡片回调参数")

        action = str(val.get("action") or "").strip().lower()
        task_id = str(val.get("task_id") or "").strip()
        if not task_id:
            return _toast_dict("error", "缺少任务编号 task_id")

        # Pre-validate action parameters before reserving event_id
        if action == "approve":
            choice = str(val.get("choice") or "").strip().lower()
            approval_id = str(val.get("approval_id") or "").strip()
            gate_version = _as_positive_int(val.get("gate_version"))
            if choice not in ("once", "deny") or not approval_id or gate_version is None:
                return _toast_dict("error", "审批参数不完整或 gate_version 非法")
        elif action == "answer":
            question_id = str(val.get("question_id") or "").strip()
            answer = str(val.get("answer") or "").strip()
            gate_version = _as_positive_int(val.get("gate_version"))
            if not question_id or not answer or gate_version is None:
                return _toast_dict("error", "回复参数不完整或 gate_version 非法")
        elif action not in ("pause", "resume", "cancel"):
            return _toast_dict("warning", f"不支持的操作类型：{action or 'unknown'}")

        # 3. Atomic reservation prevents concurrent duplicate execution with the same event_id
        event_id = fields["event_id"]
        if not self._try_reserve_event(event_id):
            return _toast_dict("warning", "重复点击已忽略")

        raw_actor = fields["open_id"] or fields["user_id"] or fields["union_id"]
        actor_label = f"feishu:{raw_actor}" if raw_actor else None

        committed = False
        try:
            if action == "approve":
                status_code, res = self.control_client.answer_approval(
                    task_id,
                    choice=choice,
                    approval_id=approval_id,
                    gate_version=gate_version,
                    actor=actor_label,
                    via="feishu_card",
                )
                if status_code == 200:
                    committed = True
                    self._notify_refresh(task_id)
                    return _toast_dict("success", "已允许本次执行" if choice == "once" else "已拒绝本次请求")
                if status_code == 409:
                    committed = True
                    self._notify_refresh(task_id)
                    return _toast_dict("warning", "该审批已处理或版本号已过期")
                return _toast_dict("error", f"审批失败（HTTP {status_code}）：{_extract_error_message(res)}")

            if action == "answer":
                status_code, res = self.control_client.answer_question(
                    task_id,
                    answer=answer,
                    question_id=question_id,
                    gate_version=gate_version,
                    actor=actor_label,
                    via="feishu_card",
                )
                if status_code == 200:
                    committed = True
                    self._notify_refresh(task_id)
                    return _toast_dict("success", "已提交回复")
                if status_code == 409:
                    committed = True
                    self._notify_refresh(task_id)
                    return _toast_dict("warning", "该提问已关闭或版本号已过期")
                return _toast_dict("error", f"提交回复失败（HTTP {status_code}）：{_extract_error_message(res)}")

            if action == "pause":
                status_code, res = self.control_client.pause_task(task_id)
                if status_code == 200:
                    committed = True
                    self._notify_refresh(task_id)
                    return _toast_dict("success", "已发送暂停指令")
                if status_code == 409:
                    committed = True
                    self._notify_refresh(task_id)
                    return _toast_dict("warning", f"当前状态无法暂停：{_extract_error_message(res)}")
                return _toast_dict("error", f"暂停失败（HTTP {status_code}）：{_extract_error_message(res)}")

            if action == "resume":
                status_code, res = self.control_client.resume_task(task_id)
                if status_code == 200:
                    committed = True
                    self._notify_refresh(task_id)
                    return _toast_dict("success", "已恢复任务排队运行")
                if status_code == 409:
                    committed = True
                    self._notify_refresh(task_id)
                    return _toast_dict("warning", f"当前状态无法恢复：{_extract_error_message(res)}")
                return _toast_dict("error", f"恢复失败（HTTP {status_code}）：{_extract_error_message(res)}")

            # action == "cancel"
            status_code, res = self.control_client.cancel_task(task_id)
            if status_code == 200:
                committed = True
                self._notify_refresh(task_id)
                return _toast_dict("success", "已取消任务")
            if status_code == 504:
                # Cancellation may outlive our strict callback ACK window while executor winds down.
                committed = True
                self._notify_refresh(task_id)
                return _toast_dict("info", "取消指令已提交，请稍候查看卡片更新")
            if status_code == 409:
                committed = True
                self._notify_refresh(task_id)
                return _toast_dict("warning", f"任务状态已变更：{_extract_error_message(res)}")
            return _toast_dict("error", f"取消失败（HTTP {status_code}）：{_extract_error_message(res)}")
        finally:
            self._finalize_event(event_id, commit=committed)

    def handle_p2_trigger(self, data: Any) -> Any:
        """SDK callback entrypoint returning ``P2CardActionTriggerResponse``."""
        result_dict = self.handle_raw(data)
        from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

        return P2CardActionTriggerResponse(result_dict)


class LarkWsCardListener:
    """Dedicated background-thread wrapper around ``lark_oapi.ws.Client``.

    Assigns an isolated asyncio event loop to ``lark_oapi.ws.client.loop`` inside
    the worker thread, enforces a single process-wide owner for that SDK global,
    and restores the original loop upon exit.
    """

    def __init__(
        self,
        config: FeishuBridgeConfig,
        dispatcher: CardActionDispatcher,
        *,
        ws_client_factory: Callable[..., Any] | None = None,
    ) -> None:
        if config.mode != "interactive":
            raise ValueError("LarkWsCardListener must only be started in 'interactive' mode")
        self.config = config
        self.dispatcher = dispatcher
        self._ws_client_factory = ws_client_factory
        self._thread: threading.Thread | None = None
        self._ws_loop: asyncio.AbstractEventLoop | None = None
        self._ws_client: Any = None
        self._stop_event = threading.Event()
        self._started = threading.Event()
        self._exited = threading.Event()
        self.start_error: BaseException | None = None

    def build_event_handler(self) -> Any:
        lark = import_lark_oapi()
        # Keep websockets & SDK loggers at WARNING so ephemeral WS URLs/tickets are never logged.
        for dep_logger in ("websockets", "websockets.client", "websockets.protocol"):
            logging.getLogger(dep_logger).setLevel(logging.WARNING)
        return (
            lark.EventDispatcherHandler.builder("", "", level=lark.LogLevel.WARNING)
            .register_p2_card_action_trigger(self.dispatcher.handle_p2_trigger)
            .build()
        )

    def _run_thread(self) -> None:
        global _ACTIVE_WS_OWNER
        ws_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(ws_loop)
        self._ws_loop = ws_loop
        owns_global = False
        lark_ws_mod: Any = None
        prev_sdk_loop: Any = None
        try:
            handler = self.build_event_handler()
            if self._ws_client_factory is not None:
                if self._stop_event.is_set():
                    self._started.set()
                    return
                ws_client = self._ws_client_factory(
                    self.config.app_id,
                    self.config.app_secret,
                    event_handler=handler,
                    domain=self.config.resolved_domain(),
                )
                self._ws_client = ws_client
                self._started.set()
                ws_client.start()
                return

            lark = import_lark_oapi()
            import lark_oapi.ws.client as _lark_ws_mod

            lark_ws_mod = _lark_ws_mod
            with _WS_OWNER_LOCK:
                if _ACTIVE_WS_OWNER is not None and _ACTIVE_WS_OWNER != id(self):
                    raise RuntimeError("another LarkWsCardListener is already active in this process")
                _ACTIVE_WS_OWNER = id(self)
                owns_global = True
                prev_sdk_loop = getattr(lark_ws_mod, "loop", None)
                lark_ws_mod.loop = ws_loop

            if self._stop_event.is_set():
                self._started.set()
                return

            ws_client = lark.ws.Client(
                self.config.app_id,
                self.config.app_secret,
                event_handler=handler,
                log_level=lark.LogLevel.WARNING,
                domain=self.config.resolved_domain(),
                auto_reconnect=True,
            )
            self._ws_client = ws_client
            self._started.set()
            ws_client.start()
        except BaseException as exc:  # noqa: BLE001
            if not self._stop_event.is_set():
                self.start_error = exc
                logger.error("Feishu WebSocket listener exited: %s", type(exc).__name__)
            self._started.set()
        finally:
            if owns_global and lark_ws_mod is not None:
                with _WS_OWNER_LOCK:
                    if prev_sdk_loop is not None:
                        lark_ws_mod.loop = prev_sdk_loop
                    if _ACTIVE_WS_OWNER == id(self):
                        _ACTIVE_WS_OWNER = None
            cur_loop = self._ws_loop
            self._ws_loop = None
            if cur_loop is not None and not cur_loop.is_closed():
                try:
                    pending = asyncio.all_tasks(cur_loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        cur_loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                except Exception:  # noqa: BLE001
                    pass
                cur_loop.close()
            self._exited.set()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._started.clear()
        self._exited.clear()
        self.start_error = None
        self._thread = threading.Thread(target=self._run_thread, name="dispatchd-feishu-ws", daemon=True)
        self._thread.start()

    def wait_ready(self, *, timeout: float = 2.0, startup_grace: float = 0.25) -> bool:
        """Wait until the WS listener thread has initialized and survived its startup grace window.

        Returns False if initialization times out, raises during startup, or exits
        immediately after entering ``ws_client.start()``.
        """
        deadline = time.monotonic() + max(0.0, float(timeout))
        if not self._started.wait(timeout=max(0.0, deadline - time.monotonic())):
            return False
        grace = min(max(0.0, float(startup_grace)), max(0.0, deadline - time.monotonic()))
        if grace > 0.0:
            self._exited.wait(timeout=grace)
        if self._exited.is_set() or self.start_error is not None or not self.is_alive:
            if self.start_error is None and not self._stop_event.is_set():
                self.start_error = RuntimeError("Feishu WebSocket listener exited immediately after start")
            return False
        return True

    @property
    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def stop(self, *, timeout: float = 3.0) -> None:
        self._stop_event.set()
        ws_client = self._ws_client
        ws_loop = self._ws_loop
        if ws_client is not None:
            setattr(ws_client, "_auto_reconnect", False)
            stop_fn = getattr(ws_client, "stop", None)
            if callable(stop_fn):
                try:
                    stop_fn()
                except Exception:  # noqa: BLE001
                    pass
        if ws_loop is not None and not ws_loop.is_closed():
            def _cancel_all() -> None:
                for task in asyncio.all_tasks(ws_loop):
                    task.cancel()
                ws_loop.stop()

            try:
                ws_loop.call_soon_threadsafe(_cancel_all)
            except RuntimeError:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        if self._thread is None or not self._thread.is_alive():
            self._thread = None
            self._ws_client = None
