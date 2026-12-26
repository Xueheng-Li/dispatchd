"""Main daemon and control CLI for ``dispatchd``."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import secrets
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import yaml

from ..adapters import (
    AcpProfile,
    AcpRunner,
    ClaudeCodeAdapter,
    CodexAppServerAdapter,
    HttpAgentAdapter,
    HttpAgentConfig,
)
from ..approval import DefaultApprovalPolicy, load_approval_policy
from ..limits import default_core_data_dir
from ..notify import FeishuWebhookSink, NullNotifySink, SlackWebhookSink, WebhookNotifySink
from ..protocols import ApprovalDecision, CoreSettings
from ..router import create_core_app
from ..selfrestart import EXIT_CODE as RESTART_EXIT_CODE, SelfRestart
from ..service import CoreTaskService


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so daemon Bearer keys cannot be forwarded off-host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"refusing HTTP redirect ({code}) to prevent bearer token leakage",
            headers,
            fp,
        )


def _make_can_use_tool(service: CoreTaskService, task: Any):
    """Build an async tool approval bridge escalating ``ask`` decisions to CoreTaskService."""

    async def _can_use_tool(tool_name: str, tool_input: dict[str, Any], ctx: Any = None) -> ApprovalDecision:
        del ctx
        mode = str((task.native or {}).get("permission_mode") or "default")
        if tool_name == "Bash":
            return await service.evaluate_command_approval(
                task,
                str(tool_input.get("command") or ""),
                mode=mode,
                cwd=tool_input.get("cwd"),
                metadata=tool_input,
            )
        if tool_name in ("Write", "Edit", "MultiEdit"):
            return await service.evaluate_write_approval(
                task,
                str(tool_input.get("file_path") or ""),
                mode=mode,
                metadata=tool_input,
            )
        if tool_name in ("Read", "Glob", "Grep", "LS", "WebFetch", "WebSearch"):
            return ApprovalDecision("allow", "read-only tool", tier="readonly")
        if mode == "plan":
            return ApprovalDecision("deny", f"tool {tool_name} denied in plan mode", tier="mode")
        return await service.evaluate_command_approval(
            task,
            f"{tool_name} {json.dumps(tool_input, ensure_ascii=False)[:200]}",
            mode=mode,
            metadata=tool_input,
        )

    return _can_use_tool


def _make_claude_can_use_tool(service: CoreTaskService, task: Any):
    bridge = _make_can_use_tool(service, task)

    async def _cb(tool_name: str, tool_input: dict[str, Any], ctx: Any = None) -> Any:
        from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

        dec = await bridge(tool_name, tool_input, ctx)
        if dec.action == "allow":
            return PermissionResultAllow(updated_input=tool_input)
        return PermissionResultDeny(message=dec.reason)

    return _cb


def _build_adapters(cfg: dict[str, Any], service: CoreTaskService) -> dict[str, Any]:
    adapters: dict[str, Any] = {}
    acp_cfg = cfg.get("acp") if isinstance(cfg.get("acp"), dict) else {}
    for preset_name in ("gemini", "opencode", "claude-agent-acp", "codex-acp"):
        def _make_acp(pname: str):
            def _factory(task: Any, **_kw: Any) -> AcpRunner:
                profile = AcpProfile.preset(pname)
                _, auth_path = service.issue_cli_token(task.task_id)
                return AcpRunner(
                    cwd=task.workdir or str(service.store.task_dir(task.task_id)),
                    profile=profile,
                    model=task.model,
                    approval_policy=service.approval_policy,
                    can_use_tool=_make_can_use_tool(service, task),
                    cli_auth_file=str(auth_path),
                    cli_task_id=task.task_id,
                    task=task,
                )
            return _factory

        adapters[preset_name] = _make_acp(preset_name)
    default_acp = str(acp_cfg.get("default_preset") or "gemini")
    adapters["acp"] = adapters.get(default_acp, adapters["gemini"])

    def _claude_factory(task: Any, **_kw: Any) -> ClaudeCodeAdapter:
        _, auth_path = service.issue_cli_token(task.task_id)
        return ClaudeCodeAdapter(
            cwd=task.workdir or str(service.store.task_dir(task.task_id)),
            model=task.model,
            effort=task.reasoning_effort,
            approval_policy=service.approval_policy,
            can_use_tool=_make_claude_can_use_tool(service, task),
            cli_auth_file=str(auth_path),
            cli_task_id=task.task_id,
            task=task,
        )

    def _codex_factory(task: Any, **_kw: Any) -> CodexAppServerAdapter:
        _, auth_path = service.issue_cli_token(task.task_id)
        return CodexAppServerAdapter(
            cwd=task.workdir or str(service.store.task_dir(task.task_id)),
            model=task.model,
            effort=task.reasoning_effort,
            approval_policy=service.approval_policy,
            can_use_tool=_make_can_use_tool(service, task),
            cli_auth_file=str(auth_path),
            cli_task_id=task.task_id,
            task=task,
        )

    adapters["claude_code"] = _claude_factory
    adapters["codex"] = _codex_factory

    http_cfg = cfg.get("http_agent") if isinstance(cfg.get("http_agent"), dict) else None
    if http_cfg and http_cfg.get("base_url"):
        hc = HttpAgentConfig(
            base_url=str(http_cfg["base_url"]),
            api_key=os.environ.get(str(http_cfg.get("api_key_env") or ""), str(http_cfg.get("api_key") or "")),
            default_model=http_cfg.get("default_model"),
        )
        adapters["http"] = lambda task, **_kw: HttpAgentAdapter(
            config=hc,
            title=task.title,
            model=task.model,
            workdir=task.workdir,
            approval_policy=service.approval_policy,
            task=task,
        )
    return adapters


def _build_notify_sink(cfg: dict[str, Any], *, bus: Any = None) -> Any:
    notify = cfg.get("notify") if isinstance(cfg.get("notify"), dict) else {}
    kind = str(notify.get("kind") or "null").strip().lower()
    url = str(notify.get("webhook_url") or os.environ.get("DISPATCHD_WEBHOOK_URL") or "").strip()
    secret = str(notify.get("secret") or os.environ.get("DISPATCHD_WEBHOOK_SECRET") or "")
    if kind == "slack" and url:
        return SlackWebhookSink(url, secret=secret, bus=bus)
    if kind == "feishu" and url:
        return FeishuWebhookSink(url, secret=secret, bus=bus)
    if url:
        return WebhookNotifySink(url, secret=secret, bus=bus)
    return NullNotifySink(bus=bus)


def _load_config(path: str | None) -> dict[str, Any]:
    if not path:
        return {}
    p = Path(path).expanduser()
    if not p.is_file():
        return {}
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    return dict(raw) if isinstance(raw, dict) else {}


def _resolve_policy_source(policy_src: Any, config_path: str | None) -> Any:
    if isinstance(policy_src, (str, Path)):
        p = Path(policy_src).expanduser()
        if not p.is_absolute() and config_path:
            p = Path(config_path).expanduser().resolve().parent / p
        return p
    return policy_src


def build_serve_runtime(ns: argparse.Namespace) -> tuple[Any, CoreTaskService, SelfRestart, str, int]:
    """Build the configured FastAPI app, CoreTaskService, SelfRestart, host, and port."""
    cfg = _load_config(ns.config)
    host = str(ns.host if ns.host is not None else (cfg.get("host") or "127.0.0.1"))
    port = int(ns.port if ns.port is not None else (cfg.get("port") or 8420))
    data_dir = Path(ns.data_dir or cfg.get("data_dir") or default_core_data_dir()).expanduser()
    key = ns.server_key or os.environ.get("DISPATCHD_SERVER_KEY") or str(cfg.get("server_key") or "")
    if not key and not ns.no_auth:
        key = secrets.token_urlsafe(24)
        print(f"Generated ephemeral DISPATCHD_SERVER_KEY (set env var for persistence): {key}", file=sys.stderr)
    raw_roots = cfg.get("work_roots")
    work_roots = tuple(Path(r).expanduser() for r in raw_roots) if isinstance(raw_roots, list) else ()
    settings = CoreSettings(
        data_dir=data_dir,
        work_roots=work_roots,
        max_active=int(cfg.get("max_active") or 3),
        max_scheduled=int(cfg.get("max_scheduled") or 2),
        server_key=key,
        port=port,
        default_executor=str(cfg.get("default_executor") or "acp"),
        owner_label=str(cfg.get("owner_label") or "owner"),
    )
    policy_src = cfg.get("approval_policy_file") or cfg.get("approval_policy")
    policy = load_approval_policy(_resolve_policy_source(policy_src, ns.config)) if policy_src else DefaultApprovalPolicy()
    sink = _build_notify_sink(cfg)
    svc = CoreTaskService(settings, approval_policy=policy, notify_sink=sink)
    for name, factory in _build_adapters(cfg, svc).items():
        svc.register_executor_adapter(name, factory)
    sr = SelfRestart(
        {"default": svc},
        path=data_dir / "restart-request",
        port=port,
    )
    sr.prepare_startup()
    app = create_core_app(svc, authenticate=not ns.no_auth, server_key=key, with_mcp=True, with_cli=True)
    return app, svc, sr, host, port


def _cmd_serve(ns: argparse.Namespace) -> int:
    import uvicorn

    app, _svc, sr, host, port = build_serve_runtime(ns)

    async def _run_server() -> int:
        config = uvicorn.Config(app, host=host, port=port, log_level=ns.log_level)
        server = uvicorn.Server(config)
        watch_task = asyncio.create_task(sr.watch(), name="dispatchd-selfrestart")
        try:
            await server.serve()
        finally:
            watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await watch_task
        return RESTART_EXIT_CODE if sr.exiting else 0

    return asyncio.run(_run_server())


def _cmd_init_config(ns: argparse.Namespace) -> int:
    dest = Path(ns.dir).expanduser()
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    cfg_path = dest / "dispatchd.yaml"
    pol_path = dest / "approval_policy.yaml"
    if not cfg_path.exists() or ns.force:
        cfg_path.write_text(
            "host: 127.0.0.1\n"
            "port: 8420\n"
            "max_active: 3\n"
            "max_scheduled: 2\n"
            "default_executor: acp\n"
            "owner_label: owner\n"
            "acp:\n"
            "  default_preset: gemini\n"
            "approval_policy_file: approval_policy.yaml\n",
            encoding="utf-8",
        )
    if not pol_path.exists() or ns.force:
        pol_path.write_text(
            "allow_write_in_workdir: true\n"
            "readonly_bins:\n"
            "  - ls\n"
            "  - cat\n"
            "  - rg\n"
            "  - grep\n"
            "  - head\n"
            "  - tail\n",
            encoding="utf-8",
        )
    print(json.dumps({"ok": True, "config": str(cfg_path), "approval_policy": str(pol_path)}, indent=2))
    return 0


def _api_call(ns: argparse.Namespace, method: str, path: str, body: dict[str, Any] | None = None) -> int:
    base = str(ns.url or os.environ.get("DISPATCHD_URL") or "http://127.0.0.1:8420").rstrip("/")
    key = str(ns.server_key or os.environ.get("DISPATCHD_SERVER_KEY") or "")
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    try:
        with opener.open(req, timeout=30.0) as resp:
            print(resp.read().decode("utf-8", errors="replace"))
            return 0
    except urllib.error.HTTPError as exc:
        print(exc.read().decode("utf-8", errors="replace"), file=sys.stderr)
        return 1
    except urllib.error.URLError as exc:
        print(json.dumps({"ok": False, "error": str(exc.reason)}), file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dispatchd", description="Headless multi-agent task control plane.")
    p.add_argument("--url", default=None, help="Daemon URL (default http://127.0.0.1:8420)")
    p.add_argument("--server-key", default=None, help="Bearer token (default DISPATCHD_SERVER_KEY)")
    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("serve", help="Run the dispatchd HTTP/SSE/MCP daemon")
    ps.add_argument("--host", default=None, help="Bind host (overrides YAML host, default 127.0.0.1)")
    ps.add_argument("--port", type=int, default=None, help="Bind port (overrides YAML port, default 8420)")
    ps.add_argument("--config", default=None, help="Path to dispatchd.yaml")
    ps.add_argument("--data-dir", default=None)
    ps.add_argument("--no-auth", action="store_true")
    ps.add_argument("--log-level", default="info")

    pi = sub.add_parser("init-config", help="Write starter configuration files")
    pi.add_argument("--dir", default=str(Path.home() / ".config" / "dispatchd"))
    pi.add_argument("--force", action="store_true")

    sub.add_parser("health", help="Check daemon /health")
    sub.add_parser("list", help="List tasks")

    pd = sub.add_parser("dispatch", help="Schedule a new task")
    pd.add_argument("--title", required=True)
    pd.add_argument("--brief", required=True)
    pd.add_argument("--workdir", default=None)
    pd.add_argument("--executor", default=None)
    pd.add_argument("--model", default=None)

    pst = sub.add_parser("status", help="Show detail for one task")
    pst.add_argument("ref")

    pc = sub.add_parser("cancel", help="Cancel a task")
    pc.add_argument("ref")

    pa = sub.add_parser("approval", help="Answer a pending approval gate")
    pa.add_argument("ref")
    pa.add_argument("choice", choices=("once", "deny"))
    pa.add_argument("--approval-id", default=None)
    pa.add_argument("--version", type=int, default=None)

    return p


def main(argv: list[str] | None = None) -> int:
    ns = build_parser().parse_args(argv)
    if ns.cmd == "serve":
        return _cmd_serve(ns)
    if ns.cmd == "init-config":
        return _cmd_init_config(ns)
    if ns.cmd == "health":
        return _api_call(ns, "GET", "/health")
    if ns.cmd == "list":
        return _api_call(ns, "GET", "/v1/tasks")
    if ns.cmd == "dispatch":
        return _api_call(
            ns,
            "POST",
            "/v1/tasks",
            {
                "title": ns.title,
                "brief": ns.brief,
                "workdir": ns.workdir,
                "executor": ns.executor,
                "model": ns.model,
            },
        )
    if ns.cmd == "status":
        return _api_call(ns, "GET", f"/v1/tasks/{ns.ref}")
    if ns.cmd == "cancel":
        return _api_call(ns, "POST", f"/v1/tasks/{ns.ref}/cancel", {})
    if ns.cmd == "approval":
        return _api_call(
            ns,
            "POST",
            f"/v1/tasks/{ns.ref}/approval",
            {"choice": ns.choice, "approval_id": ns.approval_id, "gate_version": ns.version},
        )
    return 2


if __name__ == "__main__":
    sys.exit(main())
