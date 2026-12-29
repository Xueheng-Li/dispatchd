"""Tests for ClaudeCodeAdapter, CodexAppServerAdapter, and HttpAgentAdapter."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
import pytest

from dispatchd import __version__
from dispatchd.adapters.claude import ClaudeCodeAdapter, ClaudeCodeConfig, write_mcp_config
from dispatchd.adapters.codex import CodexAppServerAdapter, CodexConfig, strip_shell, turn_policy
from dispatchd.adapters.http_agent import HttpAgentAdapter, HttpAgentConfig, parse_sse_lines
from dispatchd.approval import DefaultApprovalPolicy
from dispatchd.protocols import ExecutorAdapter

FAKE_CODEX_APP_SERVER = r"""
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

thread_has_model = None
init_client_version = None

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    meth = msg.get("method", "")
    params = msg.get("params") or {}
    if meth == "initialize":
        init_client_version = (params.get("clientInfo") or {}).get("version")
        send({"id": rid, "result": {"ok": True}})
    elif meth == "account/read":
        send({"id": rid, "result": {"account": {"type": "chatgpt", "planType": "pro"}}})
    elif meth == "thread/start":
        thread_has_model = "model" in params
        send({"id": rid, "result": {"thread": {"id": "thr-001", "model": "server-default-model"}}})
    elif meth == "turn/start":
        turn_meta = f"v={init_client_version}/tm={thread_has_model}/m={'model' in params}/e={'effort' in params}"
        send({"id": rid, "result": {"turn": {"id": "turn-1"}}})
        send({"method": "turn/started", "params": {"threadId": "thr-001", "turn": {"id": "turn-1"}}})
        send({
            "id": 900,
            "method": "item/commandExecution/requestApproval",
            "params": {"threadId": "thr-001", "itemId": "it-1", "command": "/bin/sh -lc 'git status'"},
        })
        dec1 = json.loads(sys.stdin.readline())["result"]["decision"]
        send({
            "id": 901,
            "method": "item/commandExecution/requestApproval",
            "params": {"threadId": "thr-001", "itemId": "it-2", "command": "/bin/sh -lc 'sudo id'"},
        })
        dec2 = json.loads(sys.stdin.readline())["result"]["decision"]
        send({
            "method": "item/completed",
            "params": {
                "threadId": "thr-001",
                "turnId": "turn-1",
                "item": {"id": "msg-1", "type": "agentMessage", "text": f"codex:{dec1}/{dec2}:{turn_meta}"},
            },
        })
        send({
            "method": "turn/completed",
            "params": {"threadId": "thr-001", "turn": {"id": "turn-1", "status": "completed"}},
        })
