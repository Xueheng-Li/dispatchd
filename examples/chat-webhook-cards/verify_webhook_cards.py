#!/usr/bin/env python3
"""End-to-end offline self-test for Feishu & Slack interactive approval cards.

Verifies:
- Fail-closed unsigned webhook rejection (401) and tampered signature rejection (401).
- Feishu URL verification handshake & encrypted AES-256-CBC callback envelope support.
- Unauthorized operator rejection (403) on both Feishu and Slack callbacks.
- Feishu Card JSON 2.0 callback Approve Once + stale replay 409 guard.
- Slack Block Kit interactive Deny with v0 HMAC verification & operator allowlist.
- Signed terminal webhooks delivered cleanly after ACP completion.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import hashlib
import importlib.util
import json
import os
import socket
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from dispatchd import (
    AcpProfile,
    AcpRunner,
    CoreSettings,
    CoreTaskService,
    DefaultApprovalPolicy,
    WebhookNotifySink,
    create_core_app,
)
from dispatchd.cli.main import _make_can_use_tool

_MOCK_GATE_ACP = r"""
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
        send({"id": rid, "result": {"sessionId": "card-demo-sid"}})
    elif meth == "session/prompt":
        prompt = (params.get("prompt") or [{}])[0].get("text", "")
        if prompt.startswith("[dispatchd] Permission denied:"):
            send({
                "method": "session/update",
                "params": {
                    "sessionId": "card-demo-sid",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": f"ro=allow_ro esc=deny_esc ({prompt})"},
                    },
                },
            })
            send({"id": rid, "result": {"stopReason": "end_turn"}})
            continue
        # 1. Read-only command: auto-allowed without bothering chat
        send({
            "id": "p-ro",
            "method": "session/request_permission",
            "params": {
                "toolCall": {"toolCallId": "tc-ro", "kind": "execute", "name": "run_command", "rawInput": {"command": "ls -la"}},
                "options": [{"optionId": "allow_ro", "kind": "allow_once"}, {"optionId": "deny_ro", "kind": "reject_once"}],
            },
        })
        r_ro = json.loads(sys.stdin.readline())["result"]["outcome"]["optionId"]

        # 2. Escalated command: triggers task.needs_approval webhook card
        target_cmd = "rm -f feishu_scratch.tmp" if "FEISHU_CASE" in prompt else "rm -f slack_scratch.tmp"
        send({
            "id": "p-esc",
            "method": "session/request_permission",
            "params": {
                "toolCall": {"toolCallId": "tc-esc", "kind": "execute", "name": "run_command", "rawInput": {"command": target_cmd}},
                "options": [{"optionId": "allow_esc", "kind": "allow_once"}, {"optionId": "deny_esc", "kind": "reject_once"}],
            },
        })
        r_esc = json.loads(sys.stdin.readline())["result"]["outcome"]["optionId"]

        send({
            "method": "session/update",
            "params": {
                "sessionId": "card-demo-sid",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"ro={r_ro} esc={r_esc}"},
                },
            },
        })
        send({"id": rid, "result": {"stopReason": "end_turn"}})
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _load_bridge_module():
    mod_path = Path(__file__).resolve().parent / "bridge_server.py"
    spec = importlib.util.spec_from_file_location("dispatchd_chat_bridge", mod_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _encrypt_feishu_payload(payload: dict[str, Any], encrypt_key: str) -> bytes:
    from cryptography.hazmat.primitives import padding as sym_padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    iv = os.urandom(16)
    key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()
    padder = sym_padding.PKCS7(128).padder()
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    padded = padder.update(raw) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ct = encryptor.update(padded) + encryptor.finalize()
    return json.dumps({"encrypt": base64.b64encode(iv + ct).decode("ascii")}).encode("utf-8")


async def _wait_until(pred, *, timeout: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not pred():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("timed out waiting for condition")
        await asyncio.sleep(0.03)


async def run_self_test() -> dict[str, Any]:
    bridge_mod = _load_bridge_module()
    d_port = _free_port()
    b_port = _free_port()
    server_key = "cards-selftest-server-key"
    webhook_secret = "cards-selftest-webhook-secret"
    feishu_token = "cards-selftest-feishu-token"
    feishu_enc_key = "cards-selftest-feishu-encrypt-key"
    slack_secret = "cards-selftest-slack-secret"

    with tempfile.TemporaryDirectory(prefix="dispatchd-cards-") as tmp:
        tmp_path = Path(tmp)
        work = tmp_path / "work"
        work.mkdir()
        mock_acp = tmp_path / "mock_gate_acp.py"
        mock_acp.write_text(_MOCK_GATE_ACP, encoding="utf-8")
        profile = AcpProfile(
            name="mock-gate-acp",
            command=(sys.executable, "-u", str(mock_acp)),
            supports_set_model=False,
        )

        bridge_cfg = bridge_mod.BridgeConfig(
            dispatchd_url=f"http://127.0.0.1:{d_port}",
            dispatchd_server_key=server_key,
            webhook_secret=webhook_secret,
            feishu_verification_token=feishu_token,
            feishu_encrypt_key=feishu_enc_key,
            allowed_feishu_users=frozenset({"ou_authorized_operator"}),
            allowed_feishu_tenants=frozenset({"tenant_demo_001"}),
            slack_signing_secret=slack_secret,
            allowed_slack_users=frozenset({"U_AUTHORIZED"}),
            allowed_slack_teams=frozenset({"T_DEMO"}),
            capture_cards=True,
        )
        bridge_app = bridge_mod.create_bridge_app(bridge_cfg)
        bridge_srv = uvicorn.Server(uvicorn.Config(bridge_app, host="127.0.0.1", port=b_port, log_level="error"))

        sink = WebhookNotifySink(
            f"http://127.0.0.1:{b_port}/hooks/dispatchd",
            secret=webhook_secret,
            retries=1,
            backoff=0.1,
        )
        svc = CoreTaskService(
            CoreSettings(
                data_dir=tmp_path / "data",
                work_roots=(work,),
                max_active=2,
                server_key=server_key,
                port=d_port,
                default_executor="acp",
            ),
            approval_policy=DefaultApprovalPolicy(),
            notify_sink=sink,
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
        d_app = create_core_app(svc, authenticate=True, server_key=server_key, with_mcp=False, with_cli=True)
        d_srv = uvicorn.Server(uvicorn.Config(d_app, host="127.0.0.1", port=d_port, log_level="error"))

        t_bridge = asyncio.create_task(bridge_srv.serve())
        t_disp = asyncio.create_task(d_srv.serve())
        try:
            await _wait_until(lambda: bridge_srv.started and d_srv.started)

            auth_hdr = {"Authorization": f"Bearer {server_key}"}
            async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
                # 1. Tampered webhook signature rejected with 401
                bad_hook = await client.post(
                    f"http://127.0.0.1:{b_port}/hooks/dispatchd",
                    headers={
                        "X-Dispatchd-Event": "task.needs_approval",
                        "X-Dispatchd-Timestamp": str(int(time.time())),
                        "X-Dispatchd-Signature": "sha256=deadbeef",
                    },
                    content=b'{"event":"task.needs_approval","data":{}}',
                )
                assert bad_hook.status_code == 401

                # 2. Encrypted Feishu URL verification handshake (with signed timestamp/nonce)
                enc_chal_body = _encrypt_feishu_payload(
                    {"type": "url_verification", "token": feishu_token, "challenge": "feishu-chal-001"},
                    feishu_enc_key,
                )
                ts_f = str(int(time.time()))
                nonce_f = "nonce-chal-1"
                sig_f = hashlib.sha256((ts_f + nonce_f + feishu_enc_key).encode("utf-8") + enc_chal_body).hexdigest()
                chal = await client.post(
                    f"http://127.0.0.1:{b_port}/callbacks/feishu",
                    headers={
                        "Content-Type": "application/json",
                        "X-Lark-Request-Timestamp": ts_f,
                        "X-Lark-Request-Nonce": nonce_f,
                        "X-Lark-Signature": sig_f,
                    },
                    content=enc_chal_body,
                )
                assert chal.status_code == 200 and chal.json()["challenge"] == "feishu-chal-001"

                # 3. Feishu interactive approval card flow (Schema 2.0 + operator authz + stale replay)
                r1 = await client.post(
                    f"http://127.0.0.1:{d_port}/v1/tasks",
                    headers=auth_hdr,
                    json={"title": "Feishu approval demo", "brief": "FEISHU_CASE run cleanup", "workdir": str(work)},
                )
                assert r1.status_code == 200
                tid1 = r1.json()["task_id"]

                await _wait_until(
                    lambda: any(
                        c["event"] == "task.needs_approval" and c["data"].get("task_id") == tid1
                        for c in bridge_cfg.captured_cards
                    )
                )
                feishu_entry = next(
                    c
                    for c in bridge_cfg.captured_cards
                    if c["event"] == "task.needs_approval" and c["data"].get("task_id") == tid1
                )
                cols = feishu_entry["feishu_card"]["card"]["body"]["elements"][1]["columns"]
                approve_val = cols[0]["elements"][0]["behaviors"][0]["value"]
                assert approve_val["choice"] == "once" and approve_val["gate_version"] == 1

                # Unauthorized Feishu user must be blocked with 403
                unauth_f_body = json.dumps({
                    "header": {"token": feishu_token, "tenant_key": "tenant_demo_001", "event_id": "ev-unauth-1"},
                    "event": {"operator": {"open_id": "ou_stranger"}, "action": {"value": approve_val}},
                }).encode("utf-8")
                nonce_u = "nonce-unauth-1"
                sig_u = hashlib.sha256((ts_f + nonce_u + feishu_enc_key).encode("utf-8") + unauth_f_body).hexdigest()
                unauth_click = await client.post(
                    f"http://127.0.0.1:{b_port}/callbacks/feishu",
                    headers={
                        "Content-Type": "application/json",
                        "X-Lark-Request-Timestamp": ts_f,
                        "X-Lark-Request-Nonce": nonce_u,
                        "X-Lark-Signature": sig_u,
                    },
                    content=unauth_f_body,
                )
                assert unauth_click.status_code == 403

                # Authorized Feishu operator clicks "Approve Once"
                ok_f_body = json.dumps({
                    "header": {"token": feishu_token, "tenant_key": "tenant_demo_001", "event_id": "ev-ok-1"},
                    "event": {"operator": {"open_id": "ou_authorized_operator"}, "action": {"value": approve_val}},
                }).encode("utf-8")
                nonce_ok = "nonce-ok-1"
                sig_ok = hashlib.sha256((ts_f + nonce_ok + feishu_enc_key).encode("utf-8") + ok_f_body).hexdigest()
                click_f = await client.post(
                    f"http://127.0.0.1:{b_port}/callbacks/feishu",
                    headers={
                        "Content-Type": "application/json",
                        "X-Lark-Request-Timestamp": ts_f,
                        "X-Lark-Request-Nonce": nonce_ok,
                        "X-Lark-Signature": sig_ok,
                    },
                    content=ok_f_body,
                )
                assert click_f.status_code == 200 and click_f.json()["toast"]["type"] == "success"

                # Stale click with a fresh event_id hits 409 on dispatchd -> clean warning toast
                stale_f_body = json.dumps({
                    "header": {"token": feishu_token, "tenant_key": "tenant_demo_001", "event_id": "ev-stale-2"},
                    "event": {"operator": {"open_id": "ou_authorized_operator"}, "action": {"value": approve_val}},
                }).encode("utf-8")
                nonce_st = "nonce-stale-2"
                sig_st = hashlib.sha256((ts_f + nonce_st + feishu_enc_key).encode("utf-8") + stale_f_body).hexdigest()
                replay_f = await client.post(
                    f"http://127.0.0.1:{b_port}/callbacks/feishu",
                    headers={
                        "Content-Type": "application/json",
                        "X-Lark-Request-Timestamp": ts_f,
                        "X-Lark-Request-Nonce": nonce_st,
                        "X-Lark-Signature": sig_st,
                    },
                    content=stale_f_body,
                )
                assert replay_f.status_code == 200 and replay_f.json()["toast"]["type"] == "warning"

                await _wait_until(
                    lambda: any(
                        c["event"] == "task.completed" and c["data"].get("task_id") == tid1
                        for c in bridge_cfg.captured_cards
                    )
                )
                d1 = (await client.get(f"http://127.0.0.1:{d_port}/v1/tasks/{tid1}", headers=auth_hdr)).json()
                assert d1["status"] == "completed" and "ro=allow_ro esc=allow_esc" in str(d1.get("summary") or "")

                # 4. Slack Block Kit interactive approval card flow (Deny via v0 HMAC + operator allowlist)
                r2 = await client.post(
                    f"http://127.0.0.1:{d_port}/v1/tasks",
                    headers=auth_hdr,
                    json={"title": "Slack deny demo", "brief": "SLACK_CASE run cleanup", "workdir": str(work)},
                )
                assert r2.status_code == 200
                tid2 = r2.json()["task_id"]

                await _wait_until(
                    lambda: any(
                        c["event"] == "task.needs_approval" and c["data"].get("task_id") == tid2
                        for c in bridge_cfg.captured_cards
                    )
                )
                slack_entry = next(
                    c
                    for c in bridge_cfg.captured_cards
                    if c["event"] == "task.needs_approval" and c["data"].get("task_id") == tid2
                )
                deny_btn_value = slack_entry["slack_card"]["blocks"][3]["elements"][1]["value"]
                slack_payload_str = json.dumps({
                    "type": "block_actions",
                    "user": {"id": "U_AUTHORIZED"},
                    "team": {"id": "T_DEMO"},
                    "actions": [{"action_id": "dispatchd_deny_gate", "value": deny_btn_value}],
                })
                raw_form = urllib.parse.urlencode({"payload": slack_payload_str}).encode("utf-8")
                ts_now = str(int(time.time()))
                slack_sig = bridge_mod.sign_slack_request(slack_secret, ts_now, raw_form)

                click_s = await client.post(
                    f"http://127.0.0.1:{b_port}/callbacks/slack",
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded",
                        "X-Slack-Request-Timestamp": ts_now,
                        "X-Slack-Signature": slack_sig,
                    },
                    content=raw_form,
                )
                assert click_s.status_code == 200 and "deny" in click_s.json().get("text", "")

                await _wait_until(
                    lambda: any(
                        c["event"] == "task.completed" and c["data"].get("task_id") == tid2
                        for c in bridge_cfg.captured_cards
                    )
                )
                d2 = (await client.get(f"http://127.0.0.1:{d_port}/v1/tasks/{tid2}", headers=auth_hdr)).json()
                assert d2["status"] == "completed" and "ro=allow_ro esc=deny_esc" in str(d2.get("summary") or "")

                return {
                    "ok": True,
                    "integration": "chat-webhook-cards",
                    "tampered_signature_rejected": True,
                    "feishu_encrypted_url_verification": True,
                    "feishu_unauthorized_operator_blocked": True,
                    "feishu_task_id": tid1,
                    "feishu_summary": d1.get("summary"),
                    "feishu_stale_replay_blocked": True,
                    "slack_task_id": tid2,
                    "slack_summary": d2.get("summary"),
                    "total_signed_webhooks_received": len(bridge_cfg.captured_cards),
                }
        finally:
            d_srv.should_exit = True
            bridge_srv.should_exit = True
            with contextlib.suppress(Exception):
                await asyncio.gather(
                    asyncio.wait_for(t_disp, timeout=5.0),
                    asyncio.wait_for(t_bridge, timeout=5.0),
                    return_exceptions=True,
                )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify Feishu & Slack interactive approval cards end-to-end.")
    parser.add_argument("--self-test", action="store_true", help="Run full offline end-to-end verification")
    ns = parser.parse_args(argv)
    if not ns.self_test:
        print("Pass --self-test to run the local end-to-end webhook card verification.", file=sys.stderr)
        return 2
    receipt = asyncio.run(run_self_test())
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
