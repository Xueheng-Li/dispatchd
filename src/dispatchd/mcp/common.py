"""Shared FastMCP helpers and <512 B schema compaction for dispatchd."""

from __future__ import annotations

import json
from typing import Any

from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations
from starlette.types import Receive, Scope, Send

from ..common import TaskError

PARAM_MAX_BYTES = 512
CORE_SECURITY = TransportSecuritySettings(enable_dns_rebinding_protection=False)
RO_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)


def ok_result(data: Any) -> CallToolResult:
    text = json.dumps(data, ensure_ascii=False, default=str)
    return CallToolResult(content=[TextContent(type="text", text=text)], isError=False)


def err_result(
    code: str,
    message: str,
    *,
    candidates: list[dict[str, Any]] | None = None,
) -> CallToolResult:
    payload: dict[str, Any] = {"error": {"code": code, "message": message}}
    if candidates:
        payload["error"]["candidates"] = candidates
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
        isError=True,
    )


async def run_tool(coro: Any) -> CallToolResult:
    try:
        res = await coro if hasattr(coro, "__await__") else coro
        return ok_result(res)
    except TaskError as exc:
        return err_result(exc.code, exc.message, candidates=exc.candidates)
    except Exception as exc:  # noqa: BLE001
        return err_result("internal_error", str(exc))


def compact_schema(value: Any, *, drop_enum: bool = True) -> Any:
    """Strip JSON Schema boilerplate so resident MCP tool schemas stay under 512 B."""
    if isinstance(value, list):
        return [compact_schema(item, drop_enum=drop_enum) for item in value]
    if not isinstance(value, dict):
        return value
    alternatives = value.get("anyOf", [])
    if len(alternatives) == 2 and {"type": "null"} in alternatives:
        non_null = next(item for item in alternatives if item != {"type": "null"})
        return compact_schema(non_null, drop_enum=drop_enum)
    drop = {"title", "description", "default", "minimum", "maximum", "additionalProperties"}
    if drop_enum:
        drop.add("enum")
    out: dict[str, Any] = {}
    for key, item in value.items():
        if key == "properties" and isinstance(item, dict):
            out[key] = {name: compact_schema(schema, drop_enum=drop_enum) for name, schema in item.items()}
        elif key not in drop:
            out[key] = compact_schema(item, drop_enum=drop_enum)
    if out.get("type") == "array":
        items = out.get("items")
        if not isinstance(items, dict) or not items:
            out["items"] = {"type": "string"}
        elif "type" not in items and "anyOf" not in items and "oneOf" not in items and "$ref" not in items:
            out["items"] = {**items, "type": "string"}
    return out


def tool_params_bytes(tool: Tool) -> int:
    """Measure UTF-8 byte length of a tool's compact JSON Schema."""
    return len(json.dumps(tool.inputSchema or {}, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


class CoreMCPApp:
    """Thin ASGI wrapper routing HTTP requests to a FastMCP StreamableHTTPSessionManager."""

    def __init__(self, manager: StreamableHTTPSessionManager) -> None:
        self.manager = manager

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        await self.manager.handle_request(scope, receive, send)
