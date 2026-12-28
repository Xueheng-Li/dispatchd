"""Pure public HTTP REST + SSE client for dispatchd.

Communicates strictly with dispatchd's documented HTTP REST and ``/v1/events``
SSE endpoints using Bearer authentication without importing internal scheduler
state.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import urllib.parse
from collections.abc import AsyncIterator
from typing import Any

import httpx

from .constants import (
    DEFAULT_API_TIMEOUT_SECONDS,
    DEFAULT_CONTROL_TIMEOUT_SECONDS,
    DEFAULT_SSE_READ_TIMEOUT_SECONDS,
    DEFAULT_SSE_RECONNECT_MAX,
    DEFAULT_SSE_RECONNECT_MIN,
)

logger = logging.getLogger("dispatchd.feishu.client")


class DispatchdAuthError(RuntimeError):
    """Raised when dispatchd rejects our Bearer token with HTTP 401/403."""


def _quote_ref(ref: str) -> str:
    return urllib.parse.quote(str(ref), safe="")


def _auth_headers(server_key: str, *, accept: str = "application/json") -> dict[str, str]:
    headers = {"Accept": accept}
    if server_key:
        headers["Authorization"] = f"Bearer {server_key}"
    return headers


async def parse_sse_lines(lines: AsyncIterator[str]) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """Parse an SSE text line stream into ``(event_name, json_dict)`` tuples."""
    event_name = "message"
    data_lines: list[str] = []

    def _flush() -> tuple[str, dict[str, Any]] | None:
        nonlocal event_name, data_lines
        if not data_lines:
            event_name = "message"
            return None
        ev = event_name or "message"
        raw = "\n".join(data_lines)
        event_name = "message"
        data_lines = []
        try:
            parsed = json.loads(raw)
        except ValueError:
            logger.warning("ignoring non-JSON SSE payload for event %r", ev)
            return None
        if not isinstance(parsed, dict):
            return None
        return ev, parsed

    async for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        if not line:
            item = _flush()
            if item is not None:
                yield item
            continue
        if line.startswith(":"):
            continue
        field, sep, val = line.partition(":")
        if sep and val.startswith(" "):
            val = val[1:]
        if field == "event":
            event_name = val.strip() or "message"
        elif field == "data":
            data_lines.append(val)

    tail = _flush()
    if tail is not None:
        yield tail


async def _cancel_and_drain(task: asyncio.Task[Any]) -> None:
    if not task.done():
        task.cancel()
    with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration, Exception):
        await task


class DispatchdApiClient:
    """Async HTTP REST + SSE client for dispatchd."""

    def __init__(
        self,
        base_url: str,
        server_key: str = "",
        *,
        timeout: float = DEFAULT_API_TIMEOUT_SECONDS,
        sse_read_timeout: float = DEFAULT_SSE_READ_TIMEOUT_SECONDS,
        reconnect_min: float = DEFAULT_SSE_RECONNECT_MIN,
        reconnect_max: float = DEFAULT_SSE_RECONNECT_MAX,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = str(base_url).rstrip("/")
        self.server_key = str(server_key or "")
        self.timeout = float(timeout)
        self.sse_read_timeout = max(1.0, float(sse_read_timeout))
        self.reconnect_min = max(0.05, float(reconnect_min))
        self.reconnect_max = max(self.reconnect_min, float(reconnect_max))
        self._transport = transport
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.timeout,
            trust_env=False,
            follow_redirects=False,
            transport=transport,
        )
        self.sse_reconnects: int = 0

    async def aclose(self) -> None:
        await self._client.aclose()

    async def health(self) -> dict[str, Any]:
        resp = await self._client.get("/health", headers={"Accept": "application/json"})
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {}

    async def list_tasks(self) -> dict[str, Any]:
        resp = await self._client.get("/v1/tasks", headers=_auth_headers(self.server_key))
        if resp.status_code in (401, 403):
            raise DispatchdAuthError(f"dispatchd rejected Bearer token ({resp.status_code})")
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {}

    async def get_task(self, task_id: str) -> dict[str, Any] | None:
        resp = await self._client.get(
            f"/v1/tasks/{_quote_ref(task_id)}",
            headers=_auth_headers(self.server_key),
        )
        if resp.status_code == 404:
            return None
        if resp.status_code in (401, 403):
            raise DispatchdAuthError(f"dispatchd rejected Bearer token ({resp.status_code})")
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else None

    async def get_trace(self, task_id: str, *, since_seq: int = 0) -> list[dict[str, Any]]:
        resp = await self._client.get(
            f"/v1/tasks/{_quote_ref(task_id)}/trace",
            params={"since_seq": max(0, int(since_seq))},
            headers=_auth_headers(self.server_key),
        )
        if resp.status_code == 404:
            return []
        if resp.status_code in (401, 403):
            raise DispatchdAuthError(f"dispatchd rejected Bearer token ({resp.status_code})")
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and isinstance(data.get("nodes"), list):
            return [n for n in data["nodes"] if isinstance(n, dict)]
        return []

    async def iter_events(
        self,
        *,
        stop_event: asyncio.Event | None = None,
        on_connected: Any = None,
        on_disconnected: Any = None,
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        """Stream ``GET /v1/events`` with bounded inactivity timeout and clean cancellation."""
        attempt = 0
        sse_timeout = httpx.Timeout(
            connect=self.timeout,
            read=self.sse_read_timeout,
            write=self.timeout,
            pool=self.timeout,
        )
        while stop_event is None or not stop_event.is_set():
            headers = _auth_headers(self.server_key, accept="text/event-stream")
            stream_ctx = self._client.stream("GET", "/v1/events", headers=headers, timeout=sse_timeout)
            resp: httpx.Response | None = None
            try:
                open_task = asyncio.create_task(stream_ctx.__aenter__())
                if stop_event is None:
                    resp = await open_task
                else:
                    stop_open = asyncio.create_task(stop_event.wait())
                    try:
                        done, _ = await asyncio.wait({open_task, stop_open}, return_when=asyncio.FIRST_COMPLETED)
                        if stop_open in done:
                            await _cancel_and_drain(open_task)
                            return
                        resp = open_task.result()
                    finally:
                        await _cancel_and_drain(stop_open)
                        if not open_task.done():
                            await _cancel_and_drain(open_task)

                if resp.status_code in (401, 403):
                    raise DispatchdAuthError(
                        f"dispatchd /v1/events unauthorized (HTTP {resp.status_code}); check DISPATCHD_SERVER_KEY"
                    )
                if resp.status_code != 200:
                    raise httpx.HTTPStatusError(
                        f"unexpected HTTP {resp.status_code} from /v1/events",
                        request=resp.request,
                        response=resp,
                    )

                attempt = 0
                if callable(on_connected):
                    on_connected()
                line_iter = parse_sse_lines(resp.aiter_lines())
                while stop_event is None or not stop_event.is_set():
                    next_task = asyncio.create_task(anext(line_iter))
                    if stop_event is None:
                        try:
                            ev_name, payload = await next_task
                        except StopAsyncIteration:
                            break
                        finally:
                            if not next_task.done():
                                await _cancel_and_drain(next_task)
                    else:
                        stop_task = asyncio.create_task(stop_event.wait())
                        try:
                            done, _ = await asyncio.wait(
                                {next_task, stop_task},
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if stop_task in done:
                                await _cancel_and_drain(next_task)
                                return
                            try:
                                ev_name, payload = next_task.result()
                            except StopAsyncIteration:
                                break
                        finally:
                            await _cancel_and_drain(stop_task)
                            if not next_task.done():
                                await _cancel_and_drain(next_task)
                    yield ev_name, payload
            except DispatchdAuthError:
                raise
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("dispatchd SSE stream interrupted: %s", exc)
            finally:
                if resp is not None:
                    with contextlib.suppress(Exception):
                        await stream_ctx.__aexit__(None, None, None)
                if callable(on_disconnected):
                    on_disconnected()

            if stop_event is not None and stop_event.is_set():
                return
            self.sse_reconnects += 1
            # Cap exponent before exponentiation to prevent OverflowError on long outages
            exp = min(attempt, 16)
            base_delay = min(self.reconnect_max, self.reconnect_min * (2**exp))
            delay = base_delay * (0.8 + 0.4 * random.random())
            attempt += 1
            logger.info("reconnecting to dispatchd SSE in %.2fs (attempt %d)", delay, attempt)
            if stop_event is None:
                await asyncio.sleep(delay)
            else:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                    return
                except asyncio.TimeoutError:
                    pass


class DispatchdControlClient:
    """Synchronous bounded HTTP control client for Feishu card action callbacks.

    Uses a tight per-request timeout so ``lark.ws.Client`` callbacks respond
    comfortably within Feishu's 3-second acknowledgement deadline.
    """

    def __init__(
        self,
        base_url: str,
        server_key: str = "",
        *,
        timeout: float = DEFAULT_CONTROL_TIMEOUT_SECONDS,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = str(base_url).rstrip("/")
        self.server_key = str(server_key or "")
        self.timeout = float(timeout)
        self._transport = transport

    def _post(self, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        headers = {
            **_auth_headers(self.server_key, accept="application/json"),
            "Content-Type": "application/json",
        }
        req_timeout = httpx.Timeout(
            connect=min(0.5, self.timeout),
            read=self.timeout,
            write=min(0.5, self.timeout),
            pool=min(0.5, self.timeout),
        )
        try:
            with httpx.Client(
                base_url=self.base_url,
                timeout=req_timeout,
                trust_env=False,
                follow_redirects=False,
                transport=self._transport,
            ) as client:
                resp = client.post(path, headers=headers, json=body)
        except httpx.TimeoutException as exc:
            return 504, {"ok": False, "error": f"dispatchd timed out: {exc}"}
        except httpx.HTTPError as exc:
            return 502, {"ok": False, "error": f"dispatchd unreachable: {exc}"}
        try:
            data = resp.json()
            if not isinstance(data, dict):
                data = {"data": data}
        except ValueError:
            data = {"text": resp.text[:200]}
        return resp.status_code, data

    def answer_approval(
        self,
        task_id: str,
        *,
        choice: str,
        approval_id: str,
        gate_version: int,
        actor: str | None = None,
        via: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        body: dict[str, Any] = {
            "choice": choice,
            "approval_id": approval_id,
            "gate_version": int(gate_version),
        }
        if actor:
            body["actor"] = str(actor)
        if via:
            body["via"] = str(via)
        return self._post(f"/v1/tasks/{_quote_ref(task_id)}/approval", body)

    def answer_question(
        self,
        task_id: str,
        *,
        answer: str,
        question_id: str,
        gate_version: int,
        actor: str | None = None,
        via: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        body: dict[str, Any] = {
            "answer": answer,
            "question_id": question_id,
            "gate_version": int(gate_version),
        }
        if actor:
            body["actor"] = str(actor)
        if via:
            body["via"] = str(via)
        return self._post(f"/v1/tasks/{_quote_ref(task_id)}/answer", body)

    def pause_task(self, task_id: str) -> tuple[int, dict[str, Any]]:
        return self._post(f"/v1/tasks/{_quote_ref(task_id)}/pause", {})

    def resume_task(self, task_id: str) -> tuple[int, dict[str, Any]]:
        return self._post(f"/v1/tasks/{_quote_ref(task_id)}/resume", {})

    def cancel_task(self, task_id: str) -> tuple[int, dict[str, Any]]:
        return self._post(f"/v1/tasks/{_quote_ref(task_id)}/cancel", {})
