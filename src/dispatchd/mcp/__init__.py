"""Compact dual-sided MCP builders for dispatchd."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any

from starlette.types import ASGIApp

from .common import CORE_SECURITY, PARAM_MAX_BYTES, CoreMCPApp, compact_schema, tool_params_bytes
from .executor import (
    CREDENTIAL_USE_COMPACT_SCHEMA,
    EXEC_CLI_TOOLS,
    EXEC_CORE_ORDER,
    EXEC_CORE_TOOLS,
    CliExecHandler,
    CompactExecutorMCP,
    build_core_executor_mcp,
)
from .supervisor import (
    SUPERVISOR_CORE_PRIMITIVES,
    SUPERVISOR_DISCOVERY_TOOL,
    SUPERVISOR_RESIDENT_TOOLS,
    CompactSupervisorMCP,
    build_core_supervisor_mcp,
)


def build_core_mcp(
    service: Any,
    *,
    owner_label: str | None = None,
    compact: bool = True,
    strict_executor_tools: bool = False,
) -> tuple[ASGIApp, ASGIApp, contextlib.AbstractAsyncContextManager[None]]:
    """Build standalone supervisor & executor Streamable HTTP ASGI apps plus lifespan."""
    sup = build_core_supervisor_mcp(service, owner_label=owner_label, compact=compact)
    exe = build_core_executor_mcp(
        service,
        owner_label=owner_label,
        compact=compact,
        strict_tools=strict_executor_tools,
    )
    sup.streamable_http_app()
    exe.streamable_http_app()
    managers = (sup.session_manager, exe.session_manager)

    @contextlib.asynccontextmanager
    async def lifespan() -> AsyncIterator[None]:
        async with contextlib.AsyncExitStack() as stack:
            for mgr in managers:
                await stack.enter_async_context(mgr.run())
            yield

    return CoreMCPApp(managers[0]), CoreMCPApp(managers[1]), lifespan()


__all__ = [
    "CORE_SECURITY",
    "CREDENTIAL_USE_COMPACT_SCHEMA",
    "CliExecHandler",
    "CompactExecutorMCP",
    "CompactSupervisorMCP",
    "CoreMCPApp",
    "EXEC_CLI_TOOLS",
    "EXEC_CORE_ORDER",
    "EXEC_CORE_TOOLS",
    "PARAM_MAX_BYTES",
    "SUPERVISOR_CORE_PRIMITIVES",
    "SUPERVISOR_DISCOVERY_TOOL",
    "SUPERVISOR_RESIDENT_TOOLS",
    "build_core_executor_mcp",
    "build_core_mcp",
    "build_core_supervisor_mcp",
    "compact_schema",
    "tool_params_bytes",
]
