"""Downstream 4-tool compact executor MCP and per-task runtime CLI handler.

Resident executor MCP surface is locked to 4 protocol & safety-boundary tools
(every inputSchema < 512 B):
- ``submit_report``
- ``ask_user``
- ``credential_use``
- ``push_qr_login``

Low-frequency reporting and inspection operations (``report_progress``,
``report_file``, ``wait_answer``, ``get_report``, ``task_status``,
``get_credential_meta``) are served through ``CliExecHandler``
(``POST /v1/cli/exec`` + ``GET /v1/cli/exec/tools``) authenticated by the
per-task ``0600`` runtime bearer token, while direct MCP calls remain supported
for backwards compatibility.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from contextvars import ContextVar
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, Tool
from pydantic import Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..common import TaskError
from .common import CORE_SECURITY, compact_schema, err_result, run_tool

EXEC_CORE_ORDER: tuple[str, ...] = (
    "submit_report",
    "ask_user",
    "credential_use",
    "push_qr_login",
)
EXEC_CORE_TOOLS: frozenset[str] = frozenset(EXEC_CORE_ORDER)

# Request-scoped per-task binding set by CoreBearerAuth when /mcp/executor/ is
# called using a per-task 0600 runtime token instead of the master server key.
exec_bound_task_id: ContextVar[str | None] = ContextVar("dispatchd_exec_bound_task_id", default=None)

EXEC_CLI_TOOLS: dict[str, dict[str, str]] = {
    "report_progress": {
        "domain": "progress",
        "action": "update",
        "summary": "Update task step progress and estimated remaining minutes",
    },
    "report_file": {
        "domain": "file",
        "action": "report",
        "summary": "Register an existing artifact file on the current task",
    },
    "wait_answer": {
        "domain": "ask",
        "action": "wait",
        "summary": "Wait for the owner's response to a pending ask_user question",
    },
    "get_report": {
        "domain": "report",
        "action": "get",
        "summary": "Read the persisted markdown report for the current task",
    },
    "task_status": {
        "domain": "task",
        "action": "status",
        "summary": "Inspect status and metadata for the current task",
    },
    "get_credential_meta": {
        "domain": "cred",
        "action": "get",
        "summary": "Look up non-secret credential metadata by handle or system name",
    },
}

_TASK_BOUND_CLI_TOOLS: frozenset[str] = frozenset({
    "report_progress",
    "report_file",
    "wait_answer",
    "get_report",
    "task_status",
})

CREDENTIAL_USE_COMPACT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "handle": {"type": "string"},
        "mode": {"type": "string"},
        "url": {"type": "string"},
        "host": {"type": "string"},
        "port": {"type": "integer"},
        "command": {"type": "string"},
        "options": {"type": "object"},
    },
    "required": ["handle", "mode"],
}

PUSH_QR_COMPACT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "task_id": {"type": "string"},
        "image_path": {"type": "string"},
        "label": {"type": "string"},
        "reason": {"type": "string"},
        "request_id": {"type": "string"},
        "ttl_seconds": {"type": "integer"},
    },
    "required": ["task_id", "image_path"],
}


def _decode_tool_result(res: Any) -> tuple[bool, Any]:
    is_err = bool(getattr(res, "isError", False))
    content = getattr(res, "content", None)
    if content is None and isinstance(res, list):
        content = res
    elif content is None and isinstance(res, tuple) and res and isinstance(res[0], list):
        content = res[0]
    texts = [getattr(c, "text", None) for c in (content or []) if getattr(c, "text", None) is not None]
    if not texts:
        return is_err, {}
    raw = texts[0]
    try:
        return is_err, json.loads(raw)
    except ValueError:
        return is_err, {"text": raw}


def _build_full_executor_mcp(
    service: Any,
    *,
    owner_label: str | None = None,
    allowed_task_id: str | None = None,
    grant_checker: Callable[[str], None] | None = None,
) -> FastMCP:
    owner = owner_label or (service._owner_label() if hasattr(service, "_owner_label") else "owner")

    def _check_grant(task_id: str) -> None:
        bound = exec_bound_task_id.get()
        if bound is not None and task_id != bound:
            raise TaskError("task_forbidden", f"executor token is scoped to {bound}, not {task_id}")
        if allowed_task_id is not None and task_id != allowed_task_id:
            raise TaskError("task_forbidden", f"executor grant is scoped to {allowed_task_id}, not {task_id}")
        if grant_checker is not None:
            grant_checker(task_id)

    mcp = FastMCP(
        name="dispatchd_executor_full",
        instructions=(
            "Executor reporting & safety boundary interface. Call submit_report before finishing, "
            f"ask_user when a decision from {owner} is needed, and use dispatchd-cli for progress "
            "updates, file registration, and waiting for answers."
        ),
        stateless_http=True,
        json_response=True,
        transport_security=CORE_SECURITY,
    )

    @mcp.tool(name="submit_report", description="Submit the final summary, markdown report, and structured result.")
    async def submit_report(
        task_id: Annotated[str, Field(description="Current task_id")],
        summary: Annotated[str, Field(description="Concise summary of the task outcome")],
        report_markdown: Annotated[str, Field(description="Markdown report body")] = "",
        result: Annotated[dict[str, Any] | None, Field(description="Optional structured result object")] = None,
        outcome: Annotated[
            str,
            Field(description="Outcome enum: completed/partial_metric/blocked_external/infeasible_proven"),
        ] = "completed",
    ) -> CallToolResult:
        try:
            _check_grant(task_id)
        except TaskError as exc:
            return err_result(exc.code, exc.message)
        return await run_tool(
            service.submit_report(
                task_id,
                summary=summary,
                report_markdown=report_markdown,
                result=result,
                outcome=outcome,
            )
        )

    @mcp.tool(name="ask_user", description=f"Ask {owner} a decision question with a required fallback default.")
    async def ask_user(
        task_id: Annotated[str, Field(description="Current task_id")],
        question: Annotated[str, Field(description="Short question for the owner")],
        default: Annotated[str, Field(description="Required fallback action if unanswered")],
        options: Annotated[list[str] | None, Field(description="Optional candidate choices")] = None,
    ) -> CallToolResult:
        try:
            _check_grant(task_id)
        except TaskError as exc:
            return err_result(exc.code, exc.message)
        return await run_tool(
            service.ask_user(task_id, question=question, default=default, options=list(options or []))
        )

    @mcp.tool(
        name="credential_use",
        description="Execute a blind credential operation on the server without exposing secrets to the model.",
    )
    async def credential_use(
        handle: Annotated[str, Field(description="Credential handle")],
        mode: Annotated[str, Field(description="Blind execution mode")],
        url: Annotated[str | None, Field(description="Optional target URL")] = None,
        host: Annotated[str | None, Field(description="Optional SSH host")] = None,
        port: Annotated[int | None, Field(description="Optional port")] = None,
        command: Annotated[str | None, Field(description="Optional remote command")] = None,
        options: Annotated[dict[str, Any] | None, Field(description="Optional mode-specific options")] = None,
    ) -> CallToolResult:
        if grant_checker is not None:
            try:
                grant_checker(allowed_task_id or "")
            except TaskError as exc:
                return err_result(exc.code, exc.message)
        kwargs: dict[str, Any] = dict(options or {})
        for k, v in (("url", url), ("host", host), ("port", port), ("command", command)):
            if v is not None:
                kwargs[k] = v
        return await run_tool(service.credential_provider.use(handle, mode, **kwargs))

    @mcp.tool(
        name="push_qr_login",
        description=f"Push a local QR login screenshot to {owner} without logging or exposing the QR image.",
    )
    async def push_qr_login(
        task_id: Annotated[str, Field(description="Current task_id")],
        image_path: Annotated[str, Field(description="Local path to QR screenshot")],
        label: Annotated[str | None, Field(description="Short login prompt label")] = None,
        reason: Annotated[str | None, Field(description="Why QR login is required")] = None,
        request_id: Annotated[str | None, Field(description="Existing request_id when refreshing QR")] = None,
        ttl_seconds: Annotated[int | None, Field(description="QR expiry seconds")] = None,
    ) -> CallToolResult:
        try:
            _check_grant(task_id)
        except TaskError as exc:
            return err_result(exc.code, exc.message)
        return await run_tool(
            service.credential_provider.request_input(
                task_id,
                kind="qr_login",
                image_path=image_path,
                label=label,
                reason=reason,
                request_id=request_id,
                ttl_seconds=ttl_seconds,
            )
        )

    # Low-frequency tools (primary path is dispatchd-cli -> /v1/cli/exec)
    @mcp.tool(name="report_progress", description="Update task step progress and estimated remaining minutes.")
    async def report_progress(
        task_id: Annotated[str, Field(description="Current task_id")],
        done: Annotated[int, Field(description="Completed step count", ge=0)],
        total: Annotated[int, Field(description="Total step count", ge=0)],
        current: Annotated[str | None, Field(description="Current step title")] = None,
        plan: Annotated[list[str] | None, Field(description="Full ordered step titles")] = None,
        note: Annotated[str | None, Field(description="Optional progress note")] = None,
        remaining_minutes: Annotated[float | None, Field(description="Estimated remaining minutes", ge=0)] = None,
    ) -> CallToolResult:
        try:
            _check_grant(task_id)
        except TaskError as exc:
            return err_result(exc.code, exc.message)
        return await run_tool(
            service.report_progress(
                task_id,
                done=done,
                total=total,
                current=current,
                plan=plan,
                note=note,
                remaining_minutes=remaining_minutes,
            )
        )

    @mcp.tool(name="report_file", description="Register a produced file on the current task.")
    async def report_file(
        task_id: Annotated[str, Field(description="Current task_id")],
        path: Annotated[str, Field(description="Absolute path to the existing file")],
        description: Annotated[str | None, Field(description="Short file description")] = None,
        deliverable: Annotated[bool | None, Field(description="Whether file is a primary deliverable")] = None,
    ) -> CallToolResult:
        try:
            _check_grant(task_id)
        except TaskError as exc:
            return err_result(exc.code, exc.message)
        return await run_tool(
            service.report_file(task_id, path=path, description=description, deliverable=deliverable)
        )

    @mcp.tool(name="wait_answer", description=f"Wait for {owner}'s answer to a previously asked question.")
    async def wait_answer(
        task_id: Annotated[str, Field(description="Current task_id")],
        timeout_seconds: Annotated[int | None, Field(description="Max seconds to wait", ge=0, le=50)] = None,
    ) -> CallToolResult:
        try:
            _check_grant(task_id)
        except TaskError as exc:
            return err_result(exc.code, exc.message)
        return await run_tool(service.wait_answer(task_id, timeout_seconds=timeout_seconds))

    @mcp.tool(name="get_report", description="Read the persisted markdown report for the current task.")
    async def get_report(
        task_id: Annotated[str, Field(description="Current task_id")],
        round_no: Annotated[int | None, Field(description="Optional round number")] = None,
    ) -> CallToolResult:
        try:
            _check_grant(task_id)
        except TaskError as exc:
            return err_result(exc.code, exc.message)
        return await run_tool(service.get_report_async(task_id, round_no=round_no))

    @mcp.tool(name="task_status", description="Read detail for the current task.")
    async def task_status(task_id: Annotated[str, Field(description="Current task_id")]) -> CallToolResult:
        try:
            _check_grant(task_id)
        except TaskError as exc:
            return err_result(exc.code, exc.message)
        return await run_tool(service.detail(task_id))

    @mcp.tool(name="get_credential_meta", description="Look up non-secret metadata for a credential handle or system.")
    async def get_credential_meta(
        handle_or_system: Annotated[str, Field(description="Credential handle or system identifier")],
    ) -> CallToolResult:
        if grant_checker is not None:
            try:
                grant_checker(allowed_task_id or "")
            except TaskError as exc:
                return err_result(exc.code, exc.message)
        return await run_tool({"credential": service.credential_provider.get_meta(handle_or_system)})

    return mcp


class CompactExecutorMCP(FastMCP):
    """4-tool compact executor MCP projection keeping every resident schema < 512 B."""

    def __init__(self, full_mcp: FastMCP, *, strict_tools: bool = False) -> None:
        self._full = full_mcp
        self._strict_tools = bool(strict_tools)
        super().__init__(
            name="dispatchd_executor",
            instructions=(
                "Resident executor protocol & safety tools (4 tools): submit_report, ask_user, "
                "credential_use, push_qr_login. Use dispatchd-cli for progress updates, file "
                "registration, waiting for answers, and metadata lookups."
            ),
            stateless_http=True,
            json_response=True,
            transport_security=CORE_SECURITY,
        )

    async def list_tools(self) -> list[Tool]:
        raw = {t.name: t for t in await self._full.list_tools()}
        out: list[Tool] = []
        for name in EXEC_CORE_ORDER:
            tool = raw.get(name)
            if tool is None:
                continue
            if name == "credential_use":
                schema = dict(CREDENTIAL_USE_COMPACT_SCHEMA)
            elif name == "push_qr_login":
                schema = dict(PUSH_QR_COMPACT_SCHEMA)
            else:
                schema = compact_schema(tool.inputSchema, drop_enum=True)
            out.append(
                tool.model_copy(
                    update={
                        "inputSchema": schema,
                        "meta": {"dispatchd/alwaysLoad": True},
                    }
                )
            )
        return out

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        if self._strict_tools and name not in EXEC_CORE_TOOLS:
            return err_result(
                "tool_not_allowed",
                f"tool {name!r} is not on the 4-tool executor MCP surface; use dispatchd-cli instead",
            )
        args = dict(arguments or {})
        args.pop("toolSummary", None)
        return await self._full.call_tool(name, args)


class CliExecHandler:
    """ASGI handler for ``/v1/cli/exec`` and ``/v1/cli/exec/tools`` with per-task token auth."""

    _LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})

    def __init__(
        self,
        service: Any,
        full_executor: FastMCP | None = None,
        *,
        allow_non_loopback: bool = False,
    ) -> None:
        self.service = service
        self._executor = full_executor or _build_full_executor_mcp(service)
        self._allow_non_loopback = bool(allow_non_loopback)

    def _is_loopback_peer(self, request: Request) -> bool:
        if self._allow_non_loopback:
            return True
        client = request.client
        if client is None or not client.host:
            return True  # ASGI in-memory transport without peer info
        return str(client.host).strip().lower() in self._LOOPBACK_HOSTS

    def _auth_task_id(self, request: Request) -> str | None:
        auth = request.headers.get("authorization", "")
        return self.service.verify_cli_token(auth)

    async def handle_tools(self, request: Request) -> JSONResponse:
        if not self._is_loopback_peer(request):
            return JSONResponse({"ok": False, "error": "loopback_only"}, status_code=403)
        if self._auth_task_id(request) is None:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        by_name = {t.name: t for t in await self._executor.list_tools()}
        items = []
        for name, meta in EXEC_CLI_TOOLS.items():
            t = by_name.get(name)
            if t is None:
                continue
            items.append({
                "name": name,
                "domain": meta["domain"],
                "action": meta["action"],
                "summary": meta["summary"],
                "inputSchema": t.inputSchema,
            })
        return JSONResponse({"ok": True, "tools": items})

    async def handle_exec(self, request: Request) -> JSONResponse:
        if not self._is_loopback_peer(request):
            return JSONResponse({"ok": False, "error": "loopback_only"}, status_code=403)
        bound_tid = self._auth_task_id(request)
        if bound_tid is None:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "invalid_body"}, status_code=400)
        tool_name = str(body.get("tool") or "").strip()
        if tool_name not in EXEC_CLI_TOOLS:
            return JSONResponse({"ok": False, "error": "tool_not_allowed", "tool": tool_name}, status_code=403)
        raw_args = body.get("arguments")
        if raw_args is None:
            raw_args = {}
        if not isinstance(raw_args, dict):
            return JSONResponse({"ok": False, "error": "invalid_arguments"}, status_code=400)
        args = dict(raw_args)
        if tool_name in _TASK_BOUND_CLI_TOOLS:
            supplied_tid = str(args.get("task_id") or "").strip()
            if supplied_tid and supplied_tid != bound_tid:
                return JSONResponse(
                    {"ok": False, "error": "task_forbidden", "message": "cannot act on another task_id"},
                    status_code=403,
                )
            args["task_id"] = bound_tid
        # Re-check token revocation right before execution
        if self._auth_task_id(request) != bound_tid:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        res = await self._executor.call_tool(tool_name, args)
        is_err, payload = _decode_tool_result(res)
        return JSONResponse(
            {"ok": not is_err, "tool": tool_name, "result": payload},
            status_code=400 if is_err else 200,
        )

    def as_subapp(self) -> Starlette:
        return Starlette(
            routes=[
                Route("/exec", self.handle_exec, methods=["POST"]),
                Route("/exec/tools", self.handle_tools, methods=["GET"]),
            ]
        )

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        req = Request(scope, receive)
        raw_path = str(scope.get("path") or "")
        root = str(scope.get("root_path") or "").rstrip("/")
        rel = raw_path[len(root) :] if (root and raw_path.startswith(root)) else raw_path
        path = rel.rstrip("/")
        if path == "/v1/cli/exec/tools" and req.method == "GET":
            resp = await self.handle_tools(req)
        elif path == "/v1/cli/exec" and req.method == "POST":
            resp = await self.handle_exec(req)
        else:
            resp = JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
        await resp(scope, receive, send)


def build_core_executor_mcp(
    service: Any,
    *,
    owner_label: str | None = None,
    allowed_task_id: str | None = None,
    grant_checker: Callable[[str], None] | None = None,
    compact: bool = True,
    strict_tools: bool = False,
) -> FastMCP:
    """Build the downstream executor MCP surface (defaults to 4-tool compact mode)."""
    full = _build_full_executor_mcp(
        service,
        owner_label=owner_label,
        allowed_task_id=allowed_task_id,
        grant_checker=grant_checker,
    )
    return CompactExecutorMCP(full, strict_tools=strict_tools) if compact else full
