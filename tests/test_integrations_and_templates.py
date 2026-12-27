"""Integration and Codex-review regression tests for Phase 3 templates, CLI, and examples."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import plistlib
import socket
import stat
import subprocess
import sys
import time
import tomllib
import urllib.parse
from pathlib import Path

import httpx
import pytest

from dispatchd import (
    AcpProfile,
    AcpRunner,
    CoreSettings,
    CoreTaskService,
    DefaultApprovalPolicy,
    NullNotifySink,
    build_core_executor_mcp,
    create_core_app,
)
from dispatchd.adapters.codex import CodexAppServerAdapter
from dispatchd.cli.main import (
    _make_acp_factory,
    _quote_ref,
    build_parser,
    build_serve_runtime,
    load_env_file,
    render_service_template,
)

REPO = Path(__file__).resolve().parents[1]


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_cross_platform_service_templates_valid_and_rendered(tmp_path: Path) -> None:
    static_plist = REPO / "templates" / "launchd" / "io.dispatchd.server.plist"
    parsed_static = plistlib.loads(static_plist.read_bytes())
    assert parsed_static["Label"] == "io.dispatchd.server"
    assert parsed_static["KeepAlive"] == {"SuccessfulExit": False}
    assert parsed_static["ExitTimeOut"] == 25

    wrapper = REPO / "templates" / "launchd" / "run-dispatchd.sh"
    if os.name != "nt":
        chk = subprocess.run(["/bin/sh", "-n", str(wrapper)], capture_output=True, text=True, check=False)
        assert chk.returncode == 0, chk.stderr

    static_systemd = (REPO / "templates" / "systemd" / "dispatchd.service").read_text(encoding="utf-8")
    assert "Restart=on-failure" in static_systemd
    assert "EnvironmentFile=-%h/.config/dispatchd/env" in static_systemd
    assert "UMask=0077" in static_systemd

    rendered_plist = render_service_template(
        "launchd",
        binary="/usr/local/bin/dispatchd",
        host="127.0.0.1",
        port=8421,
        config_path="/tmp/dispatchd.yaml",
        data_dir="/tmp/dispatchd-data",
        env_file="/tmp/dispatchd-env",
        log_dir="/tmp/dispatchd-logs",
    )
    plist_obj = plistlib.loads(rendered_plist.encode("utf-8"))
    assert plist_obj["ProgramArguments"][:5] == ["/usr/local/bin/dispatchd", "serve", "--host", "127.0.0.1", "--port"]
    assert "--env-file" in plist_obj["ProgramArguments"]
    assert plist_obj["EnvironmentVariables"]["DISPATCHD_DATA_DIR"] == "/tmp/dispatchd-data"
    assert plist_obj["EnvironmentVariables"]["DISPATCHD_ENV_FILE"] == "/tmp/dispatchd-env"

    # P1-9: systemd escaping & control-char rejection
    rendered_unit = render_service_template(
        "systemd",
        binary="/opt/my tools/dispatchd",
        port=8422,
        config_path="/etc/dispatchd/100%cfg.yaml",
    )
    assert '"%h' not in rendered_unit
    assert '"/opt/my tools/dispatchd"' in rendered_unit
    assert "100%%cfg.yaml" in rendered_unit
    with pytest.raises(ValueError, match="newline"):
        render_service_template("systemd", config_path="/tmp/bad\nExecStart=/bin/sh")
    with pytest.raises(ValueError, match="port"):
        render_service_template("systemd", port=70000)


def test_p0_1_p1_10_p1_12_p1_13_p1_14_p1_15_p1_16_p1_20_packaging_config_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # P0-1: MCP SDK dependency range prevents 1.2..1.7 and 2.x breakage
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    deps = pyproject["project"]["dependencies"]
    assert "mcp>=1.8,<2" in deps

    # P1-10: Safe env file loader refuses loose permissions on POSIX and loads cleanly on all platforms
    bad_env = tmp_path / "loose.env"
    bad_env.write_text("DISPATCHD_SERVER_KEY=loose-key\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(bad_env, 0o644)
        with pytest.raises(PermissionError):
            load_env_file(bad_env, environ={})

    good_env = tmp_path / "strict.env"
    good_env.write_text("# comment\nDISPATCHD_SERVER_KEY='example'\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(good_env, 0o600)
    target_env: dict[str, str] = {}
    loaded = load_env_file(good_env, environ=target_env)
    assert loaded["DISPATCHD_SERVER_KEY"] == "example"
    assert target_env["DISPATCHD_SERVER_KEY"] == "example"

    # P1-12 & P1-16: Custom ACP profiles, max_scheduled honored, unknown default rejected, null notify honored
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    custom_prof = cfg_dir / "custom_acp.yaml"
    custom_prof.write_text(
        "name: local-custom\ncommand:\n  - python3\n  - -u\n  - /tmp/agent.py\n"
        "log_file_flag: --log-file\nsupports_set_model: false\n",
        encoding="utf-8",
    )
    cfg_file = cfg_dir / "dispatchd.yaml"
    cfg_file.write_text(
        "host: 127.0.0.1\n"
        "port: 8499\n"
        "max_active: 4\n"
        "max_scheduled: 4\n"
        "notify:\n"
        "  kind: null\n"
        "  webhook_url: https://192.0.2.1/ignored\n"
        "acp:\n"
        "  default_profile: my-acp\n"
        "  profiles:\n"
        "    my-acp: custom_acp.yaml\n"
        "    inline-acp:\n"
        "      command: ['python3', '-u', '/tmp/inline.py']\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DISPATCHD_CONFIG", str(cfg_file))
    ns = build_parser().parse_args(["serve", "--data-dir", str(tmp_path / "data"), "--no-auth"])
    _app, svc, _sr, host, port = build_serve_runtime(ns)
    try:
        assert host == "127.0.0.1" and port == 8499
        assert svc.max_active == 4 and svc.max_scheduled == 4
        assert type(svc.notify_sink) is NullNotifySink
        assert {"acp", "my-acp", "inline-acp", "gemini", "opencode"} <= set(svc.executor_adapters)
        # P1-14: log_path is passed when profile configures log_file_flag
        t_obj = type("_T", (), {"task_id": "t-log-check", "workdir": str(tmp_path), "model": None, "native": {}})()
        svc.tasks["t-log-check"] = t_obj  # type: ignore[assignment]
        runner = _make_acp_factory(svc, AcpProfile.from_yaml_file(custom_prof))(t_obj)
        assert runner.log_path is not None and runner.log_path.name == "acp.log"
    finally:
        svc.store.close()

    # Unknown default preset rejected (no silent fallback to gemini)
    bad_cfg = cfg_dir / "bad.yaml"
    bad_cfg.write_text("acp:\n  default_preset: nonexistent\n", encoding="utf-8")
    ns_bad = build_parser().parse_args(["serve", "--config", str(bad_cfg), "--data-dir", str(tmp_path / "d2"), "--no-auth"])
    with pytest.raises(ValueError, match="unknown acp default profile"):
        build_serve_runtime(ns_bad)

    # P1-13: Empty command rejected immediately
    with pytest.raises(ValueError, match="cannot be empty"):
        AcpProfile.from_mapping({"name": "empty-cmd", "command": []})

    # P1-20: URL encoding preserves '#' and spaces in task refs
    assert _quote_ref("#1") == "%231"
    assert _quote_ref("audit api") == "audit%20api"


@pytest.mark.asyncio
async def test_p0_4_p0_5_acp_strict_one_time_permission_and_env_scrub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # P0-5: ACP and Codex child envs scrub DISPATCHD_WEBHOOK_SECRET & HTTP_AGENT_API_KEY
    monkeypatch.setenv("DISPATCHD_SERVER_KEY", "srv-secret")
    monkeypatch.setenv("DISPATCHD_WEBHOOK_SECRET", "wh-secret")
    monkeypatch.setenv("DISPATCHD_WEBHOOK_URL", "https://192.0.2.1/hook")
    monkeypatch.setenv("HTTP_AGENT_API_KEY", "http-secret")

    acp_env = AcpRunner(cwd=str(tmp_path), profile=AcpProfile.preset("gemini"))._env()
    codex_env = CodexAppServerAdapter(cwd=str(tmp_path))._env()
    for env in (acp_env, codex_env):
        assert "DISPATCHD_SERVER_KEY" not in env
        assert "DISPATCHD_WEBHOOK_SECRET" not in env
        assert "DISPATCHD_WEBHOOK_URL" not in env
        assert "HTTP_AGENT_API_KEY" not in env

    # P0-4: ACP adapter never falls back from allow_once to allow_always
    always_only_acp = tmp_path / "always_only_acp.py"
    always_only_acp.write_text(
        "import json, sys\n"
        "def send(o): sys.stdout.write(json.dumps({'jsonrpc':'2.0', **o}) + '\\n'); sys.stdout.flush()\n"
        "for raw in sys.stdin:\n"
        "  m = json.loads(raw); rid = m.get('id'); meth = m.get('method')\n"
        "  if meth == 'initialize': send({'id': rid, 'result': {'protocolVersion': 1}})\n"
        "  elif meth == 'session/new': send({'id': rid, 'result': {'sessionId': 'sid-ao'}})\n"
        "  elif meth == 'session/prompt':\n"
        "    send({'id': 'p1', 'method': 'session/request_permission', 'params': {\n"
        "      'toolCall': {'toolCallId': 't1', 'kind': 'execute', 'name': 'run_command', 'rawInput': {'command': 'ls'}},\n"
        "      'options': [{'optionId': 'persist_all', 'kind': 'allow_always'}]\n"
        "    }})\n"
        "    rep = json.loads(sys.stdin.readline())\n"
        "    outcome = rep['result']['outcome']['outcome']\n"
        "    send({'method': 'session/update', 'params': {'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'text': f'outcome={outcome}'}}}})\n"
        "    send({'id': rid, 'result': {'stopReason': 'end_turn'}})\n",
        encoding="utf-8",
    )
    runner = AcpRunner(
        cwd=str(tmp_path),
        profile=AcpProfile(name="ao", command=(sys.executable, "-u", str(always_only_acp)), supports_set_model=False),
        approval_policy=DefaultApprovalPolicy(),
    )
    await runner.connect()
    try:
        await runner.send("go")
        final_res = None
        async for ev in runner.raw_events():
            if ev.get("type") == "result":
                final_res = ev
                break
        assert final_res is not None and "outcome=cancelled" in str(final_res.get("result"))
    finally:
        await runner.close()


@pytest.mark.asyncio
async def test_p1_6_p1_7_p1_8_p1_19_mcp_security_root_path_and_gate_persistence(tmp_path: Path) -> None:
    svc = CoreTaskService(CoreSettings(data_dir=tmp_path / "sec", server_key="sec-key", max_active=0))
    app = create_core_app(svc, authenticate=True, server_key="sec-key", with_mcp=True, with_cli=True)
    fastapi_app = app.app.app
    async with fastapi_app.router.lifespan_context(fastapi_app):
        # P1-7: Strict 4-tool executor MCP rejects non-resident tool invocation
        strict_exe = build_core_executor_mcp(svc, strict_tools=True)
        res = await strict_exe.call_tool("task_status", {"task_id": "t-1"})
        assert res.isError is True and "tool_not_allowed" in res.content[0].text

        # P1-6 & P1-8: Origin validation rejects untrusted browser Origin; root_path=/api slashless MCP avoids 307
        async def _call_asgi(path: str, *, root_path: str = "", headers: list[tuple[bytes, bytes]]) -> int:
            status_holder: list[int] = []
            body_sent = False

            async def _recv():
                nonlocal body_sent
                if body_sent:
                    return {"type": "http.request", "body": b"", "more_body": False}
                body_sent = True
                return {
                    "type": "http.request",
                    "body": b'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}',
                    "more_body": False,
                }

            async def _send(msg):
                if msg["type"] == "http.response.start":
                    status_holder.append(int(msg["status"]))

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": path,
                "raw_path": path.encode("ascii"),
                "root_path": root_path,
                "query_string": b"",
                "headers": headers,
                "client": ("127.0.0.1", 50000),
                "server": ("127.0.0.1", 8420),
            }
            await app(scope, _recv, _send)
            return status_holder[0]

        base_hdrs = [
            (b"authorization", b"Bearer sec-key"),
            (b"content-type", b"application/json"),
            (b"accept", b"application/json, text/event-stream"),
        ]
        # Untrusted Origin rejected with 403
        st_evil = await _call_asgi(
            "/mcp/supervisor/",
            headers=[*base_hdrs, (b"origin", b"https://evil.example")],
        )
        assert st_evil == 403

        # Non-empty root_path="/api" normalizes cleanly and returns 200 (never 307)
        st_prefixed = await _call_asgi("/api/mcp/supervisor", root_path="/api", headers=base_hdrs)
        assert st_prefixed == 200

        # P1-19: gate_version persists across restarts and answer_approval writes resolution audit
        t_rec = await svc.dispatch(title="gate persist", brief="run gate")
        t_obj = svc.tasks[t_rec["task_id"]]
        t_obj.status = "running"
        waiter = asyncio.create_task(svc.evaluate_command_approval(t_obj, "rm -f /tmp/x"))
        for _ in range(50):
            if t_obj.status == "waiting_approval":
                break
            await asyncio.sleep(0.01)
        pa = t_obj.pending_approval
        assert pa is not None and pa["gate_version"] == 1
        await svc.answer_approval(t_obj.task_id, "once", pa["approval_id"], via="feishu", version=1)
        dec = await waiter
        assert dec.action == "allow"
        audits = svc.store.load_audit(task_id=t_obj.task_id)
        assert any(a.get("kind") == "approval_resolution" and a.get("via") == "feishu" for a in audits)

    # Restart service against the same SQLite store -> next gate_version must be 2, not 1
    svc2 = CoreTaskService(CoreSettings(data_dir=tmp_path / "sec", server_key="sec-key", max_active=0))
    await svc2.start()
    try:
        t2 = svc2.tasks[t_rec["task_id"]]
        t2.status = "running"
        waiter2 = asyncio.create_task(svc2.evaluate_command_approval(t2, "rm -f /tmp/y"))
        for _ in range(50):
            if t2.status == "waiting_approval":
                break
            await asyncio.sleep(0.01)
        assert t2.pending_approval is not None and t2.pending_approval["gate_version"] == 2
        await svc2.answer_approval(t2.task_id, "deny", t2.pending_approval["approval_id"], version=2)
        await waiter2
    finally:
        await svc2.aclose()


@pytest.mark.asyncio
async def test_p0_2_p0_3_p1_1_p1_4_p2_2_bridge_negative_security_cases() -> None:
    bridge_mod = _load_module(
        REPO / "examples" / "chat-webhook-cards" / "bridge_server.py", "test_bridge_neg"
    )
    # P0-2: Empty webhook_secret fails closed with 401
    cfg_unsigned = bridge_mod.BridgeConfig(webhook_secret="")
    app_unsigned = bridge_mod.create_bridge_app(cfg_unsigned)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_unsigned), base_url="http://127.0.0.1") as c:
        r = await c.post("/hooks/dispatchd", json={"event": "task.completed", "data": {}})
        assert r.status_code == 401

    # P1-1, P0-3, P2-2: Stale Feishu timestamp, non-object JSON, missing approval_id, unauthorized user
    cfg = bridge_mod.BridgeConfig(
        webhook_secret="wh-sec",
        feishu_verification_token="f-tok",
        feishu_encrypt_key="f-enc",
        allowed_feishu_users=frozenset({"ou_admin"}),
        slack_signing_secret="s-sec",
        allowed_slack_users=frozenset({"U_ADMIN"}),
    )
    app = bridge_mod.create_bridge_app(cfg)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as c:
        # Non-object JSON array returns 400 (never 500)
        ts = str(int(time.time()))
        arr_body = b"[1,2,3]"
        sig = bridge_mod.sign_dispatchd_webhook("wh-sec", ts, arr_body)
        r_arr = await c.post(
            "/hooks/dispatchd",
            headers={"X-Dispatchd-Timestamp": ts, "X-Dispatchd-Signature": sig},
            content=arr_body,
        )
        assert r_arr.status_code == 400

        # Stale Feishu timestamp ("1") rejected with 401
        stale_body = b'{"token":"f-tok","type":"url_verification","challenge":"x"}'
        stale_sig = hashlib.sha256(b"1nonce1f-enc" + stale_body).hexdigest()
        r_stale = await c.post(
            "/callbacks/feishu",
            headers={
                "X-Lark-Request-Timestamp": "1",
                "X-Lark-Request-Nonce": "nonce1",
                "X-Lark-Signature": stale_sig,
            },
            content=stale_body,
        )
        assert r_stale.status_code == 401

        # Slack callback missing approval_id/gate_version rejected with 400
        bad_val = json.dumps({"task_id": "t-1", "choice": "once"})
        sl_payload = json.dumps({
            "type": "block_actions",
            "user": {"id": "U_ADMIN"},
            "actions": [{"action_id": "dispatchd_approve_once", "value": bad_val}],
        })
        form = urllib.parse.urlencode({"payload": sl_payload}).encode("utf-8")
        sl_sig = bridge_mod.sign_slack_request("s-sec", ts, form)
        r_missing = await c.post(
            "/callbacks/slack",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Slack-Request-Timestamp": ts,
                "X-Slack-Signature": sl_sig,
            },
            content=form,
        )
        assert r_missing.status_code == 400

        # Slack unauthorized user rejected with 403
        unauth_payload = json.dumps({
            "type": "block_actions",
            "user": {"id": "U_STRANGER"},
            "actions": [{"action_id": "dispatchd_approve_once", "value": bad_val}],
        })
        form_u = urllib.parse.urlencode({"payload": unauth_payload}).encode("utf-8")
        sl_sig_u = bridge_mod.sign_slack_request("s-sec", ts, form_u)
        r_unauth = await c.post(
            "/callbacks/slack",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Slack-Request-Timestamp": ts,
                "X-Slack-Signature": sl_sig_u,
            },
            content=form_u,
        )
        assert r_unauth.status_code == 403


@pytest.mark.asyncio
async def test_example_openclaw_mcp_live_self_test() -> None:
    mod = _load_module(REPO / "examples" / "openclaw-mcp" / "verify_openclaw_mcp.py", "test_openclaw_example")
    receipt = await mod.run_self_test()
    assert receipt["ok"] is True
    assert receipt["resident_tool_count"] == 10
    assert receipt["max_schema_bytes"] < 512
    assert receipt["task_status"] == "completed"


@pytest.mark.asyncio
async def test_example_hermes_mcp_live_self_test() -> None:
    mod = _load_module(REPO / "examples" / "hermes-mcp" / "verify_hermes_mcp.py", "test_hermes_example")
    receipt = await mod.run_self_test()
    assert receipt["ok"] is True
    assert receipt["dag_handoff_verified"] is True
    assert receipt["approval_gate_verified"] is True
    assert receipt["steer_verified"] is True
    assert receipt["parent_status"] == "completed"
    assert receipt["child_status"] == "completed"


@pytest.mark.asyncio
async def test_example_chat_webhook_cards_live_self_test() -> None:
    mod = _load_module(REPO / "examples" / "chat-webhook-cards" / "verify_webhook_cards.py", "test_cards_example")
    receipt = await mod.run_self_test()
    assert receipt["ok"] is True
    assert receipt["tampered_signature_rejected"] is True
    assert receipt["feishu_encrypted_url_verification"] is True
    assert receipt["feishu_unauthorized_operator_blocked"] is True
    assert receipt["feishu_stale_replay_blocked"] is True
    assert "allow_esc" in str(receipt["feishu_summary"])
    assert "deny_esc" in str(receipt["slack_summary"])


@pytest.mark.asyncio
async def test_example_acp_control_plane_comparison_demo() -> None:
    mod = _load_module(REPO / "examples" / "acp-control-plane-demo" / "demo_compare.py", "test_acp_compare_demo")
    receipt = await mod.run_comparison()
    assert receipt["ok"] is True
    cp = receipt["dispatchd_control_plane"]
    assert cp["dag_handoff_verified"] is True
    assert cp["steer_delivered"] is True
    assert cp["all_webhook_signatures_verified"] is True
    assert cp["sse_bus_events_observed"] >= 2
    assert cp["planned_restart_marker_simulated"] is True
    assert cp["planned_restart_exit_code"] == 75
    assert cp["approval_audit_entries"] == 4
    assert "task.needs_approval" in cp["signed_webhooks_captured"]
    assert "task.completed" in cp["signed_webhooks_captured"]
    assert set(cp["persisted_task_statuses"].values()) == {"completed"}


def test_real_serve_subprocess_health_and_exit_75_hot_restart(tmp_path: Path) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])

    data_dir = tmp_path / "serve-data"
    env_file = tmp_path / "serve.env"
    env_file.write_text("DISPATCHD_SERVER_KEY=serve-subproc-key\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(env_file, 0o600)
    env = {k: v for k, v in os.environ.items() if not k.startswith("DISPATCHD_")}
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "dispatchd.cli.main",
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--data-dir",
            str(data_dir),
            "--env-file",
            str(env_file),
            "--log-level",
            "error",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        healthy = False
        deadline = time.monotonic() + 10.0
        with httpx.Client(timeout=2.0, trust_env=False) as client:
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    r = client.get(f"http://127.0.0.1:{port}/health")
                    if r.status_code == 200 and r.json().get("ok") is True:
                        healthy = True
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.1)
        if not healthy:
            proc.terminate()
            _out, err = proc.communicate(timeout=5.0)
            pytest.fail(f"dispatchd serve failed to become healthy (rc={proc.returncode}, stderr={err})")

        # Trigger planned hot restart via restart-request file and verify exit code 75
        (data_dir / "restart-request").write_text("planned hot restart test\n", encoding="utf-8")
        rc = proc.wait(timeout=15.0)
        assert rc == 75, f"expected planned hot restart exit code 75, got {rc}"
        assert (data_dir / "dispatchd-restart-pending").is_file()
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
