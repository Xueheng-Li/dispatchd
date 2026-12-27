"""Regression tests covering all Round-1 independent review P0/P1/P2 findings."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import httpx
import pytest

from dispatchd import (
    AcpProfile,
    AcpRunner,
    ApprovalDecision,
    CoreSettings,
    CoreSqliteStateStore,
    CoreTaskService,
    DefaultApprovalPolicy,
    Task,
    TaskError,
    build_core_executor_mcp,
)
from dispatchd.adapters.claude import ClaudeCodeAdapter, write_mcp_config
from dispatchd.adapters.http_agent import HttpAgentAdapter, HttpAgentConfig, HttpAgentError
from dispatchd.cli import exec_cli
from dispatchd.cli.main import _make_can_use_tool, build_parser, build_serve_runtime
from dispatchd.mcp.executor import CliExecHandler
from dispatchd.trace import TraceBook


def _write_exec_cmd(path: Path, body: str) -> tuple[str, ...]:
    path.write_text(body, encoding="utf-8")
    return (sys.executable, "-u", str(path))


async def _wait_until(pred, *, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not pred():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("condition timed out")
        await asyncio.sleep(0.01)


# ── P0-2: CoreTaskService + AcpRunner terminates cleanly on result & propagates is_error
@pytest.mark.asyncio
async def test_p0_2_core_service_with_acp_runner_completes_and_fails_on_is_error(tmp_path: Path) -> None:
    fake_acp_cmd = _write_exec_cmd(
        tmp_path / "fake_acp_e2e.py",
        """
import json, sys

def send(obj):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\\n")
    sys.stdout.flush()

for raw in sys.stdin:
    m = json.loads(raw)
    rid = m.get("id")
    meth = m.get("method")
    p = m.get("params") or {}
    if meth == "initialize":
        send({"id": rid, "result": {"protocolVersion": 1}})
    elif meth == "session/new":
        send({"id": rid, "result": {"sessionId": "sid-e2e-1"}})
    elif meth == "session/prompt":
        txt = (p.get("prompt") or [{}])[0].get("text", "")
        if "FAIL_NOW" in txt:
            send({"id": rid, "error": {"code": -32000, "message": "upstream model error"}})
        else:
            send({
                "method": "session/update",
                "params": {
                    "sessionId": "sid-e2e-1",
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "All checks passed."}},
                },
            })
            send({"id": rid, "result": {"stopReason": "end_turn"}})
