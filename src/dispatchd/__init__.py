"""dispatchd — Headless multi-agent background task control plane.

Uses PEP 562 lazy attribute resolution so lightweight consumers (e.g. limits,
models, protocols, or state stores) do not eagerly import FastAPI or FastMCP.
"""

from __future__ import annotations

import importlib
from typing import Any

__version__ = "0.1.0.dev0"

_EXPORTS: dict[str, tuple[str, str]] = {
    # approval & defaults
    "CoreExecutorRouter": (".defaults", "CoreExecutorRouter"),
    "DEFAULT_DENY_PATTERNS": (".approval", "DEFAULT_DENY_PATTERNS"),
    "DEFAULT_READONLY_BINS": (".approval", "DEFAULT_READONLY_BINS"),
    "DEFAULT_SAFE_GIT_SUBS": (".approval", "DEFAULT_SAFE_GIT_SUBS"),
    "DefaultApprovalPolicy": (".approval", "DefaultApprovalPolicy"),
    "FeishuWebhookSink": (".notify", "FeishuWebhookSink"),
    "NullCredentialProvider": (".defaults", "NullCredentialProvider"),
    "NullNotifySink": (".notify", "NullNotifySink"),
    "SlackWebhookSink": (".notify", "SlackWebhookSink"),
    "WebhookNotifySink": (".notify", "WebhookNotifySink"),
    "load_approval_policy": (".approval", "load_approval_policy"),
    # bus & common
    "CLOSED": (".bus", "CLOSED"),
    "DEFAULT_OWNER": (".common", "DEFAULT_OWNER"),
    "EventBus": (".bus", "EventBus"),
    "TaskError": (".common", "TaskError"),
    # executors
    "ExecutorConfig": (".executors", "ExecutorConfig"),
    "ExecutorRegistry": (".executors", "ExecutorRegistry"),
    # limits
    "MAX_ACTIVE_RANGE": (".limits", "MAX_ACTIVE_RANGE"),
    "MAX_SCHEDULED_DEFAULT": (".limits", "MAX_SCHEDULED_DEFAULT"),
    "MAX_SCHEDULED_RANGE": (".limits", "MAX_SCHEDULED_RANGE"),
    "QUESTION_TIMEOUT_DEFAULT": (".limits", "QUESTION_TIMEOUT_DEFAULT"),
    "QUESTION_TIMEOUT_RANGE": (".limits", "QUESTION_TIMEOUT_RANGE"),
    "REASONING_EFFORTS": (".limits", "REASONING_EFFORTS"),
    "RETRACT_WINDOW_DEFAULT": (".limits", "RETRACT_WINDOW_DEFAULT"),
    "RETRACT_WINDOW_RANGE": (".limits", "RETRACT_WINDOW_RANGE"),
    "default_core_data_dir": (".limits", "default_core_data_dir"),
    "sanitize_reasoning_effort": (".limits", "sanitize_reasoning_effort"),
    "valid_max_active": (".limits", "valid_max_active"),
    "valid_max_scheduled": (".limits", "valid_max_scheduled"),
    "valid_question_timeout": (".limits", "valid_question_timeout"),
    "valid_retract_window": (".limits", "valid_retract_window"),
    # models
    "ACTIVE": (".models", "ACTIVE"),
    "PAUSABLE": (".models", "PAUSABLE"),
    "RETRYABLE": (".models", "RETRYABLE"),
    "RUNNING": (".models", "RUNNING"),
    "STEERABLE": (".models", "STEERABLE"),
    "TERMINAL": (".models", "TERMINAL"),
    "Task": (".models", "Task"),
    # mcp
    "CliExecHandler": (".mcp", "CliExecHandler"),
    "CompactExecutorMCP": (".mcp", "CompactExecutorMCP"),
    "CompactSupervisorMCP": (".mcp", "CompactSupervisorMCP"),
    "CoreMCPApp": (".mcp", "CoreMCPApp"),
    "build_core_executor_mcp": (".mcp", "build_core_executor_mcp"),
    "build_core_mcp": (".mcp", "build_core_mcp"),
    "build_core_supervisor_mcp": (".mcp", "build_core_supervisor_mcp"),
    # protocols
    "ApprovalAction": (".protocols", "ApprovalAction"),
    "ApprovalDecision": (".protocols", "ApprovalDecision"),
    "ApprovalPolicy": (".protocols", "ApprovalPolicy"),
    "CoreSettings": (".protocols", "CoreSettings"),
    "CredentialProvider": (".protocols", "CredentialProvider"),
    "ExecutorAdapter": (".protocols", "ExecutorAdapter"),
    "ExecutorAdapterFactory": (".protocols", "ExecutorAdapterFactory"),
    "ExecutorLaunchSpec": (".protocols", "ExecutorLaunchSpec"),
    "ExecutorRouter": (".protocols", "ExecutorRouter"),
    "NotifySink": (".protocols", "NotifySink"),
    "PrefsCodec": (".protocols", "PrefsCodec"),
    "SessionExecutorAdapter": (".protocols", "SessionExecutorAdapter"),
    "StateStore": (".protocols", "StateStore"),
    # queue & selfrestart
    "LivenessWatchdog": (".selfrestart", "LivenessWatchdog"),
    "SelfRestart": (".selfrestart", "SelfRestart"),
    "ShutdownWatchdog": (".selfrestart", "ShutdownWatchdog"),
    "TaskQueue": (".queue", "TaskQueue"),
    # router
    "CORE_ERROR_STATUS": (".router", "CORE_ERROR_STATUS"),
    "CORE_KEEPALIVE_SECONDS": (".router", "CORE_KEEPALIVE_SECONDS"),
    "CORE_OPEN_PATHS": (".router", "CORE_OPEN_PATHS"),
    "CoreBearerAuth": (".router", "CoreBearerAuth"),
    "CoreRouterHooks": (".router", "CoreRouterHooks"),
    "bad_request": (".router", "bad_request"),
    "create_core_app": (".router", "create_core_app"),
    "create_core_router": (".router", "create_core_router"),
    "error_response": (".router", "error_response"),
    "format_sse": (".router", "format_sse"),
    "parse_opt_gate_version": (".router", "parse_opt_gate_version"),
    "read_json_body": (".router", "read_json_body"),
    # service
    "CoreTaskService": (".service", "CoreTaskService"),
    # state_store
    "CORE_SCHEMA_VERSION": (".state_store", "CORE_SCHEMA_VERSION"),
    "CORE_TASKS_COLUMNS": (".state_store", "CORE_TASKS_COLUMNS"),
    "CoreJsonStateStore": (".state_store", "CoreJsonStateStore"),
    "CoreSqliteStateStore": (".state_store", "CoreSqliteStateStore"),
    "CoreTaskExists": (".state_store", "CoreTaskExists"),
    # adapters
    "AcpGuardrailConfig": (".adapters", "AcpGuardrailConfig"),
    "AcpProfile": (".adapters", "AcpProfile"),
    "AcpRunner": (".adapters", "AcpRunner"),
    "ClaudeCodeAdapter": (".adapters", "ClaudeCodeAdapter"),
    "ClaudeCodeConfig": (".adapters", "ClaudeCodeConfig"),
    "CodexAppServerAdapter": (".adapters", "CodexAppServerAdapter"),
    "CodexConfig": (".adapters", "CodexConfig"),
    "HttpAgentAdapter": (".adapters", "HttpAgentAdapter"),
    "HttpAgentConfig": (".adapters", "HttpAgentConfig"),
}

__all__ = sorted([*list(_EXPORTS), "__version__"])


def __getattr__(name: str) -> Any:
    spec = _EXPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = spec
    mod = importlib.import_module(mod_name, __name__)
    val = getattr(mod, attr_name)
    globals()[name] = val
    return val
