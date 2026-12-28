"""Pure generic scheduling FastAPI APIRouter and standalone app factory.

Provides the 23 core HTTP + SSE scheduling routes plus optional mounted
dual-sided MCP apps and per-task runtime CLI execution routes.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import inspect
import json
import logging
import urllib.parse
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .bus import CLOSED as BUS_CLOSED
from .common import TaskError

logger = logging.getLogger("dispatchd.router")

CORE_ERROR_STATUS: dict[str, int] = {
    "task_not_found": 404,
    "report_not_found": 404,
    "task_ambiguous": 409,
    "task_bad_request": 400,
    "task_conflict": 409,
    "task_unavailable": 503,
    "task_forbidden": 403,
}
CORE_OPEN_PATHS: tuple[str, ...] = ("/health",)
CORE_KEEPALIVE_SECONDS: float = 15.0


def error_response(exc: TaskError) -> JSONResponse:
    body: dict[str, Any] = {"code": exc.code, "message": exc.message}
    if exc.candidates:
        body["candidates"] = exc.candidates
    reason = getattr(exc, "reason", None)
    if isinstance(reason, str):
        body["reason"] = reason
    return JSONResponse({"error": body}, status_code=CORE_ERROR_STATUS.get(exc.code, 400))


def bad_request(message: str) -> JSONResponse:
    return error_response(TaskError("task_bad_request", message))


async def read_json_body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
        raise TaskError("task_bad_request", "request body must be valid JSON") from exc
    if not isinstance(body, dict):
        raise TaskError("task_bad_request", "request body must be a JSON object")
    return body


def parse_opt_gate_version(body: dict[str, Any]) -> int | None:
    """Parse optional optimistic-lock version (prefer gate_version, fallback version)."""
    raw = body.get("gate_version")
    if raw is None or raw == "":
        raw = body.get("version")
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise TaskError("task_bad_request", "gate_version must be an integer")
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise TaskError("task_bad_request", "gate_version must be an integer") from exc


def format_sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


class CoreBearerAuth:
    """Pure ASGI Bearer auth middleware (skips /health and supports per-task CLI & executor MCP tokens)."""

    _LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})

    def __init__(
        self,
        app: Any,
        key: str,
        *,
        open_paths: tuple[str, ...] = CORE_OPEN_PATHS,
        cli_handler: Any = None,
        service: Any = None,
    ) -> None:
        self.app = app
        self.expected = f"Bearer {key}".encode() if key else b""
        self.open_paths = tuple(p.rstrip("/") or "/" for p in open_paths)
        self.cli_handler = cli_handler
        self.service = service

    @staticmethod
    def _relative_path(scope: dict[str, Any]) -> str:
        path = str(scope.get("path") or "")
        root = str(scope.get("root_path") or "").rstrip("/")
        if root and path.startswith(root):
            return path[len(root) :] or "/"
        return path

    @classmethod
    def _is_loopback_scope(cls, scope: dict[str, Any]) -> bool:
        client = scope.get("client")
        if not client or not client[0]:
            return True
        return str(client[0]).strip().lower() in cls._LOOPBACK_HOSTS

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        rel = self._relative_path(scope)
        rel_norm = rel.rstrip("/") or "/"
        if (
            scope["type"] == "http"
            and self.cli_handler is not None
            and rel_norm in ("/v1/cli/exec", "/v1/cli/exec/tools")
        ):
            await self.cli_handler(scope, receive, send)
            return
        if scope["type"] not in ("http", "websocket") or rel_norm in self.open_paths:
            await self.app(scope, receive, send)
            return
        got = b""
        for k, v in scope.get("headers") or []:
            if k == b"authorization":
                got = v
                break
        if self.expected and hmac.compare_digest(got, self.expected):
            await self.app(scope, receive, send)
            return
        # Allow per-task 0600 runtime CLI tokens on loopback /mcp/executor/ scoped strictly to bound_tid
        if (
            scope["type"] == "http"
            and self.service is not None
            and (rel_norm == "/mcp/executor" or rel.startswith("/mcp/executor/"))
            and self._is_loopback_scope(scope)
        ):
            verify_fn = getattr(self.service, "verify_cli_token", None)
            if callable(verify_fn):
                bound_tid = verify_fn(got.decode("latin-1", errors="replace"))
                if bound_tid:
                    from .mcp.executor import exec_bound_task_id

                    token_ctx = exec_bound_task_id.set(bound_tid)
                    try:
                        await self.app(scope, receive, send)
                    finally:
                        exec_bound_task_id.reset(token_ctx)
                    return
        resp = JSONResponse(
            {"error": {"code": "unauthorized", "message": "missing or invalid Bearer token"}},
            status_code=401,
        )
        await resp(scope, receive, send)


@dataclass
class CoreRouterHooks:
    """Optional host hooks injected into create_core_router without coupling the kernel."""

    on_list_with_limit: Callable[[Any, dict[str, Any]], None] | None = None
    on_create_request: Callable[[Request, dict[str, Any]], tuple[Any, Any, bool]] | None = None
    on_task_created: Callable[[Any, dict[str, Any], dict[str, Any]], None] | None = None
    before_get_detail: Callable[[Any, str], Any] | None = None
    enrich_detail: Callable[[Any, dict[str, Any], Any], Any] | None = None
    enrich_trace_call: Callable[[Any, dict[str, Any]], Any] | None = None
    on_followup_result: Callable[[Any, str, dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None
    before_read_file: Callable[[Any, str, str], Any] | None = None
    sse_init_events: Callable[[Request, Any, str], Any] | None = None
    sse_event_visible: Callable[[str, str, Any], bool] | None = None
    approval_via: str = "api"


def create_core_router(
    service: Any,
    *,
    hooks: CoreRouterHooks | None = None,
    keepalive_seconds: float = CORE_KEEPALIVE_SECONDS,
) -> APIRouter:
    """Build the generic headless task scheduling APIRouter."""
    h = hooks or CoreRouterHooks()
    router = APIRouter()

    @router.get("/health")
    async def health() -> dict[str, Any]:
        return service.health()

    @router.get("/v1/tasks")
    async def list_tasks(limit: int | None = None) -> dict[str, Any]:
        if limit is None:
            return service.snapshot()
        items = service._list_sync(include_finished=True, finished_limit=max(0, min(limit, 200)))
        out: dict[str, Any] = {"items": items, "limit": service.max_active}
        if h.on_list_with_limit is not None:
            h.on_list_with_limit(service, out)
        return out

    @router.post("/v1/tasks")
    async def create_task(request: Request) -> Any:
        body = await read_json_body(request)
        pre = body.get("preauth")
        if pre is not None and not isinstance(pre, list):
            return bad_request("preauth must be a list")
        links, task_id, if_absent = None, None, False
        if h.on_create_request is not None:
            links, task_id, if_absent = h.on_create_request(request, body)
        else:
            raw_links = body.get("links")
            links = raw_links if isinstance(raw_links, dict) else None
            task_id = body.get("task_id")
            if_absent = bool(body.get("if_absent"))
        out = await service.dispatch(
            depends_on=body.get("depends_on"),
            report_mode=body.get("report_mode"),
            replaces_task_id=body.get("replaces_task_id"),
            title=body.get("title") or "",
            brief=body.get("brief") or "",
            eta_minutes=body.get("eta_minutes"),
            preauth=pre,
            workdir=body.get("workdir"),
            conversation_id=body.get("conversation_id"),
            conversation_title=body.get("conversation_title"),
            model=body.get("model"),
            executor=body.get("executor"),
            reasoning_effort=body.get("reasoning_effort"),
            links=links,
            task_id=task_id,
            if_absent=if_absent,
            category=body.get("category"),
        )
        if h.on_task_created is not None:
            h.on_task_created(service, body, out)
        return out

    @router.get("/v1/tasks/{ref}")
    async def get_task(ref: str) -> dict[str, Any]:
        tid = service.resolve(ref)
        pre_ctx = None
        if h.before_get_detail is not None:
            res = h.before_get_detail(service, tid)
            pre_ctx = await res if asyncio.iscoroutine(res) else res
        detail = await service.detail(tid)
        if h.enrich_detail is not None:
            res = h.enrich_detail(service, detail, pre_ctx)
            detail = await res if asyncio.iscoroutine(res) else res
        return detail

    @router.get("/v1/executors")
    async def list_executors() -> dict[str, Any]:
        reg = getattr(service, "executors", None)
        default_id = (
            getattr(reg, "default_id", None)
            if reg is not None
            else getattr(service.settings, "default_executor", "default")
        )
        return {"items": service.executor_options(), "default": default_id}

    @router.post("/v1/tasks/{ref}/release_dependencies")
    async def release_dependencies(ref: str, request: Request) -> Any:
        body = await read_json_body(request)
        return await service.release_dependencies(service.resolve(ref), body.get("dependencies"))

    @router.post("/v1/tasks/{ref}/steer")
    async def steer(ref: str, request: Request) -> Any:
        body = await read_json_body(request)
        return await service.steer(service.resolve(ref), str(body.get("message") or ""))

    @router.post("/v1/tasks/{ref}/permission_mode")
    async def permission_mode(ref: str, request: Request) -> Any:
        body = await read_json_body(request)
        return await service.set_permission_mode(service.resolve(ref), str(body.get("mode") or ""))

    @router.get("/v1/tasks/{ref}/trace")
    async def trace(ref: str, since_seq: int = 0, plan_step: str = "", filter: str = "") -> Any:  # noqa: A002
        return service.trace_view(
            service.resolve(ref),
            since_seq=since_seq,
            plan_step=plan_step or None,
            filt=filter or None,
        )

    @router.get("/v1/tasks/{ref}/trace/{node_id}")
    async def trace_call(ref: str, node_id: str) -> Any:
        out = service.trace_call(service.resolve(ref), node_id)
        if h.enrich_trace_call is not None:
            res = h.enrich_trace_call(service, out)
            out = await res if asyncio.iscoroutine(res) else res
        return out

    @router.post("/v1/tasks/{ref}/cancel")
    async def cancel(ref: str) -> Any:
        return await service.cancel(service.resolve(ref))

    @router.post("/v1/tasks/{ref}/pause")
    async def pause(ref: str) -> Any:
        return await service.pause(service.resolve(ref))

    @router.post("/v1/tasks/{ref}/resume")
    async def resume(ref: str, request: Request) -> Any:
        body = await read_json_body(request) if await request.body() else {}
        return await service.resume(service.resolve(ref), body.get("model"), body.get("reasoning_effort"))

    @router.post("/v1/tasks/{ref}/model")
    async def set_model(ref: str, request: Request) -> Any:
        body = await read_json_body(request)
        return await service.set_model(service.resolve(ref), body.get("model"), body.get("reasoning_effort"))

    @router.post("/v1/tasks/{ref}/followup")
    async def followup(ref: str, request: Request) -> Any:
        body = await read_json_body(request)
        tid = service.resolve(ref)
        result = await service.followup(
            tid,
            str(body.get("message") or ""),
            body.get("model"),
            via=str(body.get("via") or "api"),
            request_id=str(body.get("request_id") or "") or None,
            reasoning_effort=body.get("reasoning_effort"),
        )
        if h.on_followup_result is not None:
            return h.on_followup_result(service, tid, result, body)
        return result

    @router.post("/v1/tasks/{ref}/executor")
    async def set_executor(ref: str, request: Request) -> Any:
        body = await read_json_body(request)
        return await service.set_executor(service.resolve(ref), body.get("executor"))

    @router.post("/v1/tasks/{ref}/approval")
    async def approval(ref: str, request: Request) -> Any:
        body = await read_json_body(request)
        via = (
            (str(body.get("via") or "").strip()[:40] or h.approval_via)
            if h.approval_via == "api"
            else h.approval_via
        )
        kwargs: dict[str, Any] = {
            "via": via,
            "version": parse_opt_gate_version(body),
        }
        raw_actor = str(body.get("actor") or "").strip()[:120]
        if raw_actor and "actor" in inspect.signature(service.answer_approval).parameters:
            kwargs["actor"] = raw_actor
        return await service.answer_approval(
            service.resolve(ref),
            str(body.get("choice") or ""),
            body.get("approval_id") or None,
            **kwargs,
        )

    @router.post("/v1/tasks/{ref}/answer")
    async def answer(ref: str, request: Request) -> Any:
        body = await read_json_body(request)
        kwargs: dict[str, Any] = {"version": parse_opt_gate_version(body)}
        raw_actor = str(body.get("actor") or "").strip()[:120]
        if raw_actor and "actor" in inspect.signature(service.answer_question).parameters:
            kwargs["actor"] = raw_actor
        return await service.answer_question(
            service.resolve(ref),
            str(body.get("answer") or ""),
            body.get("question_id") or None,
            body.get("via") or None,
            **kwargs,
        )

    @router.post("/v1/tasks/{ref}/retry")
    async def retry(ref: str, request: Request) -> Any:
        body = await read_json_body(request) if await request.body() else {}
        return await service.retry(service.resolve(ref), body.get("reasoning_effort"))

    @router.post("/v1/tasks/{ref}/hide")
    async def hide(ref: str) -> Any:
        return await service.hide(service.resolve(ref))

    @router.get("/v1/tasks/{ref}/file")
    async def task_file(ref: str, path: str = "") -> Any:
        if not path:
            return bad_request("missing path parameter")
        tid = service.resolve(ref)
        if h.before_read_file is not None:
            res = h.before_read_file(service, tid, path)
            if asyncio.iscoroutine(res):
                await res
        return service.read_file(tid, path)

    @router.get("/v1/tasks/{ref}/report")
    async def task_report(ref: str, round: str | None = None) -> Any:  # noqa: A002
        round_no: int | None = None
        if round is not None and str(round).strip() != "":
            try:
                round_no = int(str(round).strip())
            except ValueError:
                return bad_request("round must be a positive integer")
            if round_no < 1:
                return error_response(TaskError("report_not_found", "round must be >= 1"))
        try:
            tid = service.resolve(ref)
            return await service.get_report_async(tid, round_no=round_no)
        except TaskError as exc:
            if exc.code in ("task_not_found", "report_not_found"):
                return error_response(TaskError("report_not_found", exc.message))
            raise

    @router.get("/v1/events")
    async def events(request: Request) -> StreamingResponse:
        q = service.bus.subscribe()
        room = request.query_params.get("room", "")

        async def gen() -> AsyncIterator[str]:
            state = request.scope.get("state", {})
            authorized = state.get("authorized") or state.get("voice_authorized") or (lambda: True)
            try:
                if not authorized():
                    return
                yield format_sse("tasks", service.snapshot())
                if not authorized():
                    return
                if h.sse_init_events is not None:
                    init_items = h.sse_init_events(request, service, room)
                    if asyncio.iscoroutine(init_items):
                        init_items = await init_items
                    for ev_name, ev_data in init_items or ():
                        if not authorized():
                            return
                        yield format_sse(ev_name, ev_data)
                while True:
                    try:
                        ev, data = await asyncio.wait_for(q.get(), keepalive_seconds)
                    except asyncio.TimeoutError:
                        if await request.is_disconnected() or not authorized():
                            break
                        yield ": keepalive\n\n"
                        continue
                    if not authorized():
                        break
                    if ev == BUS_CLOSED:
                        break
                    if h.sse_event_visible is None or h.sse_event_visible(room, ev, data):
                        yield format_sse(ev, data)
            finally:
                service.bus.unsubscribe(q)

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return router


class _MCPMountPathNormalizer:
    """Normalize slashless MCP mount paths and validate browser Origin headers.

    1. Appends a trailing slash to exact ``/mcp/supervisor`` and ``/mcp/executor``
       paths (including under a non-empty ASGI ``root_path``) so POST requests
       never hit a 307 redirect that could drop ``Authorization`` headers.
    2. Blocks non-loopback ``Origin`` headers on MCP routes (DNS-rebinding /
       browser CSRF mitigation) while allowing CLI/server clients that omit
       ``Origin`` or send a loopback ``Origin``.
    """

    _EXACT_PREFIXES: frozenset[str] = frozenset({"/mcp/supervisor", "/mcp/executor"})
    _LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})

    def __init__(self, app: Any) -> None:
        self.app = app

    @classmethod
    def _is_allowed_origin(cls, origin: str) -> bool:
        try:
            parsed = urllib.parse.urlparse(origin)
        except ValueError:
            return False
        if parsed.scheme not in ("http", "https"):
            return False
        return (parsed.hostname or "").lower() in cls._LOOPBACK_HOSTS

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            path = str(scope.get("path") or "")
            root = str(scope.get("root_path") or "").rstrip("/")
            rel = path[len(root) :] if (root and path.startswith(root)) else path
            is_mcp = rel in self._EXACT_PREFIXES or rel.startswith(("/mcp/supervisor/", "/mcp/executor/"))
            if is_mcp:
                for k, v in scope.get("headers") or ():
                    if k == b"origin":
                        origin_str = v.decode("latin-1", errors="replace").strip()
                        if origin_str and not self._is_allowed_origin(origin_str):
                            resp = JSONResponse(
                                {"error": {"code": "forbidden_origin", "message": "untrusted Origin header"}},
                                status_code=403,
                            )
                            await resp(scope, receive, send)
                            return
            if rel in self._EXACT_PREFIXES:
                scope = dict(scope)
                scope["path"] = path + "/"
                raw_path = scope.get("raw_path")
                if isinstance(raw_path, (bytes, bytearray)) and not raw_path.endswith(b"/"):
                    scope["raw_path"] = bytes(raw_path) + b"/"
        await self.app(scope, receive, send)


def create_core_app(
    service: Any,
    *,
    authenticate: bool = True,
    server_key: str | None = None,
    hooks: CoreRouterHooks | None = None,
    with_mcp: bool = False,
    with_cli: bool = True,
    strict_executor_tools: bool = True,
    title: str = "dispatchd task server",
) -> Any:
    """Create a standalone headless FastAPI application wrapping CoreTaskService."""
    sup_app = exe_app = mcp_lifespan = None
    cli_handler = None
    if with_mcp:
        from .mcp import build_core_mcp

        sup_app, exe_app, mcp_lifespan = build_core_mcp(service, strict_executor_tools=strict_executor_tools)
    if with_cli:
        from .mcp.executor import CliExecHandler

        cli_handler = CliExecHandler(service)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        async with contextlib.AsyncExitStack() as stack:
            await service.start()
            if mcp_lifespan is not None:
                await stack.enter_async_context(mcp_lifespan)
            try:
                yield
            finally:
                await service.aclose()

    app = FastAPI(title=title, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.service = service

    @app.exception_handler(TaskError)
    async def _task_error(_req: Request, exc: TaskError) -> JSONResponse:
        return error_response(exc)

    app.include_router(create_core_router(service, hooks=hooks))
    if sup_app is not None:
        app.mount("/mcp/supervisor", sup_app)
    if exe_app is not None:
        app.mount("/mcp/executor", exe_app)
    if cli_handler is not None and not authenticate:
        app.mount("/v1/cli", cli_handler.as_subapp())
    inner: Any = _MCPMountPathNormalizer(app) if sup_app is not None or exe_app is not None else app
    key = server_key if server_key is not None else str(getattr(service.settings, "server_key", "") or "")
    return CoreBearerAuth(inner, key, cli_handler=cli_handler, service=service) if authenticate else inner
