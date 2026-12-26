"""Built-in ExecutorAdapter implementations for dispatchd."""

from __future__ import annotations

from .acp import (
    PROXY_ENV_VAR,
    AcpGuardrailConfig,
    AcpProfile,
    AcpRunner,
    apply_optional_proxy_env,
    normalize_tool_call,
    resolve_proxy_url,
)
from .claude import ClaudeCodeAdapter, ClaudeCodeConfig, write_mcp_config
from .codex import CodexAppServerAdapter, CodexConfig, strip_shell, turn_policy
from .http_agent import HttpAgentAdapter, HttpAgentConfig, HttpAgentError, parse_sse_lines

__all__ = [
    "AcpGuardrailConfig",
    "AcpProfile",
    "AcpRunner",
    "ClaudeCodeAdapter",
    "ClaudeCodeConfig",
    "CodexAppServerAdapter",
    "CodexConfig",
    "HttpAgentAdapter",
    "HttpAgentConfig",
    "HttpAgentError",
    "PROXY_ENV_VAR",
    "apply_optional_proxy_env",
    "normalize_tool_call",
    "parse_sse_lines",
    "resolve_proxy_url",
    "strip_shell",
    "turn_policy",
    "write_mcp_config",
]
