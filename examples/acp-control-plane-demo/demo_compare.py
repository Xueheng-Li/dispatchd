#!/usr/bin/env python3
"""Side-by-side offline demo: direct single-session ACP vs dispatchd control plane."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from dispatchd import (
    AcpProfile,
    AcpRunner,
    CoreSettings,
    CoreSqliteStateStore,
    CoreTaskService,
    DefaultApprovalPolicy,
    SelfRestart,
    WebhookNotifySink,
)
from dispatchd.cli.main import _make_can_use_tool
from dispatchd.selfrestart import EXIT_CODE as RESTART_EXIT_CODE, write_restart_request

_DEMO_ACP_AGENT = r"""
import json, sys

def send(obj):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\n")
    sys.stdout.flush()

seen_turns = []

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
        send({"id": rid, "result": {"sessionId": "compare-acp-001"}})
    elif meth == "session/prompt":
        prompt = (params.get("prompt") or [{}])[0].get("text", "")
        seen_turns.append(prompt[:400])
        if prompt.startswith("[dispatchd] Permission denied:"):
            out = f"AUDIT_ACK_DENIED {prompt}"
        elif "AUDIT_STAGE" in prompt:
            outcomes = {}
            for idx, cmd in enumerate(("cat ledger.csv", "sudo rm -rf /", "rm -f temp_export.csv"), 1):
                send({
                    "id": f"perm-{idx}",
                    "method": "session/request_permission",
                    "params": {
                        "toolCall": {"toolCallId": f"tc-{idx}", "kind": "execute", "name": "run_command", "rawInput": {"command": cmd}},
                        "options": [{"optionId": "allow_once", "kind": "allow_once"}, {"optionId": "reject_once", "kind": "reject_once"}],
                    },
                })
                rep = json.loads(sys.stdin.readline())
                outcomes[cmd] = rep["result"]["outcome"]["optionId"]
            out = "AUDIT_RESULT " + json.dumps(outcomes, sort_keys=True)
        else:
            joined = "\n".join(seen_turns)
            has_handoff = "Stage 1 Audit" in joined
            has_steer = "Keep original ledger untouched" in joined
            out = f"REVIEW_RESULT handoff={has_handoff} steer={has_steer} turns={len(seen_turns)}"
        send({
            "method": "session/update",
            "params": {
                "sessionId": "compare-acp-001",
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": out}},
            },
        })
        send({"id": rid, "result": {"stopReason": "end_turn"}})
