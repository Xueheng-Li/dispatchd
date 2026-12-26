"""Upstream 9+1 compact supervisor MCP surface for AI assistants and bots.

Resident tools (10 total, every inputSchema < 512 B):
- 9 high-frequency scheduling primitives:
  dispatch_task, list_tasks, task_status, steer_task, pause_task,
  resume_task, cancel_task, answer_approval, answer_question
- 1 on-demand discovery & dispatch tool:
  dispatch_tool(action="list"|"help"|"call", name=..., domain=..., args=...)

Low-frequency operations (retry_task, followup_task, set_task_model,
set_permission_mode, release_dependencies, hide_task, list_executors,
get_prefs, set_prefs, get_report, read_file) are discovered and called through
``dispatch_tool`` while direct invocation remains supported for compatibility.
"""

from __future__ import annotations

from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, Tool
from pydantic import Field

from .common import CORE_SECURITY, RO_ANNOTATIONS, compact_schema, err_result, ok_result, run_tool

SUPERVISOR_CORE_PRIMITIVES: tuple[str, ...] = (
    "dispatch_task",
    "list_tasks",
    "task_status",
    "steer_task",
    "pause_task",
    "resume_task",
    "cancel_task",
    "answer_approval",
    "answer_question",
)
SUPERVISOR_DISCOVERY_TOOL = "dispatch_tool"
SUPERVISOR_RESIDENT_TOOLS: tuple[str, ...] = (*SUPERVISOR_CORE_PRIMITIVES, SUPERVISOR_DISCOVERY_TOOL)

_TOOL_DOMAINS: dict[str, str] = {
    "dispatch_task": "tasks",
    "list_tasks": "tasks",
    "task_status": "tasks",
    "steer_task": "tasks",
    "pause_task": "tasks",
    "resume_task": "tasks",
    "cancel_task": "tasks",
    "retry_task": "tasks",
    "followup_task": "tasks",
    "set_task_model": "tasks",
    "set_permission_mode": "tasks",
    "release_dependencies": "tasks",
    "hide_task": "tasks",
    "answer_approval": "gates",
    "answer_question": "gates",
    "list_executors": "system",
    "get_prefs": "system",
    "set_prefs": "system",
    "get_report": "artifacts",
    "read_file": "artifacts",
}

_DISPATCH_TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {"type": "string"},
        "name": {"type": "string"},
        "domain": {"type": "string"},
        "args": {"type": "object"},
    },
    "required": ["action"],
}