""",
    )
    profile = AcpProfile(name="fake-e2e", command=fake_acp_cmd, supports_set_model=False)
    ws = tmp_path / "ws"
    ws.mkdir()
    svc = CoreTaskService(
        CoreSettings(data_dir=tmp_path / "data", max_active=2, default_executor="acp"),
        executor_adapters={"acp": lambda t, **_kw: AcpRunner(cwd=str(ws), profile=profile, task=t)},
    )
    await svc.start()
    try:
        ok_task = await svc.dispatch(title="acp ok", brief="run checks", workdir=str(ws))
        await _wait_until(lambda: svc.tasks[ok_task["task_id"]].status == "completed")
        assert "All checks passed" in (svc.tasks[ok_task["task_id"]].summary or "")

        bad_task = await svc.dispatch(title="acp fail", brief="FAIL_NOW", workdir=str(ws))
        await _wait_until(lambda: svc.tasks[bad_task["task_id"]].status == "failed")
        assert "upstream model error" in (svc.tasks[bad_task["task_id"]].error or "")
    finally:
        await svc.aclose()


# ── P0-3: Default _file_roots blocks cross-task cli_auth.json while allowing task.workdir
@pytest.mark.asyncio
async def test_p0_3_default_file_roots_block_cli_auth_and_allow_task_workdir(tmp_path: Path) -> None:
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()
    deliverable = ws_a / "output.md"
    deliverable.write_text("# Deliverable OK", encoding="utf-8")

    svc = CoreTaskService(CoreSettings(data_dir=tmp_path / "data", work_roots=(), max_active=0))
    await svc.start()
    try:
        ta = await svc.dispatch(title="task A", brief="do A", workdir=str(ws_a))
        tb = await svc.dispatch(title="task B", brief="do B", workdir=str(ws_b))
        _, auth_a = svc.issue_cli_token(ta["task_id"])

        # Legitimate deliverable inside task.workdir succeeds with empty work_roots
        await svc.report_file(ta["task_id"], path=str(deliverable), deliverable=True)
        assert svc.read_file(ta["task_id"], str(deliverable))["content"] == "# Deliverable OK"

        # Cross-task cli_auth.json exfiltration is forbidden
        with pytest.raises(TaskError) as exc_cross:
            await svc.report_file(tb["task_id"], path=str(auth_a))
        assert exc_cross.value.code == "task_forbidden"

        # Even own cli_auth.json cannot be registered or read
        with pytest.raises(TaskError) as exc_self:
            await svc.report_file(ta["task_id"], path=str(auth_a))
        assert exc_self.value.code == "task_forbidden"
    finally:
        await svc.aclose()


# ── P0-4: Wrapper option values & shell keywords cannot bypass hard-deny under bypassPermissions
def test_p0_4_hard_deny_blocks_wrapper_options_keywords_and_subshells() -> None:
    ap = DefaultApprovalPolicy()
    bypasses = (
        "nice -n 10 sudo rm -rf /",
        "env -u FOO sudo id",
        "timeout 5 sudo id",
        "timeout -s KILL 5 su -",
        "nice -n 5 git -C /tmp/repo push --force origin main",
        "if true; then sudo id; fi",
        "echo $(sudo id)",
        "ls & sudo id",
    )
    for cmd in bypasses:
        dec = ap.decide_command(None, cmd, mode="bypassPermissions")
        assert dec.action == "deny", f"expected deny under bypassPermissions for {cmd!r}, got {dec}"


# ── P0-5, P1-1, P2-3: Relative approval_policy_file, YAML host/port, SelfRestart, notify_sink.bus
def test_p0_5_p1_1_p2_3_serve_runtime_resolves_relative_policy_and_binds_bus(tmp_path: Path, monkeypatch) -> None:
    from dispatchd.cli.main import main as cli_main

    cfg_dir = tmp_path / "cfg"
    assert cli_main(["init-config", "--dir", str(cfg_dir)]) == 0
    cfg_file = cfg_dir / "dispatchd.yaml"
    cfg_file.write_text(
        cfg_file.read_text(encoding="utf-8").replace("port: 8420", "port: 9123"),
        encoding="utf-8",
    )

    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)

    ns = build_parser().parse_args(["serve", "--config", str(cfg_file), "--data-dir", str(tmp_path / "data"), "--no-auth"])
    app, svc, sr, host, port = build_serve_runtime(ns)
    try:
        assert app is not None
        assert host == "127.0.0.1"
        assert port == 9123
        assert svc.notify_sink.bus is svc.bus  # type: ignore[attr-defined]
        assert sr.path == tmp_path / "data" / "restart-request"
    finally:
        svc.store.close()


# ── P1-2: Approval bridge escalates ask -> waiting_approval -> human answer
@pytest.mark.asyncio
async def test_p1_2_can_use_tool_bridge_escalates_ask_to_human_approval(tmp_path: Path) -> None:
    svc = CoreTaskService(CoreSettings(data_dir=tmp_path / "ap", max_active=0))
    await svc.start()
    try:
        created = await svc.dispatch(title="escalate test", brief="run rm")
        t = svc.tasks[created["task_id"]]
        t.status = "running"
        cb = _make_can_use_tool(svc, t)

        wait_dec = asyncio.create_task(cb("Bash", {"command": "rm -f /tmp/demo.tmp"}))
        await _wait_until(lambda: t.status == "waiting_approval")
        pa = t.pending_approval
        assert pa is not None
        await svc.answer_approval(t.task_id, "once", pa["approval_id"], version=pa["gate_version"])
        dec = await wait_dec
        assert dec.action == "allow"
    finally:
        await svc.aclose()


# ── P1-3: steer() before adapter ready queues cleanly; transport error does not drop steer
@pytest.mark.asyncio
async def test_p1_3_steer_before_ready_and_error_preserves_queue(tmp_path: Path) -> None:
    connect_gate = asyncio.Event()
    steers_seen: list[str] = []
    fail_once = {"flag": True}

    class _SlowAdapter:
        async def connect(self) -> None:
            await connect_gate.wait()

        async def send(self, text: str) -> None:
            del text

        async def steer(self, text: str) -> None:
            if fail_once["flag"]:
                fail_once["flag"] = False
                raise RuntimeError("transient transport glitch")
            steers_seen.append(text)

        async def interrupt(self) -> None:
            pass

        async def raw_events(self):
            yield {"type": "result", "subtype": "success", "is_error": False, "text": "done"}

        async def set_model(self, model: str | None) -> None:
            del model

        async def set_permission_mode(self, mode: str) -> None:
            del mode

        async def close(self, *, interrupt: bool = False) -> None:
            del interrupt

    svc = CoreTaskService(
        CoreSettings(data_dir=tmp_path / "steer", max_active=1, default_executor="slow"),
        executor_adapters={"slow": lambda _t: _SlowAdapter()},
    )
    await svc.start()
    try:
        created = await svc.dispatch(title="slow start", brief="go")
        tid = created["task_id"]
        await _wait_until(lambda: tid in svc._active_adapters)
        # Adapter is not ready yet -> must queue, NOT fail calling steer on unconnected adapter
        res = await svc.steer(tid, "early steer")
        assert res.get("queued") is True
        assert len(svc.tasks[tid].steer_queue) == 1

        # Simulate ready adapter raising on steer -> item must stay in steer_queue (not dropped)
        svc._ready_adapters.add(tid)
        with pytest.raises(RuntimeError, match="transient transport glitch"):
            await svc._flush_steers(svc.tasks[tid])
        assert len(svc.tasks[tid].steer_queue) == 1
        svc._ready_adapters.discard(tid)

        # Release connect_gate -> retry succeeds and completes
        connect_gate.set()
        await _wait_until(lambda: svc.tasks[tid].status == "completed")
        assert steers_seen == ["early steer"]
        assert svc.tasks[tid].steer_queue == []
    finally:
        await svc.aclose()


# ── P1-4: AcpRunner cleans up subprocess on connect failure
@pytest.mark.asyncio
async def test_p1_4_acp_connect_failure_terminates_child(tmp_path: Path) -> None:
    bad_acp_cmd = _write_exec_cmd(
        tmp_path / "bad_acp.py",
        """
