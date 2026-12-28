"""Main daemon and control CLI for ``dispatchd``."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import yaml

from .. import __version__
from .._platform import (
    check_private_file_permissions,
    configure_stdio_utf8,
    default_core_config_dir,
    ensure_private_dir,
    is_windows,
)
from ..adapters import (
    AcpProfile,
    AcpRunner,
    ClaudeCodeAdapter,
    CodexAppServerAdapter,
    HttpAgentAdapter,
    HttpAgentConfig,
)
from ..approval import DefaultApprovalPolicy, load_approval_policy
from ..limits import default_core_data_dir, valid_max_active, valid_max_scheduled
from ..notify import FeishuWebhookSink, NullNotifySink, SlackWebhookSink, WebhookNotifySink
from ..protocols import ApprovalDecision, CoreSettings
from ..router import create_core_app
from ..selfrestart import EXIT_CODE as RESTART_EXIT_CODE, SelfRestart, ShutdownWatchdog
from ..service import CoreTaskService

_BUILTIN_ACP_PRESETS: tuple[str, ...] = ("gemini", "opencode", "codebuddy", "claude-agent-acp", "codex-acp")
_RESERVED_ADAPTER_NAMES: frozenset[str] = frozenset({"acp", "claude_code", "codex", "http", *_BUILTIN_ACP_PRESETS})
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CONTROL_CHARS_RE = re.compile(r"[\r\n\x00]")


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


def load_env_file(path: str | Path, *, environ: dict[str, str] | None = None) -> dict[str, str]:
    """Safely parse a private KEY=VALUE env file without executing shell code."""
    p = Path(path).expanduser()
    if p.is_symlink():
        raise ValueError(f"refusing symlink env file: {p}")
    if not p.is_file():
        return {}
    check_private_file_permissions(p, label="env file")
    target = os.environ if environ is None else environ
    loaded: dict[str, str] = {}
    for lineno, raw in enumerate(p.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            raise ValueError(f"{p}:{lineno}: expected KEY=VALUE assignment")
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not _ENV_KEY_RE.match(key):
            raise ValueError(f"{p}:{lineno}: invalid environment variable name {key!r}")
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        loaded[key] = val
        target.setdefault(key, val)
    return loaded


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


def _make_acp_factory(service: CoreTaskService, profile: AcpProfile):
    def _factory(task: Any, **_kw: Any) -> AcpRunner:
        _, auth_path = service.issue_cli_token(task.task_id)
        tdir = service.store.task_dir(task.task_id)
        log_path = (
            tdir / "acp.log"
            if (profile.log_file_flag or profile.guardrails.verify_model_log_pattern)
            else None
        )
        return AcpRunner(
            cwd=task.workdir or str(tdir),
            profile=profile,
            model=task.model,
            approval_policy=service.approval_policy,
            can_use_tool=_make_can_use_tool(service, task),
            stderr_path=tdir / "acp.stderr.log",
            log_path=log_path,
            cli_auth_file=str(auth_path),
            cli_task_id=task.task_id,
            task=task,
        )

    return _factory


def _load_acp_profile(spec: Any, config_path: str | None, *, name_hint: str) -> AcpProfile:
    if isinstance(spec, (str, Path)):
        p = Path(spec).expanduser()
        if not p.is_absolute() and config_path:
            p = Path(config_path).expanduser().resolve().parent / p
        if not p.is_file():
            raise FileNotFoundError(f"ACP profile {name_hint!r} YAML file not found: {p}")
        return AcpProfile.from_yaml_file(p)
    if isinstance(spec, dict):
        return AcpProfile.from_mapping(spec, name_hint=name_hint)
    raise ValueError(f"acp.profiles[{name_hint!r}] must be a YAML file path or mapping")


def _build_adapters(
    cfg: dict[str, Any],
    service: CoreTaskService,
    *,
    config_path: str | None = None,
) -> dict[str, Any]:
    adapters: dict[str, Any] = {}
    raw_acp = cfg.get("acp")
    if raw_acp is not None and not isinstance(raw_acp, dict):
        raise ValueError("config field 'acp' must be a mapping")
    acp_cfg = raw_acp if isinstance(raw_acp, dict) else {}

    for preset_name in _BUILTIN_ACP_PRESETS:
        adapters[preset_name] = _make_acp_factory(service, AcpProfile.preset(preset_name))

    custom_profiles = acp_cfg.get("profiles")
    if custom_profiles is not None:
        if not isinstance(custom_profiles, dict):
            raise ValueError("config field 'acp.profiles' must be a mapping")
        for pname, spec in custom_profiles.items():
            key = str(pname or "").strip()
            if not key:
                raise ValueError("acp.profiles keys must be non-empty strings")
            if key in _RESERVED_ADAPTER_NAMES:
                raise ValueError(f"acp.profiles key {key!r} collides with a built-in adapter name")
            prof = _load_acp_profile(spec, config_path, name_hint=key)
            adapters[key] = _make_acp_factory(service, prof)

    default_acp_raw = acp_cfg.get("default_profile") or acp_cfg.get("default_preset")
    if default_acp_raw is not None:
        default_acp = str(default_acp_raw).strip()
        if default_acp not in adapters:
            raise ValueError(
                f"unknown acp default profile {default_acp!r}; available: {', '.join(sorted(adapters))}"
            )
    else:
        default_acp = "gemini"
    adapters["acp"] = adapters[default_acp]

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
    raw_kind = notify.get("kind")
    kind = "null" if raw_kind is None else str(raw_kind).strip().lower()
    if kind in ("null", "none", "off", "disabled"):
        return NullNotifySink(bus=bus)
    url = str(notify.get("webhook_url") or os.environ.get("DISPATCHD_WEBHOOK_URL") or "").strip()
    secret = str(notify.get("secret") or os.environ.get("DISPATCHD_WEBHOOK_SECRET") or "")
    if kind == "slack" and url:
        return SlackWebhookSink(url, secret=secret, bus=bus)
    if kind == "feishu" and url:
        return FeishuWebhookSink(url, secret=secret, bus=bus)
    if kind == "webhook" and url:
        return WebhookNotifySink(url, secret=secret, bus=bus)
    if kind not in ("slack", "feishu", "webhook"):
        raise ValueError(f"unsupported notify.kind {raw_kind!r}; expected null, webhook, slack, or feishu")
    return NullNotifySink(bus=bus)


def _load_config(path: str | None) -> dict[str, Any]:
    if not path:
        return {}
    p = Path(path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"config file not found: {p}")
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"invalid config YAML ({p}): root document must be a mapping")
    return dict(raw)


def _resolve_policy_source(policy_src: Any, config_path: str | None) -> Any:
    if isinstance(policy_src, (str, Path)):
        p = Path(policy_src).expanduser()
        if not p.is_absolute() and config_path:
            p = Path(config_path).expanduser().resolve().parent / p
        return p
    return policy_src


def _is_loopback_host(host: str) -> bool:
    h = str(host or "").strip().lower().strip("[]")
    if h in ("127.0.0.1", "localhost", "::1"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def build_serve_runtime(ns: argparse.Namespace) -> tuple[Any, CoreTaskService, SelfRestart, str, int]:
    """Build the configured FastAPI app, CoreTaskService, SelfRestart, host, and port."""
    env_file = getattr(ns, "env_file", None) or os.environ.get("DISPATCHD_ENV_FILE") or None
    if env_file:
        load_env_file(env_file)
    config_path = ns.config or os.environ.get("DISPATCHD_CONFIG") or None
    cfg = _load_config(config_path)
    host = str(ns.host if ns.host is not None else (cfg.get("host") or "127.0.0.1"))
    port = int(ns.port if ns.port is not None else (cfg.get("port") or 8420))
    if not (1 <= port <= 65535):
        raise ValueError(f"port must be between 1 and 65535, got {port}")
    allow_insecure = bool(getattr(ns, "allow_insecure_bind", False))
    if ns.no_auth and not _is_loopback_host(host) and not allow_insecure:
        raise ValueError(
            f"refusing to bind non-loopback host {host!r} with --no-auth; "
            "set DISPATCHD_SERVER_KEY or pass --allow-insecure-bind explicitly"
        )
    if not _is_loopback_host(host):
        print(
            f"WARNING: dispatchd is binding to non-loopback address {host!r} without built-in TLS; "
            "place behind an authenticated TLS reverse proxy.",
            file=sys.stderr,
        )
    data_dir = Path(ns.data_dir or cfg.get("data_dir") or default_core_data_dir()).expanduser()
    key = ns.server_key or os.environ.get("DISPATCHD_SERVER_KEY") or str(cfg.get("server_key") or "")
    if not key and not ns.no_auth:
        key = secrets.token_urlsafe(24)
        print(f"Generated ephemeral DISPATCHD_SERVER_KEY (set env var for persistence): {key}", file=sys.stderr)
    raw_roots = cfg.get("work_roots")
    work_roots = tuple(Path(r).expanduser() for r in raw_roots) if isinstance(raw_roots, list) else ()
    raw_active = cfg.get("max_active", 3)
    raw_sched = cfg.get("max_scheduled", 2)
    max_active = valid_max_active(raw_active)
    if max_active is None:
        raise ValueError(f"invalid max_active value: {raw_active!r}")
    max_scheduled = valid_max_scheduled(raw_sched)
    if max_scheduled is None:
        raise ValueError(f"invalid max_scheduled value: {raw_sched!r}")
    settings = CoreSettings(
        data_dir=data_dir,
        work_roots=work_roots,
        max_active=max_active,
        max_scheduled=max_scheduled,
        server_key=key,
        port=port,
        default_executor=str(cfg.get("default_executor") or "acp"),
        owner_label=str(cfg.get("owner_label") or "owner"),
    )
    policy_src = cfg.get("approval_policy_file") or cfg.get("approval_policy")
    policy = (
        load_approval_policy(_resolve_policy_source(policy_src, config_path))
        if policy_src
        else DefaultApprovalPolicy()
    )
    sink = _build_notify_sink(cfg)
    svc = CoreTaskService(settings, approval_policy=policy, notify_sink=sink)
    adapters = _build_adapters(cfg, svc, config_path=config_path)
    if settings.default_executor not in adapters:
        raise ValueError(
            f"unknown default_executor {settings.default_executor!r}; available: {', '.join(sorted(adapters))}"
        )
    for name, factory in adapters.items():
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
        config = uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level=ns.log_level,
            timeout_graceful_shutdown=20,
        )
        server = uvicorn.Server(config)
        watchdog = ShutdownWatchdog(
            deadline=22.0,
            code=lambda: RESTART_EXIT_CODE if sr.exiting else 1,
        )

        def _trigger_shutdown() -> None:
            watchdog.arm("planned hot restart")
            sr.close_streams()
            server.should_exit = True

        sr.kill = _trigger_shutdown
        await sr.start()
        try:
            await server.serve()
        finally:
            await sr.aclose()
            _svc.store.close()
        if sr.exiting:
            return RESTART_EXIT_CODE
        if not server.started:
            return 1
        return 0

    return asyncio.run(_run_server())


def _cmd_init_config(ns: argparse.Namespace) -> int:
    dest = Path(ns.dir).expanduser()
    ensure_private_dir(dest)
    cfg_path = dest / "dispatchd.yaml"
    pol_path = dest / "approval_policy.yaml"
    env_example_path = dest / "env.example"
    if not cfg_path.exists() or ns.force:
        cfg_path.write_text(
            "host: 127.0.0.1\n"
            "port: 8420\n"
            "max_active: 3\n"
            "max_scheduled: 2\n"
            "default_executor: acp\n"
            "owner_label: owner\n"
            "acp:\n"
            "  # Built-in presets: gemini, opencode, codebuddy, claude-agent-acp, codex-acp\n"
            "  default_preset: gemini\n"
            "approval_policy_file: approval_policy.yaml\n",
            encoding="utf-8",
        )
    if not pol_path.exists() or ns.force:
        protected_lines = ["  - ~/.ssh", "  - ~/.config/dispatchd"]
        if is_windows():
            dest_str = str(dest)
            if dest_str not in ("~/.config/dispatchd",):
                protected_lines.append(f"  - {json.dumps(dest_str)}")
        pol_path.write_text(
            "allow_write_in_workdir: true\n"
            "protected_paths:\n"
            + "\n".join(protected_lines)
            + "\n"
            "# Built-in cross-platform POSIX + Windows read-only bins are enabled automatically.\n"
            "# Add extra read-only binaries without replacing built-ins:\n"
            "extra_readonly_bins: []\n"
            "# Uncomment readonly_bins only if you want to replace the built-in list completely:\n"
            "# readonly_bins:\n"
            "#   - ls\n"
            "#   - cat\n",
            encoding="utf-8",
        )
    if not env_example_path.exists() or ns.force:
        env_example_path.write_text(
            "# Copy to 'env' (chmod 600 on macOS/Linux; user-private ACL on Windows) and set a random key.\n"
            "DISPATCHD_SERVER_KEY=change-me-local-secret\n"
            "# Optional webhook signing secret (HMAC-SHA256):\n"
            "# DISPATCHD_WEBHOOK_SECRET=change-me-webhook-secret\n"
            "# Optional outbound proxy for ACP runners:\n"
            "# ACP_PROXY_URL=http://192.0.2.1:8080\n",
            encoding="utf-8",
        )
    print(
        json.dumps(
            {
                "ok": True,
                "config": str(cfg_path),
                "approval_policy": str(pol_path),
                "env_example": str(env_example_path),
            },
            indent=2,
        )
    )
    return 0


def _validate_no_control_chars(label: str, value: str) -> str:
    if _CONTROL_CHARS_RE.search(value):
        raise ValueError(f"{label} cannot contain newline or NUL characters")
    return value


def _systemd_escape_arg(value: str, *, allow_home_specifier: bool = False) -> str:
    _validate_no_control_chars("systemd argument", value)
    if allow_home_specifier and value.startswith("%h/"):
        escaped = "%h/" + value[3:].replace("%", "%%")
    else:
        escaped = value.replace("%", "%%")
    escaped = escaped.replace("\\", "\\\\").replace('"', '\\"').replace("$", "$$")
    if any(ch.isspace() or ch in ("'", '"', ";", "$", "\\") for ch in value):
        return f'"{escaped}"'
    return escaped


def _systemd_escape_env_value(value: str, *, allow_home_specifier: bool = False) -> str:
    _validate_no_control_chars("systemd environment value", value)
    if allow_home_specifier and value.startswith("%h/"):
        escaped = "%h/" + value[3:].replace("%", "%%")
    else:
        escaped = value.replace("%", "%%")
    escaped = escaped.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"' if any(ch.isspace() or ch in ('"', "\\") for ch in value) else escaped


def _ps_single_quote(value: str) -> str:
    _validate_no_control_chars("PowerShell argument", value)
    return "'" + value.replace("'", "''") + "'"


def render_service_template(
    platform: str,
    *,
    binary: str | None = None,
    host: str = "127.0.0.1",
    port: int = 8420,
    config_path: str | None = None,
    data_dir: str | None = None,
    env_file: str | None = None,
    log_dir: str | None = None,
) -> str:
    """Render a ready-to-install macOS launchd plist, Linux systemd unit, or Windows PowerShell installer."""
    plat = platform.strip().lower()
    _validate_no_control_chars("host", host)
    if not host.strip() or any(ch.isspace() for ch in host):
        raise ValueError(f"invalid host: {host!r}")
    port_int = int(port)
    if not (1 <= port_int <= 65535):
        raise ValueError(f"port must be between 1 and 65535, got {port_int}")
    for lbl, opt in (
        ("binary", binary),
        ("config_path", config_path),
        ("data_dir", data_dir),
        ("env_file", env_file),
        ("log_dir", log_dir),
    ):
        if opt is not None:
            _validate_no_control_chars(lbl, opt)

    if plat == "systemd":
        bin_is_default = binary is None
        cfg_is_default = config_path is None
        ddir_is_default = data_dir is None
        ef_is_default = env_file is None
        bin_path = _systemd_escape_arg(binary or "%h/.local/bin/dispatchd", allow_home_specifier=bin_is_default)
        cfg = _systemd_escape_arg(
            config_path or "%h/.config/dispatchd/dispatchd.yaml", allow_home_specifier=cfg_is_default
        )
        ddir = _systemd_escape_env_value(
            data_dir or "%h/.local/share/dispatchd/tasks", allow_home_specifier=ddir_is_default
        )
        ef = _systemd_escape_env_value(env_file or "%h/.config/dispatchd/env", allow_home_specifier=ef_is_default)
        host_arg = _systemd_escape_arg(host)
        return (
            "[Unit]\n"
            "Description=dispatchd Headless Multi-Agent Task Control Plane\n"
            "After=network-online.target\n"
            "Wants=network-online.target\n"
            "\n"
            "[Service]\n"
            "Type=simple\n"
            "UMask=0077\n"
            f"ExecStart={bin_path} serve --host {host_arg} --port {port_int} --config {cfg}\n"
            f"Environment=DISPATCHD_DATA_DIR={ddir}\n"
            f"EnvironmentFile=-{ef}\n"
            "# Exit code 75 signals a planned hot restart; systemd relaunches cleanly.\n"
            "Restart=on-failure\n"
            "RestartSec=2s\n"
            "TimeoutStopSec=25s\n"
            "StandardOutput=journal\n"
            "StandardError=journal\n"
            "\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        )
    if plat == "launchd":
        detected = binary or shutil.which("dispatchd") or str(Path(sys.executable).parent / "dispatchd")
        home = str(Path.home())
        cfg = config_path or f"{home}/.config/dispatchd/dispatchd.yaml"
        ddir = data_dir or f"{home}/.local/share/dispatchd/tasks"
        ef = env_file or f"{home}/.config/dispatchd/env"
        ldir = log_dir or f"{home}/Library/Logs/dispatchd"
        path_val = f"{Path(detected).parent}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
        args = [detected, "serve", "--host", host, "--port", str(port_int), "--config", cfg, "--env-file", ef]
        args_xml = "\n".join(f"    <string>{xml_escape(a)}</string>" for a in args)
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0">\n'
            "<dict>\n"
            "  <key>Label</key>\n"
            "  <string>io.dispatchd.server</string>\n"
            "\n"
            "  <key>ProgramArguments</key>\n"
            "  <array>\n"
            f"{args_xml}\n"
            "  </array>\n"
            "\n"
            "  <key>EnvironmentVariables</key>\n"
            "  <dict>\n"
            "    <key>PATH</key>\n"
            f"    <string>{xml_escape(path_val)}</string>\n"
            "    <key>DISPATCHD_DATA_DIR</key>\n"
            f"    <string>{xml_escape(ddir)}</string>\n"
            "    <key>DISPATCHD_ENV_FILE</key>\n"
            f"    <string>{xml_escape(ef)}</string>\n"
            "  </dict>\n"
            "\n"
            "  <key>RunAtLoad</key>\n"
            "  <true/>\n"
            "\n"
            "  <!-- Relaunch on non-zero exit (including exit code 75 planned hot restart). -->\n"
            "  <key>KeepAlive</key>\n"
            "  <dict>\n"
            "    <key>SuccessfulExit</key>\n"
            "    <false/>\n"
            "  </dict>\n"
            "\n"
            "  <key>StandardOutPath</key>\n"
            f"  <string>{xml_escape(ldir)}/dispatchd.stdout.log</string>\n"
            "  <key>StandardErrorPath</key>\n"
            f"  <string>{xml_escape(ldir)}/dispatchd.stderr.log</string>\n"
            "\n"
            "  <key>ExitTimeOut</key>\n"
            "  <integer>25</integer>\n"
            "\n"
            "  <key>ThrottleInterval</key>\n"
            "  <integer>2</integer>\n"
            "</dict>\n"
            "</plist>\n"
        )
    if plat == "windows":
        detected = (
            binary
            or (shutil.which("dispatchd.exe") if is_windows() else None)
            or (shutil.which("dispatchd") if is_windows() else None)
            or (str(Path(sys.executable).parent / "dispatchd.exe") if is_windows() else "dispatchd.exe")
        )
        cfg_expr = (
            _ps_single_quote(config_path)
            if config_path is not None
            else '(Join-Path $env:LOCALAPPDATA "dispatchd\\config\\dispatchd.yaml")'
        )
        data_expr = (
            _ps_single_quote(data_dir)
            if data_dir is not None
            else '(Join-Path $env:LOCALAPPDATA "dispatchd\\tasks")'
        )
        env_expr = (
            _ps_single_quote(env_file)
            if env_file is not None
            else '(Join-Path $env:LOCALAPPDATA "dispatchd\\config\\env")'
        )
        log_expr = (
            _ps_single_quote(log_dir)
            if log_dir is not None
            else '(Join-Path $env:LOCALAPPDATA "dispatchd\\logs")'
        )
        bin_expr = _ps_single_quote(detected)
        host_expr = _ps_single_quote(host)
        return (
            "#requires -Version 5.1\n"
            "<#\n"
            ".SYNOPSIS\n"
            "  Install, run, or uninstall the dispatchd background Task Scheduler service on Windows.\n"
            "  Supports exit-code 75 planned hot restarts via a lightweight user-level PowerShell supervisor.\n"
            "#>\n"
            "[CmdletBinding()]\n"
            "param(\n"
            "    [switch]$Uninstall,\n"
            "    [switch]$RunForeground,\n"
            "    [string]$TaskName = 'dispatchd'\n"
            ")\n"
            "\n"
            "$ErrorActionPreference = 'Stop'\n"
            f"$Binary = {bin_expr}\n"
            f"$BindHost = {host_expr}\n"
            f"$Port = {port_int}\n"
            f"$ConfigPath = {cfg_expr}\n"
            f"$DataDir = {data_expr}\n"
            f"$EnvFile = {env_expr}\n"
            f"$LogDir = {log_expr}\n"
            "$ServiceRoot = Join-Path $env:LOCALAPPDATA 'dispatchd'\n"
            "$RunnerScript = Join-Path $ServiceRoot 'run-dispatchd.ps1'\n"
            "\n"
            "if ($Uninstall) {\n"
            "    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue\n"
            "    Write-Output \"Unregistered scheduled task '$TaskName'.\"\n"
            "    exit 0\n"
            "}\n"
            "\n"
            "New-Item -ItemType Directory -Force -Path $ServiceRoot | Out-Null\n"
            "New-Item -ItemType Directory -Force -Path $DataDir | Out-Null\n"
            "New-Item -ItemType Directory -Force -Path $LogDir | Out-Null\n"
            "\n"
            "$runnerContent = @'\n"
            "#requires -Version 5.1\n"
            "param(\n"
            "    [Parameter(Mandatory=$true)][string]$Binary,\n"
            "    [Parameter(Mandatory=$true)][string]$BindHost,\n"
            "    [Parameter(Mandatory=$true)][int]$Port,\n"
            "    [string]$ConfigPath = '',\n"
            "    [Parameter(Mandatory=$true)][string]$DataDir,\n"
            "    [string]$EnvFile = '',\n"
            "    [Parameter(Mandatory=$true)][string]$LogDir\n"
            ")\n"
            "$ErrorActionPreference = 'Stop'\n"
            "$env:PYTHONUTF8 = '1'\n"
            "$env:PYTHONIOENCODING = 'utf-8'\n"
            "$env:DISPATCHD_DATA_DIR = $DataDir\n"
            "$stdoutLog = Join-Path $LogDir 'dispatchd.stdout.log'\n"
            "$stderrLog = Join-Path $LogDir 'dispatchd.stderr.log'\n"
            "$backoff = 2\n"
            "function Quote-WinArg([string]$Value) {\n"
            "    if ($null -eq $Value -or $Value -eq '') { return '\"\"' }\n"
            "    if ($Value -notmatch '[\\s\"]') { return $Value }\n"
            "    $esc = ($Value -replace '(\\\\*)\\\"', '$1$1\\\\\"') -replace '(\\\\+)$', '$1$1'\n"
            "    return '\"' + $esc + '\"'\n"
            "}\n"
            "while ($true) {\n"
            "    $argsList = @('serve', '--host', $BindHost, '--port', \"$Port\")\n"
            "    if ($ConfigPath -and (Test-Path -LiteralPath $ConfigPath)) { $argsList += @('--config', $ConfigPath) }\n"
            "    if ($EnvFile -and (Test-Path -LiteralPath $EnvFile)) { $argsList += @('--env-file', $EnvFile) }\n"
            "    $quotedArgs = ($argsList | ForEach-Object { Quote-WinArg $_ }) -join ' '\n"
            "    $proc = Start-Process -FilePath $Binary -ArgumentList $quotedArgs -NoNewWindow -PassThru -RedirectStandardOutput $stdoutLog -RedirectStandardError $stderrLog\n"
            "    $null = $proc.Handle\n"
            "    $proc.WaitForExit()\n"
            "    $code = $proc.ExitCode\n"
            "    $proc.Dispose()\n"
            "    if ($null -ne $code -and $code -eq 0) { break }\n"
            "    if ($null -ne $code -and $code -eq 75) { $backoff = 2; Start-Sleep -Seconds 2; continue }\n"
            "    Start-Sleep -Seconds $backoff\n"
            "    $backoff = [Math]::Min($backoff * 2, 30)\n"
            "}\n"
            "'@\n"
            "Set-Content -LiteralPath $RunnerScript -Value $runnerContent -Encoding UTF8\n"
            "\n"
            "if ($RunForeground) {\n"
            "    & $RunnerScript -Binary $Binary -BindHost $BindHost -Port $Port -ConfigPath $ConfigPath -DataDir $DataDir -EnvFile $EnvFile -LogDir $LogDir\n"
            "    exit $LASTEXITCODE\n"
            "}\n"
            "\n"
            "function Quote-TaskArg([string]$Value) {\n"
            "    if ($null -eq $Value -or $Value -eq '') { return '\"\"' }\n"
            "    $esc = ($Value -replace '(\\\\*)\\\"', '$1$1\\\\\"') -replace '(\\\\+)$', '$1$1'\n"
            "    return '\"' + $esc + '\"'\n"
            "}\n"
            "$taskArgs = @(\n"
            "    '-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-ExecutionPolicy', 'Bypass',\n"
            "    '-File', (Quote-TaskArg $RunnerScript),\n"
            "    '-Binary', (Quote-TaskArg $Binary),\n"
            "    '-BindHost', (Quote-TaskArg $BindHost),\n"
            "    '-Port', \"$Port\",\n"
            "    '-ConfigPath', (Quote-TaskArg $ConfigPath),\n"
            "    '-DataDir', (Quote-TaskArg $DataDir),\n"
            "    '-EnvFile', (Quote-TaskArg $EnvFile),\n"
            "    '-LogDir', (Quote-TaskArg $LogDir)\n"
            ") -join ' '\n"
            "\n"
            "$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $taskArgs\n"
            "$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME\n"
            "$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Seconds 0)\n"
            "Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Description 'dispatchd Headless Multi-Agent Task Control Plane' -Force | Out-Null\n"
            "Start-ScheduledTask -TaskName $TaskName\n"
            "Write-Output \"Registered and started Windows Scheduled Task '$TaskName' (runner: $RunnerScript).\"\n"
        )
    raise ValueError(f"unsupported platform {platform!r}; expected 'launchd', 'systemd', or 'windows'")


def _cmd_service_template(ns: argparse.Namespace) -> int:
    rendered = render_service_template(
        ns.platform,
        binary=ns.binary,
        host=ns.host,
        port=ns.port,
        config_path=ns.config,
        data_dir=ns.data_dir,
        env_file=ns.env_file,
        log_dir=ns.log_dir,
    )
    if ns.output:
        out = Path(ns.output).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out_encoding = "utf-8-sig" if ns.platform == "windows" else "utf-8"
        out.write_text(rendered, encoding=out_encoding)
        print(json.dumps({"ok": True, "platform": ns.platform, "output": str(out)}, indent=2))
    else:
        print(rendered, end="")
    return 0


def _quote_ref(ref: str) -> str:
    return urllib.parse.quote(str(ref), safe="")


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


def _cmd_feishu_bridge(ns: argparse.Namespace) -> int:
    import logging

    try:
        env_file = getattr(ns, "env_file", None) or os.environ.get("DISPATCHD_ENV_FILE") or None
        if env_file:
            load_env_file(env_file)

        level_name = str(getattr(ns, "log_level", "info") or "info").upper()
        level_val = getattr(logging, level_name, logging.INFO)
        # Keep root and HTTP/WebSocket dependency loggers at WARNING so --log-level debug
        # never prints ephemeral WebSocket handshake URLs, query tickets, or auth headers.
        logging.basicConfig(
            level=logging.WARNING,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
        logging.getLogger("dispatchd").setLevel(level_val)
        for noisy in ("websockets", "websockets.client", "websockets.protocol", "httpx", "httpcore", "urllib3", "lark_oapi"):
            logging.getLogger(noisy).setLevel(logging.WARNING)

        from ..feishu import load_feishu_bridge_config, run_feishu_bridge
        from ..feishu.transport import import_lark_oapi

        cfg = load_feishu_bridge_config(
            dispatchd_url=ns.url,
            dispatchd_server_key=ns.server_key,
            app_id=ns.app_id,
            app_secret=ns.app_secret,
            chat_id=ns.chat_id,
            open_id=ns.open_id,
            mode=ns.mode,
            card_mode=ns.card_mode,
            allowed_users=ns.allowed_users,
            allowed_tenants=ns.allowed_tenants,
            throttle_seconds=ns.throttle,
            heartbeat_seconds=ns.heartbeat,
            state_file=ns.state_file,
            brand_name=ns.brand_name,
            feishu_domain=ns.domain,
            attach_existing_active=(False if ns.no_attach_existing else None),
        )
        cfg.validate(require_credentials=True, require_target=True)
        import_lark_oapi()
    except (ImportError, ValueError, FileNotFoundError, PermissionError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    try:
        return asyncio.run(run_feishu_bridge(cfg))
    except KeyboardInterrupt:
        return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dispatchd", description="Headless multi-agent task control plane.")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--url", default=None, help="Daemon URL (default http://127.0.0.1:8420)")
    p.add_argument("--server-key", default=None, help="Bearer token (default DISPATCHD_SERVER_KEY)")
    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("serve", help="Run the dispatchd HTTP/SSE/MCP daemon")
    ps.add_argument("--host", default=None, help="Bind host (overrides YAML host, default 127.0.0.1)")
    ps.add_argument("--port", type=int, default=None, help="Bind port (overrides YAML port, default 8420)")
    ps.add_argument("--config", default=None, help="Path to dispatchd.yaml (or DISPATCHD_CONFIG)")
    ps.add_argument("--env-file", default=None, help="Optional 0600 KEY=VALUE env file (or DISPATCHD_ENV_FILE)")
    ps.add_argument("--data-dir", default=None)
    ps.add_argument("--no-auth", action="store_true")
    ps.add_argument(
        "--allow-insecure-bind",
        action="store_true",
        help="Explicitly allow --no-auth on non-loopback hosts (not recommended)",
    )
    ps.add_argument("--log-level", default="info")

    pi = sub.add_parser("init-config", help="Write starter configuration files")
    pi.add_argument("--dir", default=str(default_core_config_dir()))
    pi.add_argument("--force", action="store_true")

    pt = sub.add_parser("service-template", help="Render a macOS launchd, Linux systemd, or Windows Task Scheduler script")
    pt.add_argument("--platform", choices=("launchd", "systemd", "windows"), required=True)
    pt.add_argument("--binary", default=None, help="Path to dispatchd executable or launcher script")
    pt.add_argument("--host", default="127.0.0.1")
    pt.add_argument("--port", type=int, default=8420)
    pt.add_argument("--config", default=None)
    pt.add_argument("--data-dir", default=None)
    pt.add_argument("--env-file", default=None)
    pt.add_argument("--log-dir", default=None)
    pt.add_argument("-o", "--output", default=None, help="Write template to file instead of stdout")

    sub.add_parser("health", help="Check daemon /health")
    sub.add_parser("list", help="List tasks")

    pd = sub.add_parser("dispatch", help="Schedule a new task")
    pd.add_argument("--title", required=True)
    pd.add_argument("--brief", required=True)
    pd.add_argument("--workdir", default=None)
    pd.add_argument("--executor", default=None)
    pd.add_argument("--model", default=None)
    pd.add_argument("--depends-on", action="append", default=None, help="Prerequisite task id or seq (repeatable)")

    pst = sub.add_parser("status", help="Show detail for one task")
    pst.add_argument("ref")

    pstr = sub.add_parser("steer", help="Send a mid-run steering message to a task")
    pstr.add_argument("ref")
    pstr.add_argument("message")

    pp = sub.add_parser("pause", help="Pause a queued or active task")
    pp.add_argument("ref")

    pr = sub.add_parser("resume", help="Resume a paused task")
    pr.add_argument("ref")
    pr.add_argument("--model", default=None)

    pc = sub.add_parser("cancel", help="Cancel a task")
    pc.add_argument("ref")

    pa = sub.add_parser("approval", help="Answer a pending approval gate")
    pa.add_argument("ref")
    pa.add_argument("choice", choices=("once", "deny"))
    pa.add_argument("--approval-id", default=None)
    pa.add_argument("--version", type=int, default=None)

    pan = sub.add_parser("answer", help="Answer a pending executor question")
    pan.add_argument("ref")
    pan.add_argument("answer")
    pan.add_argument("--question-id", default=None)
    pan.add_argument("--version", type=int, default=None)

    pf = sub.add_parser(
        "feishu-bridge",
        help="Run the optional Feishu live progress card bridge (requires dispatchd[feishu])",
    )
    pf.add_argument("--env-file", default=None, help="Optional 0600 KEY=VALUE env file (or DISPATCHD_ENV_FILE)")
    pf.add_argument(
        "--mode",
        choices=("push", "interactive"),
        default=None,
        help="push (default, REST-only, safe to share Hermes App ID) or interactive (WebSocket card callbacks)",
    )
    pf.add_argument(
        "--card-mode",
        choices=("per_task", "overview"),
        default=None,
        help="per_task (default, one live card per task) or overview (single summary board card)",
    )
    pf.add_argument("--app-id", default=None, help="Feishu App ID (or FEISHU_APP_ID)")
    pf.add_argument("--app-secret", default=None, help="Feishu App Secret (or FEISHU_APP_SECRET)")
    pf.add_argument("--chat-id", default=None, help="Target Feishu group chat_id (or FEISHU_CHAT_ID)")
    pf.add_argument("--open-id", default=None, help="Target Feishu DM open_id (or FEISHU_OPEN_ID)")
    pf.add_argument(
        "--allowed-users",
        default=None,
        help="Comma-separated Feishu operator IDs allowed in interactive mode (or ALLOWED_FEISHU_USERS)",
    )
    pf.add_argument(
        "--allowed-tenants",
        default=None,
        help="Optional comma-separated Feishu tenant keys (or ALLOWED_FEISHU_TENANTS)",
    )
    pf.add_argument(
        "--throttle",
        type=float,
        default=None,
        help="Minimum seconds between normal in-place card refreshes (default 1.8)",
    )
    pf.add_argument(
        "--heartbeat",
        type=float,
        default=None,
        help="Elapsed-time heartbeat interval in seconds for running tasks (0 disables, default 15)",
    )
    pf.add_argument(
        "--state-file",
        default=None,
        help="Optional private JSON file preserving active task_id -> message_id mappings across restarts",
    )
    pf.add_argument("--brand-name", default=None, help="Optional display brand name in card footer")
    pf.add_argument("--domain", default=None, help="Feishu API domain: feishu (default), lark, or custom URL")
    pf.add_argument(
        "--no-attach-existing",
        action="store_true",
        help="Skip creating cards for tasks already active before bridge startup",
    )
    pf.add_argument("--log-level", default="info", choices=("debug", "info", "warning", "error"))

    return p


def main(argv: list[str] | None = None) -> int:
    configure_stdio_utf8()
    ns = build_parser().parse_args(argv)
    try:
        if ns.cmd == "serve":
            return _cmd_serve(ns)
        if ns.cmd == "init-config":
            return _cmd_init_config(ns)
        if ns.cmd == "service-template":
            return _cmd_service_template(ns)
        if ns.cmd == "health":
            return _api_call(ns, "GET", "/health")
        if ns.cmd == "list":
            return _api_call(ns, "GET", "/v1/tasks")
        if ns.cmd == "dispatch":
            body: dict[str, Any] = {
                "title": ns.title,
                "brief": ns.brief,
                "workdir": ns.workdir,
                "executor": ns.executor,
                "model": ns.model,
            }
            if ns.depends_on:
                body["depends_on"] = list(ns.depends_on)
            return _api_call(ns, "POST", "/v1/tasks", body)
        if ns.cmd == "status":
            return _api_call(ns, "GET", f"/v1/tasks/{_quote_ref(ns.ref)}")
        if ns.cmd == "steer":
            return _api_call(ns, "POST", f"/v1/tasks/{_quote_ref(ns.ref)}/steer", {"message": ns.message})
        if ns.cmd == "pause":
            return _api_call(ns, "POST", f"/v1/tasks/{_quote_ref(ns.ref)}/pause", {})
        if ns.cmd == "resume":
            return _api_call(ns, "POST", f"/v1/tasks/{_quote_ref(ns.ref)}/resume", {"model": ns.model})
        if ns.cmd == "cancel":
            return _api_call(ns, "POST", f"/v1/tasks/{_quote_ref(ns.ref)}/cancel", {})
        if ns.cmd == "approval":
            return _api_call(
                ns,
                "POST",
                f"/v1/tasks/{_quote_ref(ns.ref)}/approval",
                {"choice": ns.choice, "approval_id": ns.approval_id, "gate_version": ns.version},
            )
        if ns.cmd == "answer":
            return _api_call(
                ns,
                "POST",
                f"/v1/tasks/{_quote_ref(ns.ref)}/answer",
                {"answer": ns.answer, "question_id": ns.question_id, "gate_version": ns.version},
            )
        if ns.cmd == "feishu-bridge":
            return _cmd_feishu_bridge(ns)
        return 2
    except (ValueError, FileNotFoundError, PermissionError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
