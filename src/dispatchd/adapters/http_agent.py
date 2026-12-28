"""Generic HTTP + SSE Agent adapter implementing ``ExecutorAdapter``.

Compatible with REST+SSE remote agent servers (such as Hermes Agent, OpenClaw
gateways, or custom HTTP runtimes) supporting:
- ``POST /api/sessions`` / ``GET /api/sessions/{id}``
- ``POST /v1/runs`` (with ``Idempotency-Key``)
- ``GET /v1/runs/{id}/events`` (SSE with ``Last-Event-ID`` / ``?last_seq=``)
- ``POST /v1/runs/{id}/steer``, ``POST /v1/runs/{id}/stop``, ``POST /v1/runs/{id}/approval``
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Any

import aiohttp

from ..protocols import ApprovalDecision, ApprovalPolicy
from ..stream_lines import max_stdout_line_bytes

logger = logging.getLogger("dispatchd.adapters.http_agent")


class HttpAgentError(RuntimeError):
    """Raised on HTTP or transport failure from a remote HTTP agent."""

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class HttpAgentConfig:
    """Endpoint and authentication settings for a remote HTTP+SSE agent."""

    base_url: str
    api_key: str = ""
    default_model: str | None = None
    timeout: float = 20.0
    sse_read_timeout: float = 120.0
    sessions_path: str = "/api/sessions"
    runs_path: str = "/v1/runs"
    extra_headers: dict[str, str] = field(default_factory=dict)


def parse_sse_lines(lines: list[str]) -> dict[str, Any] | None:
    """Parse one raw SSE frame into a normalized event dict."""
    event_name = ""
    event_id = ""
    data_lines: list[str] = []
    for raw in lines:
        if not raw or raw.startswith(":"):
            continue
        k, sep, v = raw.partition(":")
        if not sep:
            continue
        v = v[1:] if v.startswith(" ") else v
        if k == "event":
            event_name = v
        elif k == "id":
            event_id = v
        elif k == "data":
            data_lines.append(v)
    if not data_lines and not event_name:
        return None
    joined = "\n".join(data_lines)
    try:
        parsed: Any = json.loads(joined) if joined else {}
    except ValueError:
        parsed = {"text": joined}
    if not isinstance(parsed, dict):
        parsed = {"data": parsed}
    if event_name and "event" not in parsed:
        parsed["event"] = event_name
    if event_id and "id" not in parsed:
        parsed["id"] = event_id
    return parsed


class HttpAgentAdapter:
    """Async HTTP+SSE agent client implementing ``ExecutorAdapter``."""

    kind = "http"

    def __init__(
        self,
        *,
        config: HttpAgentConfig,
        session_id: str | None = None,
        title: str = "dispatchd task",
        model: str | None = None,
        instructions: str | None = None,
        approval_policy: ApprovalPolicy | None = None,
        permission_mode: str = "default",
        workdir: str | None = None,
        session: aiohttp.ClientSession | None = None,
        task: Any = None,
    ) -> None:
        self.config = config
        self.base = config.base_url.rstrip("/")
        self.session_id = session_id or f"dispatchd-{uuid.uuid4().hex[:12]}"
        self.title = title
        self.model = model or config.default_model
        self.instructions = instructions
        self._approval_policy = approval_policy
        self.permission_mode = permission_mode
        self.workdir = workdir
        self._external_session = session is not None
        self._session: aiohttp.ClientSession | None = session
        self._task = task

        self.run_id: str | None = None
        self._last_seq: int | None = None
        self._closed = False
        self._run_ready = asyncio.Event()

    @property
    def alive(self) -> bool:
        return not self._closed and self.run_id is not None

    def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            headers = {"Content-Type": "application/json", **self.config.extra_headers}
            if self.config.api_key:
                headers["Authorization"] = f"Bearer {self.config.api_key}"
            self._session = aiohttp.ClientSession(headers=headers)
        return self._session

    async def _request(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        try:
            async with self._http().request(
                method,
                self.base + path,
                json=body,
                params=params,
                headers=headers,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=self.config.timeout),
            ) as resp:
                text = await resp.text()
                try:
                    data = json.loads(text) if text else {}
                except ValueError:
                    data = {"raw": text}
                if 200 <= resp.status < 300:
                    return data if isinstance(data, dict) else {"data": data}
                if 300 <= resp.status < 400:
                    raise HttpAgentError(
                        f"HTTP {resp.status} redirect blocked to prevent credential leakage",
                        status=resp.status,
                        code="redirect_blocked",
                    )
                err = data.get("error") if isinstance(data, dict) else None
                msg = err.get("message") if isinstance(err, dict) else None
                code = err.get("code") if isinstance(err, dict) else None
                raise HttpAgentError(msg or f"HTTP {resp.status}: {text[:200]}", status=resp.status, code=code)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise HttpAgentError(f"HTTP agent request failed: {exc!r}") from exc

    async def connect(self) -> dict[str, Any]:
        try:
            data = await self._request(
                "POST",
                self.config.sessions_path,
                body={"id": self.session_id, "title": self.title},
            )
            return data.get("session") or data
        except HttpAgentError as exc:
            if exc.status in (404, 405, 409):
                return {"id": self.session_id}
            raise

    async def send(self, text: str, *, idempotency_key: str | None = None) -> str:
        body: dict[str, Any] = {"input": text, "session_id": self.session_id}
        if self.model:
            body["model"] = self.model
        if self.instructions:
            body["instructions"] = self.instructions
        if self.workdir:
            body["workdir"] = self.workdir
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        data = await self._request("POST", self.config.runs_path, body=body, headers=headers)
        rid = str(data.get("run_id") or data.get("id") or "")
        if not rid:
            raise HttpAgentError(f"POST {self.config.runs_path} returned no run_id")
        self.run_id = rid
        self._run_ready.set()
        return rid

    async def steer(self, text: str) -> dict[str, Any]:
        if not self.run_id:
            await self.send(text)
            return {"ok": True, "run_id": self.run_id}
        return await self._request("POST", f"{self.config.runs_path}/{self.run_id}/steer", body={"input": text})

    async def interrupt(self) -> dict[str, Any] | None:
        if not self.run_id:
            return None
        return await self._request("POST", f"{self.config.runs_path}/{self.run_id}/stop", body={})

    async def set_model(self, model: str | None) -> None:
        self.model = model

    async def set_permission_mode(self, mode: str) -> None:
        self.permission_mode = str(mode or "default")

    async def approve(self, choice: str, request_id: str | None = None) -> dict[str, Any]:
        if not self.run_id:
            raise HttpAgentError("no active run_id for approval")
        body: dict[str, Any] = {"choice": choice}
        if request_id:
            body["request_id"] = request_id
        return await self._request("POST", f"{self.config.runs_path}/{self.run_id}/approval", body=body)

    async def raw_events(self) -> AsyncIterator[dict[str, Any]]:
        if not self.run_id:
            await self._run_ready.wait()
        if not self.run_id or self._closed:
            return
        timeout = aiohttp.ClientTimeout(
            total=None,
            sock_connect=self.config.timeout,
            sock_read=self.config.sse_read_timeout,
        )
        headers = {"Accept": "text/event-stream"}
        params: dict[str, str] | None = None
        if self._last_seq is not None and self._last_seq >= 0:
            headers["Last-Event-ID"] = str(self._last_seq)
            params = {"last_seq": str(self._last_seq)}
        url = f"{self.base}{self.config.runs_path}/{self.run_id}/events"
        async with self._http().get(
            url,
            timeout=timeout,
            headers=headers,
            params=params,
            allow_redirects=False,
        ) as resp:
            if 300 <= resp.status < 400:
                raise HttpAgentError(
                    f"SSE HTTP {resp.status} redirect blocked to prevent credential leakage",
                    status=resp.status,
                    code="redirect_blocked",
                )
            if resp.status >= 400:
                text = await resp.text()
                raise HttpAgentError(f"SSE HTTP {resp.status}: {text[:200]}", status=resp.status)
            block: list[str] = []
            buf = b""
            max_line = max_stdout_line_bytes()
            async for chunk in resp.content.iter_any():
                buf += chunk
                if len(buf) > max_line:
                    raise HttpAgentError(f"SSE line exceeded buffer limit ({max_line} bytes)")
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    line = raw.decode("utf-8", errors="replace").rstrip("\r")
                    if line == "":
                        if block:
                            ev = parse_sse_lines(block)
                            block = []
                            if ev is not None:
                                async for mapped in self._handle_sse_event(ev):
                                    yield mapped
                        continue
                    block.append(line)
            if buf:
                tail_line = buf.decode("utf-8", errors="replace").rstrip("\r")
                if tail_line:
                    block.append(tail_line)
            if block:
                ev = parse_sse_lines(block)
                if ev is not None:
                    async for mapped in self._handle_sse_event(ev):
                        yield mapped

    async def _handle_sse_event(self, ev: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        ev_id = ev.get("id")
        if isinstance(ev_id, str) and ev_id.isdigit():
            self._last_seq = int(ev_id)
        ev_name = str(ev.get("event") or ev.get("type") or "")
        if ev_name in ("approval.requested", "approval_request"):
            cmd = str(ev.get("command") or "")
            req_id = str(ev.get("request_id") or ev.get("approval_id") or "")

            async def _respond(dec: ApprovalDecision) -> None:
                await self.approve("once" if dec.action == "allow" else "deny", request_id=req_id or None)

            if self._approval_policy is not None:
                dec = self._approval_policy.decide_command(
                    self._task,
                    cmd,
                    mode=self.permission_mode,
                    workdir=self.workdir,
                    metadata=ev,
                )
                if dec.action in ("allow", "deny"):
                    await _respond(dec)
                    return

            yield {"type": "approval_request", "command": cmd, "request_id": req_id, "respond": _respond}
            return
        if ev_name in ("run.completed", "completed"):
            txt = str(ev.get("output") or ev.get("text") or ev.get("result") or "")
            yield {"type": "result", "text": txt, "runner": "http"}
            return
        if ev_name in ("run.failed", "error"):
            yield {"type": "error", "message": str(ev.get("error") or ev.get("message") or "remote run failed")}
            return
        if "text" in ev or "content" in ev:
            yield {"type": "text", "text": str(ev.get("text") or ev.get("content") or ""), "runner": "http"}
            return
        yield ev

    async def close(self, *, interrupt: bool = False) -> None:
        self._closed = True
        self._run_ready.set()
        if interrupt and self.run_id:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.interrupt(), 5.0)
        if not self._external_session and self._session is not None and not self._session.closed:
            await self._session.close()
