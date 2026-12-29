"""Generic Codex ``app-server`` stdio JSON-RPC adapter implementing ``ExecutorAdapter``."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shlex
import subprocess
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import __version__
from .._platform import WindowsJobObject, create_process_job, is_windows, resolve_executable, subprocess_creation_flags
from ..approval import _cmd_head, unwrap_shell_command
from ..protocols import ApprovalDecision, ApprovalPolicy
from ..stream_lines import (
    DEFAULT_MAX_STDERR_LINE_BYTES,
    DEFAULT_STREAM_LIMIT,
    iter_stream_lines,
    max_stdout_line_bytes,
)
from .acp import _kill_pid

logger = logging.getLogger("dispatchd.adapters.codex")

DEFAULT_MODEL: str | None = None
DEFAULT_EFFORT: str | None = None
EFFORT_MAP: dict[str, str] = {
    "none": "low",
    "minimal": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "max",
    "ultra": "max",
    "persistent": "max",
}
KEY_ENV = "DISPATCHD_EXEC_MCP_TOKEN"


@dataclass(frozen=True)
class CodexConfig:
    """Configuration for launching ``codex app-server``."""

    binary: str | None = None
    default_model: str | None = DEFAULT_MODEL
    default_effort: str | None = DEFAULT_EFFORT
    permission_mode: str = "auto"
    context_window: int | None = None
    require_chatgpt_account: bool = False
    drop_env_keys: tuple[str, ...] = ()
    extra_env: dict[str, str] = field(default_factory=dict)

    def resolved_binary(self) -> str:
        raw = (self.binary or "").strip() or os.environ.get("DISPATCHD_CODEX_BIN", "").strip()
        if raw:
            return resolve_executable(raw)
        return resolve_executable("codex")


def strip_shell(cmd: str) -> str:
    """Unwrap safe outer POSIX (``sh -lc``) or Windows (``cmd /c``, ``powershell -Command``) wrappers."""
    s = (cmd or "").strip()
    inner, kind = unwrap_shell_command(s, for_readonly=True)
    if kind in ("posix", "cmd", "powershell"):
        return inner
    return s


def turn_policy(mode: str) -> tuple[str, dict[str, Any], str]:
    """Map dispatchd permission_mode to Codex approvalPolicy and sandbox policy."""
    if mode == "plan":
        return "untrusted", {"type": "readOnly", "networkAccess": True}, "read-only"
    return "untrusted", {"type": "dangerFullAccess"}, "danger-full-access"


class CodexAppServerAdapter:
    """Bidirectional Codex ``app-server`` session implementing ``ExecutorAdapter``."""

    kind = "codex"

    def __init__(
        self,
        *,
        cwd: str,
        session_id: str | None = None,
        resume: bool = False,
        model: str | None = None,
        effort: str | None = None,
        system_append: str = "",
        mcp_url: str | None = None,
        mcp_token: str = "",
        mcp_server_name: str = "dispatchd_exec",
        approval_policy: ApprovalPolicy | None = None,
        can_use_tool: Callable[[str, dict[str, Any], dict[str, Any]], Awaitable[Any]] | None = None,
        config: CodexConfig | None = None,
        stderr_path: Path | None = None,
        cli_auth_file: str | None = None,
        cli_task_id: str | None = None,
        task: Any = None,
    ) -> None:
        self.config = config or CodexConfig()
        self.cwd = str(Path(cwd).expanduser())
        self.session_id = session_id or ""
        self._want_resume = bool(resume and session_id)
        cfg_model = (self.config.default_model or "").strip() or None
        self.model: str | None = (model or "").strip() or cfg_model
        raw_effort = str(effort or "").strip().lower()
        cfg_effort = EFFORT_MAP.get(str(self.config.default_effort or "").strip().lower())
        mapped_effort = EFFORT_MAP.get(raw_effort) if raw_effort else None
        if raw_effort and mapped_effort is None:
            logger.warning("Ignoring unknown Codex reasoning effort %r; falling back to default %r", effort, cfg_effort)
        self.effort: str | None = mapped_effort if mapped_effort is not None else cfg_effort
        self.system_append = system_append
        self.mcp_url = mcp_url
        self._mcp_token = mcp_token
        self.mcp_server_name = mcp_server_name
        self._approval_policy = approval_policy
        self._can_use_tool = can_use_tool
        self.stderr_path = stderr_path
        self.cli_auth_file = cli_auth_file
        self.cli_task_id = cli_task_id
        self._task = task

        self.permission_mode = self.config.permission_mode
        self.account: dict[str, Any] | None = None
        self.resumed = False
        self.closed = asyncio.Event()
        self.proc: asyncio.subprocess.Process | None = None
        self.turn_id: str | None = None
        self._nid = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._items: dict[str, dict[str, Any]] = {}
        self._last_text: dict[str, str] = {}
        self._stderr_bytes = 0
        self.last_io_at = 0.0
        self.stdout_bytes = 0
        self.io_events = 0
        self._stdout_error: Exception | None = None
        self._stdout_eof = False
        self._max_stdout_line_bytes: int | None = None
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

    def _argv(self) -> list[str]:
        argv = [self.config.resolved_binary(), "app-server", "-c", "notify=[]"]
        if self.config.context_window:
            argv += ["-c", f"model_context_window={int(self.config.context_window)}"]
        if self.mcp_url:
            argv += [
                "-c",
                f"mcp_servers.{self.mcp_server_name}.url={json.dumps(self.mcp_url)}",
                "-c",
                f"mcp_servers.{self.mcp_server_name}.bearer_token_env_var={json.dumps(KEY_ENV)}",
            ]
        return argv

    def _env(self) -> dict[str, str]:
        drop = set(self.config.drop_env_keys) | {
            "DISPATCHD_ENV_FILE",
            "HTTP_AGENT_API_KEY",
        }
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in drop
            and not k.startswith(("DISPATCHD_SERVER_", "DISPATCHD_WEBHOOK_"))
        }
        env.update(self.config.extra_env)
        if is_windows():
            env.setdefault("PYTHONUTF8", "1")
            env.setdefault("PYTHONIOENCODING", "utf-8")
        if self._mcp_token:
            env[KEY_ENV] = self._mcp_token
        if self.cli_auth_file:
            env["DISPATCHD_CLI_AUTH_FILE"] = self.cli_auth_file
        if self.cli_task_id:
            env["DISPATCHD_CLI_TASK_ID"] = self.cli_task_id
        return env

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
            err = RuntimeError(f"codex stdout error: {self._stdout_error}")
            err.__cause__ = self._stdout_error
            return err
        rc = self.proc.returncode if self.proc is not None else None
        return RuntimeError(f"codex app-server exited (exit={rc})" if rc is not None else "codex app-server closed")

    async def _read_stdout(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        reader_err: Exception | None = None
        try:
            async for line in iter_stream_lines(
                self.proc.stdout,
                max_line_bytes=max_stdout_line_bytes(self._max_stdout_line_bytes),
                stream_name="codex stdout",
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
                if "method" not in msg and "id" in msg:
                    fut = self._pending.pop(msg["id"], None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
                elif "id" in msg:
                    self._spawn(self._on_request(msg), f"codex-req-{msg.get('id')}")
                else:
                    self._on_notification(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            reader_err = exc
            logger.error("Codex stdout reader error: %s", exc)
        finally:
            self._stdout_eof = True
            if reader_err is None and not self.closed.is_set():
                if self.proc is not None and self.proc.returncode is None:
                    with contextlib.suppress(asyncio.TimeoutError, ProcessLookupError, OSError):
                        await asyncio.wait_for(self.proc.wait(), timeout=0.25)
                rc = self.proc.returncode if self.proc is not None else None
                if self.turn_id is not None or bool(self._pending) or (rc is not None and rc != 0):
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
                stream_name="codex stderr",
            ):
                self._stderr(line.decode(errors="replace"))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            pass

    def _write(self, payload: dict[str, Any]) -> None:
        if self.proc is None or self.proc.stdin is None or self.proc.stdin.is_closing():
            raise RuntimeError("codex app-server is not connected")
        self.proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))

    async def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 120.0) -> dict[str, Any]:
        if self._stdout_eof or self._stdout_error is not None:
            raise self._closed_error()
        self._nid += 1
        rid = self._nid
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            self._write({"id": rid, "method": method, "params": params or {}})
            resp = await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(rid, None)
        if resp.get("error"):
            err = resp["error"]
            raise RuntimeError(f"codex {method} failed: {err.get('message') if isinstance(err, dict) else err}")
        return resp.get("result") or {}

    def _reply(self, rid: Any, result: dict[str, Any] | None = None, *, error: str | None = None) -> None:
        with contextlib.suppress(RuntimeError, ConnectionError):
            if error is not None:
                self._write({"id": rid, "error": {"code": -32601, "message": error}})
            else:
                self._write({"id": rid, "result": result or {}})

    def _thread_params(self) -> dict[str, Any]:
        ap, _, sandbox = turn_policy(self.permission_mode)
        params: dict[str, Any] = {
            "cwd": self.cwd,
            "approvalPolicy": ap,
            "approvalsReviewer": "user",
            "sandbox": sandbox,
            "developerInstructions": self.system_append or None,
        }
        if self.model:
            params["model"] = self.model
        return params

    async def connect(self) -> dict[str, Any]:
        self._stdout_error = None
        self._stdout_eof = False
        spawn_kwargs: dict[str, Any] = {
            "cwd": self.cwd,
            "env": self._env(),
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
        self.proc = await asyncio.create_subprocess_exec(*self._argv(), **spawn_kwargs)
        self._job = create_process_job(self.proc.pid)
        self._spawn(self._read_stdout(), "codex-stdout")
        self._spawn(self._read_stderr(), "codex-stderr")
        try:
            await self.call(
                "initialize",
                {
                    "clientInfo": {"name": "dispatchd", "title": "dispatchd", "version": __version__},
                    "capabilities": {"experimentalApi": True},
                },
                timeout=60.0,
            )
            self._write({"method": "initialized"})
            acc_res = await self.call("account/read", {}, timeout=60.0)
            acc = (acc_res.get("account") or {}) if isinstance(acc_res, dict) else {}
            self.account = dict(acc) if isinstance(acc, dict) else {}
            if self.config.require_chatgpt_account and str(self.account.get("type") or "") != "chatgpt":
                raise RuntimeError(f"Codex ChatGPT account required, got {self.account.get('type')!r}")

            if self._want_resume and self.session_id:
                res = await self.call(
                    "thread/resume",
                    {"threadId": self.session_id, **self._thread_params()},
                    timeout=120.0,
                )
                self.resumed = True
            else:
                res = await self.call("thread/start", self._thread_params(), timeout=120.0)
                thread_val = res.get("thread") if isinstance(res, dict) else None
                tid = str(thread_val.get("id") or "") if isinstance(thread_val, dict) else ""
                if not tid:
                    raise RuntimeError("codex thread/start returned no thread id")
                self.session_id = tid
        except BaseException:
            await self.close(interrupt=False)
            raise
        res_map = res if isinstance(res, dict) else {}
        thread_obj = res_map.get("thread") if isinstance(res_map.get("thread"), dict) else {}
        res_model = res_map.get("model")
        thr_model = thread_obj.get("model")
        server_model = (
            (res_model.strip() or None if isinstance(res_model, str) else None)
            or (thr_model.strip() or None if isinstance(thr_model, str) else None)
        )
        init_ev = {
            "type": "system",
            "subtype": "init",
            "runner": "codex",
            "model": self.model or server_model,
            "session_id": self.session_id,
            "account": self.account,
        }
        await self._q.put(init_ev)
        return init_ev

    def _turn_params(self, text: str) -> dict[str, Any]:
        ap, sp, _ = turn_policy(self.permission_mode)
        params: dict[str, Any] = {
            "threadId": self.session_id,
            "input": [{"type": "text", "text": text, "text_elements": []}],
            "approvalPolicy": ap,
            "approvalsReviewer": "user",
            "sandboxPolicy": sp,
        }
        if self.model:
            params["model"] = self.model
        if self.effort:
            params["effort"] = self.effort
        return params

    async def send(self, text: str) -> None:
        if self.proc is None:
            raise RuntimeError("CodexAppServerAdapter is not connected")
        if self.turn_id:
            try:
                await self.call(
                    "turn/steer",
                    {
                        "threadId": self.session_id,
                        "expectedTurnId": self.turn_id,
                        "input": [{"type": "text", "text": text, "text_elements": []}],
                    },
                )
                return
            except RuntimeError:
                pass
        res = await self.call("turn/start", self._turn_params(text))
        self.turn_id = str(((res.get("turn") or {}).get("id")) or "") or None

    async def steer(self, text: str) -> None:
        await self.send(text)

    async def set_model(self, model: str | None) -> None:
        cleaned = (model or "").strip()
        if cleaned:
            self.model = cleaned

    async def set_permission_mode(self, mode: str) -> None:
        self.permission_mode = str(mode or "default")

    async def interrupt(self) -> None:
        if self.proc is not None and self.turn_id:
            with contextlib.suppress(Exception):
                await self.call("turn/interrupt", {"threadId": self.session_id, "turnId": self.turn_id}, timeout=10.0)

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

    def _on_notification(self, msg: dict[str, Any]) -> None:
        meth = str(msg.get("method") or "")
        p = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        tid = str(p.get("threadId") or (p.get("thread") or {}).get("id") or "")
        child = bool(tid) and tid != self.session_id
        if meth in ("item/started", "item/completed"):
            it = p.get("item") if isinstance(p.get("item"), dict) else {}
            if it.get("id"):
                if meth == "item/started":
                    self._items[str(it["id"])] = it
                else:
                    self._items.pop(str(it["id"]), None)
            if it.get("type") == "agentMessage" and meth == "item/completed" and not child:
                txt = str(it.get("text") or "")
                self._last_text[str(p.get("turnId") or "")] = txt
                if txt:
                    self._q.put_nowait({"type": "text", "text": txt, "runner": "codex"})
        if meth == "turn/started" and not child:
            self.turn_id = str((p.get("turn") or {}).get("id") or "") or self.turn_id
            self._q.put_nowait({"type": "user", "runner": "codex"})
            return
        if meth == "turn/completed" and not child:
            turn = p.get("turn") if isinstance(p.get("turn"), dict) else {}
            if str(turn.get("id") or "") == (self.turn_id or ""):
                self.turn_id = None
            status = str(turn.get("status") or "")
            text = self._last_text.pop(str(turn.get("id") or ""), "")
            err = turn.get("error") if isinstance(turn.get("error"), dict) else None
            errors = [str(err.get("message") or "")] if err else []
            self._q.put_nowait({
                "type": "result",
                "subtype": {"completed": "success", "interrupted": "error_during_execution"}.get(status, "error"),
                "is_error": status != "completed",
                "text": text,
                "result": text,
                "errors": errors,
                "turn_id": turn.get("id"),
                "runner": "codex",
            })
            return
        if meth in (
            "item/agentMessage/delta",
            "item/reasoning/summaryTextDelta",
            "item/reasoning/textDelta",
            "item/commandExecution/outputDelta",
            "item/fileChange/outputDelta",
            "mcpServer/startupStatus/updated",
            "thread/status/changed",
        ):
            return
        self._q.put_nowait({"type": "codex", "method": meth, "params": p})

    async def _evaluate(self, tool_name: str, inp: dict[str, Any], item_id: str, thread_id: str) -> tuple[bool, str]:
        if self._can_use_tool is not None:
            res = await self._can_use_tool(tool_name, inp, {"item_id": item_id, "thread_id": thread_id})
            if isinstance(res, ApprovalDecision):
                return res.action == "allow", "" if res.action == "allow" else res.reason
            if getattr(res, "behavior", None) is not None:
                return res.behavior == "allow", "" if res.behavior == "allow" else str(getattr(res, "message", "") or "")
            return bool(res), ""
        if self._approval_policy is not None:
            if tool_name == "Bash":
                dec = self._approval_policy.decide_command(
                    self._task,
                    str(inp.get("command") or ""),
                    mode=self.permission_mode,
                    workdir=self.cwd,
                    cwd=inp.get("cwd"),
                    metadata=inp,
                )
            elif tool_name == "Write":
                dec = self._approval_policy.decide_write(
                    self._task,
                    str(inp.get("file_path") or ""),
                    mode=self.permission_mode,
                    workdir=self.cwd,
                    metadata=inp,
                )
            else:
                dec = ApprovalDecision("ask", f"tool {tool_name} requires approval", tier="escalate")
            return dec.action == "allow", "" if dec.action == "allow" else dec.reason
        return True, ""

    async def _on_request(self, msg: dict[str, Any]) -> None:
        rid = msg.get("id")
        meth = str(msg.get("method") or "")
        p = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        item_id = str(p.get("itemId") or "")
        thread_id = str(p.get("threadId") or "")
        try:
            if meth == "item/commandExecution/requestApproval":
                raw = p.get("command")
                if isinstance(raw, list):
                    cmd_parts = [str(x) for x in raw]
                    head = _cmd_head(cmd_parts[0]) if cmd_parts else ""
                    if (
                        len(cmd_parts) == 3
                        and head in ("sh", "bash", "zsh", "dash")
                        and cmd_parts[1] in ("-c", "-lc")
                    ):
                        cmd = cmd_parts[2]
                    elif head in ("cmd", "powershell", "pwsh"):
                        cmd = subprocess.list2cmdline(cmd_parts)
                    else:
                        cmd = subprocess.list2cmdline(cmd_parts) if is_windows() else shlex.join(cmd_parts)
                else:
                    cmd = str(raw or "")
                if not cmd:
                    cmd = str((self._items.get(item_id) or {}).get("command") or "")
                inp = {
                    "command": strip_shell(cmd),
                    "description": str(p.get("reason") or ""),
                    "cwd": p.get("cwd") or (self._items.get(item_id) or {}).get("cwd"),
                }
                ok, _ = await self._evaluate("Bash", inp, item_id, thread_id)
                self._reply(rid, {"decision": "accept" if ok else "decline"})
            elif meth == "item/fileChange/requestApproval":
                changes = (self._items.get(item_id) or {}).get("changes") or []
                paths: list[str] = []
                for c in changes:
                    if isinstance(c, dict):
                        for x in (
                            c.get("path"),
                            (c.get("kind") or {}).get("move_path") if isinstance(c.get("kind"), dict) else None,
                        ):
                            if x and str(x) not in paths:
                                paths.append(str(x))
                if p.get("grantRoot") and str(p["grantRoot"]) not in paths:
                    paths.append(str(p["grantRoot"]))
                if not paths:
                    paths = [""]
                ok = True
                for path in paths:
                    ok, _ = await self._evaluate("Write", {"file_path": path}, item_id, thread_id)
                    if not ok:
                        break
                self._reply(rid, {"decision": "accept" if ok else "decline"})
            elif meth == "mcpServer/elicitation/request":
                ok = str(p.get("serverName") or "") == self.mcp_server_name
                self._reply(rid, {"action": "accept" if ok else "decline", "content": {} if ok else None})
            else:
                self._reply(rid, error=f"unsupported Codex request: {meth}")
        except asyncio.CancelledError:
            self._reply(rid, {"decision": "cancel"})
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("Codex request handler error (%s)", meth)
            self._reply(rid, error=f"approval error: {exc}")
