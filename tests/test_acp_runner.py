"""End-to-end tests for zero-config standard AcpRunner and optional guardrail templates."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from dispatchd.adapters.acp import (
    AcpGuardrailConfig,
    AcpProfile,
    AcpRunner,
    apply_optional_proxy_env,
    normalize_tool_call,
    resolve_proxy_url,
)
from dispatchd.approval import DefaultApprovalPolicy
from dispatchd.protocols import ExecutorAdapter

FAKE_ACP_SERVER_CODE = r"""
import json, sys, time

log_path = None
for arg in sys.argv[1:]:
    if arg.startswith("--log-file="):
        log_path = arg.split("=", 1)[1]

session_id = "acp-sess-001"

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    meth = msg.get("method", "")
    params = msg.get("params") or {}
    if meth == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {}}})
    elif meth == "session/new":
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessionId": session_id,
                "_meta": {"antigravity": {"tier": {"name": "Pro", "id": "pro"}}},
                "models": {
                    "availableModels": [
                        {"modelId": "gemini-2.5-pro", "name": "Gemini 2.5 Pro"},
                        {"modelId": "gemini-2.5-flash", "name": "Gemini 2.5 Flash"},
                    ]
                },
            },
        })
    elif meth == "session/load":
        sid = params.get("sessionId", session_id)
        # Replay historic notification that runner must filter out during load
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"text": "OLD_HISTORY"}}},
        })
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessionId": sid,
                "_meta": {"antigravity": {"tier": {"name": "Pro", "id": "pro"}}},
                "models": {"availableModels": [{"modelId": "gemini-2.5-pro", "name": "Gemini 2.5 Pro"}]},
            },
        })
    elif meth == "session/set_model":
        mid = params.get("modelId")
        label = {"gemini-2.5-pro": "Gemini 2.5 Pro", "gemini-2.5-flash": "Gemini 2.5 Flash"}.get(mid, mid)
        if log_path:
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(f"Switching model in session {params.get('sessionId')} to: {label} (enum: X)\n")
        send({"jsonrpc": "2.0", "id": rid, "result": {"ok": True}})
    elif meth == "session/prompt":
        prompt_text = params["prompt"][0]["text"]
        if prompt_text == "TRIGGER_PERMISSION":
            # Ask client permission for a read-only command and a blocked command
            send({
                "jsonrpc": "2.0",
                "id": "perm-1",
                "method": "session/request_permission",
                "params": {
                    "toolCall": {"toolCallId": "tc-1", "kind": "execute", "name": "run_command", "rawInput": {"command": "ls -la"}},
                    "options": [{"optionId": "allow_1", "kind": "allow_once"}, {"optionId": "deny_1", "kind": "reject_once"}],
                },
            })
            resp1 = json.loads(sys.stdin.readline())
            send({
                "jsonrpc": "2.0",
                "id": "perm-2",
                "method": "session/request_permission",
                "params": {
                    "toolCall": {"toolCallId": "tc-2", "kind": "execute", "name": "run_command", "rawInput": {"command": "sudo rm -rf /"}},
                    "options": [{"optionId": "allow_2", "kind": "allow_once"}, {"optionId": "deny_2", "kind": "reject_once"}],
                },
            })
            resp2 = json.loads(sys.stdin.readline())
            out = f"p1={resp1['result']['outcome']['optionId']} p2={resp2['result']['outcome']['optionId']}"
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"text": out}}},
            })
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
        else:
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"text": f"ECHO:{prompt_text}"}}},
            })
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 10}}})
"""


def test_builtin_presets_and_optional_proxy_defaults() -> None:
    assert AcpProfile.preset("gemini").command == ("gemini", "--acp")
    assert AcpProfile.preset("opencode").command == ("opencode", "acp")
    assert AcpProfile.preset("claude-agent-acp").command == ("claude-agent-acp",)
    assert AcpProfile.preset("codex-acp").command == ("codex-acp",)
    with pytest.raises(ValueError):
        AcpProfile.preset("nonexistent-agent")

    # Zero default proxy unless ACP_PROXY_URL or explicit argument is provided
    assert resolve_proxy_url(None, {}) is None
    assert resolve_proxy_url(None, {"ACP_PROXY_URL": "http://192.0.2.1:8080"}) == "http://192.0.2.1:8080"
    no_proxy_env = apply_optional_proxy_env({"PATH": "/usr/bin"}, None)
    assert "HTTPS_PROXY" not in no_proxy_env
    with_proxy_env = apply_optional_proxy_env({"PATH": "/usr/bin"}, "http://192.0.2.1:8080")
    assert with_proxy_env["HTTPS_PROXY"] == "http://192.0.2.1:8080"
    assert "127.0.0.1" in with_proxy_env["NO_PROXY"]

    # Optional AGY template loads cleanly without touching core defaults
    tpl = Path(__file__).resolve().parents[1] / "templates" / "acp_agy_profile.yaml"
    prof = AcpProfile.from_yaml_file(tpl)
    assert prof.name == "agy-acp"
    assert prof.proxy_url is None
    assert prof.guardrails.require_meta_path == ("antigravity", "tier", "name")
    assert prof.guardrails.settings_patch.get("toolPermission") == "request-review"

    # Tool normalization
    assert normalize_tool_call({"kind": "execute", "rawInput": {"command": "pytest -q"}})[0] == "Bash"
    assert normalize_tool_call({"kind": "edit", "name": "write_file", "rawInput": {"path": "/tmp/a.txt"}})[0] == "Write"
    assert normalize_tool_call({"kind": "read", "rawInput": {"path": "/tmp/a.txt"}})[0] == "Read"


@pytest.mark.asyncio
async def test_acp_runner_e2e_protocol_permissions_and_optional_guardrails(tmp_path: Path) -> None:
    server_script = tmp_path / "fake_acp.py"
    server_script.write_text(FAKE_ACP_SERVER_CODE, encoding="utf-8")

    # 1. Zero-config standard ACP + deterministic approval policy
    profile = AcpProfile(name="fake-acp", command=(sys.executable, "-u", str(server_script)))
    runner = AcpRunner(
        cwd=str(tmp_path),
        profile=profile,
        model="gemini-2.5-pro",
        approval_policy=DefaultApprovalPolicy(),
        stderr_path=tmp_path / "acp.stderr.log",
    )
    assert isinstance(runner, ExecutorAdapter)

    init_ev = await runner.connect()
    try:
        assert init_ev["session_id"] == "acp-sess-001"
        assert runner.model == "gemini-2.5-pro"

        await runner.send("TRIGGER_PERMISSION")
        events: list[dict[str, Any]] = []
        async for ev in runner.raw_events():
            events.append(ev)
            if ev.get("type") == "result":
                break
        res = events[-1]
        assert res["subtype"] == "success"
        # ls -la allowed (allow_1); sudo rm -rf / denied (deny_2)
        assert "p1=allow_1 p2=deny_2" in res["result"]
    finally:
        await runner.close()

    # 2. Opt-in guardrails: settings patch, metadata tier check, model-switch log assertion, session/load replay filter
    guard_dir = tmp_path / "guarded-settings"
    log_file = tmp_path / "acp.log"
    guarded_profile = AcpProfile(
        name="guarded-acp",
        command=(sys.executable, "-u", str(server_script)),
        log_file_flag="--log-file",
        guardrails=AcpGuardrailConfig(
            settings_dir=str(guard_dir),
            settings_patch={"toolPermission": "request-review"},
            require_meta_path=("antigravity", "tier", "name"),
            verify_model_log_pattern=r"Switching model in session {session_id} to: (.+?)(?: \(enum: [^)]*\))?\s*$",
        ),
    )
    runner2 = AcpRunner(
        cwd=str(tmp_path),
        profile=guarded_profile,
        session_id="acp-sess-001",
        resume=True,
        model="gemini-2.5-pro",
        log_path=log_file,
    )
    await runner2.connect()
    try:
        assert runner2.resumed is True
        assert json.loads((guard_dir / "settings.json").read_text(encoding="utf-8"))["toolPermission"] == "request-review"
        await runner2.send("HELLO")
        seen_texts: list[str] = []
        async for ev in runner2.raw_events():
            if ev.get("type") == "text":
                seen_texts.append(ev["text"])
            if ev.get("type") == "result":
                break
        assert "OLD_HISTORY" not in "".join(seen_texts)
        assert "ECHO:HELLO" in "".join(seen_texts)
    finally:
        await runner2.close()
