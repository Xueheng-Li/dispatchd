"""Feishu Card JSON 2.0 renderer for live task progress and overview boards.

Pure deterministic rendering with strict UTF-8 byte-budget enforcement
(well under Feishu's 30 KB interactive card limit), faithful approval-command
presentation, Markdown/tag escaping, lightweight secret redaction, and zero I/O.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import time
from collections.abc import Mapping, Sequence
from typing import Any

from .config import BridgeMode
from .constants import (
    BRAND_NAME,
    DEFAULT_MAX_CARD_BYTES,
    DEFAULT_MAX_OVERVIEW_ITEMS,
    DEFAULT_RECENT_TRACE_LINES,
    STATUS_META,
    TERMINAL_STATUSES,
)

_HIDDEN_TRACE_CLASSES: frozenset[str] = frozenset({"report", "todo"})
_TRACE_STATUS_LABELS: dict[str, str] = {
    "running": "执行中",
    "done": "完成",
    "failed": "失败",
    "denied": "拒绝",
    "interrupted": "中断",
    "pending": "待执行",
    "skipped": "已跳过",
}
_MD_SPECIAL_RE = re.compile(r"([\\`*_\[\]()~>#+=|{}])")
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/-]{8,}"), r"\1[REDACTED]"),
    (
        re.compile(r"(?i)\b([A-Z0-9_]*(?:SECRET|TOKEN|API_KEY|PASSWORD|PASSWD)\s*[=:]\s*)(['\"]?)[^\s'\"]{4,}\2"),
        r"\1[REDACTED]",
    ),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), "[REDACTED]"),
)


def redact_display_secrets(text: str) -> str:
    """Mask obvious credential/token patterns before publishing outbound card text."""
    out = str(text or "")
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _clip(text: Any, limit: int) -> str:
    s = str(text or "").strip()
    if limit <= 0 or not s:
        return ""
    if len(s) <= limit:
        return s
    if limit <= 3:
        return s[:limit]
    return s[: limit - 3] + "..."


def _escape_md(text: Any, limit: int = 0) -> str:
    s = redact_display_secrets(str(text or ""))
    if limit > 0:
        s = _clip(s, limit)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = s.replace("<", "&lt;").replace(">", "&gt;")
    return _MD_SPECIAL_RE.sub(r"\\\1", s)


def _inline_code(text: Any, limit: int = 0) -> str:
    s = redact_display_secrets(re.sub(r"\s+", " ", str(text or "")).strip())
    if limit > 0:
        s = _clip(s, limit)
    return s.replace("`", "'").replace("<", "&lt;").replace(">", "&gt;")


def _literal_command_block(command: str, *, max_chars: int) -> tuple[str, bool]:
    """Render a command preserving newlines faithfully; return ``(markdown_block, was_truncated)``."""
    raw = redact_display_secrets(str(command or "").replace("\r\n", "\n").replace("\r", "\n")).strip()
    truncated = len(raw) > max_chars
    shown = _clip(raw, max_chars) if truncated else raw
    # Escape Feishu tags and prevent triple-backtick fence breakout without mutating single backticks
    safe = shown.replace("<", "&lt;").replace(">", "&gt;")
    fence = "```"
    while fence in safe:
        fence += "`"
    return f"{fence}text\n{safe}\n{fence}", truncated


def format_duration(seconds: float | None) -> str:
    """Format elapsed seconds into concise Chinese duration text with explicit units."""
    if seconds is None:
        return "等待开始"
    secs = max(0, int(seconds))
    if secs < 60:
        return f"{secs} 秒"
    minutes, rem_s = divmod(secs, 60)
    if minutes < 60:
        return f"{minutes} 分 {rem_s:02d} 秒"
    hours, rem_m = divmod(minutes, 60)
    return f"{hours} 小时 {rem_m:02d} 分"


def _compute_elapsed(task: Mapping[str, Any], *, now: float) -> float | None:
    started = task.get("started_at")
    if not isinstance(started, (int, float)) or isinstance(started, bool):
        return None
    status = str(task.get("status") or "")
    finished = task.get("finished_at")
    if status in TERMINAL_STATUSES and isinstance(finished, (int, float)) and not isinstance(finished, bool):
        return max(0.0, float(finished) - float(started))
    return max(0.0, float(now) - float(started))


def _status_label_and_color(status: str) -> tuple[str, str]:
    return STATUS_META.get(status, (_clip(status or "未知状态", 24), "grey"))


def _extract_pending_question(task: Mapping[str, Any], detail: Mapping[str, Any] | None) -> dict[str, Any] | None:
    pq = task.get("pending_question")
    if isinstance(pq, Mapping) and pq.get("question"):
        return dict(pq)
    if isinstance(detail, Mapping):
        dq = detail.get("pending_question")
        if isinstance(dq, Mapping) and dq.get("question"):
            return dict(dq)
        qs = detail.get("questions")
        if isinstance(qs, list):
            for item in reversed(qs):
                if isinstance(item, Mapping) and item.get("status") == "pending":
                    return dict(item)
    return None


def _extract_pending_approval(task: Mapping[str, Any], detail: Mapping[str, Any] | None) -> dict[str, Any] | None:
    pa = task.get("pending_approval")
    if isinstance(pa, Mapping) and (pa.get("approval_id") or pa.get("command")):
        return dict(pa)
    if isinstance(detail, Mapping):
        da = detail.get("pending_approval")
        if isinstance(da, Mapping) and (da.get("approval_id") or da.get("command")):
            return dict(da)
    return None


def _format_trace_line(node: Mapping[str, Any], *, max_chars: int) -> str:
    st = str(node.get("status") or "running")
    st_label = _escape_md(_TRACE_STATUS_LABELS.get(st, st), 16)
    raw_tool = str(node.get("tool") or node.get("cls") or node.get("kind") or "step").strip()
    tool = _escape_md(raw_tool, 32)
    title = str(node.get("title") or "").strip()
    args = str(node.get("args") or "").strip()
    body = title or args
    dur_part = ""
    s_at = node.get("started_at")
    e_at = node.get("ended_at")
    if (
        isinstance(s_at, (int, float))
        and isinstance(e_at, (int, float))
        and not isinstance(s_at, bool)
        and not isinstance(e_at, bool)
        and e_at >= s_at
    ):
        dur_part = f" ({e_at - s_at:.1f}s)"
    head = f"[{st_label}] {tool}"
    if body:
        budget = max(16, max_chars - len(head) - len(dur_part) - 2)
        return f"- {head}: `{_inline_code(body, budget)}`{dur_part}"
    return f"- {head}{dur_part}"


def _format_step_line(step: Mapping[str, Any], *, max_chars: int) -> str:
    st = str(step.get("status") or "running")
    st_label = _escape_md(_TRACE_STATUS_LABELS.get(st, st), 16)
    name = str(step.get("name") or step.get("kind") or "step").strip()
    detail = str(step.get("detail") or "").strip()
    dur = step.get("duration")
    dur_part = f" ({dur}s)" if isinstance(dur, (int, float)) and not isinstance(dur, bool) else ""
    head = f"[{st_label}] {_escape_md(name, 48)}"
    if detail:
        budget = max(16, max_chars - len(head) - len(dur_part) - 2)
        return f"- {head}: `{_inline_code(detail, budget)}`{dur_part}"
    return f"- {head}{dur_part}"


def _collect_trajectory_lines(
    task: Mapping[str, Any],
    detail: Mapping[str, Any] | None,
    trace_nodes: Sequence[Mapping[str, Any]],
    *,
    max_lines: int,
    max_line_chars: int,
) -> tuple[list[str], int]:
    """Return formatted recent trajectory lines and total visible node count."""
    visible = [
        n
        for n in trace_nodes
        if isinstance(n, Mapping)
        and str(n.get("cls") or "") not in _HIDDEN_TRACE_CLASSES
        and str(n.get("kind") or "") != "dialog"
    ]
    if visible:
        ordered = sorted(visible, key=lambda n: int(n.get("seq") or 0))
        if max_lines <= 0:
            return [], len(ordered)
        recent = ordered[-max_lines:]
        lines = [_format_trace_line(n, max_chars=max_line_chars) for n in recent]
        return lines, len(ordered)

    steps_raw = detail.get("steps") if isinstance(detail, Mapping) else None
    flat_steps: list[Mapping[str, Any]] = []
    if isinstance(steps_raw, list):
        for s in steps_raw:
            if not isinstance(s, Mapping):
                continue
            flat_steps.append(s)
            children = s.get("children")
            if isinstance(children, list):
                for ch in children:
                    if isinstance(ch, Mapping):
                        flat_steps.append(ch)
    if flat_steps:
        if max_lines <= 0:
            return [], len(flat_steps)
        recent_steps = flat_steps[-max_lines:]
        lines = [_format_step_line(s, max_chars=max_line_chars) for s in recent_steps]
        return lines, len(flat_steps)

    return [], 0


def _button(label: str, *, btn_type: str, value: dict[str, Any]) -> dict[str, Any]:
    return {
        "tag": "column",
        "width": "auto",
        "elements": [
            {
                "tag": "button",
                "type": btn_type,
                "size": "small",
                "text": {"tag": "plain_text", "content": label},
                "behaviors": [{"type": "callback", "value": value}],
            }
        ],
    }


def _button_row(columns: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "small",
        "columns": columns,
    }


def _build_interactive_controls(
    *,
    task_id: str,
    status: str,
    pending_approval: Mapping[str, Any] | None,
    pending_question: Mapping[str, Any] | None,
    command_truncated: bool = False,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if status == "waiting_approval":
        cols: list[dict[str, Any]] = []
        aid = str((pending_approval or {}).get("approval_id") or "").strip()
        raw_ver = (pending_approval or {}).get("gate_version")
        if aid and isinstance(raw_ver, int) and not isinstance(raw_ver, bool) and raw_ver >= 1:
            base = {"action": "approve", "task_id": task_id, "approval_id": aid, "gate_version": raw_ver}
            if not command_truncated:
                cols.append(_button("允许一次", btn_type="primary", value={**base, "choice": "once"}))
            cols.append(_button("拒绝", btn_type="danger", value={**base, "choice": "deny"}))
        cols.append(_button("取消任务", btn_type="default", value={"action": "cancel", "task_id": task_id}))
        rows.append(_button_row(cols))
        return rows

    if status == "waiting_answer":
        qid = str((pending_question or {}).get("question_id") or "").strip()
        raw_ver = (pending_question or {}).get("gate_version")
        if qid and isinstance(raw_ver, int) and not isinstance(raw_ver, bool) and raw_ver >= 1:
            opts = [str(o).strip() for o in ((pending_question or {}).get("options") or []) if str(o).strip()]
            q_cols: list[dict[str, Any]] = []
            if opts:
                for opt in opts[:4]:
                    q_cols.append(
                        _button(
                            _clip(opt, 24),
                            btn_type="primary" if not q_cols else "default",
                            value={
                                "action": "answer",
                                "task_id": task_id,
                                "question_id": qid,
                                "gate_version": raw_ver,
                                "answer": opt,
                            },
                        )
                    )
            else:
                default_ans = str((pending_question or {}).get("default") or "").strip()
                if default_ans:
                    q_cols.append(
                        _button(
                            "采用默认值",
                            btn_type="primary",
                            value={
                                "action": "answer",
                                "task_id": task_id,
                                "question_id": qid,
                                "gate_version": raw_ver,
                                "answer": default_ans,
                            },
                        )
                    )
            if q_cols:
                rows.append(_button_row(q_cols))
        rows.append(
            _button_row([
                _button("暂停任务", btn_type="default", value={"action": "pause", "task_id": task_id}),
                _button("取消任务", btn_type="danger", value={"action": "cancel", "task_id": task_id}),
            ])
        )
        return rows

    if status in ("running", "queued"):
        rows.append(
            _button_row([
                _button("暂停任务", btn_type="default", value={"action": "pause", "task_id": task_id}),
                _button("取消任务", btn_type="danger", value={"action": "cancel", "task_id": task_id}),
            ])
        )
        return rows

    if status == "paused":
        rows.append(
            _button_row([
                _button("恢复任务", btn_type="primary", value={"action": "resume", "task_id": task_id}),
                _button("取消任务", btn_type="danger", value={"action": "cancel", "task_id": task_id}),
            ])
        )
        return rows

    if status == "waiting_deps":
        rows.append(
            _button_row([
                _button("取消任务", btn_type="danger", value={"action": "cancel", "task_id": task_id}),
            ])
        )
        return rows

    return rows


def _render_task_card_once(
    task: Mapping[str, Any],
    *,
    detail: Mapping[str, Any] | None,
    trace_nodes: Sequence[Mapping[str, Any]],
    changes_summary: Mapping[str, Any] | None,
    mode: BridgeMode,
    brand_name: str,
    now: float,
    trace_lines_cap: int,
    line_chars_cap: int,
    summary_chars_cap: int,
    error_chars_cap: int,
    cmd_chars_cap: int,
    files_cap: int,
) -> dict[str, Any]:
    task_id = str(task.get("task_id") or "")
    seq = task.get("seq")
    raw_title = str(task.get("title") or task_id or "未命名任务").strip()
    status = str(task.get("status") or "queued")
    status_label, header_color = _status_label_and_color(status)

    executor = str(task.get("executor") or "default").strip()
    model = str(task.get("model") or "").strip()
    exec_model = f"{executor} / {model}" if model else f"{executor} / 默认模型"

    qpos = task.get("queue_position")
    status_display = f"{status_label}（队列第 {qpos} 位）" if status == "queued" and qpos else status_label
    elapsed_text = format_duration(_compute_elapsed(task, now=now))

    progress = task.get("progress") if isinstance(task.get("progress"), Mapping) else {}
    prog_done = progress.get("done")
    prog_total = progress.get("total")
    prog_current = str(progress.get("current") or "").strip()
    prog_note = str(progress.get("note") or "").strip()

    traj_lines, total_steps = _collect_trajectory_lines(
        task,
        detail,
        trace_nodes,
        max_lines=trace_lines_cap,
        max_line_chars=line_chars_cap,
    )

    if isinstance(prog_total, int) and prog_total > 0 and isinstance(prog_done, int):
        progress_text = f"{prog_done} / {prog_total} 步"
    elif total_steps > 0:
        progress_text = f"已记录 {total_steps} 个步骤"
    elif status in TERMINAL_STATUSES:
        progress_text = "已结束"
    else:
        progress_text = "准备中"

    elements: list[dict[str, Any]] = []

    # 1. Core status block
    meta_lines = [
        f"**状态**：{_escape_md(status_display, 48)} | **已用时长**：{elapsed_text}",
        f"**执行者**：`{_inline_code(exec_model, 64)}` | **进度**：{progress_text}",
    ]
    if prog_current and status not in TERMINAL_STATUSES:
        meta_lines.append(f"**当前步骤**：{_escape_md(prog_current, 140)}")
    if prog_note and status not in TERMINAL_STATUSES:
        meta_lines.append(f"**进展备注**：{_escape_md(prog_note, 160)}")
    elements.append({"tag": "markdown", "content": "\n".join(meta_lines)})

    pending_approval = _extract_pending_approval(task, detail) if status == "waiting_approval" else None
    pending_question = _extract_pending_question(task, detail) if status == "waiting_answer" else None
    command_truncated = False

    # 2. Pending gate highlight block
    if status == "waiting_approval":
        cmd = str((pending_approval or {}).get("command") or "")
        reason = str((pending_approval or {}).get("reason") or "需要人工确认")
        gver = (pending_approval or {}).get("gate_version")
        gate_lines = ["**需要人工审批**"]
        if cmd:
            cmd_block, command_truncated = _literal_command_block(cmd, max_chars=cmd_chars_cap)
            gate_lines.append("**待执行命令**：\n" + cmd_block)
            if command_truncated:
                gate_lines.append("**安全提示**：命令过长已截断，请先通过 CLI 或 Hermes 核对完整命令后再决定是否放行。")
        gate_lines.append(f"**拦截原因**：{_escape_md(reason, 200)}")
        if gver is not None:
            gate_lines.append(f"**审批版本**：`v{gver}`")
        if mode == "push":
            ref_label = f"#{seq}" if seq is not None else task_id
            gate_lines.append(
                f"**操作提示**：请直接向 Hermes 助手回复“允许 {ref_label}”或“拒绝 {ref_label}”完成批复（当前为纯推送模式，不占用飞书长连接）。"
            )
        elements.append({"tag": "hr"})
        elements.append({"tag": "markdown", "content": "\n".join(gate_lines)})
    elif status == "waiting_answer":
        q_text = str((pending_question or {}).get("question") or "执行者正在等待你的回复")
        q_default = str((pending_question or {}).get("default") or "")
        q_opts = [str(o).strip() for o in ((pending_question or {}).get("options") or []) if str(o).strip()]
        q_lines = [
            "**执行者提问**",
            f"**问题**：{_escape_md(q_text, cmd_chars_cap)}",
        ]
        if q_opts:
            q_lines.append(f"**候选项**：{_escape_md(' / '.join(q_opts[:6]), 160)}")
        if q_default:
            q_lines.append(f"**超时默认值**：`{_inline_code(q_default, 100)}`")
        if mode == "push":
            ref_label = f"#{seq}" if seq is not None else task_id
            q_lines.append(
                f"**操作提示**：请直接向 Hermes 助手回复任务 {ref_label} 的答案（当前为纯推送模式，不占用飞书长连接）。"
            )
        elements.append({"tag": "hr"})
        elements.append({"tag": "markdown", "content": "\n".join(q_lines)})

    # 3. Interactive buttons (interactive mode only)
    if mode == "interactive":
        control_rows = _build_interactive_controls(
            task_id=task_id,
            status=status,
            pending_approval=pending_approval,
            pending_question=pending_question,
            command_truncated=command_truncated,
        )
        elements.extend(control_rows)

    # 4. Real-time execution trajectory
    if traj_lines:
        cs = changes_summary if isinstance(changes_summary, Mapping) else {}
        stats_parts: list[str] = []
        edits = cs.get("edits")
        fails = cs.get("failures")
        if isinstance(edits, int) and edits > 0:
            stats_parts.append(f"变更文件 {edits} 个")
        if isinstance(fails, int) and fails > 0:
            stats_parts.append(f"失败调用 {fails} 次")
        heading = "**最近执行轨迹**"
        if stats_parts:
            heading += f"（{' | '.join(stats_parts)}）"
        elements.append({"tag": "hr"})
        elements.append({"tag": "markdown", "content": heading + "\n" + "\n".join(traj_lines)})

    # 5. Terminal summary / deliverables / error
    if status in TERMINAL_STATUSES:
        term_lines: list[str] = []
        summary_text = str(task.get("summary") or (detail or {}).get("summary") or "").strip()
        error_text = str(task.get("error") or (detail or {}).get("error") or "").strip()
        if status == "completed":
            if summary_text:
                term_lines.append(f"**执行结果**：{_escape_md(summary_text, summary_chars_cap)}")
            else:
                term_lines.append("**执行结果**：任务已完成。")
            files = (detail or {}).get("files") if isinstance(detail, Mapping) else None
            if isinstance(files, list) and files:
                deliv = [f for f in files if isinstance(f, Mapping) and f.get("deliverable") is not False]
                shown_list = deliv if deliv else [f for f in files if isinstance(f, Mapping)]
                names = [str(f.get("name") or "").strip() for f in shown_list if str(f.get("name") or "").strip()]
                if files_cap > 0 and names:
                    shown = names[:files_cap]
                    rendered_names = "、".join(f"`{_inline_code(n, 64)}`" for n in shown)
                    suffix = f" 等共 {len(names)} 个" if len(names) > files_cap else ""
                    term_lines.append(f"**交付文件**：{len(names)} 个（{rendered_names}{suffix}）")
                else:
                    term_lines.append(f"**交付文件**：{len(shown_list)} 个")
        elif status in ("failed", "interrupted"):
            if error_text:
                term_lines.append(f"**报错信息**：`{_inline_code(error_text, error_chars_cap)}`")
            if summary_text:
                term_lines.append(f"**阶段摘要**：{_escape_md(summary_text, summary_chars_cap)}")
            if not term_lines:
                term_lines.append(f"**状态说明**：任务已{_escape_md(status_label, 24)}。")
        else:
            term_lines.append(f"**状态说明**：任务已取消（已运行 {elapsed_text}）。")
        elements.append({"tag": "hr"})
        elements.append({"tag": "markdown", "content": "\n".join(term_lines)})

    # 6. Subtle footer
    mode_label = "全交互长连接" if mode == "interactive" else "纯推送进度卡"
    updated_hhmmss = dt.datetime.fromtimestamp(now).strftime("%H:%M:%S")
    footer = (
        f"<font color='grey'>{_escape_md(brand_name, 32)} | {_inline_code(task_id, 48)} | "
        f"{mode_label} | 更新于 {updated_hhmmss}</font>"
    )
    elements.append({"tag": "markdown", "content": footer})

    header_title = f"[#{seq}] {_clip(raw_title, 72)}" if seq is not None else _clip(raw_title, 80)
    header_sub = f"{status_label} | {_clip(exec_model, 48)}"
    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "fill",
        },
        "header": {
            "template": header_color,
            "title": {"tag": "plain_text", "content": header_title},
            "subtitle": {"tag": "plain_text", "content": header_sub},
        },
        "body": {
            "elements": elements,
        },
    }


def serialize_card_json(card: Mapping[str, Any]) -> str:
    """Serialize a Feishu Card JSON 2.0 dictionary deterministically."""
    return json.dumps(card, ensure_ascii=False, separators=(",", ":"))


def card_utf8_bytes(card: Mapping[str, Any]) -> int:
    """Measure the exact serialized UTF-8 byte length of a card payload."""
    return len(serialize_card_json(card).encode("utf-8"))


def _minimal_guaranteed_card(
    *,
    header_color: str,
    title: str,
    body_text: str,
    max_card_bytes: int,
) -> dict[str, Any]:
    """Return a valid Card JSON 2.0 strictly bounded within ``max_card_bytes``."""
    for t_cap, b_cap in ((36, 120), (20, 64), (12, 32), (8, 16)):
        card: dict[str, Any] = {
            "schema": "2.0",
            "config": {"update_multi": True, "width_mode": "fill"},
            "header": {
                "template": header_color,
                "title": {"tag": "plain_text", "content": _clip(title, t_cap)},
            },
            "body": {
                "elements": [
                    {"tag": "markdown", "content": _clip(body_text, b_cap)},
                ]
            },
        }
        if card_utf8_bytes(card) <= max_card_bytes:
            return card
    return {
        "schema": "2.0",
        "config": {"update_multi": True},
        "header": {"template": header_color, "title": {"tag": "plain_text", "content": "Task"}},
        "body": {"elements": [{"tag": "markdown", "content": "Trimmed"}]},
    }


def render_task_card(
    task: Mapping[str, Any],
    *,
    detail: Mapping[str, Any] | None = None,
    trace_nodes: Sequence[Mapping[str, Any]] = (),
    changes_summary: Mapping[str, Any] | None = None,
    mode: BridgeMode = "push",
    brand_name: str = BRAND_NAME,
    now: float | None = None,
    max_trace_lines: int = DEFAULT_RECENT_TRACE_LINES,
    max_card_bytes: int = DEFAULT_MAX_CARD_BYTES,
) -> dict[str, Any]:
    """Render a Feishu Card JSON 2.0 live progress card bounded within ``max_card_bytes``."""
    ts = time.time() if now is None else float(now)
    safe_brand = _clip(brand_name or BRAND_NAME, 32)
    profiles = (
        (max_trace_lines, 120, 600, 500, 520, 6),
        (min(4, max_trace_lines), 80, 360, 300, 520, 4),
        (min(2, max_trace_lines), 56, 200, 180, 260, 2),
        (0, 40, 120, 120, 140, 0),
    )
    for t_cap, l_cap, s_cap, e_cap, c_cap, f_cap in profiles:
        card = _render_task_card_once(
            task,
            detail=detail,
            trace_nodes=trace_nodes,
            changes_summary=changes_summary,
            mode=mode,
            brand_name=safe_brand,
            now=ts,
            trace_lines_cap=t_cap,
            line_chars_cap=l_cap,
            summary_chars_cap=s_cap,
            error_chars_cap=e_cap,
            cmd_chars_cap=c_cap,
            files_cap=f_cap,
        )
        if card_utf8_bytes(card) <= max_card_bytes:
            return card

    task_id = str(task.get("task_id") or "")
    seq = task.get("seq")
    status = str(task.get("status") or "queued")
    status_label, header_color = _status_label_and_color(status)
    title = _clip(str(task.get("title") or task_id), 36)
    header_title = f"[#{seq}] {title}" if seq is not None else title
    return _minimal_guaranteed_card(
        header_color=header_color,
        title=header_title,
        body_text=f"**状态**：{status_label} | `{_inline_code(task_id, 40)}`（内容超长已精简）",
        max_card_bytes=max_card_bytes,
    )


def render_overview_card(
    tasks: Sequence[Mapping[str, Any]],
    *,
    mode: BridgeMode = "push",
    brand_name: str = BRAND_NAME,
    now: float | None = None,
    max_items: int = DEFAULT_MAX_OVERVIEW_ITEMS,
    max_card_bytes: int = DEFAULT_MAX_CARD_BYTES,
) -> dict[str, Any]:
    """Render a compact multi-task overview card strictly bounded within ``max_card_bytes``."""
    ts = time.time() if now is None else float(now)
    safe_brand = _clip(brand_name or BRAND_NAME, 32)
    active = [t for t in tasks if str(t.get("status") or "") not in TERMINAL_STATUSES]
    finished = [t for t in tasks if str(t.get("status") or "") in TERMINAL_STATUSES]
    waiting = [t for t in active if str(t.get("status") or "") in ("waiting_approval", "waiting_answer")]

    if waiting:
        header_color = "orange"
    elif active:
        header_color = "blue"
    elif any(str(t.get("status") or "") in ("failed", "interrupted") for t in finished[:max_items]):
        header_color = "red"
    elif finished:
        header_color = "green"
    else:
        header_color = "grey"

    combined = [*active, *finished][: max(1, max_items)]
    mode_label = "全交互长连接" if mode == "interactive" else "纯推送进度卡"
    updated_hhmmss = dt.datetime.fromtimestamp(ts).strftime("%H:%M:%S")

    def _build(cap_items: int, title_len: int) -> dict[str, Any]:
        lines: list[str] = [
            f"**运行与排队**：{len(active)} 个 | **待处理审批/提问**：{len(waiting)} 个 | **近期结束**：{len(finished)} 个"
        ]
        if not combined:
            lines.append("当前暂无跟踪中的后台任务。")
        else:
            for item in combined[:cap_items]:
                seq = item.get("seq")
                st = str(item.get("status") or "queued")
                st_lbl, _ = _status_label_and_color(st)
                ttl = _escape_md(item.get("title") or item.get("task_id") or "", title_len)
                exe = _inline_code(item.get("executor") or "default", 24)
                elap = format_duration(_compute_elapsed(item, now=ts))
                prog = item.get("progress") if isinstance(item.get("progress"), Mapping) else {}
                cur = str(prog.get("current") or "").strip()
                suffix = f" | {_escape_md(cur, 36)}" if cur and st not in TERMINAL_STATUSES else ""
                prefix = f"#{seq} " if seq is not None else ""
                lines.append(f"- **{prefix}{ttl}** [{_escape_md(st_lbl, 16)}] `{exe}` {elap}{suffix}")
        footer = f"<font color='grey'>{_escape_md(safe_brand, 32)} 总览 | {mode_label} | 更新于 {updated_hhmmss}</font>"
        return {
            "schema": "2.0",
            "config": {"update_multi": True, "width_mode": "fill"},
            "header": {
                "template": header_color,
                "title": {"tag": "plain_text", "content": f"{safe_brand} 后台任务总览"},
                "subtitle": {
                    "tag": "plain_text",
                    "content": f"进行中 {len(active)} | 待响应 {len(waiting)} | 近期结束 {len(finished)}",
                },
            },
            "body": {
                "elements": [
                    {"tag": "markdown", "content": "\n".join(lines)},
                    {"tag": "markdown", "content": footer},
                ]
            },
        }

    for cap_n, t_len in ((max_items, 42), (6, 30), (3, 24), (1, 20)):
        card = _build(cap_n, t_len)
        if card_utf8_bytes(card) <= max_card_bytes:
            return card
    return _minimal_guaranteed_card(
        header_color=header_color,
        title=f"{safe_brand} 总览",
        body_text=f"进行中 {len(active)} | 待响应 {len(waiting)} | 近期结束 {len(finished)}",
        max_card_bytes=max_card_bytes,
    )