def _build_full_supervisor_mcp(service: Any, *, owner_label: str | None = None) -> FastMCP:
    owner = owner_label or (service._owner_label() if hasattr(service, "_owner_label") else "owner")
    mcp = FastMCP(
        name="dispatchd_supervisor_full",
        instructions=(
            "Headless multi-agent background task control plane. Schedule tasks, inspect "
            "progress, steer active runs, and resolve approval/question gates for "
            f"{owner}."
        ),
        stateless_http=True,
        json_response=True,
        transport_security=CORE_SECURITY,
    )

    @mcp.tool(name="dispatch_task", description="Schedule a new background task.")
    async def dispatch_task(
        title: Annotated[str, Field(description="Short task title")],
        brief: Annotated[str, Field(description="Complete task brief and instructions")],
        workdir: Annotated[str | None, Field(description="Optional working directory path")] = None,
        executor: Annotated[str | None, Field(description="Optional executor adapter id")] = None,
        model: Annotated[str | None, Field(description="Optional model identifier")] = None,
        depends_on: Annotated[list[str] | None, Field(description="Optional prerequisite task ids or seqs")] = None,
    ) -> CallToolResult:
        return await run_tool(
            service.dispatch(
                title=title,
                brief=brief,
                workdir=workdir,
                executor=executor,
                model=model,
                depends_on=depends_on,
            )
        )

    @mcp.tool(name="list_tasks", description="List active and recent background tasks.", annotations=RO_ANNOTATIONS)
    async def list_tasks(
        include_finished: Annotated[bool, Field(description="Include terminal tasks")] = True,
        finished_limit: Annotated[int, Field(description="Max terminal tasks to return", ge=0, le=200)] = 20,
    ) -> CallToolResult:
        return await run_tool(service.list(include_finished=include_finished, finished_limit=finished_limit))

    @mcp.tool(name="task_status", description="Fetch full detail for a task by id, seq, or title.", annotations=RO_ANNOTATIONS)
    async def task_status(task: Annotated[str, Field(description="Task id, seq, or title fragment")]) -> CallToolResult:
        return await run_tool(service.detail(service.resolve(task)))

    @mcp.tool(name="steer_task", description="Send a mid-run steering message to a task.")
    async def steer_task(
        task: Annotated[str, Field(description="Task id, seq, or title")],
        message: Annotated[str, Field(description="Steering instruction")],
    ) -> CallToolResult:
        return await run_tool(service.steer(service.resolve(task), message))

    @mcp.tool(name="pause_task", description="Pause a queued or active task.")
    async def pause_task(task: Annotated[str, Field(description="Task id, seq, or title")]) -> CallToolResult:
        return await run_tool(service.pause(service.resolve(task)))

    @mcp.tool(name="resume_task", description="Resume a paused task.")
    async def resume_task(
        task: Annotated[str, Field(description="Task id, seq, or title")],
        model: Annotated[str | None, Field(description="Optional replacement model")] = None,
    ) -> CallToolResult:
        return await run_tool(service.resume(service.resolve(task), model))

    @mcp.tool(name="cancel_task", description="Cancel a task.")
    async def cancel_task(task: Annotated[str, Field(description="Task id, seq, or title")]) -> CallToolResult:
        return await run_tool(service.cancel(service.resolve(task)))

    @mcp.tool(name="answer_approval", description="Approve ('once') or deny ('deny') a pending approval gate.")
    async def answer_approval(
        task: Annotated[str, Field(description="Task id, seq, or title")],
        choice: Annotated[str, Field(description="Approval choice: once or deny")],
        approval_id: Annotated[str | None, Field(description="Optional approval id")] = None,
        gate_version: Annotated[int | None, Field(description="Optional optimistic lock version")] = None,
    ) -> CallToolResult:
        return await run_tool(
            service.answer_approval(service.resolve(task), choice, approval_id, version=gate_version)
        )

    @mcp.tool(name="answer_question", description=f"Deliver {owner}'s answer to a pending executor question.")
    async def answer_question(
        task: Annotated[str, Field(description="Task id, seq, or title")],
        answer: Annotated[str, Field(description="Answer text")],
        question_id: Annotated[str | None, Field(description="Optional question id")] = None,
        gate_version: Annotated[int | None, Field(description="Optional optimistic lock version")] = None,
    ) -> CallToolResult:
        return await run_tool(
            service.answer_question(service.resolve(task), answer, question_id, version=gate_version)
        )

    # Low-frequency operations surfaced via dispatch_tool
    @mcp.tool(name="retry_task", description="Retry a failed, interrupted, or cancelled task.")
    async def retry_task(
        task: Annotated[str, Field(description="Task id, seq, or title")],
        reasoning_effort: Annotated[str | None, Field(description="Optional reasoning effort override")] = None,
    ) -> CallToolResult:
        return await run_tool(service.retry(service.resolve(task), reasoning_effort))

    @mcp.tool(name="followup_task", description="Continue a completed/terminal task with a new follow-up round.")
    async def followup_task(
        task: Annotated[str, Field(description="Task id, seq, or title")],
        message: Annotated[str, Field(description="Follow-up prompt for the next round")],
        model: Annotated[str | None, Field(description="Optional replacement model")] = None,
    ) -> CallToolResult:
        return await run_tool(service.followup(service.resolve(task), message, model))

    @mcp.tool(name="set_task_model", description="Update the model or reasoning effort for a task.")
    async def set_task_model(
        task: Annotated[str, Field(description="Task id, seq, or title")],
        model: Annotated[str | None, Field(description="Model identifier")] = None,
        reasoning_effort: Annotated[str | None, Field(description="Reasoning effort level")] = None,
    ) -> CallToolResult:
        return await run_tool(service.set_model(service.resolve(task), model, reasoning_effort))

    @mcp.tool(name="set_permission_mode", description="Change permission mode for a task.")
    async def set_permission_mode(
        task: Annotated[str, Field(description="Task id, seq, or title")],
        mode: Annotated[str, Field(description="default|acceptEdits|plan|auto|bypassPermissions")],
    ) -> CallToolResult:
        return await run_tool(service.set_permission_mode(service.resolve(task), mode))

    @mcp.tool(name="release_dependencies", description="Release prerequisite tasks blocking a waiting task.")
    async def release_dependencies(
        task: Annotated[str, Field(description="Waiting task id or seq")],
        dependencies: Annotated[list[str], Field(description="Prerequisite task ids or seqs to release")],
    ) -> CallToolResult:
        return await run_tool(service.release_dependencies(service.resolve(task), dependencies))

    @mcp.tool(name="hide_task", description="Soft-hide a terminal task from default task listings.")
    async def hide_task(task: Annotated[str, Field(description="Task id, seq, or title")]) -> CallToolResult:
        return await run_tool(service.hide(service.resolve(task)))

    @mcp.tool(name="list_executors", description="List available executor adapters.", annotations=RO_ANNOTATIONS)
    async def list_executors() -> CallToolResult:
        return await run_tool({"items": service.executor_options()})

    @mcp.tool(name="get_prefs", description="Read scheduler preferences and pool limits.", annotations=RO_ANNOTATIONS)
    async def get_prefs() -> CallToolResult:
        return await run_tool(service.get_prefs())

    @mcp.tool(name="set_prefs", description="Update scheduler concurrency or timeout preferences.")
    async def set_prefs(
        max_active: Annotated[int | None, Field(description="Interactive pool limit")] = None,
        max_scheduled: Annotated[int | None, Field(description="Background pool limit")] = None,
        question_timeout_minutes: Annotated[int | None, Field(description="Question timeout in minutes")] = None,
    ) -> CallToolResult:
        body: dict[str, Any] = {}
        if max_active is not None:
            body["max_active"] = max_active
        if max_scheduled is not None:
            body["max_scheduled"] = max_scheduled
        if question_timeout_minutes is not None:
            body["question_timeout_minutes"] = question_timeout_minutes
        return await run_tool(service.set_prefs(body))

    @mcp.tool(name="get_report", description="Read a task's full markdown report.", annotations=RO_ANNOTATIONS)
    async def get_report(
        task: Annotated[str, Field(description="Task id, seq, or title")],
        round_no: Annotated[int | None, Field(description="Optional 1-indexed round number")] = None,
    ) -> CallToolResult:
        return await run_tool(service.get_report_async(service.resolve(task), round_no=round_no))

    @mcp.tool(name="read_file", description="Read a registered text file produced by a task.", annotations=RO_ANNOTATIONS)
    async def read_file(
        task: Annotated[str, Field(description="Task id, seq, or title")],
        path: Annotated[str, Field(description="Registered file path")],
    ) -> CallToolResult:
        return await run_tool(service.read_file(service.resolve(task), path))

    return mcp


