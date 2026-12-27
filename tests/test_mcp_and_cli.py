"""Tests for 9+1 compact supervisor MCP, 4-tool executor MCP, and stdlib dispatchd-cli."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import httpx
import pytest

from dispatchd import CoreSettings, CoreTaskService, create_core_app
from dispatchd.cli import exec_cli
from dispatchd.mcp import (
    EXEC_CORE_ORDER,
    PARAM_MAX_BYTES,
    SUPERVISOR_RESIDENT_TOOLS,
    build_core_executor_mcp,
    build_core_mcp,
    build_core_supervisor_mcp,
    tool_params_bytes,
)


def _tool_json(res: object) -> dict:
    content = getattr(res, "content", None)
    if content is None and isinstance(res, tuple):
        content = res[0]
    return json.loads(content[0].text)


@pytest.mark.asyncio
async def test_supervisor_9_plus_1_mcp_schema_budget_and_discovery(tmp_path: Path) -> None:
    svc = CoreTaskService(CoreSettings(data_dir=tmp_path / "sup", max_active=0, owner_label="operator"))
    await svc.start()
    try:
        sup = build_core_supervisor_mcp(svc)
        tools = await sup.list_tools()
        names = tuple(t.name for t in tools)
        assert names == SUPERVISOR_RESIDENT_TOOLS
        assert len(tools) == 10

        for t in tools:
            sz = tool_params_bytes(t)
            assert sz < PARAM_MAX_BYTES, f"supervisor tool {t.name} schema is {sz} B (>= {PARAM_MAX_BYTES} B)"

        # Direct call on resident primitive
        created = _tool_json(await sup.call_tool("dispatch_task", {"title": "t1", "brief": "do work"}))
        tid = created["task_id"]

        # On-demand discovery & invocation of low-frequency tools via dispatch_tool
        listed = _tool_json(await sup.call_tool("dispatch_tool", {"action": "list", "domain": "system"}))
        sys_names = {x["name"] for x in listed["tools"]}
        assert {"list_executors", "get_prefs", "set_prefs"} <= sys_names

        helped = _tool_json(await sup.call_tool("dispatch_tool", {"action": "help", "name": "set_prefs"}))
        assert helped["name"] == "set_prefs" and "properties" in helped["inputSchema"]

        prefs = _tool_json(await sup.call_tool("dispatch_tool", {"action": "call", "name": "get_prefs", "args": {}}))
        assert "max_active" in prefs

        # Cancel & retry via dispatch_tool
        await sup.call_tool("cancel_task", {"task": tid})
        retried = _tool_json(
            await sup.call_tool("dispatch_tool", {"action": "call", "name": "retry_task", "args": {"task": tid}})
        )
        assert retried["status"] == "queued"

        sup_app, exe_app, lifespan = build_core_mcp(svc)
        assert callable(sup_app) and callable(exe_app) and lifespan is not None
    finally:
        await svc.aclose()


@pytest.mark.asyncio
async def test_executor_4_tool_mcp_schema_budget_and_cli_exec_auth(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    artifact = work / "result.md"
    artifact.write_text("# Result\nOK", encoding="utf-8")

    svc = CoreTaskService(CoreSettings(data_dir=tmp_path / "exe", work_roots=(work,), server_key="srv-key", max_active=0))
    app = create_core_app(svc, authenticate=True, with_cli=True)
    await svc.start()
    try:
        exe = build_core_executor_mcp(svc)
        tools = await exe.list_tools()
        assert tuple(t.name for t in tools) == EXEC_CORE_ORDER
        assert len(tools) == 4
        for t in tools:
            sz = tool_params_bytes(t)
            assert sz < PARAM_MAX_BYTES, f"executor tool {t.name} schema is {sz} B (>= {PARAM_MAX_BYTES} B)"

        created = await svc.dispatch(title="cli test", brief="run cli", workdir=str(work))
        tid = created["task_id"]
        svc.tasks[tid].status = "running"
        token, auth_path = svc.issue_cli_token(tid)
        if os.name != "nt":
            assert stat.S_IMODE(os.stat(auth_path).st_mode) == 0o600

        # Per-task scoped executor MCP blocks wrong task_id
        scoped = build_core_executor_mcp(svc, allowed_task_id=tid)
        denied = await scoped.call_tool("submit_report", {"task_id": "t-other", "summary": "nope"})
        assert denied.isError is True and "task_forbidden" in denied.content[0].text

        # Runtime-bound /v1/cli/exec endpoint tests
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8420") as client:
            # Unauthorized rejected
            assert (await client.get("/v1/cli/exec/tools")).status_code == 401

            hdr = {"Authorization": f"Bearer {token}"}
            r_tools = await client.get("/v1/cli/exec/tools", headers=hdr)
            assert r_tools.status_code == 200
            tool_names = {t["name"] for t in r_tools.json()["tools"]}
            assert {"report_progress", "report_file", "wait_answer", "get_report", "task_status"} <= tool_names

            # Valid progress update
            r_prog = await client.post(
                "/v1/cli/exec",
                headers=hdr,
                json={"tool": "report_progress", "arguments": {"done": 1, "total": 3, "current": "testing"}},
            )
            assert r_prog.status_code == 200 and r_prog.json()["ok"] is True
            assert svc.tasks[tid].progress["done"] == 1

            # Register file via CLI endpoint
            r_file = await client.post(
                "/v1/cli/exec",
                headers=hdr,
                json={"tool": "report_file", "arguments": {"path": str(artifact), "deliverable": True}},
            )
            assert r_file.status_code == 200 and r_file.json()["ok"] is True

            # Cross-task forgery rejected with 403
            r_forb = await client.post(
                "/v1/cli/exec",
                headers=hdr,
                json={"tool": "report_progress", "arguments": {"task_id": "t-foreign", "done": 2, "total": 3}},
            )
            assert r_forb.status_code == 403

            # Resident-only safety tool blocked on CLI endpoint
            r_block = await client.post(
                "/v1/cli/exec",
                headers=hdr,
                json={"tool": "submit_report", "arguments": {"summary": "bypass"}},
            )
            assert r_block.status_code == 403

            # Token is revoked once task finishes
            await svc._finish(svc.tasks[tid], "completed")
            r_after = await client.get("/v1/cli/exec/tools", headers=hdr)
            assert r_after.status_code == 401
    finally:
        await svc.aclose()


def test_stdlib_cli_offline_catalog_and_loopback_guard(capsys: pytest.CaptureFixture[str]) -> None:
    rc = exec_cli.main(["catalog", "--json"])
    assert rc == 0
    cat = json.loads(capsys.readouterr().out)
    assert "report_progress" in cat and "report_file" in cat

    assert exec_cli.validate_loopback_url("http://127.0.0.1:8420/v1/cli/exec").startswith("http://127.0.0.1")
    with pytest.raises(ValueError):
        exec_cli.validate_loopback_url("https://192.0.2.1/v1/cli/exec")
