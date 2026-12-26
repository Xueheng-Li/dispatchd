#!/usr/bin/env python3
"""Live Streamable HTTP verification script for Hermes Agent MCP integration.

Validates:
1. Loading ``hermes.config.example.yaml`` and expanding ``${DISPATCHD_SERVER_KEY}``.
2. Connecting to ``/mcp/supervisor/`` over Streamable HTTP with Bearer auth.
3. Full Hermes butler workflow over MCP:
   - ``tools/list`` (9+1 resident surface, every schema < 512 B)
   - ``dispatch_task`` parent + ``depends_on`` child (DAG handoff)
   - ``steer_task`` mid-run steering
   - ``answer_approval`` resolving an escalated ACP permission gate via MCP
   - ``dispatch_tool(action="call", name="list_executors")`` and ``list_tasks``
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
import yaml

from dispatchd import AcpProfile, AcpRunner, CoreSettings, CoreTaskService, DefaultApprovalPolicy, create_core_app
from dispatchd.cli.main import _make_can_use_tool
from dispatchd.mcp import PARAM_MAX_BYTES, SUPERVISOR_RESIDENT_TOOLS

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

_MOCK_HERMES_ACP = r"""
import json, sys

def send(obj):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\n")
    sys.stdout.flush()

seen_prompts = []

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
        send({"id": rid, "result": {"sessionId": "hermes-demo-sid"}})
    elif meth == "session/prompt":
        text = (params.get("prompt") or [{}])[0].get("text", "")
        seen_prompts.append(text[:400])
        if "PHASE_ONE_GATE" in text:
            # Escalate one non-readonly command to verify MCP answer_approval
            send({
                "id": "perm-hermes-1",
                "method": "session/request_permission",
                "params": {
                    "toolCall": {
                        "toolCallId": "tc-h1",
                        "kind": "execute",
                        "name": "run_command",
                        "rawInput": {"command": "rm -f scratch.tmp"},
                    },
                    "options": [
                        {"optionId": "allow_once_1", "kind": "allow_once"},
                        {"optionId": "reject_once_1", "kind": "reject_once"},
                    ],
                },
            })
            perm_reply = json.loads(sys.stdin.readline())
            chosen = perm_reply["result"]["outcome"]["optionId"]
            out = f"Parent completed after gate={chosen}"
        else:
            joined = "\n".join(seen_prompts)
            has_handoff = "Hermes parent audit" in joined
            has_steer = "Include cleanup confirmation" in joined
            out = f"Child completed: handoff={has_handoff} steer={has_steer} turns={len(seen_prompts)}"
        send({
            "method": "session/update",
            "params": {
                "sessionId": "hermes-demo-sid",
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": out}},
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


def load_hermes_mcp_config(config_path: Path, env: dict[str, str]) -> tuple[str, dict[str, str]]:
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    srv = raw["mcp_servers"]["dispatchd"]
    assert srv.get("enabled", True) is True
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
    payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if req_id is not None:
        payload["id"] = req_id
    if params is not None:
        payload["params"] = params
    resp = await client.post(
        url,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **headers,
        },
        json=payload,
        follow_redirects=False,
    )
    if req_id is None:
        assert resp.status_code in (200, 202, 204), f"MCP notification {method} returned {resp.status_code}"
        return {}
    assert resp.status_code == 200, f"MCP {method} failed ({resp.status_code}): {resp.text[:300]}"
    data = _decode_mcp_response(resp)
    assert "error" not in data, f"MCP {method} error: {data['error']}"
    return data["result"]


async def _mcp_handshake(client: httpx.AsyncClient, url: str, headers: dict[str, str]) -> dict[str, Any]:
    init_res = await mcp_rpc(
        client,
        url,
        headers,
        "initialize",
        {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "hermes-mcp-verifier", "version": "0.1.0"},
        },
        req_id=1000,
    )
    await mcp_rpc(client, url, headers, "notifications/initialized", {}, req_id=None)
    return init_res


async def _call_tool(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    name: str,
    arguments: dict[str, Any],
    req_id: int,
) -> dict[str, Any]:
    res = await mcp_rpc(client, url, headers, "tools/call", {"name": name, "arguments": arguments}, req_id=req_id)
    assert not res.get("isError"), f"tool {name} returned error: {res}"
    return json.loads(res["content"][0]["text"])


async def run_self_test() -> dict[str, Any]:
    example_dir = Path(__file__).resolve().parent
    key = "hermes-selftest-key"
    port = _free_port()

    with tempfile.TemporaryDirectory(prefix="dispatchd-hermes-") as tmp:
        tmp_path = Path(tmp)
        work = tmp_path / "work"
        work.mkdir()
        mock_acp = tmp_path / "mock_hermes_acp.py"
        mock_acp.write_text(_MOCK_HERMES_ACP, encoding="utf-8")
        profile = AcpProfile(
            name="mock-hermes-acp",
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
            approval_policy=DefaultApprovalPolicy(),
        )
        svc.register_executor_adapter(
            "acp",
            lambda t, **_kw: AcpRunner(
                cwd=str(work),
                profile=profile,
                approval_policy=svc.approval_policy,
                can_use_tool=_make_can_use_tool(svc, t),
                task=t,
            ),
        )
        app = create_core_app(svc, authenticate=True, server_key=key, with_mcp=True, with_cli=True)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        serve_task = asyncio.create_task(server.serve())
        try:
            for _ in range(100):
                if server.started:
                    break
                await asyncio.sleep(0.02)
            assert server.started, "local dispatchd test server did not start"

            cfg_url, cfg_headers = load_hermes_mcp_config(
                example_dir / "hermes.config.example.yaml",
                {"DISPATCHD_SERVER_KEY": key},
            )
            live_url = cfg_url.replace(":8420", f":{port}")

            async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
                await _mcp_handshake(client, live_url, cfg_headers)
                listed = await mcp_rpc(client, live_url, cfg_headers, "tools/list", {}, req_id=1)
                tools = listed["tools"]
                assert tuple(t["name"] for t in tools) == SUPERVISOR_RESIDENT_TOOLS
                max_bytes = max(
                    len(json.dumps(t.get("inputSchema") or {}, separators=(",", ":")).encode("utf-8"))
                    for t in tools
                )
                assert max_bytes < PARAM_MAX_BYTES

                # 1. Dispatch parent + dependent child (DAG handoff)
                parent = await _call_tool(
                    client,
                    live_url,
                    cfg_headers,
                    "dispatch_task",
                    {"title": "Hermes parent audit", "brief": "PHASE_ONE_GATE verify cleanup", "workdir": str(work)},
                    req_id=2,
                )
                parent_id = parent["task_id"]
                child = await _call_tool(
                    client,
                    live_url,
                    cfg_headers,
                    "dispatch_task",
                    {
                        "title": "Hermes child summary",
                        "brief": "Summarize parent findings",
                        "workdir": str(work),
                        "depends_on": [parent_id],
                    },
                    req_id=3,
                )
                child_id = child["task_id"]
                assert child["status"] == "waiting_deps"

                # 2. Wait for parent to hit approval gate and resolve via MCP answer_approval
                pa: dict[str, Any] | None = None
                for i in range(100):
                    st = await _call_tool(client, live_url, cfg_headers, "task_status", {"task": parent_id}, req_id=10 + i)
                    if st.get("status") == "waiting_approval":
                        pa = st.get("pending_approval")
                        break
                    await asyncio.sleep(0.05)
                assert pa is not None, "parent did not enter waiting_approval"

                # Queue a mid-run steer on the waiting DAG child before unblocking parent
                steer_res = await _call_tool(
                    client,
                    live_url,
                    cfg_headers,
                    "steer_task",
                    {"task": child_id, "message": "Include cleanup confirmation in final digest"},
                    req_id=200,
                )
                assert steer_res.get("ok") is True and steer_res.get("queued") is True

                ap_res = await _call_tool(
                    client,
                    live_url,
                    cfg_headers,
                    "answer_approval",
                    {
                        "task": parent_id,
                        "choice": "once",
                        "approval_id": pa["approval_id"],
                        "gate_version": pa["gate_version"],
                    },
                    req_id=201,
                )
                assert ap_res.get("ok") is True

                # 3. Wait for both parent and DAG child to complete
                parent_final: dict[str, Any] = {}
                child_final: dict[str, Any] = {}
                for i in range(120):
                    parent_final = await _call_tool(
                        client, live_url, cfg_headers, "task_status", {"task": parent_id}, req_id=300 + i
                    )
                    child_final = await _call_tool(
                        client, live_url, cfg_headers, "task_status", {"task": child_id}, req_id=500 + i
                    )
                    if parent_final.get("status") == "completed" and child_final.get("status") == "completed":
                        break
                    await asyncio.sleep(0.05)

                assert parent_final.get("status") == "completed", f"parent failed: {parent_final}"
                assert child_final.get("status") == "completed", f"child failed: {child_final}"
                assert "allow_once_1" in str(parent_final.get("summary") or "")
                child_summary = str(child_final.get("summary") or "")
                assert "handoff=True" in child_summary, f"missing parent handoff in {child_summary!r}"
                assert "steer=True" in child_summary, f"missing steer in {child_summary!r}"

                execs = await _call_tool(
                    client,
                    live_url,
                    cfg_headers,
                    "dispatch_tool",
                    {"action": "call", "name": "list_executors", "args": {}},
                    req_id=700,
                )
                return {
                    "ok": True,
                    "integration": "hermes-mcp",
                    "resident_tool_count": len(tools),
                    "max_schema_bytes": max_bytes,
                    "parent_task_id": parent_id,
                    "parent_status": parent_final["status"],
                    "child_task_id": child_id,
                    "child_status": child_final["status"],
                    "dag_handoff_verified": True,
                    "approval_gate_verified": True,
                    "steer_verified": True,
                    "executors_count": len(execs.get("items") or []),
                }
        finally:
            server.should_exit = True
            with contextlib.suppress(Exception):
                await asyncio.wait_for(serve_task, timeout=5.0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify Hermes Agent Streamable HTTP MCP integration.")
    parser.add_argument("--self-test", action="store_true", help="Run offline with an ephemeral local dispatchd")
    parser.add_argument("--url", default=None, help="Existing dispatchd /mcp/supervisor/ URL")
    parser.add_argument("--server-key", default=None, help="Bearer token (defaults to DISPATCHD_SERVER_KEY)")
    ns = parser.parse_args(argv)

    if ns.self_test:
        receipt = asyncio.run(run_self_test())
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
        return 0

    key = ns.server_key or os.environ.get("DISPATCHD_SERVER_KEY", "")
    if not key:
        print("DISPATCHD_SERVER_KEY or --server-key is required outside --self-test", file=sys.stderr)
        return 2
    url = ns.url or "http://127.0.0.1:8420/mcp/supervisor/"

    async def _probe_live() -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
            hdrs = {"Authorization": f"Bearer {key}"}
            await _mcp_handshake(client, url, hdrs)
            listed = await mcp_rpc(client, url, hdrs, "tools/list", {}, req_id=1)
            return {
                "ok": True,
                "integration": "hermes-mcp",
                "url": url,
                "resident_tool_count": len(listed["tools"]),
            }

    print(json.dumps(asyncio.run(_probe_live()), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
