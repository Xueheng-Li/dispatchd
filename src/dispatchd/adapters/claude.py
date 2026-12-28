"""Generic Claude Code Agent SDK adapter implementing ``ExecutorAdapter``."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .._platform import atomic_write_private_text, resolve_executable
from ..protocols import ApprovalDecision, ApprovalPolicy
from .acp import _kill_pid

logger = logging.getLogger("dispatchd.adapters.claude")

MAX_BUFFER_SIZE = 256 * 1024 * 1024
DEFAULT_DISALLOWED_TOOLS: tuple[str, ...] = (
    "EnterPlanMode",
    "ExitPlanMode",
    "CronCreate",
    "CronDelete",
    "RemoteTrigger",
    "PushNotification",
    "ScheduleWakeup",
)
EFFORT_MAP: dict[str, str] = {
    "none": "low",
    "minimal": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "high",
    "ultra": "high",
    "persistent": "high",
}


@dataclass(frozen=True)
class ClaudeCodeConfig:
    """Configuration for launching Claude Code via ``claude-agent-sdk``."""

    binary: str | None = None
    default_model: str | None = None
    permission_mode: str = "auto"
    disallowed_tools: tuple[str, ...] = DEFAULT_DISALLOWED_TOOLS
    setting_sources: tuple[str, ...] = ("project",)
    extra_env: dict[str, str] = field(default_factory=dict)

    def resolved_binary(self) -> str | None:
        raw = (self.binary or "").strip() or os.environ.get("DISPATCHD_CLAUDE_BIN", "").strip()
        if raw:
            return resolve_executable(raw)
        return None


def write_mcp_config(path: Path, server_name: str, url: str, key: str = "") -> str:
    """Atomically write a 0600 MCP config JSON file, refusing symlinks."""
    if path.is_symlink():
        raise ValueError(f"refusing to write MCP config to symlink: {path}")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    cfg = {"mcpServers": {server_name: {"type": "http", "url": url, "headers": headers}}}
    atomic_write_private_text(path, json.dumps(cfg), prefix=".mcp.", chmod_parent=True)
    return str(path)


class ClaudeCodeAdapter:
    """Headless Claude Code SDK session implementing ``ExecutorAdapter``."""

    kind = "claude_code"

    def __init__(
        self,
        *,
        cwd: str,
        session_id: str | None = None,
        resume: bool = False,
        model: str | None = None,
        effort: str | None = None,
        system_append: str = "",
        mcp_config: str | Mapping[str, Any] | None = None,
        approval_policy: ApprovalPolicy | None = None,
        can_use_tool: Callable[..., Awaitable[Any]] | None = None,
        pre_tool_use: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        config: ClaudeCodeConfig | None = None,
        add_dirs: list[str] | None = None,
        stderr_path: Path | None = None,
        cli_auth_file: str | None = None,
        cli_task_id: str | None = None,
        task: Any = None,
    ) -> None:
        self.config = config or ClaudeCodeConfig()
        self.cwd = str(Path(cwd).expanduser())
        self.session_id = session_id or ""
        self._want_resume = bool(resume and session_id)
        cfg_model = (self.config.default_model or "").strip() or None
        self.model = (model or "").strip() or cfg_model
        self.effort = EFFORT_MAP.get(str(effort or "").strip().lower())
        self.system_append = system_append
        self.mcp_config = mcp_config
        self._approval_policy = approval_policy
        self._can_use_tool = can_use_tool
        self._pre_tool_use = pre_tool_use
        self.add_dirs = list(add_dirs or [])
        self.stderr_path = stderr_path
        self.cli_auth_file = cli_auth_file
        self.cli_task_id = cli_task_id
        self._task = task

        self.permission_mode = self.config.permission_mode
        self.client: Any = None
        self.closed = asyncio.Event()
        self.resumed = self._want_resume
        self._stderr_bytes = 0
        self.last_io_at = 0.0
        self.stdout_bytes = 0
        self.io_events = 0

    @property
    def pid(self) -> int | None:
        proc = getattr(getattr(self.client, "_transport", None), "_process", None)
        return getattr(proc, "pid", None)

    @property
    def alive(self) -> bool:
        return self.client is not None and not self.closed.is_set()

    def _stderr(self, line: str) -> None:
        if self.stderr_path is None or self._stderr_bytes > 1_000_000:
            return
        with contextlib.suppress(OSError):
            self.stderr_path.parent.mkdir(parents=True, exist_ok=True)
            with self.stderr_path.open("a", encoding="utf-8") as fh:
                fh.write(line.rstrip("\n")[:2000] + "\n")
            self._stderr_bytes += len(line)

    async def _default_can_use_tool(self, tool_name: str, tool_input: dict[str, Any], ctx: Any) -> Any:
        del ctx
        from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

        if self._approval_policy is None:
            return PermissionResultAllow(updated_input=tool_input)
        if tool_name == "Bash":
            dec = self._approval_policy.decide_command(
                self._task,
                str(tool_input.get("command") or ""),
                mode=self.permission_mode,
                workdir=self.cwd,
                cwd=tool_input.get("cwd"),
                metadata=tool_input,
            )
        elif tool_name in ("Write", "Edit", "MultiEdit"):
            dec = self._approval_policy.decide_write(
                self._task,
                str(tool_input.get("file_path") or ""),
                mode=self.permission_mode,
                workdir=self.cwd,
                metadata=tool_input,
            )
        elif tool_name in ("Read", "Glob", "Grep", "LS", "WebFetch", "WebSearch"):
            dec = ApprovalDecision("allow", "read-only tool", tier="readonly")
        elif self.permission_mode == "plan":
            dec = ApprovalDecision("deny", f"tool {tool_name} denied in plan mode", tier="mode")
        else:
            dec = ApprovalDecision("allow", "non-mutating tool", tier="default")
        if dec.action == "allow":
            return PermissionResultAllow(updated_input=tool_input)
        return PermissionResultDeny(message=dec.reason)

    def build_options(self) -> Any:
        try:
            from claude_agent_sdk import ClaudeAgentOptions, HookMatcher
        except ImportError as exc:
            raise RuntimeError(
                "claude-agent-sdk is not installed; install with `pip install 'dispatchd[claude]'`"
            ) from exc

        hooks = (
            {"PreToolUse": [HookMatcher(matcher=None, hooks=[self._pre_tool_use])]}
            if self._pre_tool_use is not None
            else None
        )
        scrubbed_env = {
            k: ""
            for k in os.environ
            if k.startswith(("DISPATCHD_SERVER_", "DISPATCHD_WEBHOOK_"))
            or k in ("DISPATCHD_ENV_FILE", "HTTP_AGENT_API_KEY")
        }
        env = {
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
            "DISPATCHD_SERVER_KEY": "",
            "DISPATCHD_WEBHOOK_SECRET": "",
            "DISPATCHD_WEBHOOK_URL": "",
            "DISPATCHD_ENV_FILE": "",
            "HTTP_AGENT_API_KEY": "",
            **scrubbed_env,
            **self.config.extra_env,
        }
        if self.cli_auth_file:
            env["DISPATCHD_CLI_AUTH_FILE"] = self.cli_auth_file
        if self.cli_task_id:
            env["DISPATCHD_CLI_TASK_ID"] = self.cli_task_id

        kwargs: dict[str, Any] = {
            "cwd": self.cwd,
            "model": self.model or None,
            "effort": self.effort,
            "permission_mode": self.permission_mode,
            "can_use_tool": self._can_use_tool or self._default_can_use_tool,
            "disallowed_tools": list(self.config.disallowed_tools),
            "mcp_servers": self.mcp_config or {},
            "strict_mcp_config": bool(self.mcp_config),
            "setting_sources": list(self.config.setting_sources),
            "add_dirs": list(self.add_dirs),
            "forward_subagent_text": True,
            "env": env,
            "max_buffer_size": MAX_BUFFER_SIZE,
            "stderr": self._stderr,
        }
        cli_path = self.config.resolved_binary()
        if cli_path is not None:
            kwargs["cli_path"] = cli_path
        if hooks is not None:
            kwargs["hooks"] = hooks
        if self.system_append:
            kwargs["system_prompt"] = {"type": "preset", "preset": "claude_code", "append": self.system_append}
        if self._want_resume and self.session_id:
            kwargs["resume"] = self.session_id
        elif self.session_id:
            kwargs["session_id"] = self.session_id
        return ClaudeAgentOptions(**kwargs)

    async def connect(self) -> Any:
        try:
            from claude_agent_sdk import ClaudeSDKClient
        except ImportError as exc:
            raise RuntimeError(
                "claude-agent-sdk is not installed; install with `pip install 'dispatchd[claude]'`"
            ) from exc
        opts = self.build_options()
        self.client = ClaudeSDKClient(opts)
        await self.client.connect()
        return await self.client.get_server_info()

    async def send(self, text: str) -> None:
        if self.client is None:
            raise RuntimeError("ClaudeCodeAdapter is not connected")
        await self.client.query(text)

    async def steer(self, text: str) -> None:
        await self.send(text)

    async def set_model(self, model: str | None) -> None:
        cleaned = (model or "").strip()
        if cleaned and self.client is not None:
            await self.client.set_model(cleaned)
            self.model = cleaned

    async def set_permission_mode(self, mode: str) -> None:
        self.permission_mode = str(mode or "default")
        if self.client is not None and getattr(self.client, "_query", None) is not None:
            await self.client.set_permission_mode(self.permission_mode)

    async def interrupt(self) -> None:
        if self.client is not None:
            await self.client.interrupt()

    async def raw_events(self) -> AsyncIterator[dict[str, Any]]:
        query = getattr(self.client, "_query", None)
        if query is None:
            return
        async for data in query.receive_messages():
            if isinstance(data, dict):
                self.last_io_at = time.time()
                self.io_events += 1
                self.stdout_bytes += max(1, len(str(data)))
                yield data

    async def close(self, *, interrupt: bool = False) -> None:
        if self.closed.is_set():
            return
        pid = self.pid
        try:
            if interrupt and self.client is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self.client.interrupt(), 5.0)
            if self.client is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self.client.disconnect(), 10.0)
        finally:
            if pid:
                await _kill_pid(pid)
            self.closed.set()
