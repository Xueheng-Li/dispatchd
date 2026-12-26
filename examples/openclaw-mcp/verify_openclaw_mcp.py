#!/usr/bin/env python3
"""Live Streamable HTTP verification script for the OpenClaw MCP integration.

Validates:
1. Loading ``openclaw.mcp.example.json`` and expanding ``${DISPATCHD_SERVER_KEY}``.
2. Unauthenticated requests are rejected with HTTP 401.
3. Full MCP Streamable HTTP lifecycle handshake (``initialize`` ->
   ``notifications/initialized``) on both ``/mcp/supervisor`` (no redirect)
   and ``/mcp/supervisor/``.
4. ``tools/list`` (exact 9+1 resident surface, every schema < 512 B) and
   ``dispatch_tool`` discovery; dispatches a task only in ``--self-test`` or
   when ``--dispatch-smoke`` is explicitly passed.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import socket
import sys
import tempfile
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from dispatchd import AcpProfile, AcpRunner, CoreSettings, CoreTaskService, create_core_app
from dispatchd.mcp import PARAM_MAX_BYTES, SUPERVISOR_RESIDENT_TOOLS

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

_MOCK_ACP_SCRIPT = r"""
import json, sys

def send(obj):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\n")
    sys.stdout.flush()

for raw in sys.stdin:
    if not raw.strip():
        continue
    msg = json.loads(raw)
    rid = msg.get("id")
    meth = msg.get("method")
    params = msg.get("params") or {}
    if meth == "initialize":
        send({"id": rid, "result": {"protocolVersion": 1}})
    elif meth == "session/new":
        send({"id": rid, "result": {"sessionId": "openclaw-demo-sid-1"}})
    elif meth == "session/prompt":
        prompt = (params.get("prompt") or [{}])[0].get("text", "")
        send({
            "method": "session/update",
            "params": {
                "sessionId": "openclaw-demo-sid-1",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"OpenClaw ACP worker finished: {prompt[:80]}"},
                },
            },
        })
        send({"id": rid, "result": {"stopReason": "end_turn"}})
