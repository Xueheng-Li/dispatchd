"""Comprehensive contract, schema, edge-case, redaction, and budget tests for Feishu Card JSON 2.0 rendering."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from typing import Any

import pytest

from dispatchd import CoreSettings, CoreTaskService
from dispatchd.feishu import (
    DispatchdApiClient,
    FeishuBridgeConfig,
    FeishuProgressBridge,
    FeishuTarget,
    STATUS_META,
    STATUS_VISUALS,
    TaskCardState,
    card_utf8_bytes,
    format_duration,
    redact_display_secrets,
    render_overview_card,
    render_task_card,
    serialize_card_json,
)
from dispatchd.feishu.constants import TRACE_STATUS_VISUALS
from dispatchd.feishu.transport import PatchCardResult, SendCardResult

MIDDOT_CHARS = ("·", "•", "‧", "・")

VALID_HEADER_TEMPLATES = frozenset({
    "blue",
    "wathet",
    "turquoise",
    "green",
    "yellow",
    "orange",
    "red",
    "carmine",
    "violet",
    "purple",
    "indigo",
    "grey",
    "default",
})
VALID_TEXT_TAG_COLORS = frozenset({
    "neutral",
    "blue",
    "turquoise",
    "lime",
    "orange",
    "violet",
    "indigo",
    "wathet",
    "green",
    "yellow",
    "red",
    "purple",
    "carmine",
})
VALID_BG_STYLES = frozenset({
    "default",
    "grey",
    "blue-50",
    "blue-100",
    "wathet-50",
    "wathet-100",
    "orange-50",
    "orange-100",
    "yellow-50",
    "yellow-100",
    "green-50",
    "green-100",
    "red-50",
    "red-100",
    "grey-50",
    "grey-100",
    "grey-200",
    "grey-300",
    "indigo-50",
    "indigo-100",
})
VALID_BUTTON_TYPES = frozenset({
    "default",
    "primary",
    "danger",
    "text",
    "primary_text",
    "danger_text",
    "primary_filled",
    "danger_filled",
    "laser",
})
VALID_BUTTON_SIZES = frozenset({"tiny", "small", "medium", "large"})
VALID_TEXT_SIZES = frozenset({"heading", "normal", "notation"})
VALID_TEXT_ALIGNS = frozenset({"left", "center", "right"})
TEXT_TAG_RE = re.compile(r"<text_tag\s+color='([^']+)'>")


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


def _extract_panels(card: Mapping[str, Any]) -> list[dict[str, Any]]:
    panels: list[dict[str, Any]] = []

    def _walk(node: Any) -> None:
        if isinstance(node, Mapping):
            if node.get("tag") == "collapsible_panel":
                panels.append(dict(node))
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(card)
    return panels


def assert_valid_card_json_2_0(card: Mapping[str, Any], *, check_no_middot: bool = True) -> None:
    """Validate structural legality against Feishu Card JSON 2.0 specification."""
    assert card.get("schema") == "2.0"
    cfg = card.get("config")
    assert isinstance(cfg, Mapping)
    assert cfg.get("update_multi") is True

    hdr = card.get("header")
    assert isinstance(hdr, Mapping)
    assert hdr.get("template") in VALID_HEADER_TEMPLATES
    title = hdr.get("title")
    assert isinstance(title, Mapping) and title.get("tag") == "plain_text"
    assert isinstance(title.get("content"), str) and title["content"].strip()
    if "subtitle" in hdr:
        sub = hdr["subtitle"]
        assert isinstance(sub, Mapping) and sub.get("tag") == "plain_text"
        assert isinstance(sub.get("content"), str)
    if "text_tag_list" in hdr:
        tags = hdr["text_tag_list"]
        assert isinstance(tags, list) and 1 <= len(tags) <= 3
        for item in tags:
            assert item.get("tag") == "text_tag"
            assert item.get("color") in VALID_TEXT_TAG_COLORS
            assert isinstance(item.get("text"), Mapping) and item["text"].get("tag") == "plain_text"
            assert isinstance(item["text"].get("content"), str) and item["text"]["content"].strip()

    body = card.get("body")
    assert isinstance(body, Mapping)
    elements = body.get("elements")
    assert isinstance(elements, list) and len(elements) >= 1

    def _validate_element(el: Any, *, colset_depth: int) -> None:
        assert isinstance(el, Mapping)
        tag = el.get("tag")
        assert tag in ("column_set", "markdown", "button", "collapsible_panel", "hr", "div")
        if tag == "column_set":
            assert colset_depth < 5, "column_set nesting depth must stay within Feishu Card 2.0 limit"
            assert "corner_radius" not in el, "column_set does not support corner_radius in Card JSON 2.0"
            if "background_style" in el:
                assert el["background_style"] in VALID_BG_STYLES
            cols = el.get("columns")
            assert isinstance(cols, list) and len(cols) >= 1
            for col in cols:
                assert isinstance(col, Mapping) and col.get("tag") == "column"
                assert "corner_radius" not in col, "column does not support corner_radius in Card JSON 2.0"
                assert col.get("width") in ("auto", "weighted")
                if col.get("width") == "weighted":
                    assert isinstance(col.get("weight"), int) and col["weight"] >= 1
                if "background_style" in col:
                    assert col["background_style"] in VALID_BG_STYLES
                col_els = col.get("elements")
                assert isinstance(col_els, list) and len(col_els) >= 1
                for child in col_els:
                    _validate_element(child, colset_depth=colset_depth + 1)
        elif tag == "markdown":
            content = el.get("content")
            assert isinstance(content, str) and content.strip()
            assert "****" not in content, f"Broken empty bold syntax in markdown: {content!r}"
            assert "<at " not in content, f"Unescaped Feishu mention tag in markdown: {content!r}"
            for color in TEXT_TAG_RE.findall(content):
                assert color in VALID_TEXT_TAG_COLORS, f"Invalid <text_tag> color {color!r}"
            if "text_align" in el:
                assert el["text_align"] in VALID_TEXT_ALIGNS
            if "text_size" in el:
                assert el["text_size"] in VALID_TEXT_SIZES
        elif tag == "button":
            assert el.get("type") in VALID_BUTTON_TYPES
            assert el.get("size") in VALID_BUTTON_SIZES
            txt = el.get("text")
            assert isinstance(txt, Mapping) and txt.get("tag") == "plain_text"
            assert isinstance(txt.get("content"), str) and txt["content"].strip()
            behaviors = el.get("behaviors")
            assert isinstance(behaviors, list) and len(behaviors) == 1
            assert behaviors[0].get("type") == "callback"
            assert isinstance(behaviors[0].get("value"), Mapping)
        elif tag == "collapsible_panel":
            assert isinstance(el.get("expanded"), bool)
            p_hdr = el.get("header")
            assert isinstance(p_hdr, Mapping)
            p_title = p_hdr.get("title")
            assert isinstance(p_title, Mapping) and p_title.get("tag") in ("markdown", "plain_text")
            if "background_color" in p_hdr:
                assert p_hdr["background_color"] in VALID_BG_STYLES
            if "border" in el:
                border = el["border"]
                assert isinstance(border, Mapping)
                assert border.get("color") in VALID_BG_STYLES
            if "icon" in p_hdr:
                assert p_hdr["icon"].get("tag") == "standard_icon"
                assert p_hdr["icon"].get("token") == "down-small-ccm_outlined"
            p_els = el.get("elements")
            assert isinstance(p_els, list) and len(p_els) >= 1
            for child in p_els:
                _validate_element(child, colset_depth=colset_depth)

    for elem in elements:
        _validate_element(elem, colset_depth=0)

    raw = serialize_card_json(card)
    if check_no_middot:
        for ch in MIDDOT_CHARS:
            assert ch not in raw, f"Forbidden middle dot {ch!r} in card JSON"


def test_status_visuals_and_status_meta_parity_and_enum_validity() -> None:
    expected_legacy_meta = {
        "waiting_deps": ("等待前置任务", "wathet"),
        "queued": ("排队中", "wathet"),
        "running": ("运行中", "blue"),
        "waiting_approval": ("等待审批", "orange"),
        "waiting_answer": ("等待回复", "orange"),
        "pausing": ("暂停中", "grey"),
        "paused": ("已暂停", "grey"),
        "cancelling": ("取消中", "grey"),
        "completed": ("已完成", "green"),
        "failed": ("执行失败", "red"),
        "cancelled": ("已取消", "grey"),
        "interrupted": ("已中断", "red"),
    }
    assert STATUS_META == expected_legacy_meta
    assert set(STATUS_VISUALS.keys()) == set(STATUS_META.keys())
    for status, vis in STATUS_VISUALS.items():
        assert (vis.label, vis.header_template) == STATUS_META[status]
        assert vis.header_template in VALID_HEADER_TEMPLATES
        assert vis.left_bg in VALID_BG_STYLES
        assert vis.right_bg in VALID_BG_STYLES
        assert vis.left_bg != vis.right_bg
        assert vis.tag_color in VALID_TEXT_TAG_COLORS
        for ch in MIDDOT_CHARS:
            assert ch not in vis.label and ch not in vis.left_kicker
    for _st, (lbl, color) in TRACE_STATUS_VISUALS.items():
        assert color in VALID_TEXT_TAG_COLORS
        for ch in MIDDOT_CHARS:
            assert ch not in lbl


@pytest.mark.parametrize("mode", ["push", "interactive"])
def test_all_12_statuses_plus_unknown_render_valid_two_tone_schema_2_0(mode: str) -> None:
    now = 1_750_000_500.0
    statuses = [*STATUS_VISUALS.keys(), "custom_future_state"]
    for status in statuses:
        task: dict[str, Any] = {
            "task_id": f"t-vis-{status}",
            "seq": 12,
            "title": f"视觉契约校验 {status}",
            "status": status,
            "executor": "codex",
            "model": "gpt-6.2-astra",
            "round": 2 if status == "running" else 1,
            "eta_minutes": 8 if status == "running" else None,
            "started_at": now - 95.0,
            "finished_at": now - 10.0 if status in ("completed", "failed", "cancelled", "interrupted") else None,
            "queue_position": 3 if status == "queued" else None,
            "progress": {"done": 2, "total": 5, "current": "核对接口响应", "note": "已完成前置校验"},
            "pending_approval": (
                {
                    "approval_id": "ap-42",
                    "command": "rm -rf dist/tmp\necho `whoami`",
                    "reason": "删除临时构建产物",
                    "gate_version": 4,
                }
                if status == "waiting_approval"
                else None
            ),
            "pending_question": (
                {
                    "question_id": "q-42",
                    "question": "是否同步发布到测试环境？",
                    "default": "暂不发布",
                    "options": ["同步发布", "暂不发布"],
                    "gate_version": 2,
                }
                if status == "waiting_answer"
                else None
            ),
            "summary": "全部检查通过，交付报告已生成。" if status == "completed" else None,
            "error": "AssertionError: schema mismatch on line 42" if status in ("failed", "interrupted") else None,
        }
        detail = {
            "files": [
                {"name": "summary.md", "description": "结构化总结", "deliverable": True},
                {"name": "debug.log", "description": "内部日志", "deliverable": False},
            ]
        }
        trace_nodes = [
            {"id": "n-1", "seq": 1, "kind": "tool", "tool": "read", "status": "done", "title": "cards.py", "started_at": now - 50, "ended_at": now - 49.4},
            {"id": "n-2", "seq": 2, "kind": "tool", "tool": "exec", "status": "running", "title": "pytest -q", "started_at": now - 5},
        ]
        card = render_task_card(
            task,
            detail=detail,
            trace_nodes=trace_nodes,
            changes_summary={"edits": 3, "failures": 1},
            mode=mode,  # type: ignore[arg-type]
            now=now,
        )
        assert_valid_card_json_2_0(card)
        assert card_utf8_bytes(card) <= 24_576

        # First element is the signature two-tone split column_set block
        first = card["body"]["elements"][0]
        assert first["tag"] == "column_set"
        left_col, right_col = first["columns"]
        if status in STATUS_VISUALS:
            assert left_col["background_style"] == STATUS_VISUALS[status].left_bg
            assert right_col["background_style"] == STATUS_VISUALS[status].right_bg
        else:
            assert left_col["background_style"] == "grey-200"
            assert right_col["background_style"] == "grey-50"

        # Trajectory collapsible_panel expanded ONLY while running, collapsed otherwise
        panels = _extract_panels(card)
        assert len(panels) == 1
        assert panels[0]["expanded"] is (status == "running")

        # Running task with round=2 and eta=8 renders non-redundant header tags
        if status == "running":
            tag_texts = [t["text"]["content"] for t in card["header"].get("text_tag_list", [])]
            assert "第 2 轮" in tag_texts
            assert "预计 8 分" in tag_texts

        # Mode separation
        btns = _extract_buttons(card)
        if mode == "push":
            assert btns == []
        elif status in ("completed", "failed", "cancelled", "interrupted", "pausing", "cancelling"):
            assert btns == []
        elif status == "waiting_approval":
            assert btns[0]["type"] == "primary_filled"
            assert btns[0]["behaviors"][0]["value"]["choice"] == "once"
        elif status == "paused":
            assert btns[0]["type"] == "primary_filled"
            assert btns[0]["behaviors"][0]["value"]["action"] == "resume"

        # Completed card renders separate deliverables split block with deliverable filtering
        if status == "completed":
            second = card["body"]["elements"][1]
            assert second["tag"] == "column_set"
            second_json = json.dumps(second, ensure_ascii=False)
            assert "summary.md" in second_json
            assert "结构化总结" in second_json
            assert "debug.log" not in second_json


def test_approval_command_fidelity_fence_escaping_and_truncation_safety() -> None:
    now = 1_750_000_600.0
    # 1) Multi-line command with triple backticks, single backticks, and Feishu tag injection
    tricky_cmd = "echo `uname -a`\ncat <<'EOF'\n```python\nprint('<at id=all>')\n```\nEOF"
    card = render_task_card(
        {
            "task_id": "t-ap-tricky",
            "seq": 5,
            "title": "特殊命令原样展示",
            "status": "waiting_approval",
            "pending_approval": {
                "approval_id": "ap-tricky",
                "command": tricky_cmd,
                "reason": "多行脚本含代码块与反引号，需要人工逐行核对确认后放行\n第二行补充说明",
                "gate_version": 2,
            },
        },
        mode="interactive",
        now=now,
    )
    assert_valid_card_json_2_0(card)
    raw = serialize_card_json(card)
    assert "````text\\n" in raw  # Dynamically widened fence prevents breakout
    assert "`uname -a`" in raw  # Single backticks preserved faithfully
    assert "&lt;at id=all&gt;" in raw
    assert "<at id=all>" not in raw
    assert "高风险操作待确认" in raw
    assert "拦截原因" in raw
    # Untruncated command keeps primary Approve Once button
    vals = [b["behaviors"][0]["value"] for b in _extract_buttons(card)]
    assert any(v.get("action") == "approve" and v.get("choice") == "once" and v.get("gate_version") == 2 for v in vals)

    # 2) Huge trace nodes + medium untruncated command: trace degrades BEFORE command truncates
    huge_traces = [
        {"id": f"n-{i}", "seq": i, "kind": "tool", "tool": "exec", "status": "done", "title": "步骤" * 100}
        for i in range(1, 30)
    ]
    med_cmd = "pytest -q " + ("tests/test_case.py " * 15)  # ~300 chars (< 520 cap)
    card_med = render_task_card(
        {
            "task_id": "t-ap-med",
            "seq": 6,
            "title": "中等命令保留审批",
            "status": "waiting_approval",
            "pending_approval": {"approval_id": "ap-med", "command": med_cmd, "reason": "run", "gate_version": 1},
        },
        trace_nodes=huge_traces,
        mode="interactive",
        max_card_bytes=4_096,
        now=now,
    )
    assert_valid_card_json_2_0(card_med)
    assert card_utf8_bytes(card_med) <= 4_096
    vals_med = [b["behaviors"][0]["value"] for b in _extract_buttons(card_med)]
    assert any(v.get("choice") == "once" for v in vals_med)

    # 3) Over-cap command (>520 chars) hides Approve Once and emits red truncation warning
    long_cmd = "rm -rf " + ("/tmp/seg_" * 80)
    card_long = render_task_card(
        {
            "task_id": "t-ap-long",
            "seq": 7,
            "title": "超长命令截断保护",
            "status": "waiting_approval",
            "pending_approval": {"approval_id": "ap-long", "command": long_cmd, "reason": "cleanup", "gate_version": 3},
        },
        mode="interactive",
        now=now,
    )
    assert_valid_card_json_2_0(card_long)
    vals_long = [b["behaviors"][0]["value"] for b in _extract_buttons(card_long)]
    assert not any(v.get("choice") == "once" for v in vals_long)
    assert any(v.get("choice") == "deny" for v in vals_long)
    assert any(v.get("action") == "cancel" for v in vals_long)
    assert "命令过长已截断" in serialize_card_json(card_long)

    # 4) Invalid gate_version or missing approval_id suppresses approve/deny buttons
    for bad_pa in (
        {"approval_id": "", "command": "ls", "gate_version": 1},
        {"approval_id": "ap-1", "command": "ls", "gate_version": 0},
        {"approval_id": "ap-1", "command": "ls", "gate_version": True},
        {"approval_id": "ap-1", "command": "ls", "gate_version": "1"},
    ):
        c_bad = render_task_card(
            {"task_id": "t-bad-g", "seq": 8, "title": "非法版本", "status": "waiting_approval", "pending_approval": bad_pa},
            mode="interactive",
            now=now,
        )
        assert_valid_card_json_2_0(c_bad)
        acts = [b["behaviors"][0]["value"]["action"] for b in _extract_buttons(c_bad)]
        assert acts == ["cancel"]


def test_question_card_option_wrapping_overflow_and_default_fallback() -> None:
    now = 1_750_000_700.0
    # 1) 4 wide Chinese options wrap into 2 rows of 2 buttons inside the right column
    card_4 = render_task_card(
        {
            "task_id": "t-q-4",
            "seq": 10,
            "title": "多选项换行布局",
            "status": "waiting_answer",
            "pending_question": {
                "question_id": "q-4",
                "question": "请选择本轮回归验证的目标发布通道",
                "options": ["仅本地预发布环境", "灰度测试集群通道", "全量生产集群通道", "跳过发布仅留报告"],
                "default": "仅本地预发布环境",
                "gate_version": 1,
            },
        },
        mode="interactive",
        now=now,
    )
    assert_valid_card_json_2_0(card_4)
    right_col_els = card_4["body"]["elements"][0]["columns"][1]["elements"]
    btn_rows = [e for e in right_col_els if e.get("tag") == "column_set"]
    # 2 option rows (2 buttons each) + 1 control row (pause + cancel) = 3 button rows
    assert len(btn_rows) == 3
    assert len(btn_rows[0]["columns"]) == 2
    assert len(btn_rows[1]["columns"]) == 2
    assert len(btn_rows[2]["columns"]) == 2

    # 2) 6 options -> 4 buttons + text listing all options so choices 5-6 remain visible
    card_6 = render_task_card(
        {
            "task_id": "t-q-6",
            "seq": 11,
            "title": "超四选项展示",
            "status": "waiting_answer",
            "pending_question": {
                "question_id": "q-6",
                "question": "第一行长问题说明\n第二行详细补充上下文",
                "options": ["选项一", "选项二", "选项三", "选项四", "选项五", "选项六"],
                "gate_version": 2,
            },
        },
        mode="interactive",
        now=now,
    )
    assert_valid_card_json_2_0(card_6)
    ans_btns = [b for b in _extract_buttons(card_6) if b["behaviors"][0]["value"]["action"] == "answer"]
    assert len(ans_btns) == 4
    raw6 = serialize_card_json(card_6)
    assert "候选项" in raw6 and "选项五" in raw6 and "选项六" in raw6

    # 3) No options + default -> "采用默认值" primary_filled button
    card_def = render_task_card(
        {
            "task_id": "t-q-def",
            "seq": 12,
            "title": "默认回复快捷按钮",
            "status": "waiting_answer",
            "pending_question": {
                "question_id": "q-def",
                "question": "请输入自定义标签",
                "default": "v0.2.2-rc1",
                "options": [],
                "gate_version": 1,
            },
        },
        mode="interactive",
        now=now,
    )
    assert_valid_card_json_2_0(card_def)
    ans_def = [b for b in _extract_buttons(card_def) if b["behaviors"][0]["value"]["action"] == "answer"]
    assert len(ans_def) == 1
    assert ans_def[0]["text"]["content"] == "采用默认值"
    assert ans_def[0]["behaviors"][0]["value"]["answer"] == "v0.2.2-rc1"


def test_secret_redaction_across_all_card_surfaces_including_headers_and_overview() -> None:
    fake_jwt = "Bearer " + "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" + ".payload.sig"
    fake_sk = "sk-" + "proj-1234567890abcdefghij"
    fake_ghp = "ghp_" + "1234567890abcdefghijklmnop"
    fake_aiza = "AIza" + "SyD1234567890abcdefghijklmnopqrstuv"
    secrets = [
        fake_jwt,
        "API_KEY=" + "super_secret_api_value_9988",
        "PASSWORD=" + "my_db_pass_2026",
        fake_sk,
        fake_ghp,
        fake_aiza,
    ]
    for sec in secrets:
        redacted = redact_display_secrets(f"prefix {sec} suffix")
        assert "[REDACTED]" in redacted
        assert "super_secret_api_value_9988" not in redacted
        assert "my_db_pass_2026" not in redacted
        assert "1234567890abcdefghij" not in redacted
        assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in redacted

    now = 1_750_000_800.0
    leak_task = {
        "task_id": "t-sec-1",
        "seq": 3,
        "title": "部署 " + "Bearer " + "topsecret_header_token_12345",
        "status": "completed",
        "executor": "codex",
        "model": "API_KEY=" + "model_secret_9876",
        "started_at": now - 40,
        "finished_at": now - 1,
        "summary": "使用了 " + ("sk-" + "live_secret_token_9876543210") + " 与 " + ("ghp_" + "abcdefghijklmnopqrstuvwx"),
    }
    leak_detail = {
        "files": [{"name": "out_PASSWORD=" + "filepass999.txt", "description": "TOKEN=" + "desc_secret_4455", "deliverable": True}]
    }
    leak_trace = [
        {
            "id": "n1",
            "seq": 1,
            "kind": "tool",
            "tool": "exec",
            "status": "done",
            "title": "curl -H '" + "Authorization: " + "Bearer " + "trace_secret_77889900'",
        }
    ]
    card = render_task_card(leak_task, detail=leak_detail, trace_nodes=leak_trace, now=now)
    assert_valid_card_json_2_0(card)
    raw = serialize_card_json(card)
    for forbidden in (
        "topsecret_header_token_12345",
        "model_secret_9876",
        "sk-live_secret_token_9876543210",
        "ghp_abcdefghijklmnopqrstuvwx",
        "filepass999",
        "desc_secret_4455",
        "trace_secret_77889900",
    ):
        assert forbidden not in raw

    # Tight minimal fallback must ALSO redact secrets
    tiny = render_task_card(leak_task, max_card_bytes=1_024, now=now)
    assert_valid_card_json_2_0(tiny)
    assert "topsecret_header_token_12345" not in serialize_card_json(tiny)

    # Overview card must redact secrets in titles, commands, questions, summaries, errors
    ov = render_overview_card(
        [
            {
                "task_id": "t-ov-1",
                "seq": 1,
                "title": "任务 sk-overview_secret_1234567890",
                "status": "waiting_approval",
                "pending_approval": {"command": "export API_KEY=ov_cmd_secret_8888 && run"},
            },
            {
                "task_id": "t-ov-2",
                "seq": 2,
                "title": "失败任务",
                "status": "failed",
                "error": "auth failed: Bearer ov_err_secret_99999999",
            },
        ],
        now=now,
    )
    assert_valid_card_json_2_0(ov)
    ov_raw = serialize_card_json(ov)
    assert "sk-overview_secret_1234567890" not in ov_raw
    assert "ov_cmd_secret_8888" not in ov_raw
    assert "ov_err_secret_99999999" not in ov_raw


def test_malformed_empty_nan_bool_and_extreme_unicode_inputs() -> None:
    now = 1_750_000_900.0
    # Empty dict
    empty_card = render_task_card({}, mode="interactive", now=now)
    assert_valid_card_json_2_0(empty_card)
    assert _extract_buttons(empty_card) == []  # Empty task_id emits no dead buttons

    # Non-finite floats, booleans in numeric fields, whitespace-only strings
    weird_task = {
        "task_id": "t-weird",
        "seq": True,
        "title": "   \t\n  ",
        "status": "waiting_approval",
        "executor": "   ",
        "started_at": float("nan"),
        "finished_at": float("inf"),
        "eta_minutes": float("inf"),
        "round": True,
        "queue_position": True,
        "progress": {"done": True, "total": True, "current": "   ", "note": "   "},
        "pending_approval": {"approval_id": "ap-1", "command": "   ", "reason": "   ", "gate_version": 1},
    }
    weird_traces = [
        {"id": "n-1", "seq": "not-an-int", "kind": "tool", "tool": "  ", "status": "done", "started_at": float("nan"), "ended_at": 10.0},
        {"id": "n-2", "seq": 2, "cls": "report", "tool": "hidden", "status": "done"},
        {"id": "n-3", "seq": 3, "kind": "dialog", "tool": "hidden2", "status": "done"},
    ]
    c_weird = render_task_card(
        weird_task,
        trace_nodes=weird_traces,
        changes_summary={"edits": True, "failures": False},  # type: ignore[dict-item]
        mode="interactive",
        max_trace_lines=-5,
        now=now,
    )
    assert_valid_card_json_2_0(c_weird)
    raw = serialize_card_json(c_weird)
    assert "hidden" not in raw
    assert "等待开始" in raw

    # format_duration edge cases
    assert format_duration(float("nan")) == "等待开始"
    assert format_duration(float("inf")) == "等待开始"
    assert format_duration(-12.5) == "0 秒"
    assert format_duration(True) == "等待开始"  # type: ignore[arg-type]

    # Overview card with empty list, max_items <= 0, and whitespace-only titles
    ov_empty = render_overview_card([], max_items=0, now=now)
    assert_valid_card_json_2_0(ov_empty)
    assert ov_empty["header"]["template"] == "grey"
    assert "暂无任务" in serialize_card_json(ov_empty)

    ov_weird = render_overview_card(
        [{"task_id": "t-w", "seq": True, "title": "   ", "status": "queued", "queue_position": True, "started_at": float("nan")}],
        max_items=-2,
        now=now,
    )
    assert_valid_card_json_2_0(ov_weird)


def test_overview_priority_ordering_header_rules_and_progressive_budget_sweep() -> None:
    now = 1_750_001_000.0
    mixed_tasks = [
        {"task_id": "t-done-1", "seq": 1, "title": "旧完成任务", "status": "completed", "executor": "codex", "summary": "交付完成", "started_at": now - 300, "finished_at": now - 100},
        {"task_id": "t-fail-2", "seq": 2, "title": "异常失败任务", "status": "failed", "executor": "gemini", "error": "timeout", "started_at": now - 250, "finished_at": now - 200},
        {"task_id": "t-queue-3", "seq": 3, "title": "排队等待任务", "status": "queued", "executor": "claude_code", "queue_position": 2},
        {"task_id": "t-run-4", "seq": 4, "title": "正在运行任务", "status": "running", "executor": "codex", "model": "gpt-6.2-astra", "started_at": now - 85, "progress": {"done": 3, "total": 6, "current": "跑集成测试"}},
        {"task_id": "t-ans-5", "seq": 5, "title": "待回答提问任务", "status": "waiting_answer", "executor": "acp", "started_at": now - 40, "pending_question": {"question": "采用方案 A 还是 B？"}},
        {"task_id": "t-app-6", "seq": 6, "title": "待审批命令任务", "status": "waiting_approval", "executor": "codex", "started_at": now - 25, "pending_approval": {"command": "git push origin main", "reason": "远端推送"}},
    ]
    ov = render_overview_card(mixed_tasks, now=now)
    assert_valid_card_json_2_0(ov)
    assert ov["header"]["template"] == "orange"
    assert ov["header"]["text_tag_list"][0]["text"]["content"] == "2 项待处理"

    # Verify strict visual priority order: waiting gates (t-ans-5, t-app-6) -> running (t-run-4) -> queued (t-queue-3) -> terminal (t-done-1, t-fail-2)
    row_blocks = [el for el in ov["body"]["elements"] if el.get("tag") == "column_set"]
    assert len(row_blocks) == 6
    row_titles = [el["columns"][1]["elements"][0]["content"] for el in row_blocks]
    assert "待回答提问任务" in row_titles[0]
    assert "待审批命令任务" in row_titles[1]
    assert "正在运行任务" in row_titles[2]
    assert "排队等待任务" in row_titles[3]
    assert "旧完成任务" in row_titles[4]
    assert "异常失败任务" in row_titles[5]

    # Verify each row's two-tone colors match STATUS_VISUALS
    assert row_blocks[0]["columns"][0]["background_style"] == "yellow-100"
    assert row_blocks[0]["columns"][1]["background_style"] == "yellow-50"
    assert row_blocks[1]["columns"][0]["background_style"] == "orange-100"
    assert row_blocks[1]["columns"][1]["background_style"] == "orange-50"
    assert row_blocks[2]["columns"][0]["background_style"] == "blue-100"
    assert row_blocks[2]["columns"][1]["background_style"] == "blue-50"
    assert row_blocks[3]["columns"][0]["background_style"] == "wathet-100"
    assert row_blocks[3]["columns"][1]["background_style"] == "wathet-50"
    assert row_blocks[4]["columns"][0]["background_style"] == "green-100"
    assert row_blocks[4]["columns"][1]["background_style"] == "green-50"
    assert row_blocks[5]["columns"][0]["background_style"] == "red-100"
    assert row_blocks[5]["columns"][1]["background_style"] == "red-50"

    # Header template precedence: blue (running only), red (failed terminal), green (completed only)
    assert render_overview_card([mixed_tasks[3]], now=now)["header"]["template"] == "blue"
    assert render_overview_card([mixed_tasks[1], mixed_tasks[0]], now=now)["header"]["template"] == "red"
    assert render_overview_card([mixed_tasks[0]], now=now)["header"]["template"] == "green"

    # Omitted counter when tasks exceed max_items
    many_tasks = [
        {"task_id": f"t-many-{i}", "seq": i, "title": f"批处理任务 {i} " + ("很长的中文说明" * 8), "status": "running", "executor": "codex", "started_at": now - i * 10}
        for i in range(1, 16)
    ]
    ov_many = render_overview_card(many_tasks, max_items=10, now=now)
    assert_valid_card_json_2_0(ov_many)
    assert "另有 5 个任务未展示（共 15 个）" in serialize_card_json(ov_many)

    # Budget stress sweep across tight byte caps for BOTH overview and single-task cards
    huge_task = {
        "task_id": "t-stress-1",
        "seq": 88,
        "title": "字节预算极限压测 " + ("长标题" * 30),
        "status": "completed",
        "executor": "claude_code",
        "model": "opus",
        "started_at": now - 500,
        "finished_at": now - 10,
        "summary": "详细交付结论内容。" * 200,
    }
    huge_detail = {"files": [{"name": f"artifact_{i:02d}.pdf", "description": "交付说明" * 15, "deliverable": True} for i in range(15)]}
    huge_traces = [
        {"id": f"tr-{i}", "seq": i, "kind": "tool", "tool": "exec", "status": "done", "title": f"cmd-{i} " + ("参数" * 40)}
        for i in range(1, 25)
    ]
    for cap in (24_576, 8_192, 4_096, 2_048, 1_536, 1_024):
        c_task = render_task_card(huge_task, detail=huge_detail, trace_nodes=huge_traces, max_card_bytes=cap, now=now)
        assert_valid_card_json_2_0(c_task)
        assert card_utf8_bytes(c_task) <= cap

        c_ov = render_overview_card(many_tasks, max_items=10, max_card_bytes=cap, now=now)
        assert_valid_card_json_2_0(c_ov)
        assert card_utf8_bytes(c_ov) <= cap


@pytest.mark.asyncio
async def test_bridge_overview_fingerprint_detects_gate_summary_and_priority_changes() -> None:
    class _MemTransport:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []
            self.patched: list[dict[str, Any]] = []

        async def send_card(self, target: FeishuTarget, card: Mapping[str, Any], *, idempotency_key: str | None = None) -> SendCardResult:
            self.sent.append(json.loads(serialize_card_json(card)))
            return SendCardResult(ok=True, message_id="om_ov_fp", status_code=200, code=0)

        async def patch_card(self, message_id: str, card: Mapping[str, Any]) -> PatchCardResult:
            self.patched.append(json.loads(serialize_card_json(card)))
            return PatchCardResult(ok=True, message_id=message_id, status_code=200, code=0)

    class _NoopApi(DispatchdApiClient):
        async def get_task(self, task_id: str) -> dict[str, Any] | None:
            return None

        async def get_trace(self, task_id: str, *, since_seq: int = 0) -> list[dict[str, Any]]:
            return []

    mono = [100.0]
    tr = _MemTransport()
    cfg = FeishuBridgeConfig(
        dispatchd_url="http://127.0.0.1:8420",
        target=FeishuTarget("ou_owner", "open_id"),
        mode="push",
        card_mode="overview",
        throttle_seconds=0.5,
        heartbeat_seconds=0.0,
    )
    br = FeishuProgressBridge(
        cfg,
        api_client=_NoopApi("http://127.0.0.1:8420"),
        transport=tr,
        clock=lambda: mono[0],
        wall_clock=lambda: 1_750_000_000.0,
    )
    try:
        # Initial snapshot with one waiting_approval command
        await br.handle_sse_event(
            "tasks",
            {
                "items": [
                    {
                        "task_id": "t-1",
                        "seq": 1,
                        "title": "审批任务",
                        "status": "waiting_approval",
                        "pending_approval": {"approval_id": "ap-1", "command": "rm -f a.tmp", "gate_version": 1},
                    }
                ]
            },
        )
        assert len(tr.sent) == 1
        assert "rm -f a.tmp" in serialize_card_json(tr.sent[0])

        # Same status, but new approval command arrives -> fingerprint MUST detect and patch!
        mono[0] = 102.0
        await br.handle_sse_event(
            "tasks",
            {
                "items": [
                    {
                        "task_id": "t-1",
                        "seq": 1,
                        "title": "审批任务",
                        "status": "waiting_approval",
                        "pending_approval": {"approval_id": "ap-2", "command": "rm -f b.tmp", "gate_version": 2},
                    }
                ]
            },
        )
        assert len(tr.patched) == 1
        assert "rm -f b.tmp" in serialize_card_json(tr.patched[-1])

        # Exact duplicate snapshot -> deduplicated (no extra patch)
        mono[0] = 104.0
        await br.handle_sse_event(
            "tasks",
            {
                "items": [
                    {
                        "task_id": "t-1",
                        "seq": 1,
                        "title": "审批任务",
                        "status": "waiting_approval",
                        "pending_approval": {"approval_id": "ap-2", "command": "rm -f b.tmp", "gate_version": 2},
                    }
                ]
            },
        )
        assert len(tr.patched) == 1
        assert br.patches_skipped_dedupe >= 1
    finally:
        await br.aclose()


# ── Codex Independent Review Regression Tests (P0-1..P1-12) ──


@pytest.mark.asyncio
async def test_p0_1_p0_2_upstream_truncation_missing_withheld_and_shell_separator_redaction(tmp_path: Any) -> None:
    import asyncio

    # 1) End-to-end CoreTaskService._wait_for_approval truncating a 512-char command
    svc = CoreTaskService(CoreSettings(data_dir=tmp_path / "p01", server_key="k", max_active=0))
    await svc.start()
    try:
        rec = await svc.dispatch(title="长命令上游截断", brief="test")
        t = svc.tasks[rec["task_id"]]
        t.status = "running"
        long_cmd = "echo start && " + ("x" * 490) + "\nrm -rf /tmp/tail"
        assert len(long_cmd) > 500
        waiter = asyncio.create_task(svc.evaluate_command_approval(t, long_cmd))
        for _ in range(50):
            if t.status == "waiting_approval":
                break
            await asyncio.sleep(0.01)
        snap = svc.snapshot()["items"][0]
        assert snap["pending_approval"]["command_truncated"] is True
        assert snap["pending_approval"]["command_length"] == len(long_cmd)

        card = render_task_card(snap, mode="interactive")
        assert_valid_card_json_2_0(card)
        vals = [b["behaviors"][0]["value"] for b in _extract_buttons(card)]
        assert not any(v.get("choice") == "once" for v in vals)
        assert any(v.get("choice") == "deny" for v in vals)
        assert "命令过长已截断" in serialize_card_json(card)

        await svc.answer_approval(t.task_id, "deny", snap["pending_approval"]["approval_id"], version=1)
        await waiter
    finally:
        await svc.aclose()

    # 2) Legacy server 500-char command without command_truncated flag conservatively hides Approve Once
    legacy_500 = render_task_card(
        {
            "task_id": "t-leg500",
            "seq": 1,
            "title": "旧版500字符",
            "status": "waiting_approval",
            "pending_approval": {"approval_id": "ap-1", "command": "a" * 500, "gate_version": 1},
        },
        mode="interactive",
    )
    assert not any(b["behaviors"][0]["value"].get("choice") == "once" for b in _extract_buttons(legacy_500))

    # Explicit command_truncated=False from upgraded server allows exact 500-char command
    explicit_ok = render_task_card(
        {
            "task_id": "t-ex500",
            "seq": 1,
            "title": "新版精确500字符",
            "status": "waiting_approval",
            "pending_approval": {
                "approval_id": "ap-1",
                "command": "a" * 500,
                "command_truncated": False,
                "command_length": 500,
                "gate_version": 1,
            },
        },
        mode="interactive",
    )
    assert any(b["behaviors"][0]["value"].get("choice") == "once" for b in _extract_buttons(explicit_ok))

    # 3) Missing, whitespace-only, or scrub-withheld command MUST hide Approve Once
    for bad_cmd in (None, "", "   \n  ", "[scrub failed: content withheld]"):
        c_bad = render_task_card(
            {
                "task_id": "t-missing-cmd",
                "seq": 2,
                "title": "缺失命令",
                "status": "waiting_approval",
                "pending_approval": {"approval_id": "ap-2", "command": bad_cmd, "gate_version": 1},
            },
            mode="interactive",
        )
        assert_valid_card_json_2_0(c_bad)
        vals = [b["behaviors"][0]["value"] for b in _extract_buttons(c_bad)]
        assert not any(v.get("choice") == "once" for v in vals)
        assert any(v.get("choice") == "deny" for v in vals)
        assert "已禁用快捷放行" in serialize_card_json(c_bad)

    # 4) Secret redaction stops at shell command separators (`;`, `|`, `&`) preserving command structure
    sep_card = render_task_card(
        {
            "task_id": "t-sep",
            "seq": 3,
            "title": "分隔符保真",
            "status": "waiting_approval",
            "pending_approval": {
                "approval_id": "ap-3",
                "command": "TOKEN=abcd;echo SECOND|cat",
                "gate_version": 1,
            },
        },
        mode="interactive",
    )
    raw_sep = serialize_card_json(sep_card)
    assert "TOKEN=[REDACTED];echo SECOND|cat" in raw_sep
    assert "abcd" not in raw_sep
    assert any(b["behaviors"][0]["value"].get("choice") == "once" for b in _extract_buttons(sep_card))


def test_p0_3_p1_1_secret_callback_suppression_and_cjk_quoted_key_redaction() -> None:
    # P1-1: Chinese-adjacent, quoted-with-spaces, and DISPATCHD_SERVER_KEY patterns
    cases = [
        ("导出TOKEN=abcde", "abcde"),
        ('API_KEY="sample value"', "sample value"),
        ("API_KEY='other value'", "other value"),
        ("中文" + ("ghp_" + "a" * 30) + "中文", "ghp_" + "a" * 30),
        ("DISPATCHD_SERVER_KEY=samplekey12345", "samplekey12345"),
    ]
    for raw_text, leaked in cases:
        out = redact_display_secrets(raw_text)
        assert "[REDACTED]" in out, f"Expected redaction for {raw_text!r}, got {out!r}"
        assert leaked not in out

    # P0-3: Question options and default containing secrets must NOT leak into button callback values
    q_card = render_task_card(
        {
            "task_id": "t-q-sec",
            "seq": 4,
            "title": "敏感选项防泄露",
            "status": "waiting_answer",
            "pending_question": {
                "question_id": "q-sec",
                "question": "请选择凭据配置",
                "options": ["TOKEN=secret_opt_9999", "使用只读模式"],
                "default": "API_KEY=secret_def_8888",
                "gate_version": 1,
            },
        },
        mode="interactive",
    )
    assert_valid_card_json_2_0(q_card)
    raw = serialize_card_json(q_card)
    assert "secret_opt_9999" not in raw
    assert "secret_def_8888" not in raw
    ans_btns = [b for b in _extract_buttons(q_card) if b["behaviors"][0]["value"]["action"] == "answer"]
    assert len(ans_btns) == 1
    assert ans_btns[0]["behaviors"][0]["value"]["answer"] == "使用只读模式"

    # Default-only secret question hides "采用默认值" button
    q_def_sec = render_task_card(
        {
            "task_id": "t-q-defsec",
            "seq": 5,
            "title": "敏感默认值",
            "status": "waiting_answer",
            "pending_question": {
                "question_id": "q-ds",
                "question": "是否使用默认令牌",
                "options": [],
                "default": "Bearer my_secret_default_token_12345",
                "gate_version": 1,
            },
        },
        mode="interactive",
    )
    assert_valid_card_json_2_0(q_def_sec)
    assert "my_secret_default_token_12345" not in serialize_card_json(q_def_sec)
    assert [b for b in _extract_buttons(q_def_sec) if b["behaviors"][0]["value"]["action"] == "answer"] == []


def test_p1_2_p1_3_p1_4_p1_5_p1_11_p1_12_overview_fidelity_options_deliverables_escaping_budget_queue() -> None:
    now = 1_750_002_000.0
    # P1-2: Overview card does not rewrite multi-line / backtick approval commands into fake single-line commands
    ov_cmd = render_overview_card(
        [
            {
                "task_id": "t-ov-ml",
                "seq": 3,
                "title": "多行命令总览",
                "status": "waiting_approval",
                "pending_approval": {"command": "echo `date`\nrm -rf /tmp/x"},
            }
        ],
        now=now,
    )
    assert_valid_card_json_2_0(ov_cmd)
    ov_raw = serialize_card_json(ov_cmd)
    assert "echo 'date' rm -rf" not in ov_raw
    assert "命令摘要（请核对完整命令）" in ov_raw

    # P1-3: Colliding long options (>24 chars sharing same prefix) get disambiguated labels AND full numbered text
    opt_a = "部署到华南生产集群并且开启全链路自动化灰度放量通道_A"
    opt_b = "部署到华南生产集群并且开启全链路自动化灰度放量通道_B"
    c_collide = render_task_card(
        {
            "task_id": "t-collide",
            "seq": 4,
            "title": "长选项区分",
            "status": "waiting_answer",
            "pending_question": {
                "question_id": "q-c",
                "question": "选择方案",
                "options": [opt_a, opt_b],
                "gate_version": 1,
            },
        },
        mode="interactive",
        now=now,
    )
    assert_valid_card_json_2_0(c_collide)
    ans_labels = [b["text"]["content"] for b in _extract_buttons(c_collide) if b["behaviors"][0]["value"]["action"] == "answer"]
    assert len(set(ans_labels)) == 2
    assert ans_labels[0].startswith("1. ") and ans_labels[1].startswith("2. ")
    raw_col = serialize_card_json(c_collide)
    assert "_A" in raw_col and "_B" in raw_col

    c_seven = render_task_card(
        {
            "task_id": "t-seven",
            "seq": 5,
            "title": "七选项提示",
            "status": "waiting_answer",
            "pending_question": {
                "question_id": "",
                "question": "七选一",
                "options": ["A", "B", "C", "D", "E", "F", "G"],
                "gate_version": 1,
            },
        },
        mode="interactive",
        now=now,
    )
    raw_7 = serialize_card_json(c_seven)
    assert "全部候选项" not in raw_7
    assert "候选项（共 7 项）" in raw_7
    assert "其余 1 项" in raw_7

    # P1-4: All deliverable=False files must stay completely hidden
    c_no_deliv = render_task_card(
        {"task_id": "t-nodeliv", "seq": 6, "title": "仅含内部日志任务", "status": "completed", "summary": "done"},
        detail={"files": [{"name": "internal.log", "description": "internal notes", "deliverable": False}]},
        now=now,
    )
    assert_valid_card_json_2_0(c_no_deliv)
    raw_nd = serialize_card_json(c_no_deliv)
    assert "internal.log" not in raw_nd
    assert "internal notes" not in raw_nd
    assert "交付文件" not in json.dumps(c_no_deliv["body"], ensure_ascii=False)
    assert len(c_no_deliv["body"]["elements"]) == 2  # Primary block + footer only

    # P1-5: Malicious seq and unknown status Markdown injection closed (including 1KB fallback)
    c_inj_seq = render_task_card(
        {"task_id": "t-inj", "seq": "<at id=all></at>", "title": "注入测试", "status": "waiting_approval", "pending_approval": {"command": "ls"}},
        mode="push",
        now=now,
    )
    assert_valid_card_json_2_0(c_inj_seq)
    assert "<at id=all>" not in serialize_card_json(c_inj_seq)

    c_inj_st = render_task_card({"task_id": "t-st", "seq": 1, "title": "状态注入", "status": "**x**"}, now=now)
    assert_valid_card_json_2_0(c_inj_st)
    assert "状态待确认" in serialize_card_json(c_inj_st)

    c_inj_fb = render_task_card(
        {"task_id": "t-fb", "seq": 1, "title": "超长" * 200, "status": "<at id=all>", "summary": "长" * 500},
        max_card_bytes=1_024,
        now=now,
    )
    assert_valid_card_json_2_0(c_inj_fb)
    assert "<at id=all>" not in serialize_card_json(c_inj_fb)

    # P1-11: Sub-minimum max_card_bytes raises explicit ValueError instead of silent overflow
    with pytest.raises(ValueError, match="max_card_bytes"):
        render_task_card({"task_id": "t-1", "status": "running"}, max_card_bytes=64)
    with pytest.raises(ValueError, match="max_card_bytes"):
        render_overview_card([], max_card_bytes=128)

    # P1-12: Queued task with prior progress still preserves queue position in left column
    c_q = render_task_card(
        {
            "task_id": "t-q-oldprog",
            "seq": 7,
            "title": "恢复排队",
            "status": "queued",
            "queue_position": 7,
            "progress": {"done": 1, "total": 3, "current": "上一轮步骤"},
        },
        now=now,
    )
    assert_valid_card_json_2_0(c_q)
    left_md = c_q["body"]["elements"][0]["columns"][0]["elements"][0]["content"]
    right_md = c_q["body"]["elements"][0]["columns"][1]["elements"][0]["content"]
    assert "队列 #7" in left_md
    assert "已有进展" in right_md and "上一轮步骤" in right_md

    # Class 2 polishes: interrupted wording + tiny positive ETA
    c_int = render_task_card({"task_id": "t-int", "seq": 8, "title": "中断", "status": "interrupted"}, now=now)
    assert "已已中断" not in serialize_card_json(c_int)
    assert "任务执行中断" in serialize_card_json(c_int)

    c_tiny_eta = render_task_card({"task_id": "t-eta", "seq": 9, "title": "短ETA", "status": "running", "eta_minutes": 0.25}, now=now)
    assert "不足 1 分" in serialize_card_json(c_tiny_eta)


def test_p1_9_extreme_malformed_inputs_never_raise() -> None:
    # inf seq, options=True, options="XYZ", now=nan, eta=10**400, lone surrogate
    c = render_task_card(
        {
            "task_id": "t-fuzz",
            "seq": float("inf"),
            "title": "孤立代理\ud800测试",
            "status": "waiting_answer",
            "eta_minutes": 10**400,
            "pending_question": {"question_id": "q1", "question": "问\ud83d题", "options": "XYZ", "gate_version": 1},
        },
        trace_nodes=[{"id": "n1", "seq": float("inf"), "tool": "exec", "status": "done", "title": "ok"}],
        mode="interactive",
        now=float("nan"),
    )
    assert_valid_card_json_2_0(c)
    assert _extract_buttons(c) == [b for b in _extract_buttons(c) if b["behaviors"][0]["value"]["action"] != "answer"]

    c_bool_opts = render_task_card(
        {
            "task_id": "t-bopt",
            "status": "waiting_answer",
            "pending_question": {"question_id": "q2", "question": "布尔选项", "options": True, "gate_version": 1},
        },
        mode="interactive",
        now=float("inf"),
    )
    assert_valid_card_json_2_0(c_bool_opts)

    ov_inf = render_overview_card(
        [{"task_id": "t-1", "seq": float("inf"), "title": "代理\ud800", "status": "running"}],
        now=float("nan"),
    )
    assert_valid_card_json_2_0(ov_inf)


@pytest.mark.asyncio
async def test_p1_6_p1_7_p1_8_p1_10_bridge_fingerprints_live_question_overview_and_heartbeat_race(tmp_path: Any) -> None:
    import asyncio

    # 1) P1-8: Real CoreTaskService.ask_user() projects pending_question into summary & overview card
    svc = CoreTaskService(CoreSettings(data_dir=tmp_path / "p18", server_key="k", max_active=0))
    await svc.start()
    try:
        rec = await svc.dispatch(title="总览提问联动", brief="ask")
        t = svc.tasks[rec["task_id"]]
        t.status = "running"
        await svc.ask_user(t.task_id, question="是否启用夜间归档？", default="启用", options=["启用", "关闭"])
        snap_items = svc.snapshot()["items"]
        assert snap_items[0]["pending_question"]["question"] == "是否启用夜间归档？"
        ov_q = render_overview_card(snap_items)
        assert_valid_card_json_2_0(ov_q)
        assert "是否启用夜间归档？" in serialize_card_json(ov_q)
    finally:
        await svc.aclose()

    # 2) P1-7: Single-task fingerprint detects started_at, detail.steps, and 17th deliverable after 16 non-deliverables
    st = TaskCardState("t-fp", {"task_id": "t-fp", "seq": 1, "status": "completed"})
    fp0 = FeishuProgressBridge._fingerprint(st)
    st.summary["started_at"] = 1_750_000_000.0
    fp1 = FeishuProgressBridge._fingerprint(st)
    assert fp1 != fp0
    st.detail = {"steps": [{"name": "step1", "status": "done"}], "files": [{"name": f"f{i}", "deliverable": False} for i in range(16)]}
    fp2 = FeishuProgressBridge._fingerprint(st)
    assert fp2 != fp1
    st.detail["files"].append({"name": "final.pdf", "deliverable": True})
    fp3 = FeishuProgressBridge._fingerprint(st)
    assert fp3 != fp2

    # 3) P1-6 & P1-10: Overview fingerprint detects 21st removal + finished_at update; heartbeat tick consumes concurrent terminal transition
    class _RaceTransport:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []
            self.patched: list[dict[str, Any]] = []
            self.block_next_patch = False
            self.patch_entered = asyncio.Event()
            self.release_patch = asyncio.Event()

        async def send_card(self, target: FeishuTarget, card: Mapping[str, Any], *, idempotency_key: str | None = None) -> SendCardResult:
            self.sent.append(json.loads(serialize_card_json(card)))
            return SendCardResult(ok=True, message_id="om_race", status_code=200, code=0)

        async def patch_card(self, message_id: str, card: Mapping[str, Any]) -> PatchCardResult:
            if self.block_next_patch:
                self.block_next_patch = False
                self.patch_entered.set()
                await self.release_patch.wait()
            self.patched.append(json.loads(serialize_card_json(card)))
            return PatchCardResult(ok=True, message_id=message_id, status_code=200, code=0)

    class _NoopApi(DispatchdApiClient):
        async def get_task(self, task_id: str) -> dict[str, Any] | None:
            return None

        async def get_trace(self, task_id: str, *, since_seq: int = 0) -> list[dict[str, Any]]:
            return []

    mono = [100.0]
    wall = [1_750_000_000.0]
    tr = _RaceTransport()
    cfg = FeishuBridgeConfig(
        dispatchd_url="http://127.0.0.1:8420",
        target=FeishuTarget("ou_owner", "open_id"),
        mode="push",
        card_mode="overview",
        throttle_seconds=0.5,
        heartbeat_seconds=0.0,
    )
    br = FeishuProgressBridge(
        cfg,
        api_client=_NoopApi("http://127.0.0.1:8420"),
        transport=tr,
        clock=lambda: mono[0],
        wall_clock=lambda: wall[0],
    )
    try:
        # P1-6: 21 completed items -> remove 21st & change finished_at of 1st -> MUST patch
        items21 = [
            {"task_id": f"t-{i}", "seq": i, "title": f"任务{i}", "status": "completed", "started_at": 1000.0, "finished_at": 1010.0}
            for i in range(1, 22)
        ]
        await br.handle_sse_event("tasks", {"items": items21})
        assert len(tr.sent) == 1
        mono[0] += 3.0
        items20 = [dict(x) for x in items21[:20]]
        items20[0]["finished_at"] = 1080.0
        await br.handle_sse_event("tasks", {"items": items20})
        assert len(tr.patched) == 1
        assert "近期结束 20" in tr.patched[-1]["header"]["subtitle"]["content"]

        # P1-10: Heartbeat tick in flight while task transitions running -> completed MUST flush final completed state
        mono[0] += 3.0
        await br.handle_sse_event("tasks", {"items": [{"task_id": "t-live", "seq": 99, "title": "心跳竞态", "status": "running", "started_at": wall[0]}]})
        wall[0] += 15.0
        tr.block_next_patch = True
        hb_task = asyncio.create_task(br._flush_overview(allow_elapsed_tick=True))
        await asyncio.wait_for(tr.patch_entered.wait(), timeout=2.0)
        await br.handle_sse_event("tasks", {"items": [{"task_id": "t-live", "seq": 99, "title": "心跳竞态", "status": "completed", "started_at": wall[0] - 15.0, "finished_at": wall[0]}]})
        tr.release_patch.set()
        await asyncio.wait_for(hb_task, timeout=2.0)
        assert "近期结束 1" in tr.patched[-1]["header"]["subtitle"]["content"]
        assert "进行中 0" in tr.patched[-1]["header"]["subtitle"]["content"]
    finally:
        await br.aclose()

    # P1-9: Malformed SSE trace seq="not-an-int" must NOT crash handle_sse_event
    tr2 = _RaceTransport()
    br2 = FeishuProgressBridge(
        FeishuBridgeConfig(dispatchd_url="http://127.0.0.1:8420", target=FeishuTarget("ou_owner", "open_id"), mode="push", heartbeat_seconds=0.0),
        api_client=_NoopApi("http://127.0.0.1:8420"),
        transport=tr2,
    )
    try:
        await br2.handle_sse_event("tasks", {"items": [{"task_id": "t-badseq", "seq": 1, "title": "异常轨迹", "status": "running"}]})
        await br2.handle_sse_event("task.trace", {"task_id": "t-badseq", "nodes": [{"id": "n1", "seq": "not-an-int", "tool": "exec", "status": "done"}]})
        assert "n1" in br2._states["t-badseq"].trace_nodes
    finally:
        await br2.aclose()