class CompactSupervisorMCP(FastMCP):
    """9+1 compact supervisor MCP projection keeping every resident schema < 512 B."""

    def __init__(self, full_mcp: FastMCP, *, owner_label: str = "owner") -> None:
        self._full = full_mcp
        super().__init__(
            name="dispatchd_supervisor",
            instructions=(
                "Headless background task control plane (9 core primitives + dispatch_tool). "
                "Use dispatch_task, list_tasks, task_status, steer_task, pause_task, resume_task, "
                "cancel_task, answer_approval, and answer_question directly; discover and call "
                "additional control operations (retry_task, followup_task, set_task_model, "
                "release_dependencies, get_report, prefs, executors) via "
                f"dispatch_tool(action='list'|'help'|'call') on behalf of {owner_label}."
            ),
            stateless_http=True,
            json_response=True,
            transport_security=CORE_SECURITY,
        )

    async def list_tools(self) -> list[Tool]:
        raw = {t.name: t for t in await self._full.list_tools()}
        out: list[Tool] = []
        for name in SUPERVISOR_CORE_PRIMITIVES:
            t = raw.get(name)
            if t is None:
                continue
            out.append(
                t.model_copy(
                    update={
                        "inputSchema": compact_schema(t.inputSchema, drop_enum=True),
                        "meta": {"dispatchd/alwaysLoad": True},
                    }
                )
            )
        out.append(
            Tool(
                name=SUPERVISOR_DISCOVERY_TOOL,
                description=(
                    "Discover or invoke low-frequency scheduler tools. "
                    "action='list' (optional domain), action='help' (requires name), "
                    "or action='call' (requires name and args object)."
                ),
                inputSchema=dict(_DISPATCH_TOOL_SCHEMA),
                meta={"dispatchd/alwaysLoad": True},
            )
        )
        return out

    async def _handle_discovery(self, arguments: dict[str, Any]) -> CallToolResult:
        action = str(arguments.get("action") or "").strip().lower()
        all_tools = await self._full.list_tools()
        by_name = {t.name: t for t in all_tools}
        if action == "list":
            domain = str(arguments.get("domain") or "").strip().lower()
            items = []
            for t in all_tools:
                dom = _TOOL_DOMAINS.get(t.name, "other")
                if domain and dom != domain:
                    continue
                items.append({
                    "name": t.name,
                    "domain": dom,
                    "resident": t.name in SUPERVISOR_CORE_PRIMITIVES,
                    "description": t.description or "",
                })
            return ok_result({"tools": items, "domains": sorted(set(_TOOL_DOMAINS.values()))})
        if action == "help":
            name = str(arguments.get("name") or "").strip()
            t = by_name.get(name)
            if t is None:
                return err_result("tool_not_found", f"unknown tool: {name}")
            return ok_result({
                "name": t.name,
                "domain": _TOOL_DOMAINS.get(t.name, "other"),
                "description": t.description or "",
                "inputSchema": t.inputSchema,
            })
        if action == "call":
            name = str(arguments.get("name") or "").strip()
            if name not in by_name:
                return err_result("tool_not_found", f"unknown tool: {name}")
            args = arguments.get("args")
            if args is None:
                args = {}
            if not isinstance(args, dict):
                return err_result("task_bad_request", "args must be a JSON object")
            return await self._full.call_tool(name, args)
        return err_result("task_bad_request", "action must be 'list', 'help', or 'call'")

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        args = dict(arguments or {})
        if name == SUPERVISOR_DISCOVERY_TOOL:
            return await self._handle_discovery(args)
        return await self._full.call_tool(name, args)


def build_core_supervisor_mcp(
    service: Any,
    *,
    owner_label: str | None = None,
    compact: bool = True,
) -> FastMCP:
    """Build the upstream supervisor MCP surface (defaults to 9+1 compact mode)."""
    owner = owner_label or (service._owner_label() if hasattr(service, "_owner_label") else "owner")
    full = _build_full_supervisor_mcp(service, owner_label=owner)
    return CompactSupervisorMCP(full, owner_label=owner) if compact else full
