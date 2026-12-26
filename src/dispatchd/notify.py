"""Event bus and outbound Webhook/chat notification sinks for dispatchd."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from typing import Any

logger = logging.getLogger("dispatchd.notify")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block HTTP redirects to mitigate webhook SSRF."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise urllib.error.HTTPError(req.full_url, code, f"redirect blocked: {msg}", headers, fp)


class NullNotifySink:
    """In-process NotifySink publishing events to an optional EventBus."""

    def __init__(self, bus: Any = None, *, record_limit: int = 100) -> None:
        self.bus = bus
        self._record_limit = max(0, int(record_limit))
        self.records: list[dict[str, Any]] = []

    def _record(self, kind: str, payload: Mapping[str, Any]) -> None:
        if self._record_limit <= 0:
            return
        self.records.append({"kind": kind, "ts": time.time(), "payload": dict(payload)})
        if len(self.records) > self._record_limit:
            del self.records[: len(self.records) - self._record_limit]

    def emit_event(self, event: str, payload: Mapping[str, Any]) -> None:
        self._record(f"event:{event}", payload)
        if self.bus is not None:
            self.bus.publish(event, dict(payload))

    def notify_terminal(
        self,
        task: Any,
        status: str,
        *,
        summary: str = "",
        error: str | None = None,
    ) -> str:
        payload = {
            "task_id": getattr(task, "task_id", ""),
            "seq": getattr(task, "seq", 0),
            "title": getattr(task, "title", ""),
            "status": status,
            "summary": summary,
            "error": error,
        }
        self._record("terminal", payload)
        return "bus"

    def notify_gate(self, task: Any, gate: Mapping[str, Any]) -> str:
        payload = {
            "task_id": getattr(task, "task_id", ""),
            "seq": getattr(task, "seq", 0),
            "gate": dict(gate),
        }
        self._record("gate", payload)
        return "bus"

    def notify_question(self, task: Any, question: Mapping[str, Any]) -> str:
        payload = {
            "task_id": getattr(task, "task_id", ""),
            "seq": getattr(task, "seq", 0),
            "question": dict(question),
        }
        self._record("question", payload)
        return "bus"


class WebhookNotifySink(NullNotifySink):
    """NotifySink delivering timestamped HMAC-SHA256 signed JSON webhooks with retry."""

    def __init__(
        self,
        webhook_url: str,
        *,
        secret: str = "",
        bus: Any = None,
        timeout: float = 5.0,
        retries: int = 2,
        backoff: float = 0.5,
        sender: Any = None,
    ) -> None:
        super().__init__(bus=bus)
        self.webhook_url = str(webhook_url or "").strip()
        self.secret = str(secret or "")
        self.timeout = float(timeout)
        self.retries = max(0, int(retries))
        self.backoff = max(0.0, float(backoff))
        self._sender = sender
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def sign(self, body: bytes, *, timestamp: str | int | None = None) -> str:
        if not self.secret:
            return ""
        msg = f"{timestamp}.".encode("utf-8") + body if timestamp is not None else body
        mac = hmac.new(self.secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
        return f"sha256={mac}"

    async def aclose(self) -> None:
        tasks = list(self._bg_tasks)
        self._bg_tasks.clear()
        for t in tasks:
            if not t.done():
                t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass

    def _build_body(self, event_type: str, payload: Mapping[str, Any]) -> bytes:
        return json.dumps(
            {"event": event_type, "ts": time.time(), "data": dict(payload)},
            ensure_ascii=False,
        ).encode("utf-8")

    def _post_sync(self, body: bytes, event_type: str) -> bool:
        if not self.webhook_url:
            return False
        ts = str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "X-Dispatchd-Event": event_type,
            "X-Dispatchd-Timestamp": ts,
        }
        sig = self.sign(body, timestamp=ts)
        if sig:
            headers["X-Dispatchd-Signature"] = sig
        if callable(self._sender):
            return bool(self._sender(self.webhook_url, body, headers))
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
        for attempt in range(self.retries + 1):
            req = urllib.request.Request(self.webhook_url, data=body, headers=headers, method="POST")
            try:
                with opener.open(req, timeout=self.timeout) as resp:
                    if 200 <= int(resp.status) < 300:
                        return True
            except (OSError, urllib.error.URLError) as exc:
                logger.warning("webhook delivery attempt %d failed (%s): %s", attempt + 1, event_type, exc)
            if attempt < self.retries and self.backoff > 0:
                time.sleep(self.backoff * (2**attempt))
        return False

    def _dispatch_webhook(self, event_type: str, payload: Mapping[str, Any]) -> str:
        if not self.webhook_url:
            return "off"
        body = self._build_body(event_type, payload)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return "webhook" if self._post_sync(body, event_type) else "webhook_failed"
        task = loop.create_task(asyncio.to_thread(self._post_sync, body, event_type), name=f"webhook-{event_type}")
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return "webhook"

    def notify_terminal(
        self,
        task: Any,
        status: str,
        *,
        summary: str = "",
        error: str | None = None,
    ) -> str:
        super().notify_terminal(task, status, summary=summary, error=error)
        return self._dispatch_webhook(
            f"task.{status}",
            {
                "task_id": getattr(task, "task_id", ""),
                "seq": getattr(task, "seq", 0),
                "title": getattr(task, "title", ""),
                "status": status,
                "summary": summary,
                "error": error,
            },
        )

    def notify_gate(self, task: Any, gate: Mapping[str, Any]) -> str:
        super().notify_gate(task, gate)
        return self._dispatch_webhook(
            "task.needs_approval",
            {
                "task_id": getattr(task, "task_id", ""),
                "seq": getattr(task, "seq", 0),
                "title": getattr(task, "title", ""),
                "gate": dict(gate),
            },
        )

    def notify_question(self, task: Any, question: Mapping[str, Any]) -> str:
        super().notify_question(task, question)
        return self._dispatch_webhook(
            "task.needs_answer",
            {
                "task_id": getattr(task, "task_id", ""),
                "seq": getattr(task, "seq", 0),
                "title": getattr(task, "title", ""),
                "question": dict(question),
            },
        )


def _format_summary_line(event_type: str, payload: Mapping[str, Any]) -> str:
    seq = payload.get("seq")
    title = str(payload.get("title") or payload.get("task_id") or "")
    prefix = f"[#{seq}] {title}" if seq else title
    if event_type == "task.needs_approval":
        cmd = str((payload.get("gate") or {}).get("command") or "")[:160]
        return f"Approval required for {prefix}: {cmd}"
    if event_type == "task.needs_answer":
        q = str((payload.get("question") or {}).get("question") or "")[:160]
        return f"Question from {prefix}: {q}"
    status = str(payload.get("status") or event_type.removeprefix("task."))
    detail = str(payload.get("summary") or payload.get("error") or "")[:240]
    return f"{prefix} ({status})" + (f": {detail}" if detail else "")


class SlackWebhookSink(WebhookNotifySink):
    """Slack Incoming Webhook NotifySink formatting concise task notifications."""

    def _build_body(self, event_type: str, payload: Mapping[str, Any]) -> bytes:
        text = _format_summary_line(event_type, payload)
        return json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")


class FeishuWebhookSink(WebhookNotifySink):
    """Feishu/Lark Custom Bot Webhook NotifySink with optional bot signing."""

    def _build_body(self, event_type: str, payload: Mapping[str, Any]) -> bytes:
        text = _format_summary_line(event_type, payload)
        doc: dict[str, Any] = {"msg_type": "text", "content": {"text": text}}
        if self.secret:
            ts = str(int(time.time()))
            string_to_sign = f"{ts}\n{self.secret}".encode("utf-8")
            mac = hmac.new(string_to_sign, digestmod=hashlib.sha256).digest()
            doc["timestamp"] = ts
            doc["sign"] = base64.b64encode(mac).decode("ascii")
        return json.dumps(doc, ensure_ascii=False).encode("utf-8")
