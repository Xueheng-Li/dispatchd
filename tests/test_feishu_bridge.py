"""Comprehensive unit, security, SDK-wire, and live-server E2E tests for dispatchd[feishu]."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import threading
import time
import tomllib
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from dispatchd import CoreSettings, CoreTaskService, create_core_app
from dispatchd.cli.main import build_parser
from dispatchd.feishu import (
    CardActionDispatcher,
    DispatchdApiClient,
    DispatchdAuthError,
    DispatchdControlClient,
    FeishuBridgeConfig,
    FeishuProgressBridge,
    FeishuTarget,
    LarkSdkTransport,
    LarkWsCardListener,
    PatchCardResult,
    SendCardResult,
    card_utf8_bytes,
    derive_message_uuid,
    format_duration,
    load_feishu_bridge_config,
    parse_sse_lines,
    render_overview_card,
    render_task_card,
    resolve_feishu_domain,
    serialize_card_json,
)
from dispatchd.feishu.constants import DEFAULT_MAX_TRACE_NODES_PER_TASK, STATUS_META
from dispatchd.feishu.transport import import_lark_oapi

REPO = Path(__file__).resolve().parents[1]
MIDDOT_CHARS = ("·", "•", "‧", "・")


class FakeFeishuTransport:
    """In-memory Feishu transport recording every send_card and patch_card payload."""

    def __init__(self, *, fail_send: SendCardResult | None = None, fail_patch: PatchCardResult | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self.patched: list[dict[str, Any]] = []
        self._seq = 0
        self.fail_send = fail_send
        self.fail_patch = fail_patch
        self.send_delay: float = 0.0

    async def send_card(
        self,
        target: FeishuTarget,
        card: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> SendCardResult:
        if self.send_delay > 0:
            await asyncio.sleep(self.send_delay)
        if self.fail_send is not None:
            return self.fail_send
        self._seq += 1
        mid = f"om_fake_{self._seq}"
        self.sent.append({
            "message_id": mid,
            "target": target,
            "card": json.loads(serialize_card_json(card)),
            "idempotency_key": idempotency_key,
            "ts": time.monotonic(),
        })
        return SendCardResult(ok=True, message_id=mid, status_code=200, code=0, msg="ok")

    async def patch_card(self, message_id: str, card: Mapping[str, Any]) -> PatchCardResult:
        if self.fail_patch is not None:
            return self.fail_patch
        self.patched.append({
            "message_id": message_id,
            "card": json.loads(serialize_card_json(card)),
            "ts": time.monotonic(),
        })
        return PatchCardResult(ok=True, message_id=message_id, status_code=200, code=0, msg="ok")


def _extract_buttons(card: Mapping[str, Any]) -> list[dict[str, Any]]:
    buttons: list[dict[str, Any]] = []

    def _walk(node: Any) -> None:
        if isinstance(node, Mapping):
            if node.get("tag") == "button":
                buttons.append(dict(node))
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(card)
    return buttons


def _assert_no_middot(text: str) -> None:
    for ch in MIDDOT_CHARS:
        assert ch not in text, f"Forbidden middle dot {ch!r} found in rendered text: {text[:200]}"


# ── 1. Packaging, Core Purity & Config Tests ──


def test_packaging_optional_extra_does_not_pollute_core_dependencies() -> None:
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    core_deps = pyproject["project"]["dependencies"]
    assert all("lark" not in d.lower() for d in core_deps)
    feishu_extra = pyproject["project"]["optional-dependencies"]["feishu"]
    assert any(d.startswith("lark-oapi") for d in feishu_extra)


def test_import_lark_oapi_helpful_error_when_absent_and_fail_closed_on_broken_internal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dispatchd.feishu.transport as tmod

    def _missing_top(name: str):
        err = ModuleNotFoundError("No module named 'lark_oapi'")
        err.name = "lark_oapi"
        raise err

    monkeypatch.setattr(tmod.importlib, "import_module", _missing_top)
    with pytest.raises(ImportError, match=r"dispatchd\[feishu\]"):
        import_lark_oapi()

    def _broken_inner(name: str):
        err = ModuleNotFoundError("No module named 'Crypto'")
        err.name = "Crypto"
        raise err

    monkeypatch.setattr(tmod.importlib, "import_module", _broken_inner)
    with pytest.raises(ModuleNotFoundError, match="Crypto"):
        import_lark_oapi()


def test_config_loading_cli_parser_and_validation() -> None:
    parser = build_parser()
    ns = parser.parse_args([
        "--url",
        "http://127.0.0.1:8425",
        "--server-key",
        "k1",
        "feishu-bridge",
        "--mode",
        "interactive",
        "--card-mode",
        "overview",
        "--open-id",
        "ou_example_owner",
        "--allowed-users",
        "ou_example_owner,ou_second",
        "--throttle",
        "2.5",
        "--brand-name",
        "custom-brand",
    ])
    assert ns.cmd == "feishu-bridge"
    assert ns.mode == "interactive"
    assert ns.card_mode == "overview"
    assert ns.throttle == 2.5

    cfg = load_feishu_bridge_config(
        environ={
            "FEISHU_APP_ID": "cli_example",
            "FEISHU_APP_SECRET": "sec_example",
            "FEISHU_CHAT_ID": "oc_env_chat",
            "ALLOWED_FEISHU_USERS": "ou_env_user",
        },
        open_id="ou_cli_override",
        brand_name="renamed-plane",
    )
    assert cfg.target == FeishuTarget("ou_cli_override", "open_id")
    assert cfg.mode == "push"
    assert cfg.brand_name == "renamed-plane"
    assert cfg.allowed_feishu_users == frozenset({"ou_env_user"})
    cfg.validate()

    # Ambiguous chat_id + open_id rejected both via CLI and via env
    with pytest.raises(ValueError, match="only one"):
        load_feishu_bridge_config(environ={}, chat_id="oc_1", open_id="ou_1")
    with pytest.raises(ValueError, match="both FEISHU_CHAT_ID and FEISHU_OPEN_ID"):
        load_feishu_bridge_config(environ={"FEISHU_CHAT_ID": "oc_1", "FEISHU_OPEN_ID": "ou_1"})

    # Invalid domain, throttle, and missing credentials rejected
    assert resolve_feishu_domain("feishu") == "https://open.feishu.cn"
    assert resolve_feishu_domain("lark") == "https://open.larksuite.com"
    with pytest.raises(ValueError, match="FEISHU_DOMAIN"):
        resolve_feishu_domain("ftp://invalid")
    with pytest.raises(ValueError, match="https://"):
        resolve_feishu_domain("http://open.feishu.cn")
    with pytest.raises(ValueError, match="credentials"):
        resolve_feishu_domain("https://user:pass@open.feishu.cn")
    with pytest.raises(ValueError, match="origin"):
        resolve_feishu_domain("https://open.feishu.cn/custom?x=1")
    with pytest.raises(ValueError, match="overview"):
        FeishuBridgeConfig(
            app_id="cli_x",
            app_secret="sec_x",
            target=FeishuTarget("ou_1", "open_id"),
            mode="interactive",
            card_mode="overview",
        ).validate()
    bad_cfg = FeishuBridgeConfig(
        app_id="cli_x",
        app_secret="sec_x",
        target=FeishuTarget("ou_1", "open_id"),
        throttle_seconds=0.1,
    )
    with pytest.raises(ValueError, match="throttle_seconds"):
        bad_cfg.validate()


# ── 2. Card JSON 2.0 Rendering, Truncation & Mode Separation Tests ──


def test_render_task_card_covers_all_statuses_without_middot_and_enforces_modes() -> None:
    now = 1_750_000_200.0
    for status, (expected_label, expected_color) in STATUS_META.items():
        task: dict[str, Any] = {
            "task_id": f"t-test-{status}",
            "seq": 7,
            "title": f"任务 {status}",
            "status": status,
            "executor": "codex",
            "model": "gpt-6.2-astra",
            "started_at": now - 75.0,
            "finished_at": now - 5.0 if status in ("completed", "failed", "cancelled", "interrupted") else None,
            "queue_position": 2 if status == "queued" else None,
            "progress": {"done": 2, "total": 5, "current": "执行单元测试", "note": "已通过 32 项"},
            "pending_approval": (
                {
                    "approval_id": "ap-123",
                    "command": "rm -rf build/cache",
                    "reason": "destructive command",
                    "gate_version": 3,
                }
                if status == "waiting_approval"
                else None
            ),
            "summary": "全部回归通过并生成报告" if status == "completed" else None,
            "error": "exit code 1: syntax error" if status in ("failed", "interrupted") else None,
        }
        detail = {
            "files": [
                {"name": "report.md", "deliverable": True},
                {"name": "chart.png", "deliverable": True},
                {"name": "raw.log", "deliverable": False},
            ],
            "questions": [
                {
                    "question_id": "q-99",
                    "question": "请选择部署目标环境",
                    "default": "staging",
                    "options": ["staging", "production"],
                    "status": "pending",
                    "gate_version": 2,
                }
            ]
            if status == "waiting_answer"
            else [],
        }
        trace_nodes = [
            {"id": "n-1", "seq": 1, "kind": "tool", "tool": "read", "status": "done", "title": "pyproject.toml", "started_at": now - 60, "ended_at": now - 59.5},
            {"id": "n-2", "seq": 2, "kind": "tool", "tool": "exec", "status": "running", "title": "pytest -q", "started_at": now - 10},
        ]

        # Push mode: NEVER includes interactive buttons
        push_card = render_task_card(
            task,
            detail=detail,
            trace_nodes=trace_nodes,
            changes_summary={"edits": 2, "failures": 0},
            mode="push",
            now=now,
        )
        assert push_card["schema"] == "2.0"
        assert push_card["config"]["update_multi"] is True
        assert push_card["header"]["template"] == expected_color
        assert expected_label in push_card["header"]["subtitle"]["content"]
        assert _extract_buttons(push_card) == []
        push_json = serialize_card_json(push_card)
        _assert_no_middot(push_json)
        if status == "waiting_approval":
            assert "Hermes" in push_json
            assert "允许 #7" in push_json
        if status == "completed":
            assert "report.md" in push_json
            assert "raw.log" not in push_json  # non-deliverable excluded when deliverables exist

        # Interactive mode: proper buttons on non-terminal states, zero buttons on terminal states
        inter_card = render_task_card(
            task,
            detail=detail,
            trace_nodes=trace_nodes,
            mode="interactive",
            now=now,
        )
        inter_json = serialize_card_json(inter_card)
        _assert_no_middot(inter_json)
        btns = _extract_buttons(inter_card)
        if status == "waiting_approval":
            actions = [b["behaviors"][0]["value"] for b in btns]
            assert any(v["action"] == "approve" and v["choice"] == "once" and v["gate_version"] == 3 for v in actions)
            assert any(v["action"] == "approve" and v["choice"] == "deny" and v["gate_version"] == 3 for v in actions)
        elif status == "waiting_answer":
            actions = [b["behaviors"][0]["value"] for b in btns]
            assert any(v["action"] == "answer" and v["answer"] == "staging" and v["gate_version"] == 2 for v in actions)
        elif status in ("running", "queued"):
            actions = {b["behaviors"][0]["value"]["action"] for b in btns}
            assert actions == {"pause", "cancel"}
        elif status == "paused":
            actions = {b["behaviors"][0]["value"]["action"] for b in btns}
            assert actions == {"resume", "cancel"}
        elif status in ("completed", "failed", "cancelled", "interrupted", "pausing", "cancelling"):
            assert btns == []


def test_render_task_card_strict_byte_truncation_and_markdown_safety() -> None:
    huge_nodes = [
        {
            "id": f"n-{i}",
            "seq": i,
            "kind": "tool",
            "tool": "exec",
            "status": "done",
            "title": f"step-{i} " + ("超长中文工具调用参数说明" * 60),
            "args": "X" * 4000,
        }
        for i in range(1, 50)
    ]
    task = {
        "task_id": "t-huge-1",
        "seq": 99,
        "title": "超长输出截断压测",
        "status": "completed",
        "executor": "claude_code",
        "model": "opus",
        "started_at": 1000.0,
        "finished_at": 5000.0,
        "summary": "详细汇总结论 <at id=all> `inject` " + ("这是一段很长的交付说明内容。" * 400),
        "error": "",
    }
    detail = {"files": [{"name": f"deliverable_{i:02d}_report_final.pdf", "deliverable": True} for i in range(30)]}

    card_default = render_task_card(task, detail=detail, trace_nodes=huge_nodes, now=5000.0)
    assert card_utf8_bytes(card_default) <= 24_576
    assert "<at id=all>" not in serialize_card_json(card_default)
    assert "&lt;at id" in serialize_card_json(card_default)

    # Tight budget triggers progressive degradation all the way down to guaranteed fallback
    card_tight = render_task_card(task, detail=detail, trace_nodes=huge_nodes, now=5000.0, max_card_bytes=1_024)
    assert card_utf8_bytes(card_tight) <= 1_024
    assert card_tight["schema"] == "2.0"

    assert format_duration(None) == "等待开始"
    assert format_duration(42) == "42 秒"
    assert format_duration(125) == "2 分 05 秒"
    assert format_duration(3720) == "1 小时 02 分"


def test_render_overview_card_and_steps_fallback() -> None:
    now = 1_750_000_300.0
    # Fallback to detail.steps when trace_nodes is empty
    card = render_task_card(
        {"task_id": "t-steps", "seq": 2, "title": "步骤回退测试", "status": "running", "started_at": now - 12},
        detail={"steps": [{"name": "初始化环境", "status": "done", "duration": 1.4, "children": [{"name": "拉取数据", "status": "running", "detail": "dataset.csv"}]}]},
        now=now,
        brand_name="my-plane",
    )
    js = serialize_card_json(card)
    assert "拉取数据" in js
    assert "my-plane" in js
    _assert_no_middot(js)

    ov = render_overview_card(
        [
            {"task_id": "t-1", "seq": 1, "title": "分析A", "status": "running", "executor": "codex", "started_at": now - 30},
            {"task_id": "t-2", "seq": 2, "title": "审批B", "status": "waiting_approval", "executor": "gemini", "started_at": now - 20},
            {"task_id": "t-3", "seq": 3, "title": "完成C", "status": "completed", "executor": "acp", "started_at": now - 90, "finished_at": now - 10},
        ],
        brand_name="my-plane",
        now=now,
    )
    assert ov["header"]["template"] == "orange"
    assert "my-plane" in ov["header"]["title"]["content"]
    _assert_no_middot(serialize_card_json(ov))


# ── 3. SSE Parsing & Auto-Reconnect Tests ──


@pytest.mark.asyncio
async def test_sse_parser_handles_keepalive_multiline_and_malformed_frames() -> None:
    async def _gen() -> AsyncIterator[str]:
        for line in (
            ": keepalive",
            "",
            "event: tasks",
            'data: {"items": [',
            'data: {"task_id": "t-1"}]}',
            "",
            "event: task.event",
            "data: not-valid-json",
            "",
            "event: task.trace",
            'data: {"task_id": "t-1", "nodes": []}',
        ):
            yield line

    events = [item async for item in parse_sse_lines(_gen())]
    assert len(events) == 2
    assert events[0] == ("tasks", {"items": [{"task_id": "t-1"}]})
    assert events[1] == ("task.trace", {"task_id": "t-1", "nodes": []})


@pytest.mark.asyncio
async def test_sse_client_auto_reconnects_after_disconnect_and_503_and_fails_fast_on_401() -> None:
    calls = 0

    class _Stream(httpx.AsyncByteStream):
        def __init__(self, chunks: list[bytes], *, drop: bool = False) -> None:
            self._chunks = chunks
            self._drop = drop

        async def __aiter__(self) -> AsyncIterator[bytes]:
            for ch in self._chunks:
                yield ch
            if self._drop:
                raise httpx.ReadError("simulated mid-stream disconnect")

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    stream=_Stream([b'event: tasks\ndata: {"items":[]}\n\n'], drop=True),
                )
            if calls == 2:
                return httpx.Response(503, text="restarting")
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_Stream([b'event: task.event\ndata: {"task_id":"t-reconn","kind":"completed","status":"completed"}\n\n']),
            )

    client = DispatchdApiClient(
        "http://127.0.0.1:8420",
        "good-key",
        reconnect_min=0.05,
        reconnect_max=0.1,
        transport=_Transport(),
    )
    stop = asyncio.Event()
    got: list[tuple[str, dict[str, Any]]] = []
    try:
        async for ev, data in client.iter_events(stop_event=stop):
            got.append((ev, data))
            if ev == "task.event":
                stop.set()
    finally:
        await client.aclose()

    assert [e[0] for e in got] == ["tasks", "task.event"]
    assert client.sse_reconnects == 2

    # 401 fails fast without spin-reconnecting
    class _UnauthTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": {"code": "unauthorized"}})

    bad_client = DispatchdApiClient("http://127.0.0.1:8420", "wrong-key", transport=_UnauthTransport())
    try:
        with pytest.raises(DispatchdAuthError):
            async for _ in bad_client.iter_events():
                pass
    finally:
        await bad_client.aclose()


# ── 4. Bridge Throttling, Transition Flushes, Dedupe, Multi-Task & Memory Cleanup ──


@pytest.mark.asyncio
async def test_bridge_throttling_immediate_transitions_dedupe_and_startup_suppression() -> None:
    fake_clock = [100.0]

    def _mono() -> float:
        return fake_clock[0]

    transport = FakeFeishuTransport()
    cfg = FeishuBridgeConfig(
        dispatchd_url="http://127.0.0.1:8420",
        target=FeishuTarget("ou_owner", "open_id"),
        mode="push",
        throttle_seconds=0.5,
        heartbeat_seconds=0.0,
    )

    # Stub API client that never hits network
    class _NoopApi(DispatchdApiClient):
        async def get_task(self, task_id: str) -> dict[str, Any] | None:
            return None

        async def get_trace(self, task_id: str, *, since_seq: int = 0) -> list[dict[str, Any]]:
            return []

    bridge = FeishuProgressBridge(
        cfg,
        api_client=_NoopApi("http://127.0.0.1:8420"),
        transport=transport,
        clock=_mono,
        wall_clock=lambda: 1_750_000_000.0,
    )
    try:
        # 1) Initial snapshot has 1 historical finished task and 1 active queued task
        await bridge.handle_sse_event(
            "tasks",
            {
                "items": [
                    {"task_id": "t-old-done", "seq": 1, "title": "旧任务", "status": "completed", "created_at": 1_700_000_000.0},
                    {"task_id": "t-live", "seq": 2, "title": "活跃任务", "status": "queued", "queue_position": 1},
                ]
            },
        )
        assert len(transport.sent) == 1
        assert transport.sent[0]["card"]["header"]["title"]["content"] == "[#2] 活跃任务"
        assert "t-old-done" not in bridge._states

        # 2) Identical snapshot is deduplicated (zero extra PATCH)
        await bridge.handle_sse_event(
            "tasks",
            {"items": [{"task_id": "t-live", "seq": 2, "title": "活跃任务", "status": "queued", "queue_position": 1}]},
        )
        assert len(transport.patched) == 0
        assert bridge.patches_skipped_dedupe >= 1

        # 3) Status transition queued -> running flushes IMMEDIATELY despite being within throttle window
        fake_clock[0] = 100.05
        await bridge.handle_sse_event(
            "tasks",
            {"items": [{"task_id": "t-live", "seq": 2, "title": "活跃任务", "status": "running", "started_at": 1_750_000_000.0}]},
        )
        assert len(transport.patched) == 1
        assert transport.patched[-1]["card"]["header"]["template"] == "blue"

        # 4) Burst of 10 rapid trace events within 0.1s coalesces into ONE trailing-edge PATCH
        for i in range(1, 11):
            fake_clock[0] = 100.05 + i * 0.01
            await bridge.handle_sse_event(
                "task.trace",
                {
                    "task_id": "t-live",
                    "nodes": [{"id": f"n-{i}", "seq": i, "kind": "tool", "tool": "exec", "status": "done", "title": f"cmd-{i}"}],
                    "changes_summary": {"edits": i, "failures": 0},
                },
            )
        assert len(transport.patched) == 1  # Not flushed immediately
        fake_clock[0] = 100.65
        await asyncio.sleep(0.55)
        assert len(transport.patched) == 2  # Coalesced into 1 trailing PATCH containing latest cmd-10
        assert "cmd-10" in serialize_card_json(transport.patched[-1]["card"])

        # 5) Critical transition running -> waiting_approval flushes IMMEDIATELY
        fake_clock[0] = 100.70
        await bridge.handle_sse_event(
            "tasks",
            {
                "items": [
                    {
                        "task_id": "t-live",
                        "seq": 2,
                        "title": "活跃任务",
                        "status": "waiting_approval",
                        "pending_approval": {"approval_id": "ap-1", "command": "rm x", "reason": "confirm", "gate_version": 1},
                    }
                ]
            },
        )
        assert len(transport.patched) == 3
        assert transport.patched[-1]["card"]["header"]["template"] == "orange"

        # 6) Terminal transition -> completed flushes IMMEDIATELY and freezes thereafter
        fake_clock[0] = 100.75
        await bridge.handle_sse_event(
            "tasks",
            {
                "items": [
                    {
                        "task_id": "t-live",
                        "seq": 2,
                        "title": "活跃任务",
                        "status": "completed",
                        "summary": "全部成功",
                    }
                ]
            },
        )
        assert len(transport.patched) == 4
        assert transport.patched[-1]["card"]["header"]["template"] == "green"

        # Repeated snapshot for frozen terminal task produces zero additional PATCHes
        fake_clock[0] = 105.0
        await bridge.handle_sse_event(
            "tasks",
            {"items": [{"task_id": "t-live", "seq": 2, "title": "活跃任务", "status": "completed", "summary": "全部成功"}]},
        )
        assert len(transport.patched) == 4
    finally:
        await bridge.aclose()


@pytest.mark.asyncio
async def test_multi_task_parallel_memory_cleanup_state_persistence_and_overview_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dispatchd._platform as plat

    now = [1_000.0]
    transport = FakeFeishuTransport()
    state_file = tmp_path / "feishu_state.json"

    class _NoopApi(DispatchdApiClient):
        async def get_task(self, task_id: str) -> dict[str, Any] | None:
            return None

        async def get_trace(self, task_id: str, *, since_seq: int = 0) -> list[dict[str, Any]]:
            return []

    cfg = FeishuBridgeConfig(
        dispatchd_url="http://127.0.0.1:8420",
        target=FeishuTarget("oc_group", "chat_id"),
        mode="push",
        throttle_seconds=0.5,
        heartbeat_seconds=0.0,
        completed_ttl_seconds=10.0,
        max_retained_completed=2,
        state_file=state_file,
    )
    bridge = FeishuProgressBridge(cfg, api_client=_NoopApi("http://127.0.0.1:8420"), transport=transport, clock=lambda: now[0])
    try:
        # 5 concurrent tasks -> 5 independent message IDs
        items = [{"task_id": f"t-p-{i}", "seq": i, "title": f"并行任务 {i}", "status": "running"} for i in range(1, 6)]
        await bridge.handle_sse_event("tasks", {"items": items})
        assert len(transport.sent) == 5
        assert len(bridge.stats["message_ids"]) == 5
        assert state_file.is_file()

        # Verify trace ring-buffer cap (300 nodes pushed -> bounded to DEFAULT_MAX_TRACE_NODES_PER_TASK)
        many_nodes = [{"id": f"n-{k}", "seq": k, "kind": "tool", "tool": "read", "status": "done"} for k in range(1, 301)]
        await bridge.handle_sse_event("task.trace", {"task_id": "t-p-1", "nodes": many_nodes})
        assert len(bridge._states["t-p-1"].trace_nodes) == DEFAULT_MAX_TRACE_NODES_PER_TASK

        # Complete 4 of the 5 tasks -> max_retained_completed=2 prunes 2 immediately
        for idx in range(1, 5):
            now[0] += 1.0
            items[idx - 1]["status"] = "completed"
            items[idx - 1]["summary"] = f"done {idx}"
        await bridge.handle_sse_event("tasks", {"items": items})
        assert bridge.pruned_mappings == 2
        assert len(bridge._states) == 3  # 1 running (t-p-5) + 2 retained completed

        # Advance clock past TTL -> remaining 2 completed tasks pruned cleanly, active t-p-5 kept
        now[0] += 20.0
        pruned_more = bridge.prune_completed()
        assert pruned_more == 2
        assert list(bridge._states.keys()) == ["t-p-5"]
    finally:
        await bridge.aclose()

    # Bridge 2 reloads state_file -> resumes patching t-p-5 on the SAME message_id without duplicate send!
    saved_mid = transport.sent[4]["message_id"]
    monkeypatch.setattr(plat, "is_windows", lambda: True)  # Also exercise Windows atomic_write path
    transport2 = FakeFeishuTransport()
    bridge2 = FeishuProgressBridge(cfg, api_client=_NoopApi("http://127.0.0.1:8420"), transport=transport2)
    try:
        await bridge2.handle_sse_event(
            "tasks",
            {"items": [{"task_id": "t-p-5", "seq": 5, "title": "并行任务 5", "status": "completed", "summary": "已收尾"}]},
        )
        assert len(transport2.sent) == 0
        assert len(transport2.patched) == 1
        assert transport2.patched[0]["message_id"] == saved_mid
    finally:
        await bridge2.aclose()

    # Overview mode: single card updated in-place across multiple tasks
    ov_transport = FakeFeishuTransport()
    ov_cfg = FeishuBridgeConfig(
        dispatchd_url="http://127.0.0.1:8420",
        target=FeishuTarget("oc_group", "chat_id"),
        mode="push",
        card_mode="overview",
        throttle_seconds=0.5,
        heartbeat_seconds=0.0,
    )
    ov_bridge = FeishuProgressBridge(ov_cfg, api_client=_NoopApi("http://127.0.0.1:8420"), transport=ov_transport)
    try:
        await ov_bridge.handle_sse_event(
            "tasks",
            {"items": [{"task_id": "t-a", "seq": 1, "title": "任务A", "status": "running"}]},
        )
        await ov_bridge.handle_sse_event(
            "tasks",
            {
                "items": [
                    {"task_id": "t-a", "seq": 1, "title": "任务A", "status": "completed"},
                    {"task_id": "t-b", "seq": 2, "title": "任务B", "status": "running"},
                ]
            },
        )
        assert len(ov_transport.sent) == 1
        assert len(ov_transport.patched) == 1
        assert ov_transport.patched[0]["message_id"] == ov_transport.sent[0]["message_id"]
    finally:
        await ov_bridge.aclose()


# ── 5. Dual Mode (push vs interactive) & Fail-Closed Action Dispatcher Tests ──


@pytest.mark.asyncio
async def test_push_mode_never_starts_ws_while_interactive_mode_starts_and_stops_ws() -> None:
    ws_events: list[str] = []

    class _FakeWs:
        def start(self) -> None:
            ws_events.append("start")

        def stop(self) -> None:
            ws_events.append("stop")

    class _ImmediateEndApi(DispatchdApiClient):
        async def iter_events(self, *, stop_event=None, on_connected=None, on_disconnected=None):
            if False:
                yield ("", {})

    # Push mode MUST NOT construct or start WS listener (safe to share Hermes App ID)
    push_cfg = FeishuBridgeConfig(
        dispatchd_url="http://127.0.0.1:8420",
        target=FeishuTarget("ou_1", "open_id"),
        mode="push",
        heartbeat_seconds=0.0,
    )
    push_bridge = FeishuProgressBridge(
        push_cfg,
        api_client=_ImmediateEndApi("http://127.0.0.1:8420"),
        transport=FakeFeishuTransport(),
        ws_listener_factory=lambda c, d: (_ for _ in ()).throw(AssertionError("push mode must not start WS")),
    )
    await push_bridge.run()
    assert push_bridge.ws_started is False
    assert ws_events == []

    # Interactive mode starts and stops WS listener cleanly
    inter_cfg = FeishuBridgeConfig(
        dispatchd_url="http://127.0.0.1:8420",
        target=FeishuTarget("ou_1", "open_id"),
        mode="interactive",
        allowed_feishu_users=frozenset({"ou_1"}),
        heartbeat_seconds=0.0,
    )
    inter_bridge = FeishuProgressBridge(
        inter_cfg,
        api_client=_ImmediateEndApi("http://127.0.0.1:8420"),
        transport=FakeFeishuTransport(),
        ws_listener_factory=lambda c, d: _FakeWs(),
    )
    await inter_bridge.run()
    assert ws_events == ["start", "stop"]

    # Guardrail: LarkWsCardListener refuses instantiation in push mode
    with pytest.raises(ValueError, match="interactive"):
        LarkWsCardListener(push_cfg, CardActionDispatcher(push_cfg, DispatchdControlClient("http://127.0.0.1:8420")))


def test_card_action_dispatcher_fail_closed_allowlist_dedupe_and_validation() -> None:
    recorded: list[tuple[str, dict[str, Any]]] = []

    class _FakeControl(DispatchdControlClient):
        def _post(self, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            recorded.append((path, body))
            return 200, {"ok": True}

    def _ev(
        *,
        open_id: str = "ou_admin",
        tenant_key: str = "tenant_ok",
        event_id: str = "ev-1",
        value: Any = None,
    ) -> dict[str, Any]:
        return {
            "header": {"event_id": event_id, "tenant_key": tenant_key},
            "event": {
                "operator": {"open_id": open_id, "tenant_key": tenant_key},
                "action": {"value": value},
                "context": {"open_message_id": "om_card_1"},
            },
        }

    # 1) Empty allowlist -> fail-closed! Zero dispatchd calls!
    cfg_empty = FeishuBridgeConfig(mode="interactive", allowed_feishu_users=frozenset())
    d_empty = CardActionDispatcher(cfg_empty, _FakeControl("http://127.0.0.1:8420"))
    r = d_empty.handle_raw(_ev(value={"action": "approve", "task_id": "t-1", "approval_id": "ap-1", "choice": "once", "gate_version": 1}))
    assert r["toast"]["type"] == "warning"
    assert "ALLOWED_FEISHU_USERS" in r["toast"]["content"]
    assert recorded == []

    # 2) Unauthorized user & unauthorized tenant rejected
    refreshed: list[str] = []
    cfg_ok = FeishuBridgeConfig(
        mode="interactive",
        allowed_feishu_users=frozenset({"ou_admin"}),
        allowed_feishu_tenants=frozenset({"tenant_ok"}),
    )
    disp = CardActionDispatcher(cfg_ok, _FakeControl("http://127.0.0.1:8420"), on_action_applied=refreshed.append)
    r_bad_user = disp.handle_raw(_ev(open_id="ou_stranger", value={"action": "cancel", "task_id": "t-1"}))
    assert r_bad_user["toast"]["type"] == "error"
    r_bad_tenant = disp.handle_raw(_ev(tenant_key="tenant_other", value={"action": "cancel", "task_id": "t-1"}))
    assert r_bad_tenant["toast"]["type"] == "error"
    assert recorded == []

    # 3) Bad gate_version types (bool, string, <=0) rejected before calling dispatchd
    for bad_ver in (None, True, "1", 0, -2):
        r_bad = disp.handle_raw(
            _ev(
                event_id=f"ev-bad-{bad_ver}",
                value={"action": "approve", "task_id": "t-1", "approval_id": "ap-1", "choice": "once", "gate_version": bad_ver},
            )
        )
        assert r_bad["toast"]["type"] == "error"
    assert recorded == []

    # 4) Valid approval succeeds and deduplicates duplicate event_id
    r_ok = disp.handle_raw(
        _ev(
            event_id="ev-valid-1",
            value={"action": "approve", "task_id": "t-1", "approval_id": "ap-1", "choice": "once", "gate_version": 2},
        )
    )
    assert r_ok["toast"]["type"] == "success"
    assert len(recorded) == 1
    assert recorded[0] == (
        "/v1/tasks/t-1/approval",
        {
            "choice": "once",
            "approval_id": "ap-1",
            "gate_version": 2,
            "actor": "feishu:ou_admin",
            "via": "feishu_card",
        },
    )
    assert refreshed == ["t-1"]

    r_dup = disp.handle_raw(
        _ev(
            event_id="ev-valid-1",
            value={"action": "approve", "task_id": "t-1", "approval_id": "ap-1", "choice": "once", "gate_version": 2},
        )
    )
    assert r_dup["toast"]["type"] == "warning"
    assert len(recorded) == 1


# ── 6. Installed lark-oapi SDK Wire Construction & Retry Taxonomy Tests ──


@pytest.mark.asyncio
async def test_installed_lark_sdk_request_construction_retry_and_p2_callback_roundtrip() -> None:
    lark = pytest.importorskip("lark_oapi")
    from lark_oapi.api.im.v1 import CreateMessageRequest, PatchMessageRequest
    from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

    captured_create: list[CreateMessageRequest] = []
    captured_patch: list[PatchMessageRequest] = []
    patch_attempt = 0

    class _Raw:
        def __init__(self, status_code: int, headers: dict[str, str] | None = None) -> None:
            self.status_code = status_code
            self.headers = headers or {}

    class _Resp:
        def __init__(self, ok: bool, *, code: int = 0, msg: str = "ok", status: int = 200, mid: str = "", headers=None) -> None:
            self._ok = ok
            self.code = code
            self.msg = msg
            self.raw = _Raw(status, headers)
            self.data = type("_Data", (), {"message_id": mid})() if mid else None

        def success(self) -> bool:
            return self._ok

    class _MockMessageApi:
        def create(self, req: CreateMessageRequest) -> _Resp:
            captured_create.append(req)
            return _Resp(True, mid="om_sdk_001")

        def patch(self, req: PatchMessageRequest) -> _Resp:
            nonlocal patch_attempt
            captured_patch.append(req)
            patch_attempt += 1
            if patch_attempt == 1:
                return _Resp(False, code=99991400, msg="rate limit", status=429, headers={"x-ogw-ratelimit-reset": "0.05"})
            return _Resp(True)

    mock_client = type("_Cli", (), {"im": type("_Im", (), {"v1": type("_V1", (), {"message": _MockMessageApi()})()})()})()
    transport = LarkSdkTransport(
        "cli_example",
        "sec_example",
        max_retries=2,
        base_backoff=0.05,
        client_factory=lambda: mock_client,
    )
    card = render_task_card({"task_id": "t-sdk", "seq": 1, "title": "SDK校验", "status": "running"})

    sres = await transport.send_card(FeishuTarget("ou_sdk_user", "open_id"), card, idempotency_key="t-sdk:r1:s0")
    assert sres.ok is True and sres.message_id == "om_sdk_001"
    assert len(captured_create) == 1
    req_c = captured_create[0]
    assert req_c.receive_id_type == "open_id"
    assert req_c.request_body.msg_type == "interactive"
    assert req_c.request_body.uuid == derive_message_uuid("t-sdk:r1:s0")
    assert len(req_c.request_body.uuid) <= 50
    assert json.loads(req_c.request_body.content)["schema"] == "2.0"

    # Patch retries transient 429/99991400 and succeeds on attempt 2
    pres = await transport.patch_card("om_sdk_001", card)
    assert pres.ok is True
    assert len(captured_patch) == 2
    assert captured_patch[0].message_id == "om_sdk_001"

    # Permanent auth error does not retry; gone message flags permanent_gone
    auth_calls = 0

    class _AuthFailApi:
        def create(self, req):
            nonlocal auth_calls
            auth_calls += 1
            return _Resp(False, code=230027, msg="no scope", status=403)

        def patch(self, req):
            return _Resp(False, code=230011, msg="message deleted", status=400)

    t_fail = LarkSdkTransport(
        "cli_example",
        "sec_example",
        max_retries=2,
        base_backoff=0.05,
        client_factory=lambda: type("_Cli", (), {"im": type("_Im", (), {"v1": type("_V1", (), {"message": _AuthFailApi()})()})()})(),
    )
    a_res = await t_fail.send_card(FeishuTarget("ou_1", "open_id"), card)
    assert a_res.ok is False and a_res.auth_error is True and auth_calls == 1
    g_res = await t_fail.patch_card("om_deleted", card)
    assert g_res.ok is False and g_res.permanent_gone is True

    # Real SDK EventDispatcherHandler -> P2CardActionTrigger -> P2CardActionTriggerResponse marshal check
    class _OkCtrl(DispatchdControlClient):
        def _post(self, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            return 200, {"ok": True}

    cfg_inter = FeishuBridgeConfig(
        app_id="cli_example",
        app_secret="sec_example",
        target=FeishuTarget("ou_owner", "open_id"),
        mode="interactive",
        allowed_feishu_users=frozenset({"ou_owner"}),
    )
    disp = CardActionDispatcher(cfg_inter, _OkCtrl("http://127.0.0.1:8420"))
    listener = LarkWsCardListener(cfg_inter, disp)
    ev_handler = listener.build_event_handler()

    wire_payload = json.dumps({
        "schema": "2.0",
        "header": {
            "event_id": "ev_sdk_cb_1",
            "event_type": "card.action.trigger",
            "tenant_key": "t_demo",
            "app_id": "cli_example",
        },
        "event": {
            "operator": {"open_id": "ou_owner", "tenant_key": "t_demo"},
            "token": "c-token",
            "action": {
                "tag": "button",
                "value": {"action": "approve", "task_id": "t-9", "approval_id": "ap-9", "choice": "once", "gate_version": 1},
            },
            "context": {"open_message_id": "om_sdk_001"},
        },
    }).encode("utf-8")
    cb_resp = ev_handler._do_without_validation(wire_payload)
    assert isinstance(cb_resp, P2CardActionTriggerResponse)
    marshaled = json.loads(lark.JSON.marshal(cb_resp))
    assert marshaled["toast"]["type"] == "success"


# ── 7. Full Live Loopback Server E2E Tests (Real HTTP + SSE + Interactive Approval/Question/Pause/Cancel) ──


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.mark.asyncio
async def test_live_loopback_e2e_full_lifecycle_approval_question_pause_resume_and_conflict(tmp_path: Path) -> None:
    port = _pick_free_port()
    server_key = "e2e-feishu-bridge-secret"
    workdir = tmp_path / "work"
    workdir.mkdir()
    deliverable_file = workdir / "final_analysis.md"
    deliverable_file.write_text("# Result\nAll checks green.\n", encoding="utf-8")

    svc = CoreTaskService(CoreSettings(data_dir=tmp_path / "data", server_key=server_key, work_roots=(workdir,), max_active=2))
    step_gate = asyncio.Event()

    class _ScriptedAdapter:
        def __init__(self, task: Any) -> None:
            self._task = task
            self._closed = False

        async def connect(self) -> None:
            return None

        async def send(self, text: str) -> None:
            return None

        async def steer(self, text: str) -> None:
            return None

        async def interrupt(self) -> None:
            self._closed = True

        async def set_model(self, model: str | None) -> None:
            return None

        async def set_permission_mode(self, mode: str) -> None:
            return None

        async def close(self, *, interrupt: bool = False) -> None:
            self._closed = True

        async def raw_events(self) -> AsyncIterator[dict[str, Any]]:
            tid = self._task.task_id
            await svc.report_progress(tid, done=1, total=3, current="扫描仓库代码")
            svc.trace.put(tid, {"id": "n-scan", "kind": "tool", "tool": "grep", "cls": "search", "status": "done", "title": "src/dispatchd"})
            await asyncio.sleep(0.05)

            # Trigger real approval gate (waiting_approval, gate_version=1)
            dec = await svc.evaluate_command_approval(self._task, "rm -f temp.bin")
            assert dec.action == "allow"

            await svc.report_progress(tid, done=2, total=3, current="确认输出格式")
            # Trigger real question gate (waiting_answer, gate_version=2)
            await svc.ask_user(tid, question="采用哪种输出格式？", default="markdown", options=["markdown", "json"])
            waited = await svc.wait_answer(tid, timeout_seconds=10)
            assert waited["answer"] == "json"

            await svc.report_file(tid, path=str(deliverable_file), description="最终分析报告", deliverable=True)
            await svc.submit_report(tid, summary="已完成扫描并按 json 口径交付分析报告。", report_markdown="# 完成\nOK")
            await svc.report_progress(tid, done=3, total=3, current="收尾完成")
            yield {"type": "result", "text": "done"}

    class _HoldAdapter(_ScriptedAdapter):
        def __init__(self, task: Any) -> None:
            super().__init__(task)
            self._wake = asyncio.Event()

        async def interrupt(self) -> None:
            self._closed = True
            self._wake.set()

        async def close(self, *, interrupt: bool = False) -> None:
            self._closed = True
            self._wake.set()

        async def raw_events(self) -> AsyncIterator[dict[str, Any]]:
            wait_gate = asyncio.create_task(step_gate.wait())
            wait_wake = asyncio.create_task(self._wake.wait())
            try:
                await asyncio.wait({wait_gate, wait_wake}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                wait_gate.cancel()
                wait_wake.cancel()
            if self._closed:
                return
            yield {"type": "result", "text": "released"}

    svc.register_executor_adapter("scripted", lambda t: _ScriptedAdapter(t))
    svc.register_executor_adapter("hold", lambda t: _HoldAdapter(t))

    app = create_core_app(svc, authenticate=True, server_key=server_key, with_mcp=False, with_cli=False)
    uv_cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(uv_cfg)
    srv_task = asyncio.create_task(server.serve())
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.05)
    assert server.started

    base_url = f"http://127.0.0.1:{port}"
    transport = FakeFeishuTransport()
    bridge_cfg = FeishuBridgeConfig(
        dispatchd_url=base_url,
        dispatchd_server_key=server_key,
        target=FeishuTarget("ou_e2e_owner", "open_id"),
        mode="interactive",
        allowed_feishu_users=frozenset({"ou_e2e_owner"}),
        throttle_seconds=0.5,
        heartbeat_seconds=0.0,
    )

    class _DummyWs:
        def start(self) -> None:
            return None

        def stop(self) -> None:
            return None

    bridge = FeishuProgressBridge(
        bridge_cfg,
        transport=transport,
        ws_listener_factory=lambda c, d: _DummyWs(),
    )
    bridge_task = asyncio.create_task(bridge.run())
    try:
        # Wait until SSE connected
        await asyncio.sleep(0.2)
        headers = {"Authorization": f"Bearer {server_key}", "Content-Type": "application/json"}
        async with httpx.AsyncClient(base_url=base_url, headers=headers, trust_env=False) as http:
            r1 = await http.post(
                "/v1/tasks",
                json={"title": "E2E全链路演练", "brief": "跑完审批与提问", "executor": "scripted", "workdir": str(workdir)},
            )
            assert r1.status_code == 200
            tid1 = r1.json()["task_id"]

            # Wait until card transitions to waiting_approval (orange with buttons)
            approval_card = None
            for _ in range(100):
                for entry in reversed(transport.patched + transport.sent):
                    c = entry["card"]
                    if c["header"]["template"] == "orange" and _extract_buttons(c):
                        btns = _extract_buttons(c)
                        if any(b["behaviors"][0]["value"].get("action") == "approve" for b in btns):
                            approval_card = c
                            break
                if approval_card is not None:
                    break
                await asyncio.sleep(0.05)
            assert approval_card is not None

            approve_btn = next(
                b for b in _extract_buttons(approval_card) if b["behaviors"][0]["value"].get("choice") == "once"
            )
            approve_val = approve_btn["behaviors"][0]["value"]
            assert bridge.action_dispatcher is not None

            # Stale gate_version conflict (version=99) rejected with 409 warning toast
            stale_resp = await asyncio.to_thread(
                bridge.action_dispatcher.handle_raw,
                {
                    "header": {"event_id": "cb-stale"},
                    "event": {
                        "operator": {"open_id": "ou_e2e_owner"},
                        "action": {"value": {**approve_val, "gate_version": 99}},
                    },
                },
            )
            assert stale_resp["toast"]["type"] == "warning"

            # Correct gate_version=1 succeeds!
            ok_resp = await asyncio.to_thread(
                bridge.action_dispatcher.handle_raw,
                {
                    "header": {"event_id": "cb-approve-1"},
                    "event": {
                        "operator": {"open_id": "ou_e2e_owner"},
                        "action": {"value": approve_val},
                    },
                },
            )
            assert ok_resp["toast"]["type"] == "success"

            # Concurrent replay with same gate_version (new event_id) returns 409 warning
            replay_resp = await asyncio.to_thread(
                bridge.action_dispatcher.handle_raw,
                {
                    "header": {"event_id": "cb-approve-replay"},
                    "event": {
                        "operator": {"open_id": "ou_e2e_owner"},
                        "action": {"value": approve_val},
                    },
                },
            )
            assert replay_resp["toast"]["type"] == "warning"

            # Wait until card transitions to waiting_answer with option button "json"
            answer_btn = None
            for _ in range(100):
                for entry in reversed(transport.patched):
                    for b in _extract_buttons(entry["card"]):
                        val = b["behaviors"][0]["value"]
                        if val.get("action") == "answer" and val.get("answer") == "json":
                            answer_btn = val
                            break
                    if answer_btn is not None:
                        break
                if answer_btn is not None:
                    break
                await asyncio.sleep(0.05)
            assert answer_btn is not None

            ans_resp = await asyncio.to_thread(
                bridge.action_dispatcher.handle_raw,
                {
                    "header": {"event_id": "cb-answer-1"},
                    "event": {"operator": {"open_id": "ou_e2e_owner"}, "action": {"value": answer_btn}},
                },
            )
            assert ans_resp["toast"]["type"] == "success"

            # Wait until final green card appears with deliverable filename and 0 buttons
            final_card = None
            for _ in range(100):
                for entry in reversed(transport.patched):
                    if entry["card"]["header"]["template"] == "green":
                        final_card = entry["card"]
                        break
                if final_card is not None:
                    break
                await asyncio.sleep(0.05)
            assert final_card is not None
            final_json = serialize_card_json(final_card)
            assert "final_analysis.md" in final_json
            assert "已完成扫描并按 json 口径交付分析报告" in final_json
            assert _extract_buttons(final_card) == []
            _assert_no_middot(final_json)

            # Task 2: test interactive pause -> resume -> cancel lifecycle
            r2 = await http.post(
                "/v1/tasks",
                json={"title": "暂停取消控制测试", "brief": "等待手动控制", "executor": "hold", "workdir": str(workdir)},
            )
            assert r2.status_code == 200
            tid2 = r2.json()["task_id"]
            for _ in range(80):
                if tid2 in bridge.stats["message_ids"]:
                    break
                await asyncio.sleep(0.05)
            assert tid2 in bridge.stats["message_ids"]

            p_resp = await asyncio.to_thread(
                bridge.action_dispatcher.handle_raw,
                {"header": {"event_id": "cb-pause"}, "event": {"operator": {"open_id": "ou_e2e_owner"}, "action": {"value": {"action": "pause", "task_id": tid2}}}},
            )
            assert p_resp["toast"]["type"] == "success"
            for _ in range(80):
                if svc.tasks[tid2].status == "paused":
                    break
                await asyncio.sleep(0.05)
            assert svc.tasks[tid2].status == "paused"

            res_resp = await asyncio.to_thread(
                bridge.action_dispatcher.handle_raw,
                {"header": {"event_id": "cb-resume"}, "event": {"operator": {"open_id": "ou_e2e_owner"}, "action": {"value": {"action": "resume", "task_id": tid2}}}},
            )
            assert res_resp["toast"]["type"] == "success"
            for _ in range(80):
                if svc.tasks[tid2].status == "running":
                    break
                await asyncio.sleep(0.05)

            c_resp = await asyncio.to_thread(
                bridge.action_dispatcher.handle_raw,
                {"header": {"event_id": "cb-cancel"}, "event": {"operator": {"open_id": "ou_e2e_owner"}, "action": {"value": {"action": "cancel", "task_id": tid2}}}},
            )
            assert c_resp["toast"]["type"] == "success"
            for _ in range(80):
                if any(
                    e["message_id"] == bridge.stats["message_ids"].get(tid2)
                    and e["card"]["header"]["template"] == "grey"
                    and "已取消" in e["card"]["header"]["subtitle"]["content"]
                    for e in transport.patched
                ):
                    break
                await asyncio.sleep(0.05)
            assert svc.tasks[tid2].status == "cancelled"
            assert tid1 != tid2
    finally:
        step_gate.set()
        bridge.request_stop()
        await bridge_task
        server.should_exit = True
        await srv_task


@pytest.mark.asyncio
async def test_task_retry_reopens_frozen_card_and_heartbeat_ticks_elapsed_time() -> None:
    mono = [500.0]
    wall = [1_750_000_000.0]
    transport = FakeFeishuTransport()

    class _NoopApi(DispatchdApiClient):
        async def get_task(self, task_id: str) -> dict[str, Any] | None:
            return None

        async def get_trace(self, task_id: str, *, since_seq: int = 0) -> list[dict[str, Any]]:
            return []

    cfg = FeishuBridgeConfig(
        dispatchd_url="http://127.0.0.1:8420",
        target=FeishuTarget("ou_1", "open_id"),
        mode="push",
        throttle_seconds=0.5,
        heartbeat_seconds=1.0,
    )
    bridge = FeishuProgressBridge(
        cfg,
        api_client=_NoopApi("http://127.0.0.1:8420"),
        transport=transport,
        clock=lambda: mono[0],
        wall_clock=lambda: wall[0],
    )
    try:
        # Start running -> fail -> freeze -> retry (queued -> running -> completed) on the same card
        await bridge.handle_sse_event(
            "tasks",
            {"items": [{"task_id": "t-retry", "seq": 1, "title": "重试任务", "status": "running", "started_at": wall[0]}]},
        )
        assert len(transport.sent) == 1
        mid = transport.sent[0]["message_id"]

        mono[0] = 502.0
        wall[0] += 2.0
        await bridge.handle_sse_event(
            "tasks",
            {"items": [{"task_id": "t-retry", "seq": 1, "title": "重试任务", "status": "failed", "started_at": wall[0] - 2.0, "finished_at": wall[0], "error": "boom"}]},
        )
        assert transport.patched[-1]["card"]["header"]["template"] == "red"
        assert bridge._states["t-retry"].terminal_flushed is True

        # Retry transitions back to running -> unfreezes card and patches same message_id to blue
        mono[0] = 505.0
        wall[0] += 3.0
        await bridge.handle_sse_event(
            "tasks",
            {"items": [{"task_id": "t-retry", "seq": 1, "title": "重试任务", "status": "running", "started_at": wall[0], "round": 2}]},
        )
        assert transport.patched[-1]["message_id"] == mid
        assert transport.patched[-1]["card"]["header"]["template"] == "blue"
        assert bridge._states["t-retry"].terminal_flushed is False

        # Heartbeat elapsed tick refreshes elapsed duration when clock advances
        mono[0] = 510.0
        wall[0] += 5.0
        prev_patches = len(transport.patched)
        await bridge._trigger_task_flush(bridge._states["t-retry"], force=False, allow_elapsed_tick=True)
        assert len(transport.patched) == prev_patches + 1
        assert "5 秒" in serialize_card_json(transport.patched[-1]["card"])
    finally:
        await bridge.aclose()


def test_cli_feishu_bridge_help_and_fail_fast_without_credentials() -> None:
    import subprocess

    proc_help = subprocess.run(
        [sys.executable, "-m", "dispatchd.cli.main", "feishu-bridge", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_help.returncode == 0
    assert "--mode" in proc_help.stdout
    assert "push" in proc_help.stdout and "interactive" in proc_help.stdout

    clean_env = {k: v for k, v in os.environ.items() if not k.startswith(("FEISHU_", "DISPATCHD_", "ALLOWED_FEISHU_"))}
    proc_err = subprocess.run(
        [sys.executable, "-m", "dispatchd.cli.main", "feishu-bridge", "--mode", "push"],
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_err.returncode == 1
    assert "FEISHU_APP_ID" in proc_err.stderr


@pytest.mark.asyncio
async def test_inflight_send_race_gone_message_auth_halt_and_fast_task_delivery() -> None:
    class _NoopApi(DispatchdApiClient):
        async def get_task(self, task_id: str) -> dict[str, Any] | None:
            return None

        async def get_trace(self, task_id: str, *, since_seq: int = 0) -> list[dict[str, Any]]:
            return []

    # 1) In-flight send_card + concurrent trace burst -> exactly 1 send_card, throttled trailing PATCH
    transport = FakeFeishuTransport()
    transport.send_delay = 0.12
    cfg = FeishuBridgeConfig(
        dispatchd_url="http://127.0.0.1:8420",
        target=FeishuTarget("ou_1", "open_id"),
        mode="push",
        throttle_seconds=0.5,
        heartbeat_seconds=0.0,
    )
    bridge = FeishuProgressBridge(cfg, api_client=_NoopApi("http://127.0.0.1:8420"), transport=transport)
    try:
        t1 = asyncio.create_task(
            bridge.handle_sse_event("tasks", {"items": [{"task_id": "t-race", "seq": 1, "title": "竞态测试", "status": "running"}]})
        )
        await asyncio.sleep(0.03)  # send_card is currently in-flight
        for i in range(1, 6):
            await bridge.handle_sse_event(
                "task.trace",
                {"task_id": "t-race", "nodes": [{"id": f"n-{i}", "seq": i, "kind": "tool", "tool": "exec", "status": "done", "title": f"step-{i}"}]},
            )
        await t1
        assert len(transport.sent) == 1
        await asyncio.sleep(0.6)
        assert len(transport.patched) <= 2
        assert "step-5" in serialize_card_json((transport.patched or transport.sent)[-1]["card"])

        # 2) Fast task created after startup that already completed on first sighting still delivers a card
        await bridge.handle_sse_event(
            "tasks",
            {
                "items": [
                    {
                        "task_id": "t-fast",
                        "seq": 2,
                        "title": "极速完成任务",
                        "status": "completed",
                        "created_at": time.time(),
                        "summary": "0.1秒完成",
                    }
                ]
            },
        )
        assert len(transport.sent) == 2
        assert transport.sent[1]["card"]["header"]["template"] == "green"
    finally:
        await bridge.aclose()

    # 3) permanent_gone stops patching that task; auth_error halts further outbound sends
    gone_transport = FakeFeishuTransport(fail_patch=PatchCardResult(ok=False, message_id="om_fake_1", code=230011, permanent_gone=True))
    b_gone = FeishuProgressBridge(cfg, api_client=_NoopApi("http://127.0.0.1:8420"), transport=gone_transport)
    try:
        await b_gone.handle_sse_event("tasks", {"items": [{"task_id": "t-g", "seq": 1, "title": "删卡测试", "status": "queued"}]})
        await b_gone.handle_sse_event("tasks", {"items": [{"task_id": "t-g", "seq": 1, "title": "删卡测试", "status": "running"}]})
        assert b_gone._states["t-g"].permanent_gone is True
        # Subsequent events do not crash or patch again
        await b_gone.handle_sse_event("tasks", {"items": [{"task_id": "t-g", "seq": 1, "title": "删卡测试", "status": "completed"}]})
        assert b_gone.cards_patched == 0
    finally:
        await b_gone.aclose()

    auth_transport = FakeFeishuTransport(fail_send=SendCardResult(ok=False, status_code=403, code=230027, auth_error=True))
    b_auth = FeishuProgressBridge(cfg, api_client=_NoopApi("http://127.0.0.1:8420"), transport=auth_transport)
    try:
        await b_auth.handle_sse_event("tasks", {"items": [{"task_id": "t-a1", "seq": 1, "title": "鉴权失败", "status": "running"}]})
        assert b_auth.auth_halted is True
        await b_auth.handle_sse_event("tasks", {"items": [{"task_id": "t-a2", "seq": 2, "title": "后续跳过", "status": "running"}]})
        assert b_auth.cards_sent == 0
    finally:
        await b_auth.aclose()


@pytest.mark.asyncio
async def test_ws_listener_thread_isolation_and_concurrent_approval_double_click(tmp_path: Path) -> None:
    pytest.importorskip("lark_oapi")
    # 1) WS listener runs in isolated thread with separate loop while caller asyncio loop is active
    ws_thread_names: list[str] = []
    ready = threading.Event()
    release = threading.Event()

    class _FakeWsClient:
        def __init__(self, app_id, app_secret, *, event_handler, domain) -> None:
            self.event_handler = event_handler

        def start(self) -> None:
            ws_thread_names.append(threading.current_thread().name)
            ready.set()
            release.wait(timeout=3.0)

        def stop(self) -> None:
            release.set()

    cfg = FeishuBridgeConfig(
        app_id="cli_example",
        app_secret="sec_example",
        target=FeishuTarget("ou_owner", "open_id"),
        mode="interactive",
        allowed_feishu_users=frozenset({"ou_owner"}),
    )
    disp = CardActionDispatcher(cfg, DispatchdControlClient("http://127.0.0.1:8420"))
    listener = LarkWsCardListener(cfg, disp, ws_client_factory=lambda *a, **kw: _FakeWsClient(*a, **kw))
    listener.start()
    try:
        assert await asyncio.to_thread(ready.wait, 2.0)
        assert ws_thread_names == ["dispatchd-feishu-ws"]
    finally:
        listener.stop()

    # 2) Concurrent double-click approval race against a real live dispatchd server
    port = _pick_free_port()
    server_key = "race-key"
    svc = CoreTaskService(CoreSettings(data_dir=tmp_path / "race", server_key=server_key, max_active=1))

    class _GateAdapter:
        def __init__(self, task: Any) -> None:
            self._task = task

        async def connect(self) -> None:
            return None

        async def send(self, text: str) -> None:
            return None

        async def steer(self, text: str) -> None:
            return None

        async def interrupt(self) -> None:
            return None

        async def set_model(self, model: str | None) -> None:
            return None

        async def set_permission_mode(self, mode: str) -> None:
            return None

        async def close(self, *, interrupt: bool = False) -> None:
            return None

        async def raw_events(self) -> AsyncIterator[dict[str, Any]]:
            dec = await svc.evaluate_command_approval(self._task, "git push origin main")
            yield {"type": "result", "text": f"decision={dec.action}"}

    svc.register_executor_adapter("gate", lambda t: _GateAdapter(t))
    app = create_core_app(svc, authenticate=True, server_key=server_key, with_mcp=False, with_cli=False)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    srv_task = asyncio.create_task(server.serve())
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.05)
    assert server.started

    try:
        base_url = f"http://127.0.0.1:{port}"
        async with httpx.AsyncClient(base_url=base_url, headers={"Authorization": f"Bearer {server_key}"}, trust_env=False) as http:
            r = await http.post("/v1/tasks", json={"title": "并发双击审批", "brief": "测试乐观锁", "executor": "gate"})
            tid = r.json()["task_id"]
            pa = None
            for _ in range(80):
                d = (await http.get(f"/v1/tasks/{tid}")).json()
                if d.get("status") == "waiting_approval" and d.get("pending_approval"):
                    pa = d["pending_approval"]
                    break
                await asyncio.sleep(0.05)
            assert pa is not None

        race_disp = CardActionDispatcher(
            FeishuBridgeConfig(
                dispatchd_url=base_url,
                dispatchd_server_key=server_key,
                mode="interactive",
                allowed_feishu_users=frozenset({"ou_owner"}),
            ),
            DispatchdControlClient(base_url, server_key),
        )
        val = {"action": "approve", "task_id": tid, "approval_id": pa["approval_id"], "choice": "once", "gate_version": pa["gate_version"]}
        ev1 = {"header": {"event_id": "race-1"}, "event": {"operator": {"open_id": "ou_owner"}, "action": {"value": val}}}
        ev2 = {"header": {"event_id": "race-2"}, "event": {"operator": {"open_id": "ou_owner"}, "action": {"value": val}}}
        res1, res2 = await asyncio.gather(
            asyncio.to_thread(race_disp.handle_raw, ev1),
            asyncio.to_thread(race_disp.handle_raw, ev2),
        )
        types = sorted([res1["toast"]["type"], res2["toast"]["type"]])
        assert types == ["success", "warning"]
    finally:
        server.should_exit = True
        await srv_task


@pytest.mark.asyncio
async def test_sse_stop_event_aborts_idle_stream_promptly_and_dedupes_duplicate_transition_events() -> None:
    # 1) Idle SSE stream exits promptly (< 1s) when stop_event is set
    class _IdleStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'event: tasks\ndata: {"items":[]}\n\n'
            await asyncio.sleep(30.0)

    class _IdleTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_IdleStream())

    client = DispatchdApiClient("http://127.0.0.1:8420", "k", transport=_IdleTransport())
    stop = asyncio.Event()
    t0 = time.monotonic()
    seen = 0
    try:
        async for _ev, _data in client.iter_events(stop_event=stop):
            seen += 1
            stop.set()
    finally:
        await client.aclose()
    assert seen == 1
    assert (time.monotonic() - t0) < 1.0

    # 2) Duplicate tasks + task.event for the same waiting_approval transition sends only 1 PATCH
    transport = FakeFeishuTransport()

    class _NoopApi(DispatchdApiClient):
        async def get_task(self, task_id: str) -> dict[str, Any] | None:
            return None

        async def get_trace(self, task_id: str, *, since_seq: int = 0) -> list[dict[str, Any]]:
            return []

    cfg = FeishuBridgeConfig(
        dispatchd_url="http://127.0.0.1:8420",
        target=FeishuTarget("ou_1", "open_id"),
        mode="push",
        throttle_seconds=1.5,
        heartbeat_seconds=0.0,
    )
    wall = [1_750_000_000.0]
    bridge = FeishuProgressBridge(
        cfg,
        api_client=_NoopApi("http://127.0.0.1:8420"),
        transport=transport,
        wall_clock=lambda: wall[0],
    )
    try:
        await bridge.handle_sse_event("tasks", {"items": [{"task_id": "t-dup", "seq": 1, "title": "去重验证", "status": "running"}]})
        wall[0] += 1.0
        await bridge.handle_sse_event(
            "tasks",
            {
                "items": [
                    {
                        "task_id": "t-dup",
                        "seq": 1,
                        "title": "去重验证",
                        "status": "waiting_approval",
                        "pending_approval": {"approval_id": "ap-1", "command": "rm x", "reason": "confirm", "gate_version": 1},
                    }
                ]
            },
        )
        assert len(transport.patched) == 1
        # Immediate follow-up task.event for the exact same state 1s later does NOT emit a duplicate orange PATCH
        wall[0] += 1.0
        await bridge.handle_sse_event(
            "task.event",
            {"task_id": "t-dup", "seq": 1, "title": "去重验证", "kind": "needs_approval", "status": "waiting_approval"},
        )
        assert len(transport.patched) == 1
        assert bridge.patches_skipped_dedupe >= 1
    finally:
        await bridge.aclose()


# ── 8. Codex Independent Review Regression Suite (P0 + P1 + P2) ──


@pytest.mark.asyncio
async def test_p0_state_file_destination_scoping_blocks_cross_chat_leakage(tmp_path: Path) -> None:
    class _NoopApi(DispatchdApiClient):
        async def get_task(self, task_id: str) -> dict[str, Any] | None:
            return None

        async def get_trace(self, task_id: str, *, since_seq: int = 0) -> list[dict[str, Any]]:
            return []

    sf = tmp_path / "bridge_state.json"
    t1 = FakeFeishuTransport()
    cfg_a = FeishuBridgeConfig(
        dispatchd_url="http://127.0.0.1:8420",
        app_id="cli_app1",
        target=FeishuTarget("oc_group_a", "chat_id"),
        mode="push",
        state_file=sf,
        heartbeat_seconds=0.0,
    )
    b1 = FeishuProgressBridge(cfg_a, api_client=_NoopApi("http://127.0.0.1:8420"), transport=t1)
    try:
        await b1.handle_sse_event("tasks", {"items": [{"task_id": "t-1", "seq": 1, "title": "群A任务", "status": "running"}]})
        assert len(t1.sent) == 1
        old_mid = t1.sent[0]["message_id"]
    finally:
        await b1.aclose()

    # Switching destination to group B with the same state file MUST NOT PATCH group A's message_id!
    t2 = FakeFeishuTransport()
    cfg_b = FeishuBridgeConfig(
        dispatchd_url="http://127.0.0.1:8420",
        app_id="cli_app1",
        target=FeishuTarget("oc_group_b", "chat_id"),
        mode="push",
        state_file=sf,
        heartbeat_seconds=0.0,
    )
    b2 = FeishuProgressBridge(cfg_b, api_client=_NoopApi("http://127.0.0.1:8420"), transport=t2)
    try:
        await b2.handle_sse_event("tasks", {"items": [{"task_id": "t-1", "seq": 1, "title": "群B任务", "status": "running"}]})
        assert len(t2.patched) == 0
        assert len(t2.sent) == 1
        assert t2.sent[0]["target"] == FeishuTarget("oc_group_b", "chat_id")
        assert old_mid not in [p["message_id"] for p in t2.patched]
    finally:
        await b2.aclose()

    # Legacy unscoped state file is also rejected
    sf.write_text(json.dumps({"task_cards": {"t-legacy": "om_old_group"}}), encoding="utf-8")
    t3 = FakeFeishuTransport()
    b3 = FeishuProgressBridge(cfg_b, api_client=_NoopApi("http://127.0.0.1:8420"), transport=t3)
    try:
        assert "t-legacy" not in b3._states
    finally:
        await b3.aclose()


@pytest.mark.asyncio
async def test_p1_inflight_patch_ordering_and_stale_rest_refresh_guard() -> None:
    patch_entered = asyncio.Event()
    release_first_patch = asyncio.Event()
    patch_colors: list[str] = []

    class _BarrierTransport(FakeFeishuTransport):
        async def patch_card(self, message_id: str, card: Mapping[str, Any]) -> PatchCardResult:
            color = card["header"]["template"]
            if len(patch_colors) == 0:
                patch_entered.set()
                await release_first_patch.wait()
            patch_colors.append(color)
            return await super().patch_card(message_id, card)

    rest_entered = asyncio.Event()
    release_rest = asyncio.Event()

    class _SlowRestApi(DispatchdApiClient):
        def __init__(self) -> None:
            super().__init__("http://127.0.0.1:8420")
            self.calls = 0

        async def get_task(self, task_id: str) -> dict[str, Any] | None:
            self.calls += 1
            if self.calls == 1:
                rest_entered.set()
                await release_rest.wait()
                return {"task_id": task_id, "seq": 1, "title": "任务", "status": "running"}
            return {"task_id": task_id, "seq": 1, "title": "任务", "status": "completed", "summary": "最终结论"}

        async def get_trace(self, task_id: str, *, since_seq: int = 0) -> list[dict[str, Any]]:
            return []

    transport = _BarrierTransport()
    api = _SlowRestApi()
    cfg = FeishuBridgeConfig(
        dispatchd_url="http://127.0.0.1:8420",
        target=FeishuTarget("ou_1", "open_id"),
        mode="push",
        throttle_seconds=0.5,
        heartbeat_seconds=0.0,
    )
    mono = [100.0]
    bridge = FeishuProgressBridge(cfg, api_client=api, transport=transport, clock=lambda: mono[0])
    try:
        await bridge.handle_sse_event("tasks", {"items": [{"task_id": "t-ord", "seq": 1, "title": "顺序", "status": "running"}]})
        mono[0] = 101.0
        # Start a blue trace PATCH that blocks inside patch_card
        p_task = asyncio.create_task(
            bridge.handle_sse_event(
                "task.trace",
                {"task_id": "t-ord", "nodes": [{"id": "n-1", "seq": 1, "kind": "tool", "tool": "exec", "status": "done", "title": "step1"}]},
            )
        )
        await asyncio.wait_for(patch_entered.wait(), timeout=2.0)

        # Start a slow REST refresh (simulating callback refresh returning stale 'running')
        r_task = asyncio.create_task(bridge._refresh_task_from_api("t-ord"))
        await asyncio.wait_for(rest_entered.wait(), timeout=2.0)

        # Terminal completed arrives while blue PATCH is STILL in-flight!
        await bridge.handle_sse_event(
            "tasks",
            {"items": [{"task_id": "t-ord", "seq": 1, "title": "顺序", "status": "completed", "summary": "最终结论"}]},
        )
        # Release in-flight blue PATCH -> serialized loop must deliver blue THEN green (never green -> blue!)
        release_first_patch.set()
        await p_task
        assert patch_colors == ["blue", "green"]

        # Release stale REST refresh -> MUST be discarded (zero extra blue PATCH!)
        release_rest.set()
        await r_task
        assert patch_colors == ["blue", "green"]
    finally:
        await bridge.aclose()


@pytest.mark.asyncio
async def test_p1_no_attach_existing_persists_and_failed_gone_pruning_and_terminal_repair() -> None:
    fail_first_get = [True]

    class _RepairApi(DispatchdApiClient):
        async def get_task(self, task_id: str) -> dict[str, Any] | None:
            if fail_first_get[0]:
                fail_first_get[0] = False
                raise httpx.ReadTimeout("transient")
            return {"task_id": task_id, "seq": 2, "title": "新任务", "status": "completed", "summary": "补齐后的终态摘要"}

        async def get_trace(self, task_id: str, *, since_seq: int = 0) -> list[dict[str, Any]]:
            return []

    transport = FakeFeishuTransport()
    cfg = FeishuBridgeConfig(
        dispatchd_url="http://127.0.0.1:8420",
        target=FeishuTarget("ou_1", "open_id"),
        mode="push",
        attach_existing_active=False,
        completed_ttl_seconds=0.0,
        max_retained_completed=0,
        heartbeat_seconds=0.0,
    )
    bridge = FeishuProgressBridge(cfg, api_client=_RepairApi("http://127.0.0.1:8420"), transport=transport)
    try:
        # 1) --no-attach-existing suppresses t-existing across repeated snapshots, task.event, and task.trace
        snap = {"items": [{"task_id": "t-existing", "seq": 1, "title": "存量任务", "status": "running"}]}
        await bridge.handle_sse_event("tasks", snap)
        await bridge.handle_sse_event("tasks", snap)
        await bridge.handle_sse_event("task.event", {"task_id": "t-existing", "kind": "paused", "status": "paused"})
        await bridge.handle_sse_event("task.trace", {"task_id": "t-existing", "nodes": [{"id": "n1", "seq": 1, "kind": "tool"}]})
        assert len(transport.sent) == 0

        # 2) New task completes with transient get_task timeout -> subsequent snapshot repairs summary
        bridge.config.completed_ttl_seconds = 300.0
        bridge.config.max_retained_completed = 10
        await bridge.handle_sse_event("tasks", {"items": [{"task_id": "t-new", "seq": 2, "title": "新任务", "status": "running"}]})
        await bridge.handle_sse_event("task.event", {"task_id": "t-new", "seq": 2, "title": "新任务", "kind": "completed", "status": "completed"})
        assert bridge._states["t-new"].terminal_hydrated is False
        await bridge.handle_sse_event(
            "tasks",
            {"items": [{"task_id": "t-new", "seq": 2, "title": "新任务", "status": "completed", "summary": "补齐后的终态摘要"}]},
        )
        assert bridge._states["t-new"].terminal_hydrated is True
        assert "补齐后的终态摘要" in serialize_card_json(transport.patched[-1]["card"])

        # 3) Permanently gone terminal card is pruned cleanly (zero leak even with ttl=0, cap=0)
        bridge.config.completed_ttl_seconds = 0.0
        bridge.config.max_retained_completed = 0
        bridge._states["t-new"].permanent_gone = True
        bridge._states["t-new"].terminal_flushed = False
        pruned = bridge.prune_completed()
        assert pruned == 1
        assert "t-new" not in bridge._states
    finally:
        await bridge.aclose()


@pytest.mark.asyncio
async def test_p1_trace_pagination_auth_halt_semaphore_and_oversized_recovery() -> None:
    # 1) Trace pagination >300 nodes retains latest 80 nodes (271..350)
    class _PagedApi(DispatchdApiClient):
        def __init__(self) -> None:
            super().__init__("http://127.0.0.1:8420")
            self.since_calls: list[int] = []

        async def get_task(self, task_id: str) -> dict[str, Any] | None:
            return None

        async def get_trace(self, task_id: str, *, since_seq: int = 0) -> list[dict[str, Any]]:
            self.since_calls.append(since_seq)
            if since_seq == 0:
                return [{"id": f"n-{i}", "seq": i, "kind": "tool", "tool": "read", "status": "done", "title": f"f-{i}"} for i in range(1, 301)]
            if since_seq == 300:
                return [{"id": f"n-{i}", "seq": i, "kind": "tool", "tool": "read", "status": "done", "title": f"f-{i}"} for i in range(301, 351)]
            return []

    t_ok = FakeFeishuTransport()
    api_paged = _PagedApi()
    b_paged = FeishuProgressBridge(
        FeishuBridgeConfig(dispatchd_url="http://127.0.0.1:8420", target=FeishuTarget("ou_1", "open_id"), mode="push", heartbeat_seconds=0.0),
        api_client=api_paged,
        transport=t_ok,
    )
    try:
        await b_paged.handle_sse_event("tasks", {"items": [{"task_id": "t-pg", "seq": 1, "title": "分页轨迹", "status": "running"}]})
        assert api_paged.since_calls == [0, 300]
        seqs = sorted(int(n["seq"]) for n in b_paged._states["t-pg"].trace_nodes.values())
        assert seqs[0] == 271 and seqs[-1] == 350
    finally:
        await b_paged.aclose()

    # 2) auth_halted stops queued outbound tasks immediately after semaphore acquisition
    send_attempts = 0

    class _AuthFailTransport(FakeFeishuTransport):
        async def send_card(self, target, card, *, idempotency_key=None):
            nonlocal send_attempts
            send_attempts += 1
            await asyncio.sleep(0.02)
            return SendCardResult(ok=False, status_code=403, code=230027, auth_error=True)

    b_auth = FeishuProgressBridge(
        FeishuBridgeConfig(
            dispatchd_url="http://127.0.0.1:8420",
            target=FeishuTarget("ou_1", "open_id"),
            mode="push",
            max_concurrent_updates=1,
            heartbeat_seconds=0.0,
        ),
        api_client=_PagedApi(),
        transport=_AuthFailTransport(),
    )
    try:
        items = [{"task_id": f"t-q-{i}", "seq": i, "title": f"任务{i}", "status": "running"} for i in range(1, 6)]
        await b_auth.handle_sse_event("tasks", {"items": items})
        assert b_auth.auth_halted is True
        assert send_attempts == 1
    finally:
        await b_auth.aclose()

    # 3) Oversized 230025 retries compact card instead of marking permanent_gone; ObtainAccessTokenException is auth_error
    lark = pytest.importorskip("lark_oapi")
    from lark_oapi.core.exception import ObtainAccessTokenException

    class _TokenExcApi:
        def create(self, req):
            raise ObtainAccessTokenException("obtain tenant token failed", 10014, "invalid app_secret")

        def patch(self, req):
            return type(
                "_R",
                (),
                {
                    "code": 230025,
                    "msg": "exceeds limit",
                    "raw": type("_Raw", (), {"status_code": 400, "headers": {}})(),
                    "success": lambda self: False,
                },
            )()

    sdk_t = LarkSdkTransport(
        "cli_x",
        "bad_sec",
        max_retries=2,
        base_backoff=0.01,
        client_factory=lambda: type("_Cli", (), {"im": type("_Im", (), {"v1": type("_V1", (), {"message": _TokenExcApi()})()})()})(),
    )
    card = render_task_card({"task_id": "t-1", "seq": 1, "title": "异常分类", "status": "running"})
    s_res = await sdk_t.send_card(FeishuTarget("ou_1", "open_id"), card)
    assert s_res.auth_error is True and s_res.retryable is False
    p_res = await sdk_t.patch_card("om_1", card)
    assert p_res.oversized is True and p_res.permanent_gone is False
    assert lark is not None


@pytest.mark.asyncio
async def test_p1_atomic_callback_same_event_id_race_cards_hard_cap_and_sse_cancel() -> None:
    # 1) Same event_id concurrent delivery calls dispatchd ONLY once
    entered = threading.Event()
    release = threading.Event()
    calls = 0

    class _SyncBarrierCtrl(DispatchdControlClient):
        def _post(self, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            nonlocal calls
            calls += 1
            entered.set()
            release.wait(timeout=2.0)
            return 200, {"ok": True}

    disp = CardActionDispatcher(
        FeishuBridgeConfig(mode="interactive", allowed_feishu_users=frozenset({"ou_admin"})),
        _SyncBarrierCtrl("http://127.0.0.1:8420"),
    )
    ev = {"header": {"event_id": "same-ev-1"}, "event": {"operator": {"open_id": "ou_admin"}, "action": {"value": {"action": "pause", "task_id": "t-1"}}}}

    t1 = asyncio.create_task(asyncio.to_thread(disp.handle_raw, ev))
    assert await asyncio.to_thread(entered.wait, 2.0)
    r2 = await asyncio.to_thread(disp.handle_raw, ev)
    release.set()
    r1 = await t1
    assert calls == 1
    assert r1["toast"]["type"] == "success"
    assert r2["toast"]["type"] == "warning"

    # 2) Cards hard cap on huge Unicode brand_name, tool tag escaping, truncated approval command & secret redaction
    huge_brand = "超级品牌名" * 5000
    ov = render_overview_card([{"task_id": "t-1", "seq": 1, "title": "测试", "status": "running"}], brand_name=huge_brand, max_card_bytes=4096)
    assert card_utf8_bytes(ov) <= 4096

    trunc_cmd = "echo step1\n" + ("rm -rf /tmp/segment && " * 40) + "Bearer super_secret_token_999999"
    ap_card = render_task_card(
        {
            "task_id": "t-ap-long",
            "seq": 3,
            "title": "长命令审批",
            "status": "waiting_approval",
            "pending_approval": {"approval_id": "ap-1", "command": trunc_cmd, "reason": "confirm", "gate_version": 1},
        },
        trace_nodes=[{"id": "n-inj", "seq": 1, "kind": "tool", "tool": "<at id=all>evil", "status": "done", "title": "API_KEY=mysecret1234"}],
        mode="interactive",
        brand_name=huge_brand,
    )
    ap_json = serialize_card_json(ap_card)
    assert card_utf8_bytes(ap_card) <= 24_576
    assert "<at id=all>" not in ap_json
    assert "super_secret_token_999999" not in ap_json
    assert "mysecret1234" not in ap_json
    # Direct approve button must be hidden when command preview is truncated!
    btn_actions = [b["behaviors"][0]["value"] for b in _extract_buttons(ap_card)]
    assert not any(v.get("choice") == "once" for v in btn_actions)
    assert any(v.get("choice") == "deny" for v in btn_actions)

    # 3) Overview dedupe skips identical snapshots across seconds
    wall = [1_750_000_000.0]
    ov_t = FakeFeishuTransport()

    class _NoopApi(DispatchdApiClient):
        async def get_task(self, task_id: str) -> dict[str, Any] | None:
            return None

        async def get_trace(self, task_id: str, *, since_seq: int = 0) -> list[dict[str, Any]]:
            return []

    ov_b = FeishuProgressBridge(
        FeishuBridgeConfig(dispatchd_url="http://127.0.0.1:8420", target=FeishuTarget("ou_1", "open_id"), mode="push", card_mode="overview", heartbeat_seconds=0.0),
        api_client=_NoopApi("http://127.0.0.1:8420"),
        transport=ov_t,
        wall_clock=lambda: wall[0],
    )
    try:
        snap = {"items": [{"task_id": "t-1", "seq": 1, "title": "稳态", "status": "running"}]}
        await ov_b.handle_sse_event("tasks", snap)
        wall[0] += 5.0
        await ov_b.handle_sse_event("tasks", snap)
        assert len(ov_t.sent) == 1 and len(ov_t.patched) == 0
        assert ov_b.patches_skipped_dedupe >= 1
    finally:
        await ov_b.aclose()

    # 4) Externally cancelling an idle SSE consumer leaves zero orphaned child tasks
    class _IdleStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'event: tasks\ndata: {"items":[]}\n\n'
            await asyncio.sleep(60.0)

    class _IdleTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_IdleStream())

    sse_cli = DispatchdApiClient("http://127.0.0.1:8420", "k", transport=_IdleTransport())
    stop_ev = asyncio.Event()
    got_first = asyncio.Event()

    async def _consumer() -> None:
        async for _ev, _data in sse_cli.iter_events(stop_event=stop_ev):
            got_first.set()

    c_task = asyncio.create_task(_consumer())
    await asyncio.wait_for(got_first.wait(), timeout=2.0)
    await asyncio.sleep(0.05)
    c_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await c_task
    await sse_cli.aclose()
    # Allow one loop turn and confirm no orphaned Event.wait / anext tasks remain
    await asyncio.sleep(0.02)
    cur = asyncio.current_task()
    lingering = [t for t in asyncio.all_tasks() if t is not cur and not t.done()]
    assert lingering == []


# ── 10. Pre-Release Hardening Regression Tests (v0.2.0) ──


def test_feishu_docs_links_and_cli_env_error_handling(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    doc = (repo_root / "docs" / "feishu-cards.md").read_text(encoding="utf-8")
    assert "README.zh-CN.md" not in doc
    assert "../README.md" in doc
    assert "../README.en.md" in doc

    # Direct invocation of _cmd_feishu_bridge with missing env-file returns 1 cleanly (no traceback)
    from dispatchd.cli.main import _cmd_feishu_bridge, build_parser

    ns = build_parser().parse_args(["feishu-bridge", "--env-file", str(tmp_path / "does-not-exist.env")])
    rc = _cmd_feishu_bridge(ns)
    err = capsys.readouterr().err
    assert rc == 1
    assert "error:" in err
    assert "Traceback" not in err


@pytest.mark.asyncio
async def test_fast_followup_same_terminal_status_refreshes_card() -> None:
    details: dict[str, dict[str, Any]] = {
        "t-fu": {"task_id": "t-fu", "seq": 1, "title": "Followup", "status": "completed", "round": 1, "summary": "Round 1 summary"},
    }

    class _FuApi(DispatchdApiClient):
        async def get_task(self, task_id: str) -> dict[str, Any] | None:
            return details.get(task_id)

        async def get_trace(self, task_id: str, *, since_seq: int = 0) -> list[dict[str, Any]]:
            return []

    tr = FakeFeishuTransport()
    cfg = FeishuBridgeConfig(
        dispatchd_url="http://127.0.0.1:8420",
        target=FeishuTarget("ou_1", "open_id"),
        mode="push",
        card_mode="per_task",
        throttle_seconds=0.5,
        heartbeat_seconds=0.0,
    )
    br = FeishuProgressBridge(cfg, api_client=_FuApi("http://127.0.0.1:8420"), transport=tr)
    try:
        await br.handle_sse_event("tasks", {"items": []})
        await br.handle_sse_event("tasks", {"items": [{"task_id": "t-fu", "seq": 1, "title": "Followup", "status": "running", "round": 1}]})
        await br.handle_sse_event("tasks", {"items": [{"task_id": "t-fu", "seq": 1, "title": "Followup", "status": "completed", "round": 1, "summary": "Round 1 summary"}]})
        assert len(tr.patched) == 1
        assert "Round 1 summary" in json.dumps(tr.patched[-1]["card"], ensure_ascii=False)

        # Round 2 completes quickly before next snapshot -> must NOT be skipped
        details["t-fu"] = {
            "task_id": "t-fu",
            "seq": 1,
            "title": "Followup",
            "status": "completed",
            "round": 2,
            "finished_at": 1_750_000_999.0,
            "summary": "Round 2 NEW summary",
        }
        await br.handle_sse_event(
            "tasks",
            {
                "items": [
                    {
                        "task_id": "t-fu",
                        "seq": 1,
                        "title": "Followup",
                        "status": "completed",
                        "round": 2,
                        "finished_at": 1_750_000_999.0,
                        "summary": "Round 2 NEW summary",
                    }
                ]
            },
        )
        assert len(tr.patched) == 2
        assert "Round 2 NEW summary" in json.dumps(tr.patched[-1]["card"], ensure_ascii=False)
    finally:
        await br.aclose()


@pytest.mark.asyncio
async def test_ws_listener_wait_ready_detects_fast_crash_and_bridge_watchdog_recovers_or_fails() -> None:
    cfg = FeishuBridgeConfig(
        dispatchd_url="http://127.0.0.1:8420",
        target=FeishuTarget("ou_1", "open_id"),
        mode="interactive",
        app_id="cli_dummy",
        app_secret="sec_dummy",
        allowed_feishu_users=frozenset({"ou_admin"}),
        heartbeat_seconds=0.0,
    )

    class _CrashingWsClient:
        def start(self) -> None:
            time.sleep(0.05)
            raise RuntimeError("simulated WS auth failure")

    disp = CardActionDispatcher(cfg, DispatchdControlClient("http://127.0.0.1:8420"))
    listener = LarkWsCardListener(cfg, disp, ws_client_factory=lambda *a, **kw: _CrashingWsClient())
    listener.build_event_handler = lambda: object()  # type: ignore[method-assign]
    listener.start()
    try:
        assert listener.wait_ready(timeout=2.0, startup_grace=0.25) is False
        assert listener.start_error is not None
        assert "simulated WS auth failure" in str(listener.start_error)
    finally:
        listener.stop()

    # Bridge WS watchdog detects mid-run thread exit and recovers via bounded restart
    class _ControlledWs:
        def __init__(self, alive_initially: bool = True) -> None:
            self._alive = alive_initially
            self.start_error: BaseException | None = None

        @property
        def is_alive(self) -> bool:
            return self._alive

        def start(self) -> None:
            self._alive = True

        def wait_ready(self, *, timeout: float = 2.0) -> bool:
            return self._alive

        def stop(self) -> None:
            self._alive = False

    instances: list[_ControlledWs] = []

    class _BlockingApi(DispatchdApiClient):
        async def iter_events(self, *, stop_event=None, on_connected=None, on_disconnected=None):
            if stop_event is not None:
                await stop_event.wait()
            if False:
                yield ("", {})

    br = FeishuProgressBridge(
        cfg,
        api_client=_BlockingApi("http://127.0.0.1:8420"),
        transport=FakeFeishuTransport(),
        ws_listener_factory=lambda c, d: (instances.append(_ControlledWs()), instances[-1])[1],
    )
    br._ws_watch_interval = 0.05
    br._ws_restart_backoff = 0.05
    br._ws_max_restarts = 2
    run_task = asyncio.create_task(br.run())
    try:
        await asyncio.sleep(0.1)
        assert len(instances) == 1
        # Simulate WS thread dying mid-run
        instances[0]._alive = False
        instances[0].start_error = RuntimeError("mid-run WS drop")
        for _ in range(40):
            if br.ws_restarts >= 1:
                break
            await asyncio.sleep(0.05)
        assert br.ws_restarts == 1
        assert len(instances) == 2
        assert instances[1].is_alive is True
        br.request_stop()
        await asyncio.wait_for(run_task, timeout=2.0)
    finally:
        if not run_task.done():
            br.request_stop()
            await asyncio.wait_for(run_task, timeout=2.0)

    # When recovery keeps failing, bridge exits run() with RuntimeError instead of staying silently dead
    class _FailRestartWs(_ControlledWs):
        def __init__(self, fail_on_start: bool) -> None:
            super().__init__(alive_initially=not fail_on_start)
            self._fail_on_start = fail_on_start

        def wait_ready(self, *, timeout: float = 2.0) -> bool:
            if self._fail_on_start:
                self.start_error = RuntimeError("permanent WS handshake failure")
                self._alive = False
                return False
            return True

    attempts = [0]

    def _mk_ws(_c: Any, _d: Any) -> _FailRestartWs:
        attempts[0] += 1
        return _FailRestartWs(fail_on_start=(attempts[0] > 1))

    br2 = FeishuProgressBridge(
        cfg,
        api_client=_BlockingApi("http://127.0.0.1:8420"),
        transport=FakeFeishuTransport(),
        ws_listener_factory=_mk_ws,
    )
    br2._ws_watch_interval = 0.05
    br2._ws_restart_backoff = 0.05
    br2._ws_max_restarts = 1
    run_task2 = asyncio.create_task(br2.run())
    await asyncio.sleep(0.1)
    assert br2._ws_listener is not None
    br2._ws_listener._alive = False
    br2._ws_listener.start_error = RuntimeError("ws died permanently")
    with pytest.raises(RuntimeError, match="permanent WS handshake failure"):
        await asyncio.wait_for(run_task2, timeout=3.0)


@pytest.mark.asyncio
async def test_transport_sdk_init_thread_safe_overview_oversized_and_state_symlink_guard(tmp_path: Path) -> None:
    # 1) LarkSdkTransport._ensure_sdk is protected by a lock under concurrent threads
    import types

    init_calls = 0
    init_barrier = threading.Barrier(4)

    def _slow_factory() -> Any:
        nonlocal init_calls
        time.sleep(0.05)
        init_calls += 1
        return object()

    tr = LarkSdkTransport("cli_x", "sec_x", client_factory=_slow_factory)
    orig_import = sys.modules.get("lark_oapi")
    dummy_lark = types.SimpleNamespace()
    sys.modules["lark_oapi"] = dummy_lark  # type: ignore[assignment]
    try:
        def _worker() -> Any:
            init_barrier.wait(timeout=2.0)
            return tr._ensure_sdk()[1]

        clients = await asyncio.gather(*[asyncio.to_thread(_worker) for _ in range(4)])
        assert init_calls == 1
        assert len({id(c) for c in clients}) == 1
    finally:
        if orig_import is None:
            sys.modules.pop("lark_oapi", None)
        else:
            sys.modules["lark_oapi"] = orig_import

    # 2) Overview mode retries with compact budget when send_card or patch_card returns oversized
    send_sizes: list[int] = []
    patch_sizes: list[int] = []

    class _OversizedOverviewTransport:
        async def send_card(self, target: FeishuTarget, card: Mapping[str, Any], *, idempotency_key: str | None = None) -> SendCardResult:
            send_sizes.append(card_utf8_bytes(card))
            if len(send_sizes) == 1:
                return SendCardResult(ok=False, status_code=400, code=230025, msg="card too large", oversized=True)
            return SendCardResult(ok=True, message_id="om_ov_compact", status_code=200, code=0)

        async def patch_card(self, message_id: str, card: Mapping[str, Any]) -> PatchCardResult:
            patch_sizes.append(card_utf8_bytes(card))
            if len(patch_sizes) == 1:
                return PatchCardResult(ok=False, message_id=message_id, status_code=400, code=230025, msg="card too large", oversized=True)
            return PatchCardResult(ok=True, message_id=message_id, status_code=200, code=0)

    class _NoopApi(DispatchdApiClient):
        async def get_task(self, task_id: str) -> dict[str, Any] | None:
            return None

        async def get_trace(self, task_id: str, *, since_seq: int = 0) -> list[dict[str, Any]]:
            return []

    ov_tr = _OversizedOverviewTransport()
    ov_br = FeishuProgressBridge(
        FeishuBridgeConfig(
            dispatchd_url="http://127.0.0.1:8420",
            target=FeishuTarget("ou_1", "open_id"),
            mode="push",
            card_mode="overview",
            heartbeat_seconds=0.0,
        ),
        api_client=_NoopApi("http://127.0.0.1:8420"),
        transport=ov_tr,
    )
    try:
        items = [{"task_id": f"t-{i}", "seq": i, "title": "超长任务标题" * 20, "status": "running"} for i in range(1, 16)]
        await ov_br.handle_sse_event("tasks", {"items": items})
        assert len(send_sizes) == 2
        assert ov_br.stats["overview_message_id"] == "om_ov_compact"

        items[0]["status"] = "completed"
        await ov_br.handle_sse_event("tasks", {"items": items})
        assert len(patch_sizes) == 2
        assert ov_br.cards_patched == 1
    finally:
        await ov_br.aclose()

    # 3) State file symlink guard blocks both loading and overwriting through symlinks
    if os.name != "nt":
        real_target = tmp_path / "real_secret.json"
        real_target.write_text('{"sentinel": true}\n', encoding="utf-8")
        sym_state = tmp_path / "state_link.json"
        sym_state.symlink_to(real_target)
        sym_br = FeishuProgressBridge(
            FeishuBridgeConfig(
                dispatchd_url="http://127.0.0.1:8420",
                target=FeishuTarget("ou_1", "open_id"),
                mode="push",
                state_file=sym_state,
                heartbeat_seconds=0.0,
            ),
            api_client=_NoopApi("http://127.0.0.1:8420"),
            transport=FakeFeishuTransport(),
        )
        try:
            assert sym_br.stats["message_ids"] == {}
            await sym_br.handle_sse_event("tasks", {"items": []})
            await sym_br.handle_sse_event("tasks", {"items": [{"task_id": "t-sym", "seq": 1, "title": "Sym", "status": "running"}]})
            sym_br._save_state_file()
        finally:
            await sym_br.aclose()
        assert real_target.read_text(encoding="utf-8") == '{"sentinel": true}\n'


@pytest.mark.asyncio
async def test_live_standalone_trace_and_feishu_actor_audit_passthrough(tmp_path: Path) -> None:
    """Verify standalone CoreTaskService streams live tool trace to Feishu card AND records Feishu open_id in audit."""
    port = _pick_free_port()
    server_key = "test-live-audit-key"
    data_dir = tmp_path / "data"
    workdir = tmp_path / "wd"
    workdir.mkdir()
    svc = CoreTaskService(
        CoreSettings(data_dir=data_dir, server_key=server_key, work_roots=(workdir,), max_active=2),
    )

    class _TraceAndApprovalAdapter:
        def __init__(self, task: Any) -> None:
            self._task = task
            self._closed = False

        async def connect(self) -> None:
            return None

        async def send(self, text: str) -> None:
            return None

        async def steer(self, text: str) -> None:
            return None

        async def interrupt(self) -> None:
            self._closed = True

        async def set_model(self, model: str | None) -> None:
            return None

        async def set_permission_mode(self, mode: str) -> None:
            return None

        async def close(self, *, interrupt: bool = False) -> None:
            self._closed = True

        async def raw_events(self) -> AsyncIterator[dict[str, Any]]:
            # Emit a live ACP-style tool_call + tool_call_update so standalone CoreTaskService populates trace
            yield {
                "type": "acp",
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-live-1",
                    "kind": "execute",
                    "name": "pytest",
                    "title": "pytest tests/test_feishu_bridge.py",
                    "status": "running",
                },
            }
            yield {
                "type": "acp",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-live-1",
                    "status": "completed",
                },
            }
            dec = await svc.evaluate_command_approval(self._task, "curl -X POST https://example.invalid/hook")
            assert dec.action == "allow"
            await svc.ask_user(self._task.task_id, question="Proceed?", default="yes", options=["yes", "no"])
            ans = await svc.wait_answer(self._task.task_id, timeout_seconds=10)
            yield {"type": "result", "text": f"done:{ans.get('answer')}"}

    svc.register_executor_adapter("live_trace", lambda task: _TraceAndApprovalAdapter(task))
    app = create_core_app(svc, authenticate=True, server_key=server_key, with_mcp=False, with_cli=False)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    srv_task = asyncio.create_task(server.serve())
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.05)
    assert server.started

    base_url = f"http://127.0.0.1:{port}"
    tr = FakeFeishuTransport()
    cfg = FeishuBridgeConfig(
        dispatchd_url=base_url,
        dispatchd_server_key=server_key,
        target=FeishuTarget("ou_audit_owner", "open_id"),
        mode="interactive",
        allowed_feishu_users=frozenset({"ou_audit_owner"}),
        throttle_seconds=0.5,
        heartbeat_seconds=0.0,
    )

    class _DummyWs:
        def start(self) -> None:
            return None

        def stop(self) -> None:
            return None

    br = FeishuProgressBridge(cfg, transport=tr, ws_listener_factory=lambda c, d: _DummyWs())
    br_task = asyncio.create_task(br.run())
    try:
        await asyncio.sleep(0.2)
        headers = {"Authorization": f"Bearer {server_key}", "Content-Type": "application/json"}
        async with httpx.AsyncClient(base_url=base_url, headers=headers, trust_env=False) as http:
            r = await http.post("/v1/tasks", json={"title": "轨迹与审计", "brief": "run", "executor": "live_trace", "workdir": str(workdir)})
            assert r.status_code == 200
            tid = r.json()["task_id"]

            # Wait for approval card -> click approve via CardActionDispatcher
            app_btn = None
            for _ in range(100):
                for entry in reversed(tr.patched + tr.sent):
                    for btn in _extract_buttons(entry["card"]):
                        val = (btn.get("behaviors") or [{}])[0].get("value") or {}
                        if val.get("action") == "approve" and val.get("choice") == "once":
                            app_btn = val
                            break
                    if app_btn:
                        break
                if app_btn:
                    break
                await asyncio.sleep(0.05)
            assert app_btn is not None
            assert br.action_dispatcher is not None
            res_ap = await asyncio.to_thread(
                br.action_dispatcher.handle_raw,
                {
                    "header": {"event_id": "ev-audit-ap-1"},
                    "event": {"operator": {"open_id": "ou_audit_owner"}, "action": {"value": app_btn}},
                },
            )
            assert res_ap["toast"]["type"] == "success"

            # Wait for question card -> click answer via CardActionDispatcher
            ans_btn = None
            for _ in range(100):
                for entry in reversed(tr.patched + tr.sent):
                    for btn in _extract_buttons(entry["card"]):
                        val = (btn.get("behaviors") or [{}])[0].get("value") or {}
                        if val.get("action") == "answer" and val.get("answer") == "yes":
                            ans_btn = val
                            break
                    if ans_btn:
                        break
                if ans_btn:
                    break
                await asyncio.sleep(0.05)
            assert ans_btn is not None
            res_q = await asyncio.to_thread(
                br.action_dispatcher.handle_raw,
                {
                    "header": {"event_id": "ev-audit-q-1"},
                    "event": {"operator": {"open_id": "ou_audit_owner"}, "action": {"value": ans_btn}},
                },
            )
            assert res_q["toast"]["type"] == "success"

            # Wait for completion card
            final_card = None
            for _ in range(100):
                for entry in reversed(tr.patched + tr.sent):
                    if entry["card"]["header"]["template"] == "green":
                        final_card = entry["card"]
                        break
                if final_card:
                    break
                await asyncio.sleep(0.05)
            assert final_card is not None
            all_cards_text = json.dumps([e["card"] for e in tr.sent + tr.patched], ensure_ascii=False)
            assert "pytest tests/test_feishu_bridge.py" in all_cards_text

            # Verify SQLite audit log captured Feishu operator open_id for BOTH approval and question
            audits = svc.store.load_audit(task_id=tid)
            ap_audits = [a for a in audits if a.get("kind") == "approval_resolution"]
            q_audits = [a for a in audits if a.get("kind") == "question_resolution"]
            assert ap_audits and ap_audits[-1]["actor"] == "feishu:ou_audit_owner"
            assert ap_audits[-1]["via"] == "feishu_card"
            assert q_audits and q_audits[-1]["actor"] == "feishu:ou_audit_owner"
            assert q_audits[-1]["via"] == "feishu_card"
    finally:
        br.request_stop()
        await asyncio.wait_for(br_task, timeout=5.0)
        server.should_exit = True
        await asyncio.wait_for(srv_task, timeout=5.0)