import json, sys, time
for raw in sys.stdin:
    m = json.loads(raw)
    if m.get("method") == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": m["id"], "error": {"code": -1, "message": "boom"}}) + "\\n")
        sys.stdout.flush()
        time.sleep(30)
""",
    )
    runner = AcpRunner(cwd=str(tmp_path), profile=AcpProfile(name="bad", command=bad_acp_cmd))
    with pytest.raises(RuntimeError, match="ACP initialize failed"):
        await runner.connect()
    assert runner.closed.is_set()
    assert runner.proc is not None and runner.proc.returncode is not None


# ── P1-5: TraceBook works directly with CoreSqliteStateStore.conn
def test_p1_5_trace_book_works_with_core_sqlite_conn(tmp_path: Path) -> None:
    store = CoreSqliteStateStore(tmp_path / "trace-db")
    try:
        tb = TraceBook(store.conn)
        node = tb.put("t-1", {"kind": "tool", "cls": "read", "title": "read file", "status": "done"})
        assert node["seq"] == 1
        nodes = tb.nodes("t-1")
        assert len(nodes) == 1 and nodes[0]["title"] == "read file"
    finally:
        store.close()


# ── P1-6: _NoRedirectHandler, CliExecHandler loopback enforcement, credential_use grant check
@pytest.mark.asyncio
async def test_p1_6_redirect_loopback_and_credential_grant(tmp_path: Path) -> None:
    # 1) _NoRedirectHandler blocks 302 redirects
    handler = exec_cli._NoRedirectHandler()
    req = urllib.request.Request("http://127.0.0.1:8420/v1/cli/exec")
    with pytest.raises(urllib.error.HTTPError) as exc_redir:
        handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example.invalid/")
    assert exc_redir.value.code == 302

    # 2) CliExecHandler rejects non-loopback client peer
    svc = CoreTaskService(CoreSettings(data_dir=tmp_path / "cli-sec", max_active=0))
    await svc.start()
    try:
        t = await svc.dispatch(title="cli peer", brief="test")
        svc.tasks[t["task_id"]].status = "running"
        tok, _ = svc.issue_cli_token(t["task_id"])
        cli_handler = CliExecHandler(svc)
        statuses: list[int] = []

        async def _recv():
            return {"type": "http.request", "body": b"{}", "more_body": False}

        async def _send(msg):
            if msg["type"] == "http.response.start":
                statuses.append(msg["status"])

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/v1/cli/exec/tools",
            "headers": [(b"authorization", f"Bearer {tok}".encode())],
            "client": ("198.51.100.42", 55555),
            "query_string": b"",
        }
        await cli_handler(scope, _recv, _send)
        assert statuses == [403]

        # 3) credential_use & get_credential_meta enforce grant_checker
        def _deny_grant(_tid: str) -> None:
            raise TaskError("task_forbidden", "grant revoked")

        exe = build_core_executor_mcp(svc, allowed_task_id=t["task_id"], grant_checker=_deny_grant, compact=False)
        res_use = await exe.call_tool("credential_use", {"handle": "demo", "mode": "http"})
        res_meta = await exe.call_tool("get_credential_meta", {"handle_or_system": "demo"})
        assert res_use.isError is True and "grant revoked" in res_use.content[0].text
        assert res_meta.isError is True and "grant revoked" in res_meta.content[0].text
    finally:
        await svc.aclose()


# ── P1-7: HttpAgentAdapter trailing EOF SSE frame without newline & buffer limit
@pytest.mark.asyncio
async def test_p1_7_http_agent_eof_sse_without_newline_and_limit() -> None:
    class _FakeContent:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        async def iter_any(self):
            for c in self._chunks:
                yield c

    class _FakeResp:
        status = 200

        def __init__(self, chunks: list[bytes]) -> None:
            self.content = _FakeContent(chunks)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _FakeSession:
        closed = False

        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        def get(self, *a, **kw):
            return _FakeResp(self._chunks)

    ad = HttpAgentAdapter(
        config=HttpAgentConfig(base_url="http://127.0.0.1:9999"),
        session=_FakeSession([b'event: run.completed\ndata: {"output": "tail ok"}']),  # type: ignore[arg-type]
    )
    ad.run_id = "r-eof"
    events = [ev async for ev in ad.raw_events()]
    assert any(ev.get("type") == "result" and ev.get("text") == "tail ok" for ev in events)


# ── P1-8: ClaudeCodeAdapter scrubs DISPATCHD_SERVER_KEY & write_mcp_config refuses symlinks
def test_p1_8_claude_env_scrub_and_symlink_safe_mcp_config(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "outside.json"
    target.write_text("keep", encoding="utf-8")
    link = tmp_path / "mcp.json"
    try:
        link.symlink_to(target)
    except OSError:
        pass  # Windows without Developer Mode / SeCreateSymbolicLinkPrivilege
    else:
        with pytest.raises(ValueError, match="symlink"):
            write_mcp_config(link, "exec", "http://127.0.0.1:8420/mcp/executor/", "secret")

    real_path = tmp_path / "safe_mcp.json"
    write_mcp_config(real_path, "exec", "http://127.0.0.1:8420/mcp/executor/", "secret")
    if os.name != "nt":
        assert stat.S_IMODE(real_path.stat().st_mode) == 0o600

    # Verify build_options explicitly clears DISPATCHD_SERVER_KEY when claude_agent_sdk is available
    ad = ClaudeCodeAdapter(cwd=str(tmp_path))
    try:
        opts = ad.build_options()
        assert opts.env.get("DISPATCHD_SERVER_KEY") == ""
        assert opts.env.get("DISPATCHD_WEBHOOK_SECRET") == ""
    except RuntimeError:
        pass  # Optional extra not installed in minimal environments


# ── P2-1 & P2-2: Canonical Apache-2.0 LICENSE and CoreTaskService input validation
@pytest.mark.asyncio
async def test_p2_1_license_canonical_and_p2_2_service_validation(tmp_path: Path) -> None:
    lic = (Path(__file__).resolve().parents[1] / "LICENSE").read_text(encoding="utf-8")
    lic_flat = " ".join(lic.split())
    assert "direct, indirect, special, incidental, or consequential" in lic_flat
    assert "under no event or legal theory" not in lic_flat
    assert "boilerplate notice to the boilerplate notice" not in lic_flat

    ws = tmp_path / "ws"
    ws.mkdir()
    doc = ws / "temp.txt"
    doc.write_text("hi", encoding="utf-8")
    svc = CoreTaskService(CoreSettings(data_dir=tmp_path / "val", max_active=0))
    await svc.start()
    try:
        with pytest.raises(TaskError) as exc_eff:
            await svc.dispatch(title="bad eff", brief="go", reasoning_effort="bogus")
        assert exc_eff.value.code == "task_bad_request"

        t = await svc.dispatch(title="ok", brief="go", workdir=str(ws))
        tid = t["task_id"]
        await svc.report_file(tid, path=str(doc))
        doc.unlink()
        with pytest.raises(TaskError) as exc_nf:
            svc.read_file(tid, str(doc))
        assert exc_nf.value.code == "task_not_found"

        with pytest.raises(TaskError) as exc_out:
            await svc.submit_report(tid, summary="done", outcome="not_a_real_outcome")
        assert exc_out.value.code == "task_bad_request"

        with pytest.raises(TaskError) as exc_json:
            await svc.submit_report(tid, summary="done", result={"bad": object()})  # type: ignore[dict-item]
        assert exc_json.value.code == "task_bad_request"
    finally:
        await svc.aclose()
