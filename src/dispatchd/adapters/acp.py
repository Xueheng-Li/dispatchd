"""Zero-configuration standard Agent Client Protocol (ACP) runner.

Speaks standard ACP (JSON-RPC 2.0 over stdio: initialize, session/new,
session/load, session/prompt, session/cancel, session/set_model,
session/update, session/request_permission).

Ships built-in zero-config presets for:
- ``gemini``: ``gemini --acp``
- ``opencode``: ``opencode acp``
- ``codebuddy``: ``codebuddy --acp``
- ``claude-agent-acp``: ``claude-agent-acp``
- ``codex-acp``: ``codex-acp``

Optional vendor-specific guardrails (custom config dir, metadata subscription
checks, model-switch log assertions) and outbound proxies (``ACP_PROXY_URL``)
are strictly opt-in via ``AcpGuardrailConfig`` / YAML profile templates and are
never hardcoded as defaults.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shlex
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .._platform import (
    WindowsJobObject,
    atomic_write_private_text,
    create_process_job,
    is_windows,
    resolve_executable,
    split_command_string,
    subprocess_creation_flags,
    terminate_process,
)
from ..protocols import ApprovalDecision, ApprovalPolicy
from ..stream_lines import (
    DEFAULT_MAX_STDERR_LINE_BYTES,
    DEFAULT_STREAM_LIMIT,
    iter_stream_lines,
    max_stdout_line_bytes,
)

logger = logging.getLogger("dispatchd.adapters.acp")

PROXY_ENV_VAR = "ACP_PROXY_URL"
WAITING_PERMISSION_TOKEN = "waiting for a permission"

PATH_KEYS: tuple[str, ...] = (
    "AbsolutePath",
    "TargetFile",
    "Path",
    "FilePath",
    "File",
    "DirectoryPath",
    "SearchPath",
    "SearchDirectory",
    "path",
    "file_path",
)


@dataclass(frozen=True)
class AcpGuardrailConfig:
    """Optional opt-in guardrails for specialized ACP servers (off by default)."""

    settings_dir: str | None = None
    settings_patch: dict[str, Any] = field(default_factory=dict)
    require_meta_path: tuple[str, ...] = ()
    verify_model_log_pattern: str | None = None
    model_log_wait_seconds: float = 5.0
    extra_session_meta: dict[str, Any] = field(default_factory=dict)
    drop_env_keys: tuple[str, ...] = ()
    no_proxy_hosts: tuple[str, ...] = ("127.0.0.1", "localhost", "::1")

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> AcpGuardrailConfig:
        if not isinstance(data, Mapping):
            return cls()
        raw_path = data.get("require_meta_path") or ()
        meta_path = (
            tuple(str(p) for p in raw_path.split(".") if p)
            if isinstance(raw_path, str)
            else tuple(str(p) for p in raw_path if str(p))
        )
        return cls(
            settings_dir=(str(data["settings_dir"]).strip() or None) if data.get("settings_dir") else None,
            settings_patch=dict(data.get("settings_patch") or {})
            if isinstance(data.get("settings_patch"), Mapping)
            else {},
            require_meta_path=meta_path,
            verify_model_log_pattern=(
                str(data["verify_model_log_pattern"]).strip() or None
                if data.get("verify_model_log_pattern")
                else None
            ),
            model_log_wait_seconds=float(data.get("model_log_wait_seconds") or 5.0),
            extra_session_meta=dict(data.get("extra_session_meta") or {})
            if isinstance(data.get("extra_session_meta"), Mapping)
            else {},
            drop_env_keys=tuple(str(k) for k in (data.get("drop_env_keys") or ())),
            no_proxy_hosts=tuple(str(h) for h in (data.get("no_proxy_hosts") or ("127.0.0.1", "localhost", "::1"))),
        )


@dataclass(frozen=True)
class AcpProfile:
    """Declarative launch profile for any stdio ACP-compliant agent CLI."""

    name: str
    command: tuple[str, ...]
    default_model: str | None = None
    supports_load: bool = True
    supports_set_model: bool = True
    proxy_url: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    log_file_flag: str | None = None
    guardrails: AcpGuardrailConfig = field(default_factory=AcpGuardrailConfig)

    @classmethod
    def preset(cls, name: str, *, binary: str | None = None, model: str | None = None) -> AcpProfile:
        """Return a built-in zero-config ACP profile by preset name."""
        key = str(name or "").strip().lower()
        base = _BUILTIN_PRESETS.get(key)
        if base is None:
            raise ValueError(f"unknown ACP preset {name!r}; choose from {', '.join(sorted(_BUILTIN_PRESETS))}")
        cmd = list(base.command)
        if binary:
            cmd[0] = binary
        return cls(
            name=base.name,
            command=tuple(cmd),
            default_model=model if model is not None else base.default_model,
            supports_load=base.supports_load,
            supports_set_model=base.supports_set_model,
            proxy_url=base.proxy_url,
            env=dict(base.env),
            log_file_flag=base.log_file_flag,
            guardrails=base.guardrails,
        )

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any], *, name_hint: str = "") -> AcpProfile:
        profile_label = str(data.get("name") or name_hint or "<unnamed>").strip()
        raw_cmd = data.get("command")
        if raw_cmd is not None:
            if isinstance(raw_cmd, str):
                cmd = tuple(split_command_string(raw_cmd))
            elif isinstance(raw_cmd, (list, tuple)):
                cmd = tuple(str(x).strip() for x in raw_cmd if str(x).strip())
            else:
                raise ValueError(f"ACP profile {profile_label!r}: field 'command' must be a string or list of strings")
            if not cmd:
                raise ValueError(f"ACP profile {profile_label!r}: field 'command' cannot be empty")
        else:
            preset_name = str(data.get("preset") or "").strip()
            if preset_name:
                base = cls.preset(preset_name)
                cmd = base.command
            else:
                raise ValueError(f"ACP profile {profile_label!r} requires a non-empty 'command' or 'preset'")
        return cls(
            name=str(data.get("name") or name_hint or cmd[0]).strip(),
            command=cmd,
            default_model=(str(data["default_model"]).strip() or None) if data.get("default_model") else None,
            supports_load=bool(data.get("supports_load", True)),
            supports_set_model=bool(data.get("supports_set_model", True)),
            proxy_url=(str(data["proxy_url"]).strip() or None) if data.get("proxy_url") else None,
            env={str(k): str(v) for k, v in (data.get("env") or {}).items()}
            if isinstance(data.get("env"), Mapping)
            else {},
            log_file_flag=(str(data["log_file_flag"]).strip() or None) if data.get("log_file_flag") else None,
            guardrails=AcpGuardrailConfig.from_mapping(data.get("guardrails")),
        )

    @classmethod
    def from_yaml_file(cls, path: str | Path) -> AcpProfile:
        p = Path(path).expanduser()
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError(f"invalid ACP profile YAML ({p}): root document must be a mapping")
        try:
            return cls.from_mapping(raw, name_hint=p.stem)
        except ValueError as exc:
            raise ValueError(f"{p}: {exc}") from exc


_BUILTIN_PRESETS: dict[str, AcpProfile] = {
    "gemini": AcpProfile(name="gemini", command=("gemini", "--acp")),
    "opencode": AcpProfile(name="opencode", command=("opencode", "acp")),
    "codebuddy": AcpProfile(name="codebuddy", command=("codebuddy", "--acp")),
    "claude-agent-acp": AcpProfile(name="claude-agent-acp", command=("claude-agent-acp",)),
    "codex-acp": AcpProfile(name="codex-acp", command=("codex-acp",)),
}


def resolve_proxy_url(explicit: str | None = None, environ: Mapping[str, str] | None = None) -> str | None:
    """Resolve optional outbound proxy URL (never defaults to any hardcoded port)."""
    if explicit is not None and str(explicit).strip():
        return str(explicit).strip()
    env = os.environ if environ is None else environ
    raw = str(env.get(PROXY_ENV_VAR) or "").strip()
    return raw or None


def apply_optional_proxy_env(
    env: dict[str, str],
    proxy_url: str | None,
    *,
    no_proxy_hosts: tuple[str, ...] = ("127.0.0.1", "localhost", "::1"),
) -> dict[str, str]:
    """Attach proxy env vars only when *proxy_url* is explicitly configured."""
    out = dict(env)
    if not proxy_url:
        return out
    out.update(
        HTTPS_PROXY=proxy_url,
        HTTP_PROXY=proxy_url,
        ALL_PROXY=proxy_url,
        https_proxy=proxy_url,
        http_proxy=proxy_url,
        all_proxy=proxy_url,
    )
    existing = [out.get("NO_PROXY", ""), out.get("no_proxy", ""), *no_proxy_hosts]
    dedup: list[str] = []
    for item in existing:
        for part in str(item).split(","):
            h = part.strip()
            if h and h not in dedup:
                dedup.append(h)
    out["NO_PROXY"] = out["no_proxy"] = ",".join(dedup)
    return out


def _extract_meta_path(meta: Any, path: tuple[str, ...]) -> Any:
    cur = meta
    for seg in path:
        if not isinstance(cur, Mapping) or seg not in cur:
            return None
        cur = cur[seg]
    return cur


def _raw_tool_input(tc: Mapping[str, Any]) -> dict[str, Any]:
    raw = tc.get("rawInput")
    if isinstance(raw, Mapping):
        return dict(raw)
    args = tc.get("args")
    if isinstance(args, Mapping):
        return dict(args)
    return {}


def _tool_path(tc: Mapping[str, Any]) -> str:
    raw = _raw_tool_input(tc)
    for k in PATH_KEYS:
        v = raw.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    for loc in tc.get("locations") or ():
        if isinstance(loc, Mapping) and loc.get("path"):
            return str(loc["path"])
    return ""


def _tool_name(tc: Mapping[str, Any]) -> str:
    direct = str(tc.get("name") or "").strip()
    if direct:
        return direct
    meta = tc.get("_meta")
    if isinstance(meta, Mapping):
        tn = str(meta.get("toolName") or "").strip()
        if tn:
            return tn
        for k, v in meta.items():
            if isinstance(k, str) and k.endswith("/toolName") and isinstance(v, str) and v.strip():
                return v.strip()
    return ""


def normalize_tool_call(tc: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """Map a standard ACP ``toolCall`` payload into canonical tool name & arguments."""
    kind = str(tc.get("kind") or "").lower()
    raw_name = _tool_name(tc)
    name = raw_name.lower()
    raw = _raw_tool_input(tc)
    path = _tool_path(tc)
    if kind == "execute" or name in ("run_command", "bash", "shell", "execute_command", "terminal", "powershell", "cmd"):
        cmd = str(raw.get("CommandLine") or raw.get("command") or raw.get("cmd") or tc.get("title") or "")
        return "Bash", {
            "command": cmd,
            "description": str(raw.get("description") or raw.get("toolSummary") or ""),
            "cwd": raw.get("Cwd") or raw.get("cwd"),
        }
    if kind == "delete" or name in ("delete_file", "delete", "remove_file"):
        return "Bash", {"command": f"rm -- {shlex.quote(path)}" if path else "rm", "description": "delete file"}
    if kind == "move" or name in ("move_file", "rename_file"):
        src = str(raw.get("SourcePath") or raw.get("Source") or path)
        dst = str(raw.get("DestinationPath") or raw.get("Destination") or raw.get("TargetPath") or "")
        return "Bash", {"command": f"mv -- {shlex.quote(src)} {shlex.quote(dst)}", "description": "move file"}
    if kind == "edit" or name in ("write_file", "write_to_file", "write", "edit_file", "edit", "multiedit", "notebookedit"):
        tool = "Write" if name in ("write_file", "write_to_file", "write") else "Edit"
        return tool, {"file_path": path, **raw}
    if kind == "read" or name in ("read_file", "view_file", "read", "list_dir", "ls"):
        return "Read", {"file_path": path}
    if kind == "search" or name in ("grep_search", "find_file", "glob", "grep"):
        return "Grep", {"pattern": str(raw.get("Query") or raw.get("Pattern") or raw.get("pattern") or ""), "path": path}
    if kind == "fetch" or name in ("search_web", "web_search", "websearch", "web_fetch", "webfetch", "read_url_content"):
        return ("WebSearch" if name in ("search_web", "web_search", "websearch") else "WebFetch"), raw
    return f"acp.{raw_name or kind or 'tool'}", raw


async def _kill_pid(
    pid: int,
    grace: float = 5.0,
    *,
    proc: asyncio.subprocess.Process | None = None,
    job: WindowsJobObject | None = None,
    process_group: bool = False,
) -> None:
    await terminate_process(pid, proc=proc, job=job, grace=grace, process_group=process_group)


def _apply_settings_patch(guardrails: AcpGuardrailConfig) -> None:
    if not guardrails.settings_dir or not guardrails.settings_patch:
        return
    d = Path(guardrails.settings_dir).expanduser()
    p = d / "settings.json"
    try:
        cur = json.loads(p.read_text(encoding="utf-8"))
        cur = cur if isinstance(cur, dict) else {}
    except (OSError, ValueError):
        cur = {}
    changed = False
    for k, v in guardrails.settings_patch.items():
        if cur.get(k) != v:
            cur[k] = v
            changed = True
    if changed:
        atomic_write_private_text(
            p,
            json.dumps(cur, ensure_ascii=False, indent=2),
            prefix=".settings.",
        )


class AcpRunner:
    """Zero-configuration standard ACP executor implementing ``ExecutorAdapter``."""

    kind = "acp"

    def __init__(
        self,
        *,
        cwd: str,
        profile: AcpProfile | str = "gemini",
        session_id: str | None = None,
        resume: bool = False,
        model: str | None = None,
        system_append: str = "",
        mcp_servers: list[dict[str, Any]] | None = None,
        approval_policy: ApprovalPolicy | None = None,
        can_use_tool: Callable[[str, dict[str, Any], dict[str, Any]], Awaitable[ApprovalDecision | Any]] | None = None,
        permission_mode: str = "default",
        proxy_url: str | None = None,
        stderr_path: Path | None = None,
        log_path: Path | None = None,
        cli_auth_file: str | None = None,
        cli_task_id: str | None = None,
        task: Any = None,
    ) -> None:
        self.profile = AcpProfile.preset(profile) if isinstance(profile, str) else profile
        self.cwd = str(Path(cwd).expanduser())
        self.session_id = session_id or ""
        self._want_resume = bool(resume and session_id)
        self.model = model or self.profile.default_model
        self.system_append = system_append
        self._mcp_servers_cfg = list(mcp_servers or [])
        self._approval_policy = approval_policy
        self._can_use_tool = can_use_tool
        self.permission_mode = permission_mode
        self._explicit_proxy = proxy_url if proxy_url is not None else self.profile.proxy_url
        self.stderr_path = stderr_path
        self.log_path = log_path
        self.cli_auth_file = cli_auth_file
        self.cli_task_id = cli_task_id
        self._task = task

        self.resumed = False
        self.available_models: dict[str, str] = {}
        self.session_meta: dict[str, Any] = {}
        self.closed = asyncio.Event()
        self.proc: asyncio.subprocess.Process | None = None
        self._nid = 0
        self._pending: dict[Any, asyncio.Future[dict[str, Any]]] = {}
        self._q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._inflight = 0
        self._replaying = False
        self._perm_waiting = 0
        self._held: list[str] = []
        self._buf = ""
        self._last_text = ""
        self._errors: list[str] = []
        self._stop = "end_turn"
        self._usage: dict[str, Any] = {}
        self.session_usage: dict[str, Any] = {}
        self.config_options: list[Any] = []
        self._stderr_bytes = 0
        self.last_io_at = 0.0
        self.stdout_bytes = 0
        self.io_events = 0
        self._stdout_error: Exception | None = None
        self._stdout_eof = False
        self._max_stdout_line_bytes: int | None = None
        self._tool_calls: dict[str, dict[str, Any]] = {}
        self._job: WindowsJobObject | None = None

    @property
    def pid(self) -> int | None:
        return self.proc.pid if self.proc is not None else None

    @property
    def alive(self) -> bool:
        return (
            self.proc is not None
            and not self.closed.is_set()
            and self.proc.returncode is None
            and not self._stdout_eof
            and self._stdout_error is None
        )

    def _resolved_argv(self, *, env: Mapping[str, str] | None = None) -> list[str]:
        argv = list(self.profile.command)
        if not argv:
            raise RuntimeError("ACP profile command is empty")
        argv[0] = resolve_executable(argv[0], env=env)
        if self.log_path is not None and self.profile.log_file_flag:
            argv.append(f"{self.profile.log_file_flag}={self.log_path}")
        return argv

    def _env(self) -> dict[str, str]:
        drop = set(self.profile.guardrails.drop_env_keys) | {
            "DISPATCHD_ENV_FILE",
            "HTTP_AGENT_API_KEY",
        }
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in drop
            and not k.startswith(("DISPATCHD_SERVER_", "DISPATCHD_WEBHOOK_"))
        }
        env.update(self.profile.env)
        if is_windows():
            env.setdefault("PYTHONUTF8", "1")
            env.setdefault("PYTHONIOENCODING", "utf-8")
        if self.cli_auth_file:
            env["DISPATCHD_CLI_AUTH_FILE"] = self.cli_auth_file
        if self.cli_task_id:
            env["DISPATCHD_CLI_TASK_ID"] = self.cli_task_id
        proxy = resolve_proxy_url(self._explicit_proxy, env)
        return apply_optional_proxy_env(env, proxy, no_proxy_hosts=self.profile.guardrails.no_proxy_hosts)

    def _stderr(self, line: str) -> None:
        if self.stderr_path is None or self._stderr_bytes > 1_000_000:
            return
        with contextlib.suppress(OSError):
            self.stderr_path.parent.mkdir(parents=True, exist_ok=True)
            with self.stderr_path.open("a", encoding="utf-8") as fh:
                fh.write(line.rstrip("\n")[:2000] + "\n")
            self._stderr_bytes += len(line)

    def _spawn(self, coro: Awaitable[Any], name: str) -> None:
        t = asyncio.get_running_loop().create_task(coro, name=name)  # type: ignore[arg-type]
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    def _closed_error(self) -> RuntimeError:
        if self._stdout_error is not None:
            err = RuntimeError(f"ACP stdout error: {self._stdout_error}")
            err.__cause__ = self._stdout_error
            return err
        rc = self.proc.returncode if self.proc is not None else None
        return RuntimeError(f"ACP agent exited (exit={rc})" if rc is not None else "ACP agent closed")

    async def _read_stdout(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        reader_err: Exception | None = None
        try:
            async for line in iter_stream_lines(
                self.proc.stdout,
                max_line_bytes=max_stdout_line_bytes(self._max_stdout_line_bytes),
                stream_name=f"acp[{self.profile.name}] stdout",
            ):
                self.last_io_at = time.time()
                self.stdout_bytes += len(line)
                self.io_events += 1
                try:
                    msg = json.loads(line)
                except ValueError:
                    self._stderr("[stdout non-JSON] " + line.decode(errors="replace")[:300])
                    continue
                if not isinstance(msg, dict):
                    continue
                if "method" not in msg and msg.get("id") is not None:
                    fut = self._pending.pop(msg["id"], None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
                elif msg.get("id") is not None:
                    self._spawn(self._on_request(msg), f"acp-req-{msg.get('id')}")
                else:
                    self._on_notification(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            reader_err = exc
            logger.error("ACP stdout reader failed (%s): %s", self.profile.name, exc)
            self._stderr(f"[stdout error] {exc}")
        finally:
            self._stdout_eof = True
            if reader_err is None and not self.closed.is_set():
                if self.proc is not None and self.proc.returncode is None:
                    with contextlib.suppress(asyncio.TimeoutError, ProcessLookupError, OSError):
                        await asyncio.wait_for(self.proc.wait(), timeout=0.25)
                rc = self.proc.returncode if self.proc is not None else None
                if self._inflight > 0 or bool(self._pending) or (rc is not None and rc != 0):
                    reader_err = self._closed_error()
            self._stdout_error = reader_err
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(self._closed_error())
            self._pending.clear()
            self._q.put_nowait(None)

    async def _read_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        try:
            async for line in iter_stream_lines(
                self.proc.stderr,
                max_line_bytes=DEFAULT_MAX_STDERR_LINE_BYTES,
                on_oversize="truncate",
                stream_name=f"acp[{self.profile.name}] stderr",
            ):
                self._stderr(line.decode(errors="replace"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.debug("ACP stderr reader ended (%s): %s", self.profile.name, exc)

    def _write(self, payload: dict[str, Any]) -> None:
        if self.proc is None or self.proc.stdin is None or self.proc.stdin.is_closing():
            raise RuntimeError("ACP agent is not connected")
        raw = (json.dumps({"jsonrpc": "2.0", **payload}, ensure_ascii=False) + "\n").encode("utf-8")
        self.proc.stdin.write(raw)

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = 120.0,
    ) -> dict[str, Any]:
        if self._stdout_eof or self._stdout_error is not None:
            raise self._closed_error()
        self._nid += 1
        rid = self._nid
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            self._write({"id": rid, "method": method, "params": params or {}})
            resp = await (asyncio.wait_for(fut, timeout) if timeout else fut)
        finally:
            self._pending.pop(rid, None)
        if resp.get("error"):
            err = resp["error"]
            msg = err.get("message") if isinstance(err, dict) else err
            raise RuntimeError(f"ACP {method} failed: {msg}")
        return resp.get("result") or {}

    def _reply(self, rid: Any, result: dict[str, Any] | None = None, *, error: str | None = None) -> None:
        with contextlib.suppress(RuntimeError, ConnectionError):
            if error is not None:
                self._write({"id": rid, "error": {"code": -32601, "message": error}})
            else:
                self._write({"id": rid, "result": result or {}})

    # ── ExecutorAdapter Lifecycle ──
    async def connect(self) -> dict[str, Any]:
        self._stdout_error = None
        self._stdout_eof = False
        if self.profile.guardrails.settings_dir and self.profile.guardrails.settings_patch:
            await asyncio.to_thread(_apply_settings_patch, self.profile.guardrails)
        env = self._env()
        argv = self._resolved_argv(env=env)
        spawn_kwargs: dict[str, Any] = {
            "cwd": self.cwd,
            "env": env,
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "limit": DEFAULT_STREAM_LIMIT,
        }
        cflags = subprocess_creation_flags()
        if cflags:
            spawn_kwargs["creationflags"] = cflags
        elif not is_windows():
            spawn_kwargs["start_new_session"] = True
        self.proc = await asyncio.create_subprocess_exec(*argv, **spawn_kwargs)
        self._job = create_process_job(self.proc.pid)
        self._spawn(self._read_stdout(), f"acp-stdout-{self.profile.name}")
        self._spawn(self._read_stderr(), f"acp-stderr-{self.profile.name}")
        try:
            await self.call(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                    },
                },
                timeout=60.0,
            )
            params: dict[str, Any] = {"cwd": self.cwd, "mcpServers": list(self._mcp_servers_cfg)}
            meta = dict(self.profile.guardrails.extra_session_meta)
            if self.system_append:
                meta.setdefault("systemPrompt", {"append": self.system_append})
            if meta:
                params["_meta"] = meta

            if self._want_resume and self.profile.supports_load and self.session_id:
                self._replaying = True
                try:
                    res = await self.call("session/load", {"sessionId": self.session_id, **params}, timeout=180.0)
                finally:
                    self._replaying = False
                self.resumed = True
            else:
                res = await self.call("session/new", params, timeout=180.0)
                sid = str(res.get("sessionId") or "")
                if not sid:
                    raise RuntimeError("ACP session/new returned no sessionId")
                self.session_id = sid

            self.session_meta = dict(res.get("_meta") or {}) if isinstance(res.get("_meta"), Mapping) else {}
            if self.profile.guardrails.require_meta_path:
                val = _extract_meta_path(self.session_meta, self.profile.guardrails.require_meta_path)
                if not val:
                    joined = ".".join(self.profile.guardrails.require_meta_path)
                    raise RuntimeError(f"ACP guardrail failed: required session metadata '{joined}' missing")

            models = (res.get("models") or {}).get("availableModels") or []
            self.available_models = {
                str(m["modelId"]): str(m.get("name") or m["modelId"])
                for m in models
                if isinstance(m, Mapping) and m.get("modelId")
            }
            if self.model and self.profile.supports_set_model:
                await self.set_model(self.model)
        except BaseException:
            await self.close(interrupt=False)
            raise

        init_ev = {
            "type": "system",
            "subtype": "init",
            "runner": "acp",
            "profile": self.profile.name,
            "session_id": self.session_id,
            "model": self.model,
            "resumed": self.resumed,
        }
        await self._q.put(init_ev)
        return init_ev

    async def set_model(self, model: str | None) -> None:
        if not model:
            return
        if self.available_models and model not in self.available_models:
            raise ValueError(
                f"ACP agent '{self.profile.name}' does not offer model {model!r} "
                f"(available: {', '.join(sorted(self.available_models))})"
            )
        await self.call("session/set_model", {"sessionId": self.session_id, "modelId": model}, timeout=60.0)
        if self.profile.guardrails.verify_model_log_pattern and self.log_path is not None:
            await self._verify_model_log(model)
        self.model = model

    async def _verify_model_log(self, model: str) -> None:
        assert self.log_path is not None and self.profile.guardrails.verify_model_log_pattern is not None
        want = self.available_models.get(model, model)
        pat_text = self.profile.guardrails.verify_model_log_pattern.replace("{session_id}", re.escape(self.session_id))
        pat = re.compile(pat_text)
        deadline = time.monotonic() + self.profile.guardrails.model_log_wait_seconds
        got: str | None = None
        while True:
            with contextlib.suppress(OSError):
                text = self.log_path.read_text(encoding="utf-8", errors="replace")
                for line in text.splitlines():
                    m = pat.search(line)
                    if m:
                        got = m.group(1).strip() if m.groups() else line.strip()
            if got == want or time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.1)
        if got != want:
            raise RuntimeError(f"ACP model log verification failed: expected {want!r}, observed {got!r}")

    async def set_permission_mode(self, mode: str) -> None:
        self.permission_mode = str(mode or "default")

    async def send(self, text: str) -> None:
        if not self.alive or not self.session_id:
            raise RuntimeError("ACP session is not ready")
        if self._inflight:
            self._held.append(text)
            return
        self._start_prompt(text)

    async def steer(self, text: str) -> None:
        await self.send(text)

    def _start_prompt(self, text: str) -> None:
        if not self._inflight:
            self._buf = ""
            self._last_text = ""
            self._errors = []
            self._stop = "end_turn"
            self._q.put_nowait({"type": "user", "runner": "acp"})
        self._inflight += 1
        self._spawn(self._run_prompt(text, self.session_id), "acp-prompt")

    async def _run_prompt(self, text: str, sid: str) -> None:
        params = {"sessionId": sid, "prompt": [{"type": "text", "text": text}]}
        try:
            res = await self.call("session/prompt", params, timeout=None)
            stop = str(res.get("stopReason") or "end_turn")
            if stop != "end_turn" or self._stop == "end_turn":
                self._stop = stop
            if isinstance(res.get("usage"), Mapping):
                self._usage = dict(res["usage"])
        except RuntimeError as exc:
            msg = str(exc)
            if WAITING_PERMISSION_TOKEN in msg:
                self._held.append(text)
            else:
                self._errors.append(msg[:500])
                self._stop = "error"
        finally:
            self._inflight -= 1
            if self._inflight == 0:
                self._flush_text()
                if self._held and not self.closed.is_set() and self._stop != "cancelled":
                    self._start_prompt(self._held.pop(0))
                else:
                    self._held.clear()
                    self._q.put_nowait(self._build_result())

    def _flush_text(self) -> None:
        if self._buf.strip():
            self._last_text = self._buf
        self._buf = ""

    def _build_result(self) -> dict[str, Any]:
        stop = self._stop
        subtype = {"end_turn": "success", "cancelled": "error_during_execution"}.get(stop, "error")
        errors = list(self._errors) or ([f"ACP turn ended with stopReason={stop}"] if subtype == "error" else [])
        return {
            "type": "result",
            "subtype": subtype,
            "is_error": subtype != "success",
            "text": self._last_text,
            "result": self._last_text,
            "errors": errors,
            "num_turns": 1,
            "usage": dict(self._usage),
            "runner": "acp",
            "profile": self.profile.name,
        }

    async def interrupt(self) -> None:
        if self.proc is not None and self._inflight:
            self._held.clear()
            with contextlib.suppress(Exception):
                self._write({"method": "session/cancel", "params": {"sessionId": self.session_id}})

    async def raw_events(self) -> AsyncIterator[dict[str, Any]]:
        while True:
            msg = await self._q.get()
            if msg is None:
                if self._stdout_error is not None:
                    raise self._closed_error()
                return
            yield msg

    async def close(self, *, interrupt: bool = False) -> None:
        if self.closed.is_set():
            return
        pid = self.pid
        try:
            if interrupt:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self.interrupt(), 5.0)
            if self.proc is not None and self.proc.stdin is not None:
                with contextlib.suppress(Exception):
                    self.proc.stdin.close()
            if self.proc is not None:
                wait_s = 1.5 if interrupt else 3.0
                with contextlib.suppress(asyncio.TimeoutError, ProcessLookupError):
                    await asyncio.wait_for(self.proc.wait(), wait_s)
        finally:
            job = self._job
            self._job = None
            if pid and self.proc is not None:
                await _kill_pid(pid, grace=2.0, proc=self.proc, job=job, process_group=not is_windows())
            elif job is not None:
                job.close()
            self.closed.set()
            cur_task = asyncio.current_task()
            to_cancel = [t for t in list(self._tasks) if t is not cur_task]
            for t in to_cancel:
                t.cancel()
            if to_cancel:
                await asyncio.gather(*to_cancel, return_exceptions=True)
            if self.proc is not None and self.proc.returncode is not None:
                transport = getattr(self.proc, "_transport", None)
                if transport is not None and hasattr(transport, "close"):
                    with contextlib.suppress(Exception):
                        transport.close()
            self._q.put_nowait(None)

    # ── Incoming ACP Notifications & Permission Requests ──
    @staticmethod
    def _merge_tool_call_dict(base: Mapping[str, Any], delta: Mapping[str, Any]) -> dict[str, Any]:
        out = dict(base)
        for key in ("toolCallId", "kind", "name", "title", "locations"):
            val = delta.get(key)
            if val is None or val == "" or val == []:
                continue
            if key == "kind" and str(val).lower() == "other" and out.get("kind") not in (None, "", "other"):
                continue
            out[key] = val
        if isinstance(delta.get("rawInput"), Mapping) and delta["rawInput"]:
            merged_raw = dict(out.get("rawInput") or {}) if isinstance(out.get("rawInput"), Mapping) else {}
            merged_raw.update(delta["rawInput"])
            out["rawInput"] = merged_raw
        if isinstance(delta.get("_meta"), Mapping) and delta["_meta"]:
            merged_meta = dict(out.get("_meta") or {}) if isinstance(out.get("_meta"), Mapping) else {}
            merged_meta.update(delta["_meta"])
            out["_meta"] = merged_meta
        for key, val in delta.items():
            if key not in ("toolCallId", "kind", "name", "title", "locations", "rawInput", "_meta") and val is not None:
                out[key] = val
        return out

    def _record_tool_call_update(self, update: dict[str, Any]) -> None:
        tc_id = str(update.get("toolCallId") or "").strip()
        if not tc_id:
            return
        status = str(update.get("status") or "").lower()
        if status in ("completed", "failed", "cancelled"):
            self._tool_calls.pop(tc_id, None)
            return
        self._tool_calls[tc_id] = self._merge_tool_call_dict(self._tool_calls.get(tc_id) or {}, update)
        while len(self._tool_calls) > 256:
            oldest = next(iter(self._tool_calls))
            if oldest == tc_id:
                break
            self._tool_calls.pop(oldest, None)

    def _merge_tool_call(self, tc: dict[str, Any]) -> dict[str, Any]:
        tc_id = str(tc.get("toolCallId") or "").strip()
        cached = self._tool_calls.get(tc_id) if tc_id else None
        if not cached:
            return tc
        return self._merge_tool_call_dict(cached, tc)

    def _on_notification(self, msg: dict[str, Any]) -> None:
        if msg.get("method") != "session/update" or self._replaying:
            return
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        update = params.get("update") if isinstance(params.get("update"), dict) else {}
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content") if isinstance(update.get("content"), dict) else {}
            chunk = str(content.get("text") or "")
            self._buf += chunk
            if chunk:
                self._q.put_nowait({"type": "text", "text": chunk, "runner": "acp"})
            return
        if kind in ("tool_call", "tool_call_update"):
            self._flush_text()
            self._record_tool_call_update(update)
        if kind == "usage_update":
            if isinstance(update.get("usage"), Mapping):
                self.session_usage.update(update["usage"])
            for field_name in ("used", "size", "cost"):
                if field_name in update and update[field_name] is not None:
                    self.session_usage[field_name] = update[field_name]
        if kind == "config_option_update" and isinstance(update.get("configOptions"), list):
            self.config_options = list(update["configOptions"])
        if kind in ("available_commands_update", "session_info_update", "agent_thought_chunk", "current_mode_update"):
            return
        self._q.put_nowait({"type": "acp", "update": update})

    async def _evaluate_permission(self, tool_name: str, tool_input: dict[str, Any], tc: dict[str, Any]) -> tuple[bool, str]:
        if self._can_use_tool is not None:
            res = await self._can_use_tool(
                tool_name,
                tool_input,
                {"tool_call_id": str(tc.get("toolCallId") or ""), "profile": self.profile.name},
            )
            if isinstance(res, ApprovalDecision):
                return res.action == "allow", "" if res.action == "allow" else res.reason
            behavior = getattr(res, "behavior", None)
            if behavior is not None:
                return behavior == "allow", "" if behavior == "allow" else str(getattr(res, "message", "") or "")
            return bool(res), ""
        if self._approval_policy is not None:
            if tool_name == "Bash":
                dec = self._approval_policy.decide_command(
                    self._task,
                    str(tool_input.get("command") or ""),
                    mode=self.permission_mode,
                    workdir=self.cwd,
                    cwd=tool_input.get("cwd"),
                    metadata=tool_input,
                )
            elif tool_name in ("Write", "Edit"):
                dec = self._approval_policy.decide_write(
                    self._task,
                    str(tool_input.get("file_path") or ""),
                    mode=self.permission_mode,
                    workdir=self.cwd,
                    metadata=tool_input,
                )
            elif tool_name in ("Read", "Grep"):
                dec = ApprovalDecision("allow", "read-only ACP tool", tier="readonly")
            else:
                dec = ApprovalDecision("ask", f"tool {tool_name} requires approval", tier="escalate")
            return dec.action == "allow", "" if dec.action == "allow" else dec.reason
        return True, ""

    async def _on_request(self, msg: dict[str, Any]) -> None:
        rid = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method != "session/request_permission":
            self._reply(rid, error=f"unsupported client method: {method}")
            return
        tc = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        tc = self._merge_tool_call(tc)
        opts = [o for o in (params.get("options") or []) if isinstance(o, dict)]
        # Strictly pick one-time permission options; never fall back to allow_always / reject_always.
        allow_opt = next((o for o in opts if o.get("kind") == "allow_once"), None)
        deny_opt = next((o for o in opts if o.get("kind") == "reject_once"), None)
        self._perm_waiting += 1
        ok, reason = False, ""
        try:
            tool_name, tool_input = normalize_tool_call(tc)
            ok, reason = await self._evaluate_permission(tool_name, tool_input, tc)
        except asyncio.CancelledError:
            self._reply(rid, {"outcome": {"outcome": "cancelled"}})
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("ACP permission evaluation error")
            ok, reason = False, f"approval error: {exc!r}"
        finally:
            self._perm_waiting -= 1

        pick = allow_opt if ok else deny_opt
        if pick is None:
            self._reply(rid, {"outcome": {"outcome": "cancelled"}})
        else:
            self._reply(rid, {"outcome": {"outcome": "selected", "optionId": pick.get("optionId")}})