"""


def _expand_env(value: str, env: dict[str, str]) -> str:
    return _ENV_RE.sub(lambda m: env.get(m.group(1), m.group(0)), value)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def load_openclaw_mcp_config(config_path: Path, env: dict[str, str]) -> tuple[str, dict[str, str]]:
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    srv = raw["mcp"]["servers"]["dispatchd"]
    assert srv["transport"] == "streamable-http", f"unexpected transport: {srv['transport']}"
    url = _expand_env(str(srv["url"]), env)
    headers = {str(k): _expand_env(str(v), env) for k, v in (srv.get("headers") or {}).items()}
    return url, headers


def _decode_mcp_response(resp: httpx.Response) -> dict[str, Any]:
    ctype = (resp.headers.get("content-type") or "").lower()
    if "text/event-stream" in ctype:
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                raw = line[len("data:") :].strip()
                if raw:
                    return json.loads(raw)
        raise AssertionError(f"empty SSE response body: {resp.text[:200]}")
    return resp.json()


async def mcp_rpc(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    method: str,
    params: dict[str, Any] | None = None,
    req_id: int | None = 1,
) -> dict[str, Any]:
    req_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        **headers,
    }
    payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if req_id is not None:
        payload["id"] = req_id
    if params is not None:
        payload["params"] = params
    resp = await client.post(url, headers=req_headers, json=payload, follow_redirects=False)
    if req_id is None:
        assert resp.status_code in (200, 202, 204), f"MCP notification {method} returned {resp.status_code}"
        return {}
    assert resp.status_code == 200, f"MCP {method} to {url} returned {resp.status_code}: {resp.text[:300]}"
    data = _decode_mcp_response(resp)
    assert "error" not in data, f"MCP {method} JSON-RPC error: {data['error']}"
    return data["result"]


async def _run_probe(
    url: str,
    headers: dict[str, str],
    *,
    dispatch_smoke: bool,
    expect_completion: bool,
    workdir: str | None,
) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
        # 1. Confirm unauthorized access is rejected
        unauth = await client.post(
            url,
            headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 0, "method": "tools/list", "params": {}},
            follow_redirects=False,
        )
        assert unauth.status_code == 401, f"expected 401 without Bearer auth, got {unauth.status_code}"

        # 2. Full MCP lifecycle handshake on exact path without trailing slash (no 307 redirect)
        no_slash_url = url.rstrip("/")
        init_res = await mcp_rpc(
            client,
            no_slash_url,
            headers,
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "openclaw-mcp-verifier", "version": "0.1.0"},
            },
            req_id=1,
        )
        await mcp_rpc(client, no_slash_url, headers, "notifications/initialized", {}, req_id=None)

        # 3. Inspect resident 9+1 tool surface and <512 B budget
        listed = await mcp_rpc(client, url, headers, "tools/list", {}, req_id=2)
        tools = listed["tools"]
        tool_names = tuple(t["name"] for t in tools)
        assert tool_names == SUPERVISOR_RESIDENT_TOOLS, f"unexpected tools: {tool_names}"
        schema_sizes = {
            t["name"]: len(json.dumps(t.get("inputSchema") or {}, separators=(",", ":")).encode("utf-8"))
            for t in tools
        }
        max_bytes = max(schema_sizes.values())
        assert max_bytes < PARAM_MAX_BYTES, f"tool schema exceeded {PARAM_MAX_BYTES} B: {schema_sizes}"

        # 4. Exercise read-only dispatch_tool on-demand discovery
        disc_res = await mcp_rpc(
            client,
            url,
            headers,
            "tools/call",
            {"name": "dispatch_tool", "arguments": {"action": "list", "domain": "system"}},
            req_id=3,
        )
        disc_payload = json.loads(disc_res["content"][0]["text"])
        assert any(item["name"] == "get_prefs" for item in disc_payload["tools"])

        prefs_res = await mcp_rpc(
            client,
            url,
            headers,
            "tools/call",
            {"name": "dispatch_tool", "arguments": {"action": "call", "name": "get_prefs", "args": {}}},
            req_id=4,
        )
        prefs_payload = json.loads(prefs_res["content"][0]["text"])
        assert "max_active" in prefs_payload

        receipt: dict[str, Any] = {
            "ok": True,
            "integration": "openclaw-mcp",
            "server_info": init_res.get("serverInfo"),
            "no_redirect_path_verified": no_slash_url,
            "resident_tool_count": len(tools),
            "max_schema_bytes": max_bytes,
            "probe_mode": "dispatch_smoke" if dispatch_smoke else "readonly_discovery",
        }
        if not dispatch_smoke:
            return receipt

        # 5. Optional task dispatch verification (default in --self-test, opt-in against live servers)
        dispatch_args: dict[str, Any] = {
            "title": "OpenClaw smoke task",
            "brief": "Verify OpenClaw Streamable HTTP MCP dispatch flow",
        }
        if workdir:
            dispatch_args["workdir"] = workdir
        created_res = await mcp_rpc(
            client,
            url,
            headers,
            "tools/call",
            {"name": "dispatch_task", "arguments": dispatch_args},
            req_id=5,
        )
        assert not created_res.get("isError"), f"dispatch_task failed: {created_res}"
        created = json.loads(created_res["content"][0]["text"])
        task_id = created["task_id"]

        final_detail: dict[str, Any] = created
        if expect_completion:
            for step in range(80):
                st_res = await mcp_rpc(
                    client,
                    url,
                    headers,
                    "tools/call",
                    {"name": "task_status", "arguments": {"task": task_id}},
                    req_id=10 + step,
                )
                final_detail = json.loads(st_res["content"][0]["text"])
                if final_detail.get("status") in ("completed", "failed", "cancelled", "interrupted"):
                    break
                await asyncio.sleep(0.05)
            assert final_detail.get("status") == "completed", f"task did not complete: {final_detail}"
        else:
            st_res = await mcp_rpc(
                client,
                url,
                headers,
                "tools/call",
                {"name": "task_status", "arguments": {"task": task_id}},
                req_id=10,
            )
            final_detail = json.loads(st_res["content"][0]["text"])
            if final_detail.get("status") in ("failed", "interrupted"):
                raise AssertionError(f"dispatched task failed: {final_detail}")

        receipt.update(
            task_id=task_id,
            task_status=final_detail.get("status"),
            task_summary=final_detail.get("summary"),
        )
        return receipt


async def run_self_test() -> dict[str, Any]:
    example_dir = Path(__file__).resolve().parent
    key = "openclaw-selftest-key"
    port = _free_port()

    with tempfile.TemporaryDirectory(prefix="dispatchd-openclaw-") as tmp:
        tmp_path = Path(tmp)
        work = tmp_path / "work"
        work.mkdir()
        mock_acp = tmp_path / "mock_acp.py"
        mock_acp.write_text(_MOCK_ACP_SCRIPT, encoding="utf-8")

        profile = AcpProfile(
            name="mock-acp",
            command=(sys.executable, "-u", str(mock_acp)),
            supports_set_model=False,
        )
        svc = CoreTaskService(
            CoreSettings(
                data_dir=tmp_path / "data",
                work_roots=(work,),
                max_active=2,
                server_key=key,
                port=port,
                default_executor="acp",
            ),
            executor_adapters={"acp": lambda t, **_kw: AcpRunner(cwd=str(work), profile=profile, task=t)},
        )
        app = create_core_app(svc, authenticate=True, server_key=key, with_mcp=True, with_cli=True)
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
        server = uvicorn.Server(config)
        serve_task = asyncio.create_task(server.serve())
        try:
            for _ in range(100):
                if server.started:
                    break
                await asyncio.sleep(0.02)
            assert server.started, "local dispatchd test server did not start"

            cfg_url, cfg_headers = load_openclaw_mcp_config(
                example_dir / "openclaw.mcp.example.json",
                {"DISPATCHD_SERVER_KEY": key},
            )
            live_url = cfg_url.replace(":8420", f":{port}")
            return await _run_probe(
                live_url,
                cfg_headers,
                dispatch_smoke=True,
                expect_completion=True,
                workdir=str(work),
            )
        finally:
            server.should_exit = True
            with contextlib.suppress(Exception):
                await asyncio.wait_for(serve_task, timeout=5.0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify OpenClaw Streamable HTTP MCP integration.")
    parser.add_argument("--self-test", action="store_true", help="Run offline with an ephemeral local dispatchd")
    parser.add_argument("--url", default=None, help="Existing dispatchd /mcp/supervisor/ URL")
    parser.add_argument("--server-key", default=None, help="Bearer token (defaults to DISPATCHD_SERVER_KEY)")
    parser.add_argument(
        "--dispatch-smoke",
        action="store_true",
        help="When probing a live daemon, also dispatch a smoke task (default is read-only discovery)",
    )
    ns = parser.parse_args(argv)

    if ns.self_test:
        receipt = asyncio.run(run_self_test())
    else:
        key = ns.server_key or os.environ.get("DISPATCHD_SERVER_KEY", "")
        if not key:
            print("DISPATCHD_SERVER_KEY or --server-key is required outside --self-test", file=sys.stderr)
            return 2
        url = ns.url or "http://127.0.0.1:8420/mcp/supervisor/"
        receipt = asyncio.run(
            _run_probe(
                url,
                {"Authorization": f"Bearer {key}"},
                dispatch_smoke=bool(ns.dispatch_smoke),
                expect_completion=False,
                workdir=None,
            )
        )
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