"""


def test_claude_adapter_config_and_0600_mcp_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_bin = tmp_path / ("claude.exe" if os.name == "nt" else "claude")
    fake_bin.write_text("", encoding="utf-8")

    monkeypatch.delenv("DISPATCHD_CLAUDE_BIN", raising=False)
    default_cfg = ClaudeCodeConfig()
    assert default_cfg.resolved_binary() is None

    monkeypatch.setenv("DISPATCHD_CLAUDE_BIN", str(fake_bin))
    assert default_cfg.resolved_binary() == str(fake_bin)
    # Whitespace-only binary must fall through to DISPATCHD_CLAUDE_BIN
    assert ClaudeCodeConfig(binary="   ").resolved_binary() == str(fake_bin)
    monkeypatch.delenv("DISPATCHD_CLAUDE_BIN", raising=False)

    cfg = ClaudeCodeConfig(binary=str(fake_bin), default_model="claude-sonnet-4")
    adapter = ClaudeCodeAdapter(cwd=str(tmp_path), config=cfg, approval_policy=DefaultApprovalPolicy())
    assert isinstance(adapter, ExecutorAdapter)
    assert cfg.resolved_binary() == str(fake_bin)

    # Verify build_options omits cli_path when unset and passes it when explicitly configured
    import types

    captured: list[dict[str, Any]] = []

    class _FakeOptions:
        def __init__(self, **kw: Any) -> None:
            captured.append(kw)

    fake_sdk = types.SimpleNamespace(ClaudeAgentOptions=_FakeOptions, HookMatcher=object)
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", fake_sdk)

    ClaudeCodeAdapter(cwd=str(tmp_path), approval_policy=DefaultApprovalPolicy()).build_options()
    assert "cli_path" not in captured[-1]
    adapter.build_options()
    assert captured[-1]["cli_path"] == str(fake_bin)

    mcp_path = tmp_path / "mcp" / "exec.json"
    written = write_mcp_config(mcp_path, "dispatchd_exec", "http://127.0.0.1:8420/mcp/executor/", "tok-123")
    assert Path(written).is_file()
    if os.name != "nt":
        mode = stat.S_IMODE(os.stat(mcp_path).st_mode)
        assert mode == 0o600
    data = json.loads(mcp_path.read_text(encoding="utf-8"))
    assert data["mcpServers"]["dispatchd_exec"]["headers"]["Authorization"] == "Bearer tok-123"


def test_codex_helpers() -> None:
    assert strip_shell("/bin/zsh -lc 'git status'") == "git status"
    assert strip_shell("pytest -q") == "pytest -q"
    assert turn_policy("plan")[2] == "read-only"
    assert turn_policy("auto")[2] == "danger-full-access"

    default_adapter = CodexAppServerAdapter(cwd=".")
    assert default_adapter.model is None
    assert default_adapter.effort is None
    assert "model" not in default_adapter._thread_params()
    assert "model" not in default_adapter._turn_params("hi")
    assert "effort" not in default_adapter._turn_params("hi")

    explicit_adapter = CodexAppServerAdapter(cwd=".", model="  custom-model  ", effort="ultra")
    assert explicit_adapter._thread_params()["model"] == "custom-model"
    assert explicit_adapter._turn_params("hi")["model"] == "custom-model"
    assert explicit_adapter._turn_params("hi")["effort"] == "max"

    # Invalid effort must fall back to config.default_effort rather than clobbering it
    fallback_adapter = CodexAppServerAdapter(
        cwd=".",
        effort="unknown-tier",
        config=CodexConfig(default_effort="medium"),
    )
    assert fallback_adapter.effort == "medium"


@pytest.mark.asyncio
async def test_codex_app_server_adapter_e2e(tmp_path: Path) -> None:
    # Build a thin executable wrapper that runs FAKE_CODEX_APP_SERVER with python
    script = tmp_path / "fake_codex.py"
    script.write_text(FAKE_CODEX_APP_SERVER, encoding="utf-8")
    if os.name == "nt":
        wrapper = tmp_path / "codex.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" -u "{script}" %*\r\n', encoding="utf-8")
    else:
        wrapper = tmp_path / "codex"
        wrapper.write_text(
            f"#!{sys.executable}\nimport runpy, sys\nrunpy.run_path({str(script)!r}, run_name='__main__')\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)

    adapter = CodexAppServerAdapter(
        cwd=str(tmp_path),
        config=CodexConfig(binary=str(wrapper), require_chatgpt_account=True),
        approval_policy=DefaultApprovalPolicy(),
    )
    assert isinstance(adapter, ExecutorAdapter)
    init_ev = await adapter.connect()
    try:
        assert init_ev["session_id"] == "thr-001"
        assert init_ev["model"] == "server-default-model"
        assert adapter.model is None
        await adapter.send("run checks")
        res = None
        async for ev in adapter.raw_events():
            if ev.get("type") == "result":
                res = ev
                break
        assert res is not None and res["subtype"] == "success"
        assert res["result"] == f"codex:accept/decline:v={__version__}/tm=False/m=False/e=False"
        await adapter.set_model("   ")
        assert adapter.model is None
        await adapter.set_model("  next-model  ")
        assert adapter.model == "next-model"
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_http_agent_adapter_e2e_sse_steer_and_approval() -> None:
    received: dict[str, Any] = {"steers": [], "approvals": [], "stopped": False}

    async def create_session(req: web.Request) -> web.Response:
        body = await req.json()
        return web.json_response({"session": {"id": body["id"]}})

    async def create_run(req: web.Request) -> web.Response:
        received["idem"] = req.headers.get("Idempotency-Key")
        return web.json_response({"run_id": "run-42"})

    async def steer_run(req: web.Request) -> web.Response:
        received["steers"].append((await req.json())["input"])
        return web.json_response({"ok": True})

    async def stop_run(_req: web.Request) -> web.Response:
        received["stopped"] = True
        return web.json_response({"ok": True})

    async def approve_run(req: web.Request) -> web.Response:
        received["approvals"].append(await req.json())
        return web.json_response({"ok": True})

    async def run_events(_req: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(_req)
        await resp.write(b'id: 1\nevent: approval.requested\ndata: {"command":"rm -f /tmp/x","request_id":"req-1"}\n\n')
        await resp.write(b'id: 2\nevent: run.completed\ndata: {"output":"all done"}\n\n')
        await resp.write_eof()
        return resp

    app = web.Application()
    app.router.add_post("/api/sessions", create_session)
    app.router.add_post("/v1/runs", create_run)
    app.router.add_post("/v1/runs/{rid}/steer", steer_run)
    app.router.add_post("/v1/runs/{rid}/stop", stop_run)
    app.router.add_post("/v1/runs/{rid}/approval", approve_run)
    app.router.add_get("/v1/runs/{rid}/events", run_events)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    try:
        adapter = HttpAgentAdapter(
            config=HttpAgentConfig(base_url=f"http://127.0.0.1:{port}", api_key="k-http"),
            title="http task",
        )
        assert isinstance(adapter, ExecutorAdapter)
        await adapter.connect()
        rid = await adapter.send("start", idempotency_key="idem-1")
        assert rid == "run-42" and received["idem"] == "idem-1"
        await adapter.steer("hurry")
        assert received["steers"] == ["hurry"]

        events: list[dict[str, Any]] = []
        async for ev in adapter.raw_events():
            events.append(ev)
            if ev.get("type") == "approval_request":
                await ev["respond"](DefaultApprovalPolicy().decide_command(None, "ls"))
        assert any(e.get("type") == "result" and e.get("text") == "all done" for e in events)
        assert received["approvals"] == [{"choice": "once", "request_id": "req-1"}]
        await adapter.close(interrupt=True)
        assert received["stopped"] is True
    finally:
        await runner.cleanup()


def test_parse_sse_lines() -> None:
    ev = parse_sse_lines(["id: 7", "event: run.completed", 'data: {"output":"ok"}'])
    assert ev == {"output": "ok", "event": "run.completed", "id": "7"}


def test_pyproject_and_package_version_in_sync() -> None:
    import tomllib

    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    if pyproject.is_file():
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        assert data["project"]["version"] == __version__