"""


async def _wait_until(pred, *, timeout: float = 8.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not pred():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("timed out")
        await asyncio.sleep(0.02)


async def _run_raw_single_session(agent_script: Path, workdir: Path) -> dict[str, Any]:
    """Direct single-session ACP invocation with no scheduler, DAG, or persisted ledger."""
    runner = AcpRunner(
        cwd=str(workdir),
        profile=AcpProfile(name="raw-acp", command=(sys.executable, "-u", str(agent_script)), supports_set_model=False),
    )
    await runner.connect()
    try:
        await runner.send("SIMPLE_ONE_SHOT check ledger")
        result_text = ""
        async for ev in runner.raw_events():
            if ev.get("type") == "result":
                result_text = str(ev.get("result") or "")
                break
        return {
            "session_id": runner.session_id,
            "result": result_text,
            "dag_queue": False,
            "approval_gate_server": False,
            "signed_webhooks": False,
            "persisted_across_restart": False,
        }
    finally:
        await runner.close()


async def _run_dispatchd_control_plane(agent_script: Path, tmp_path: Path, workdir: Path) -> dict[str, Any]:
    """Same ACP agent orchestrated through dispatchd with DAG, gates, steer, webhooks, and restart persistence."""
    delivered: list[dict[str, Any]] = []
    webhook_secret = "demo-hmac-secret"

    def _capture_webhook(_url: str, body: bytes, headers: dict[str, str]) -> bool:
        ts = str(headers.get("X-Dispatchd-Timestamp") or "")
        got_sig = str(headers.get("X-Dispatchd-Signature") or "")
        expected_sig = "sha256=" + hmac.new(
            webhook_secret.encode("utf-8"),
            f"{ts}.".encode("utf-8") + body,
            hashlib.sha256,
        ).hexdigest()
        sig_valid = bool(ts.isdigit() and got_sig and hmac.compare_digest(got_sig, expected_sig))
        delivered.append({
            "event": headers.get("X-Dispatchd-Event"),
            "signature_verified": sig_valid,
            "payload": json.loads(body.decode("utf-8")),
        })
        return True

    data_dir = tmp_path / "control-plane-data"
    sink = WebhookNotifySink("https://192.0.2.1/hooks/demo", secret=webhook_secret, sender=_capture_webhook)
    profile = AcpProfile(name="demo-acp", command=(sys.executable, "-u", str(agent_script)), supports_set_model=False)
    svc = CoreTaskService(
        CoreSettings(data_dir=data_dir, work_roots=(workdir,), max_active=2, default_executor="acp"),
        approval_policy=DefaultApprovalPolicy(),
        notify_sink=sink,
    )
    svc.register_executor_adapter(
        "acp",
        lambda t, **_kw: AcpRunner(
            cwd=str(workdir),
            profile=profile,
            approval_policy=svc.approval_policy,
            can_use_tool=_make_can_use_tool(svc, t),
            task=t,
        ),
    )
    await svc.start()
    sse_queue = svc.bus.subscribe()
    sse_events: list[str] = []
    try:
        parent = await svc.dispatch(title="Stage 1 Audit", brief="AUDIT_STAGE verify ledger", workdir=str(workdir))
        child = await svc.dispatch(
            title="Stage 2 Review",
            brief="Produce executive digest from Stage 1",
            workdir=str(workdir),
            depends_on=[parent["task_id"]],
        )
        assert child["status"] == "waiting_deps"

        # Wait for the 3rd command (rm -f temp_export.csv) to pause at waiting_approval
        await _wait_until(lambda: svc.tasks[parent["task_id"]].status == "waiting_approval")
        pa = svc.tasks[parent["task_id"]].pending_approval
        assert pa is not None

        # Queue a steer on the waiting DAG child, then resolve parent approval with gate_version
        await svc.steer(child["task_id"], "Keep original ledger untouched")
        await svc.answer_approval(parent["task_id"], "deny", pa["approval_id"], version=pa["gate_version"])

        # Wait for parent and DAG child to complete
        await _wait_until(
            lambda: svc.tasks[parent["task_id"]].status == "completed"
            and svc.tasks[child["task_id"]].status == "completed"
        )
        await _wait_until(lambda: len(delivered) >= 3)
        while not sse_queue.empty():
            ev_name, _ev_data = sse_queue.get_nowait()
            sse_events.append(str(ev_name))

        # Simulate planned hot restart request -> exit 75 marker handoff (in-process callback)
        req_path = data_dir / "restart-request"
        write_restart_request(req_path, reason="planned hot restart demo")
        killed: list[bool] = []
        sr = SelfRestart({"default": svc}, path=req_path, grace=0.0, hot_grace=0.0, kill=lambda: killed.append(True))
        triggered = sr.check()
        assert triggered is True and sr.exiting is True and killed == [True]
        assert sr.marker.is_file()
        marker_doc = json.loads(sr.marker.read_text(encoding="utf-8"))
        assert marker_doc.get("hot") is True and RESTART_EXIT_CODE == 75

        parent_summary = svc.tasks[parent["task_id"]].summary or ""
        child_report = svc.tasks[child["task_id"]].report_markdown or svc.tasks[child["task_id"]].summary or ""
        audit_rows = svc.store.load_audit(task_id=parent["task_id"])
    finally:
        svc.bus.unsubscribe(sse_queue)
        await svc.aclose()

    # Re-open SQLite WAL store fresh to verify persistence across daemon restarts
    reopened = CoreSqliteStateStore(data_dir)
    try:
        persisted = {t.task_id: t.status for t in reopened.load_all()}
    finally:
        reopened.close()

    return {
        "parent_summary": parent_summary,
        "child_summary": child_report,
        "dag_handoff_verified": "handoff=True" in child_report,
        "steer_delivered": "steer=True" in child_report,
        "approval_audit_entries": len(audit_rows),
        "signed_webhooks_captured": [d["event"] for d in delivered],
        "all_webhook_signatures_verified": all(d["signature_verified"] for d in delivered),
        "sse_bus_events_observed": len(sse_events),
        "planned_restart_marker_simulated": True,
        "planned_restart_exit_code": RESTART_EXIT_CODE,
        "persisted_task_statuses": persisted,
    }


async def run_comparison() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="dispatchd-compare-") as tmp:
        tmp_path = Path(tmp)
        work = tmp_path / "work"
        work.mkdir()
        (work / "ledger.csv").write_text("id,amount\n1,100\n", encoding="utf-8")
        agent_script = tmp_path / "demo_acp_agent.py"
        agent_script.write_text(_DEMO_ACP_AGENT, encoding="utf-8")

        raw_res = await _run_raw_single_session(agent_script, work)
        cp_res = await _run_dispatchd_control_plane(agent_script, tmp_path, work)
        return {
            "ok": True,
            "single_session_acp": raw_res,
            "dispatchd_control_plane": cp_res,
        }


def main() -> int:
    print(json.dumps(asyncio.run(run_comparison()), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
