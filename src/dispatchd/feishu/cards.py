"""Feishu Card JSON 2.0 renderer for live task progress and overview boards.

Pure deterministic rendering built around official Card JSON 2.0 two-tone
``column_set`` visual blocks, inline ``<text_tag>`` semantic badges, and
``collapsible_panel`` trajectory disclosures, with strict UTF-8 byte-budget
enforcement (well under Feishu's 30 KB interactive card limit), faithful
approval-command presentation, Markdown/tag escaping, secret redaction, and
zero I/O.
"""

from __future__ import annotations

import datetime as dt
import json
import math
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
    DEFAULT_STATUS_VISUAL,
    MIN_CARD_BYTES,
    STATUS_VISUALS,
    TERMINAL_STATUSES,
    TRACE_STATUS_VISUALS,
    WAITING_GATE_STATUSES,
    StatusVisual,
)

_HIDDEN_TRACE_CLASSES: frozenset[str] = frozenset({"report", "todo"})
_MD_SPECIAL_RE = re.compile(r"([\\`*_\[\]()~>#+=|{}])")
_SECRET_KEY_NAMES = (
    r"SECRET|TOKEN|API_KEY|SERVER_KEY|ACCESS_KEY|PRIVATE_KEY|AUTH_KEY|"
    r"SIGNING_KEY|ENCRYPT_KEY|PASSWORD|PASSWD"
)
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(?<![A-Za-z0-9_])(Bearer[ \t]+)[A-Za-z0-9._~+/-]{8,}"), r"\1[REDACTED]"),
    (
        re.compile(rf'(?i)(?<![A-Za-z0-9_])([A-Za-z0-9_]*(?:{_SECRET_KEY_NAMES})[ \t]*[=:][ \t]*)"[^"\r\n]{{4,}}"'),
        r'\1"[REDACTED]"',
    ),
    (
        re.compile(rf"(?i)(?<![A-Za-z0-9_])([A-Za-z0-9_]*(?:{_SECRET_KEY_NAMES})[ \t]*[=:][ \t]*)'[^'\r\n]{{4,}}'"),
        r"\1'[REDACTED]'",
    ),
    (
        re.compile(
            rf"(?i)(?<![A-Za-z0-9_])([A-Za-z0-9_]*(?:{_SECRET_KEY_NAMES})[ \t]*[=:][ \t]*)"
            r"[^\s'\"`;&|<>()$,\r\n]{4,}"
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(?<![A-Za-z0-9_])(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|"
            r"github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_-]{30,})(?![A-Za-z0-9_])"
        ),
        "[REDACTED]",
    ),
)
_LEGACY_SERVER_CMD_CAP = 500


def _clean_utf8(text: Any) -> str:
    """Convert to string and replace any lone Unicode surrogates safely."""
    s = "" if text is None else str(text)
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return s.encode("utf-8", errors="replace").decode("utf-8")


def redact_display_secrets(text: str) -> str:
    """Mask obvious credential/token patterns before publishing outbound card text."""
    out = _clean_utf8(text)
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _contains_secret(text: str) -> bool:
    clean = _clean_utf8(text)
    return redact_display_secrets(clean) != clean


def _clip(text: Any, limit: int) -> str:
    s = _clean_utf8(text).strip()
    if limit <= 0 or not s:
        return ""
    if len(s) <= limit:
        return s
    if limit <= 3:
        return s[:limit]
    return s[: limit - 3] + "..."


def _escape_plain(text: Any, limit: int = 0) -> str:
    """Redact secrets and collapse whitespace for Feishu ``plain_text`` fields."""
    s = redact_display_secrets(re.sub(r"\s+", " ", _clean_utf8(text)).strip())
    if limit > 0:
        s = _clip(s, limit)
    return s


def _escape_md(text: Any, limit: int = 0) -> str:
    s = redact_display_secrets(_clean_utf8(text))
    if limit > 0:
        s = _clip(s, limit)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = s.replace("<", "&lt;").replace(">", "&gt;")
    return _MD_SPECIAL_RE.sub(r"\\\1", s)


def _escape_inline_heading(text: Any, limit: int = 0) -> str:
    """Escape a single-line heading safe for wrapping inside Markdown ``**...**``."""
    collapsed = re.sub(r"\s+", " ", _clean_utf8(text)).strip()
    return _escape_md(collapsed, limit)


def _inline_code(text: Any, limit: int = 0) -> str:
    s = redact_display_secrets(re.sub(r"\s+", " ", _clean_utf8(text)).strip())
    if limit > 0:
        s = _clip(s, limit)
    return s.replace("`", "'").replace("<", "&lt;").replace(">", "&gt;")


def _literal_command_block(command: str, *, max_chars: int) -> tuple[str, bool]:
    """Render a command preserving newlines faithfully; return ``(markdown_block, was_truncated)``."""
    raw = redact_display_secrets(_clean_utf8(command).replace("\r\n", "\n").replace("\r", "\n")).strip()
    if not raw:
        return "", False
    truncated = len(raw) > max_chars
    shown = _clip(raw, max_chars) if truncated else raw
    # Escape Feishu tags and prevent triple-backtick fence breakout without mutating single backticks
    safe = shown.replace("<", "&lt;").replace(">", "&gt;")
    fence = "```"
    while fence in safe:
        fence += "`"
    return f"{fence}text\n{safe}\n{fence}", truncated


def safe_int(value: Any, default: int = 0) -> int:
    """Convert numeric values to int safely, rejecting booleans and non-finite floats."""
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return default
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError):
            return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _format_seq(seq: Any) -> str:
    """Return a clean non-negative integer sequence string, or empty string if invalid."""
    if seq is None or isinstance(seq, bool):
        return ""
    if isinstance(seq, int):
        return str(seq) if seq >= 0 else ""
    if isinstance(seq, str):
        s = seq.strip()
        if s and s.isascii() and s.isdigit():
            return s[:16]
    return ""


def _resolve_now(now: float | None) -> float:
    if now is None or isinstance(now, bool) or not isinstance(now, (int, float)):
        return time.time()
    try:
        ts = float(now)
    except (TypeError, ValueError, OverflowError):
        return time.time()
    if not math.isfinite(ts):
        return time.time()
    try:
        dt.datetime.fromtimestamp(ts)
    except (OSError, OverflowError, ValueError):
        return time.time()
    return ts


def _validate_max_card_bytes(max_card_bytes: int) -> int:
    if isinstance(max_card_bytes, bool) or not isinstance(max_card_bytes, int) or max_card_bytes < MIN_CARD_BYTES:
        raise ValueError(f"max_card_bytes must be an integer >= {MIN_CARD_BYTES}, got {max_card_bytes!r}")
    return max_card_bytes


def format_duration(seconds: float | None) -> str:
    """Format elapsed seconds into concise Chinese duration text with explicit units."""
    if seconds is None or isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return "等待开始"
    try:
        val = float(seconds)
    except (TypeError, ValueError, OverflowError):
        return "等待开始"
    if not math.isfinite(val):
        return "等待开始"
    secs = max(0, int(val))
    if secs < 60:
        return f"{secs} 秒"
    minutes, rem_s = divmod(secs, 60)
    if minutes < 60:
        return f"{minutes} 分 {rem_s:02d} 秒"
    hours, rem_m = divmod(minutes, 60)
    return f"{hours} 小时 {rem_m:02d} 分"


def _compute_elapsed(task: Mapping[str, Any], *, now: float) -> float | None:
    started = task.get("started_at")
    if isinstance(started, bool) or not isinstance(started, (int, float)):
        return None
    try:
        s_val = float(started)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(s_val) or not math.isfinite(now):
        return None
    status = str(task.get("status") or "")
    finished = task.get("finished_at")
    if status in TERMINAL_STATUSES and isinstance(finished, (int, float)) and not isinstance(finished, bool):
        try:
            f_val = float(finished)
        except (TypeError, ValueError, OverflowError):
            f_val = float("nan")
        if math.isfinite(f_val):
            return max(0.0, f_val - s_val)
    return max(0.0, float(now) - s_val)


def _status_visual(status: str) -> StatusVisual:
    vis = STATUS_VISUALS.get(status)
    if vis is not None:
        return vis
    clean = _escape_plain(status or DEFAULT_STATUS_VISUAL.label, 24) or DEFAULT_STATUS_VISUAL.label
    return StatusVisual(
        label=clean,
        header_template="grey",
        left_bg="grey-200",
        right_bg="grey-50",
        tag_color="neutral",
        left_kicker=_clip(clean, 8) or "状态",
    )


def _format_eta(raw_eta: Any) -> str:
    if isinstance(raw_eta, bool) or not isinstance(raw_eta, (int, float)):
        return ""
    try:
        val = float(raw_eta)
    except (TypeError, ValueError, OverflowError):
        return ""
    if not math.isfinite(val) or val <= 0 or val > 9999:
        return ""
    if val < 1.0:
        return "不足 1 分"
    if val >= 10 or abs(val - round(val)) < 1e-6:
        return f"预计 {int(round(val))} 分"
    return f"预计 {val:.1f} 分"


def extract_pending_question(task: Mapping[str, Any], detail: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Resolve the active pending question from either task summary or task detail."""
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


def _extract_options(raw_opts: Any) -> list[str]:
    """Safely extract question options only from real list/tuple containers."""
    if not isinstance(raw_opts, (list, tuple)):
        return []
    out: list[str] = []
    for item in raw_opts:
        if item is None or isinstance(item, bool):
            continue
        s = _clean_utf8(item).strip()
        if s:
            out.append(s)
    return out


def filter_visible_trace_nodes(trace_nodes: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Filter and deterministically order visible execution trace nodes."""
    visible = [
        n
        for n in trace_nodes
        if isinstance(n, Mapping)
        and str(n.get("cls") or "") not in _HIDDEN_TRACE_CLASSES
        and str(n.get("kind") or "") != "dialog"
    ]
    return sorted(visible, key=lambda n: safe_int(n.get("seq"), 0))


def filter_deliverable_files(detail: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Return deliverable files strictly excluding entries explicitly marked ``deliverable=False``."""
    files = detail.get("files") if isinstance(detail, Mapping) else None
    if not isinstance(files, list) or not files:
        return []
    return [dict(f) for f in files if isinstance(f, Mapping) and f.get("deliverable") is not False]


def _trace_badge(st: str, *, rich: bool) -> str:
    lbl, color = TRACE_STATUS_VISUALS.get(st, (_escape_plain(st, 12) or "步骤", "neutral"))
    if rich:
        return f"<text_tag color='{color}'>{_escape_md(lbl, 16)}</text_tag>"
    return f"[{_escape_md(lbl, 16)}]"


def _format_trace_line(node: Mapping[str, Any], *, max_chars: int, rich: bool) -> str:
    st = str(node.get("status") or "running")
    badge = _trace_badge(st, rich=rich)
    raw_tool = _clean_utf8(node.get("tool") or node.get("cls") or node.get("kind") or "step").strip() or "step"
    tool = _escape_inline_heading(raw_tool, 32) or "step"
    title = _clean_utf8(node.get("title") or "").strip()
    args = _clean_utf8(node.get("args") or "").strip()
    body = title or args
    dur_part = ""
    s_at = node.get("started_at")
    e_at = node.get("ended_at")
    if (
        isinstance(s_at, (int, float))
        and isinstance(e_at, (int, float))
        and not isinstance(s_at, bool)
        and not isinstance(e_at, bool)
    ):
        try:
            s_f, e_f = float(s_at), float(e_at)
        except (TypeError, ValueError, OverflowError):
            s_f, e_f = float("nan"), float("nan")
        if math.isfinite(s_f) and math.isfinite(e_f) and e_f >= s_f:
            dur_text = f"{e_f - s_f:.1f}s"
            dur_part = f" <font color='grey'>{dur_text}</font>" if rich else f" ({dur_text})"
    head = f"{badge} **{tool}**" if rich else f"- {badge} {tool}"
    if body:
        budget = max(16, max_chars - len(raw_tool) - 18)
        code = f"`{_inline_code(body, budget)}`"
        return f"{head} {code}{dur_part}" if rich else f"{head}: {code}{dur_part}"
    return f"{head}{dur_part}"


def _format_step_line(step: Mapping[str, Any], *, max_chars: int, rich: bool) -> str:
    st = str(step.get("status") or "running")
    badge = _trace_badge(st, rich=rich)
    raw_name = _clean_utf8(step.get("name") or step.get("kind") or "step").strip() or "step"
    name = _escape_inline_heading(raw_name, 48) or "step"
    detail = _clean_utf8(step.get("detail") or "").strip()
    dur = step.get("duration")
    dur_part = ""
    if isinstance(dur, (int, float)) and not isinstance(dur, bool):
        try:
            d_f = float(dur)
        except (TypeError, ValueError, OverflowError):
            d_f = float("nan")
        if math.isfinite(d_f) and d_f >= 0:
            dur_part = f" <font color='grey'>{dur}s</font>" if rich else f" ({dur}s)"
    head = f"{badge} **{name}**" if rich else f"- {badge} {name}"
    if detail:
        budget = max(16, max_chars - len(raw_name) - 18)
        code = f"`{_inline_code(detail, budget)}`"
        return f"{head} {code}{dur_part}" if rich else f"{head}: {code}{dur_part}"
    return f"{head}{dur_part}"


def _collect_trajectory_lines(
    task: Mapping[str, Any],
    detail: Mapping[str, Any] | None,
    trace_nodes: Sequence[Mapping[str, Any]],
    *,
    max_lines: int,
    max_line_chars: int,
    rich: bool,
) -> tuple[list[str], int]:
    """Return formatted recent trajectory lines and total visible node count."""
    del task
    ordered = filter_visible_trace_nodes(trace_nodes)
    if ordered:
        if max_lines <= 0:
            return [], len(ordered)
        recent = ordered[-max_lines:]
        lines = [_format_trace_line(n, max_chars=max_line_chars, rich=rich) for n in recent]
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
        lines = [_format_step_line(s, max_chars=max_line_chars, rich=rich) for s in recent_steps]
        return lines, len(flat_steps)

    return [], 0


def _split_block(
    *,
    left_bg: str,
    right_bg: str,
    left_md: str,
    right_elements: list[dict[str, Any]],
    left_weight: int = 2,
    right_weight: int = 7,
    left_padding: str = "10px 6px",
    right_padding: str = "10px 12px",
    right_vertical_align: str = "top",
    right_vertical_spacing: str = "8px",
) -> dict[str, Any]:
    """Build a paired two-tone Feishu Card JSON 2.0 ``column_set`` container."""
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "8px",
        "background_style": "default",
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": left_weight,
                "background_style": left_bg,
                "vertical_align": "center",
                "padding": left_padding,
                "elements": [
                    {
                        "tag": "markdown",
                        "content": left_md,
                        "text_align": "center",
                    }
                ],
            },
            {
                "tag": "column",
                "width": "weighted",
                "weight": right_weight,
                "background_style": right_bg,
                "vertical_align": right_vertical_align,
                "vertical_spacing": right_vertical_spacing,
                "padding": right_padding,
                "elements": right_elements,
            },
        ],
    }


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
        "horizontal_spacing": "8px",
        "columns": columns,
    }


def _plan_answer_buttons(
    *,
    task_id: str,
    pending_question: Mapping[str, Any] | None,
) -> tuple[list[tuple[str, str]], bool, bool, bool]:
    """Return ``(label_answer_pairs, any_clipped, any_collision, suppressed_secret)``."""
    pq = pending_question or {}
    qid = _clean_utf8(pq.get("question_id") or "").strip()
    raw_ver = _positive_int(pq.get("gate_version"))
    if not task_id or not qid or raw_ver is None:
        return [], False, False, False

    opts = _extract_options(pq.get("options"))
    suppressed_secret = False
    if opts:
        raw_pairs: list[tuple[int, str, str]] = []
        any_clipped = False
        for idx, opt in enumerate(opts[:4], 1):
            if _contains_secret(opt):
                suppressed_secret = True
                continue
            clipped_lbl = _escape_plain(opt, 24) or _clip(opt, 24)
            if len(opt) > 24 or clipped_lbl != opt:
                any_clipped = True
            raw_pairs.append((idx, clipped_lbl, opt))
        if not raw_pairs:
            return [], any_clipped, False, suppressed_secret
        seen_counts: dict[str, int] = {}
        for _, lbl, _ in raw_pairs:
            seen_counts[lbl] = seen_counts.get(lbl, 0) + 1
        any_collision = any(cnt > 1 for cnt in seen_counts.values())
        final_pairs: list[tuple[str, str]] = []
        for idx, lbl, opt in raw_pairs:
            if any_collision:
                prefix = f"{idx}. "
                disambig = prefix + _clip(lbl, 24 - len(prefix))
                final_pairs.append((disambig, opt))
            else:
                final_pairs.append((lbl, opt))
        return final_pairs, any_clipped, any_collision, suppressed_secret

    default_ans = _clean_utf8(pq.get("default") or "").strip()
    if default_ans:
        if _contains_secret(default_ans):
            return [], False, False, True
        return [("采用默认值", default_ans)], False, False, False
    return [], False, False, False


def _build_interactive_controls(
    *,
    task_id: str,
    status: str,
    pending_approval: Mapping[str, Any] | None,
    pending_question: Mapping[str, Any] | None,
    allow_quick_approve: bool = False,
    planned_answer_buttons: Sequence[tuple[str, str]] = (),
) -> list[dict[str, Any]]:
    if not task_id:
        return []
    rows: list[dict[str, Any]] = []
    if status == "waiting_approval":
        cols: list[dict[str, Any]] = []
        aid = _clean_utf8((pending_approval or {}).get("approval_id") or "").strip()
        raw_ver = _positive_int((pending_approval or {}).get("gate_version"))
        if aid and raw_ver is not None:
            base = {"action": "approve", "task_id": task_id, "approval_id": aid, "gate_version": raw_ver}
            if allow_quick_approve:
                cols.append(_button("允许一次", btn_type="primary_filled", value={**base, "choice": "once"}))
            cols.append(_button("拒绝", btn_type="danger", value={**base, "choice": "deny"}))
        cols.append(_button("取消任务", btn_type="default", value={"action": "cancel", "task_id": task_id}))
        rows.append(_button_row(cols))
        return rows

    if status == "waiting_answer":
        qid = _clean_utf8((pending_question or {}).get("question_id") or "").strip()
        raw_ver = _positive_int((pending_question or {}).get("gate_version"))
        if qid and raw_ver is not None and planned_answer_buttons:
            q_cols: list[dict[str, Any]] = []
            q_labels: list[str] = []
            for lbl, ans_val in planned_answer_buttons:
                q_labels.append(lbl)
                q_cols.append(
                    _button(
                        lbl,
                        btn_type="primary_filled" if not q_cols else "primary",
                        value={
                            "action": "answer",
                            "task_id": task_id,
                            "question_id": qid,
                            "gate_version": raw_ver,
                            "answer": ans_val,
                        },
                    )
                )
            if len(q_cols) > 2 and sum(len(lbl) for lbl in q_labels) > 14:
                for idx in range(0, len(q_cols), 2):
                    rows.append(_button_row(q_cols[idx : idx + 2]))
            else:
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
                _button("恢复任务", btn_type="primary_filled", value={"action": "resume", "task_id": task_id}),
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


def _build_trajectory_element(
    traj_lines: list[str],
    *,
    total_steps: int,
    stats_parts: list[str],
    expanded: bool,
    use_panel: bool,
) -> dict[str, Any]:
    stats_suffix = f" | {' | '.join(stats_parts)}" if stats_parts else ""
    summary_meta = f"最近 {len(traj_lines)}/{total_steps} 步{stats_suffix}"
    content = "\n".join(traj_lines)
    if not use_panel:
        return {
            "tag": "markdown",
            "content": f"**执行轨迹** <font color='grey'>{summary_meta}</font>\n{content}",
        }
    return {
        "tag": "collapsible_panel",
        "expanded": expanded,
        "padding": "8px 10px 8px 10px",
        "vertical_spacing": "6px",
        "border": {"color": "grey-300", "corner_radius": "8px"},
        "header": {
            "title": {
                "tag": "markdown",
                "content": f"**执行轨迹** <font color='grey'>{summary_meta}</font>",
            },
            "background_color": "grey-50",
            "vertical_align": "center",
            "padding": "6px 8px 6px 8px",
            "icon": {
                "tag": "standard_icon",
                "token": "down-small-ccm_outlined",
                "color": "grey",
                "size": "16px 16px",
            },
            "icon_position": "right",
            "icon_expanded_angle": -180,
        },
        "elements": [{"tag": "markdown", "content": content}],
    }


def _collect_deliverables(detail: Mapping[str, Any] | None) -> tuple[list[tuple[str, str]], int]:
    """Return ``(named_deliverables, total_deliverable_count)``, strictly hiding ``deliverable=False``."""
    shown_list = filter_deliverable_files(detail)
    if not shown_list:
        return [], 0
    out: list[tuple[str, str]] = []
    for f in shown_list:
        name = _clean_utf8(f.get("name") or "").strip()
        if not name:
            continue
        desc = _clean_utf8(f.get("description") or "").strip()
        out.append((name, desc))
    return out, len(shown_list)


def _build_deliverables_block(
    deliverables: list[tuple[str, str]],
    *,
    files_cap: int,
    total_deliverable_count: int,
    rich: bool,
) -> dict[str, Any]:
    count = len(deliverables) if deliverables else total_deliverable_count
    if files_cap > 0 and deliverables:
        shown = deliverables[:files_cap]
        has_desc = rich and any(desc for _, desc in shown)
        if has_desc:
            lines = [
                (
                    f"`{_inline_code(name, 64)}`  <font color='grey'>{_escape_md(desc, 48)}</font>"
                    if desc
                    else f"`{_inline_code(name, 64)}`"
                )
                for name, desc in shown
            ]
            if len(deliverables) > files_cap:
                lines.append(f"<font color='grey'>另有 {len(deliverables) - files_cap} 个文件未展开</font>")
            body_md = "\n".join(lines)
        else:
            rendered = "、".join(f"`{_inline_code(name, 64)}`" for name, _ in shown)
            suffix = f" 等共 {len(deliverables)} 个" if len(deliverables) > files_cap else ""
            body_md = f"{rendered}{suffix}"
    else:
        body_md = f"共 {count} 个交付文件"

    if not rich:
        return {"tag": "markdown", "content": f"**交付文件（{count} 个）**：{body_md}"}

    return _split_block(
        left_bg="grey-200",
        right_bg="grey-50",
        left_md=f"**交付文件**\n{count} 个",
        right_elements=[{"tag": "markdown", "content": body_md}],
        left_padding="8px 6px",
        right_padding="8px 12px",
        right_vertical_align="center",
    )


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
    use_panel: bool,
    rich_trace: bool,
) -> dict[str, Any]:
    task_id = _clean_utf8(task.get("task_id") or "").strip()
    seq_str = _format_seq(task.get("seq"))
    raw_title = _escape_plain(_clean_utf8(task.get("title") or "").strip() or task_id) or "未命名任务"
    status = _clean_utf8(task.get("status") or "queued")
    visual = _status_visual(status)
    status_label = visual.label
    header_color = visual.header_template

    executor = _escape_plain(task.get("executor") or "default", 32) or "default"
    model = _escape_plain(task.get("model") or "", 40)
    exec_model = f"{executor} / {model}" if model else f"{executor} / 默认模型"

    qpos = _positive_int(task.get("queue_position"))
    elapsed_text = format_duration(_compute_elapsed(task, now=now))
    ref_label = f"#{seq_str}" if seq_str else (_escape_md(task_id, 32) or "当前任务")

    progress = task.get("progress") if isinstance(task.get("progress"), Mapping) else {}
    prog_done = progress.get("done")
    prog_total = progress.get("total")
    has_step_ratio = (
        isinstance(prog_total, int)
        and not isinstance(prog_total, bool)
        and prog_total > 0
        and isinstance(prog_done, int)
        and not isinstance(prog_done, bool)
    )
    prog_current = _clean_utf8(progress.get("current") or "").strip()
    prog_note = _clean_utf8(progress.get("note") or "").strip()

    traj_lines, total_steps = _collect_trajectory_lines(
        task,
        detail,
        trace_nodes,
        max_lines=trace_lines_cap,
        max_line_chars=line_chars_cap,
        rich=rich_trace,
    )

    cs = changes_summary if isinstance(changes_summary, Mapping) else {}
    edits = cs.get("edits")
    fails = cs.get("failures")
    stats_parts: list[str] = []
    if isinstance(edits, int) and not isinstance(edits, bool) and edits > 0:
        stats_parts.append(f"变更文件 {edits} 个")
    if isinstance(fails, int) and not isinstance(fails, bool) and fails > 0:
        stats_parts.append(f"失败调用 {fails} 次")

    pending_approval = _extract_pending_approval(task, detail) if status == "waiting_approval" else None
    pending_question = extract_pending_question(task, detail) if status == "waiting_answer" else None
    allow_quick_approve = False
    planned_answer_buttons: list[tuple[str, str]] = []

    # 1. Build Primary Focus Two-Tone Split Block (left anchor + right content & controls)
    left_lines: list[str] = []
    right_md_lines: list[str] = []

    if status == "waiting_approval":
        pa = pending_approval or {}
        raw_cmd_str = _clean_utf8(pa.get("command") or "")
        raw_cmd_norm = raw_cmd_str.replace("\r\n", "\n").replace("\r", "\n").strip()
        has_command = bool(raw_cmd_norm)
        scrub_withheld = "[scrub failed:" in raw_cmd_norm.lower()
        upstream_flag = pa.get("command_truncated")
        raw_cmd_len = _positive_int(pa.get("command_length"))
        upstream_truncated = (
            upstream_flag is True
            or (raw_cmd_len is not None and raw_cmd_len > len(raw_cmd_str))
            or (upstream_flag is None and len(raw_cmd_str) >= _LEGACY_SERVER_CMD_CAP)
        )

        reason = _clean_utf8(pa.get("reason") or "").strip() or "需要人工确认"
        gver = _positive_int(pa.get("gate_version"))
        left_lines.append("**待审批**")
        if gver is not None:
            left_lines.append(f"v{gver}")
        left_lines.append(elapsed_text)

        reason_heading = _escape_inline_heading(reason, 48)
        if len(reason) <= 48 and "\n" not in reason and reason_heading:
            right_md_lines.append(f"<text_tag color='orange'>需要人工审批</text_tag> **{reason_heading}**")
        else:
            right_md_lines.append("<text_tag color='orange'>需要人工审批</text_tag> **高风险操作待确认**")
            right_md_lines.append(f"**拦截原因**：{_escape_md(reason, 200)}")

        local_truncated = False
        if has_command:
            cmd_block, local_truncated = _literal_command_block(raw_cmd_str, max_chars=cmd_chars_cap)
            right_md_lines.append("**待执行命令**\n" + cmd_block)

        command_truncated = bool(upstream_truncated or local_truncated)
        allow_quick_approve = bool(has_command and not command_truncated and not scrub_withheld)

        if command_truncated:
            right_md_lines.append(
                "<font color='red'>安全提示：命令过长已截断，请先通过 CLI 或 Hermes 核对完整命令后再决定是否放行。</font>"
            )
        elif not has_command or scrub_withheld:
            right_md_lines.append(
                "<font color='red'>安全提示：待执行命令缺失或脱敏受限，已禁用快捷放行，请先通过 CLI 或 Hermes 核对完整命令。</font>"
            )

        if prog_current:
            right_md_lines.append(f"<font color='grey'>当前步骤：{_escape_md(prog_current, 100)}</font>")
        if mode == "push":
            right_md_lines.append(
                f"<font color='grey'>操作提示：请直接向 Hermes 助手回复“允许 {ref_label}”或“拒绝 {ref_label}”完成批复（纯推送模式）。</font>"
            )

    elif status == "waiting_answer":
        pq = pending_question or {}
        q_text = _clean_utf8(pq.get("question") or "").strip() or "执行者正在等待你的回复"
        q_default = _clean_utf8(pq.get("default") or "").strip()
        q_opts = _extract_options(pq.get("options"))
        gver = _positive_int(pq.get("gate_version"))
        left_lines.append("**待回复**")
        if gver is not None:
            left_lines.append(f"v{gver}")
        elif has_step_ratio:
            left_lines.append(f"{prog_done}/{prog_total} 步")
        left_lines.append(elapsed_text)

        q_heading = _escape_inline_heading(q_text, 56)
        if len(q_text) <= 56 and "\n" not in q_text and q_heading:
            right_md_lines.append(f"<text_tag color='orange'>执行者提问</text_tag> **{q_heading}**")
        else:
            right_md_lines.append("<text_tag color='orange'>执行者提问</text_tag> **等待确认回复**")
            right_md_lines.append(_escape_md(q_text, cmd_chars_cap))

        any_clipped = False
        any_collision = False
        suppressed_secret = False
        if mode == "interactive":
            planned_answer_buttons, any_clipped, any_collision, suppressed_secret = _plan_answer_buttons(
                task_id=task_id,
                pending_question=pending_question,
            )

        need_text_opts = bool(
            q_opts
            and (
                mode == "push"
                or len(q_opts) > 4
                or len(planned_answer_buttons) < min(len(q_opts), 4)
                or any_clipped
                or any_collision
                or suppressed_secret
            )
        )
        if need_text_opts:
            shown_opts = q_opts[:6]
            opt_lines = [f"{idx}. {_escape_md(opt, 120)}" for idx, opt in enumerate(shown_opts, 1)]
            if len(q_opts) > 6:
                opt_lines.append(f"<font color='grey'>其余 {len(q_opts) - 6} 项请经 CLI 或 Hermes 查看</font>")
            opt_heading = f"**候选项（共 {len(q_opts)} 项）**" if len(q_opts) > 6 else "**候选项**"
            right_md_lines.append(opt_heading + "\n" + "\n".join(opt_lines))
        if q_default:
            right_md_lines.append(f"**超时默认**：`{_inline_code(q_default, 100)}`")
        if suppressed_secret and mode == "interactive":
            right_md_lines.append(
                "<font color='grey'>安全提示：部分候选项或默认值含敏感字段，已隐藏对应快捷按钮，请经 CLI 或 Hermes 回复。</font>"
            )
        if mode == "push":
            right_md_lines.append(
                f"<font color='grey'>操作提示：请直接向 Hermes 助手回复任务 {ref_label} 的答案（纯推送模式）。</font>"
            )

    elif status in TERMINAL_STATUSES:
        left_lines.append("**总耗时**")
        left_lines.append(elapsed_text)
        if total_steps > 0 and not traj_lines:
            left_lines.append(f"{total_steps} 步")

        summary_text = _clean_utf8(task.get("summary") or (detail or {}).get("summary") or "").strip()
        error_text = _clean_utf8(task.get("error") or (detail or {}).get("error") or "").strip()

        if status == "completed":
            right_md_lines.append("<text_tag color='green'>执行完成</text_tag> **交付结论**")
            if summary_text:
                right_md_lines.append(_escape_md(summary_text, summary_chars_cap))
            else:
                right_md_lines.append("任务已完成。")
        elif status in ("failed", "interrupted"):
            right_md_lines.append(f"<text_tag color='red'>{_escape_md(status_label, 16)}</text_tag> **异常说明**")
            if error_text:
                if "\n" in error_text or len(error_text) > 100:
                    err_block, _ = _literal_command_block(error_text, max_chars=error_chars_cap)
                    right_md_lines.append("**报错信息**\n" + err_block)
                else:
                    right_md_lines.append(f"**报错信息**：`{_inline_code(error_text, error_chars_cap)}`")
            if summary_text:
                right_md_lines.append(f"**阶段摘要**：{_escape_md(summary_text, summary_chars_cap)}")
            if not error_text and not summary_text:
                right_md_lines.append("任务执行中断。" if status == "interrupted" else "任务执行失败。")
        else:
            right_md_lines.append("<text_tag color='neutral'>已取消</text_tag> **任务已终止**")
            right_md_lines.append("任务已取消，可随时发起新任务或重新执行。")

    else:
        # Active non-gate states: queued, running, waiting_deps, paused, pausing, cancelling, or unknown
        kicker_md = _escape_inline_heading(visual.left_kicker, 12) or "状态"
        if status == "queued":
            left_lines.append(f"**队列 #{qpos}**" if qpos else "**排队中**")
        elif has_step_ratio:
            left_lines.append(f"**{prog_done} / {prog_total} 步**")
        elif total_steps > 0:
            left_lines.append(f"**{total_steps} 步轨迹**")
        else:
            left_lines.append(f"**{kicker_md}**")
        left_lines.append(elapsed_text)

        prog_current_heading = _escape_inline_heading(prog_current, 120) if prog_current else ""
        if status == "queued":
            right_md_lines.append("<text_tag color='wathet'>排队等待</text_tag> **等待空闲执行槽位**")
            prev_parts: list[str] = []
            if has_step_ratio:
                prev_parts.append(f"{prog_done}/{prog_total} 步")
            if prog_current_heading:
                prev_parts.append(prog_current_heading)
            if prev_parts:
                right_md_lines.append(f"<font color='grey'>已有进展：{' | '.join(prev_parts)}</font>")
        elif prog_current_heading:
            right_md_lines.append(
                f"<text_tag color='{visual.tag_color}'>当前步骤</text_tag> **{prog_current_heading}**"
            )
        elif status == "waiting_deps":
            right_md_lines.append("<text_tag color='wathet'>等待前置</text_tag> **前置依赖完成后自动启动**")
        elif status == "paused":
            right_md_lines.append("<text_tag color='neutral'>已暂停</text_tag> **任务已暂停，可随时恢复**")
        elif status == "pausing":
            right_md_lines.append("<text_tag color='neutral'>暂停中</text_tag> **等待当前操作安全停顿**")
        elif status == "cancelling":
            right_md_lines.append("<text_tag color='neutral'>取消中</text_tag> **正在回收执行进程并落盘**")
        elif status == "running":
            right_md_lines.append("<text_tag color='blue'>正在执行</text_tag> **执行者已启动，正在处理任务**")
        else:
            right_md_lines.append(
                f"<text_tag color='neutral'>状态待确认</text_tag> **当前状态：{_escape_inline_heading(status_label, 32)}**"
            )

        if prog_note:
            right_md_lines.append(_escape_md(prog_note, 160))
        if not traj_lines and stats_parts:
            right_md_lines.append(f"<font color='grey'>{' | '.join(stats_parts)}</font>")

    right_elements: list[dict[str, Any]] = [{"tag": "markdown", "content": "\n".join(right_md_lines)}]

    # Interactive controls placed right below the primary message inside the tinted right column
    if mode == "interactive":
        control_rows = _build_interactive_controls(
            task_id=task_id,
            status=status,
            pending_approval=pending_approval,
            pending_question=pending_question,
            allow_quick_approve=allow_quick_approve,
            planned_answer_buttons=planned_answer_buttons,
        )
        right_elements.extend(control_rows)

    elements: list[dict[str, Any]] = [
        _split_block(
            left_bg=visual.left_bg,
            right_bg=visual.right_bg,
            left_md="\n".join(left_lines),
            right_elements=right_elements,
            right_vertical_align="top",
            right_vertical_spacing="8px",
        )
    ]

    # 2. Deliverable files split band (completed tasks with at least one deliverable file only)
    if status == "completed":
        deliverables, total_deliv_count = _collect_deliverables(detail)
        if total_deliv_count > 0:
            elements.append(
                _build_deliverables_block(
                    deliverables,
                    files_cap=files_cap,
                    total_deliverable_count=total_deliv_count,
                    rich=use_panel,
                )
            )

    # 3. Real-time execution trajectory (collapsible panel: open while running, collapsed otherwise)
    if traj_lines:
        elements.append(
            _build_trajectory_element(
                traj_lines,
                total_steps=total_steps,
                stats_parts=stats_parts,
                expanded=(status == "running"),
                use_panel=use_panel,
            )
        )

    # 4. Subtle footer
    mode_label = "全交互长连接" if mode == "interactive" else "纯推送进度卡"
    updated_hhmmss = dt.datetime.fromtimestamp(now).strftime("%H:%M:%S")
    footer_parts = [_escape_md(brand_name, 32)]
    if task_id:
        footer_parts.append(_inline_code(task_id, 48))
    footer_parts.extend([mode_label, f"更新于 {updated_hhmmss}"])
    footer = f"<font color='grey'>{' | '.join(footer_parts)}</font>"
    elements.append({"tag": "markdown", "content": footer, "text_size": "notation"})

    header_title = f"[#{seq_str}] {_clip(raw_title, 72)}" if seq_str else _clip(raw_title, 80)
    header_sub = f"{status_label} | {_clip(exec_model, 48)}"
    header: dict[str, Any] = {
        "template": header_color,
        "title": {"tag": "plain_text", "content": header_title},
        "subtitle": {"tag": "plain_text", "content": header_sub},
    }
    if use_panel:
        header_tags: list[dict[str, Any]] = []
        round_no = _positive_int(task.get("round"))
        if round_no is not None and round_no > 1:
            header_tags.append({
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": f"第 {round_no} 轮"},
                "color": "indigo",
            })
        if status not in TERMINAL_STATUSES:
            eta_label = _format_eta(task.get("eta_minutes"))
            if eta_label:
                header_tags.append({
                    "tag": "text_tag",
                    "text": {"tag": "plain_text", "content": eta_label},
                    "color": "wathet",
                })
        if header_tags:
            header["text_tag_list"] = header_tags[:2]

    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "fill",
        },
        "header": header,
        "body": {
            "direction": "vertical",
            "vertical_spacing": "10px",
            "padding": "12px 12px 12px 12px",
            "elements": elements,
        },
    }


def serialize_card_json(card: Mapping[str, Any]) -> str:
    """Serialize a Feishu Card JSON 2.0 dictionary deterministically."""
    raw = json.dumps(card, ensure_ascii=False, separators=(",", ":"))
    return _clean_utf8(raw)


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
    safe_title = _escape_plain(title) or "Task"
    safe_body = redact_display_secrets(_clean_utf8(body_text)).replace("<", "&lt;").replace(">", "&gt;")
    for t_cap, b_cap in ((36, 120), (20, 64), (12, 32), (8, 16)):
        card: dict[str, Any] = {
            "schema": "2.0",
            "config": {"update_multi": True, "width_mode": "fill"},
            "header": {
                "template": header_color,
                "title": {"tag": "plain_text", "content": _clip(safe_title, t_cap)},
            },
            "body": {
                "elements": [
                    {"tag": "markdown", "content": _clip(safe_body, b_cap)},
                ]
            },
        }
        if card_utf8_bytes(card) <= max_card_bytes:
            return card
    fallback: dict[str, Any] = {
        "schema": "2.0",
        "config": {"update_multi": True},
        "header": {"template": header_color, "title": {"tag": "plain_text", "content": "Task"}},
        "body": {"elements": [{"tag": "markdown", "content": "Trimmed"}]},
    }
    if card_utf8_bytes(fallback) > max_card_bytes:
        raise ValueError(f"max_card_bytes={max_card_bytes} is too small for a valid Feishu Card JSON 2.0 payload")
    return fallback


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
    budget = _validate_max_card_bytes(max_card_bytes)
    ts = _resolve_now(now)
    safe_brand = _escape_plain(brand_name or BRAND_NAME, 32) or BRAND_NAME
    effective_trace_lines = max(0, safe_int(max_trace_lines, DEFAULT_RECENT_TRACE_LINES))
    profiles = (
        # (trace_cap, line_chars, summary_chars, error_chars, cmd_chars, files_cap, use_panel, rich_trace)
        (effective_trace_lines, 120, 600, 500, 520, 6, True, True),
        (min(4, effective_trace_lines), 80, 360, 300, 520, 4, True, False),
        (min(2, effective_trace_lines), 56, 200, 180, 260, 2, False, False),
        (0, 40, 120, 120, 140, 0, False, False),
    )
    for t_cap, l_cap, s_cap, e_cap, c_cap, f_cap, use_panel, rich_trace in profiles:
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
            use_panel=use_panel,
            rich_trace=rich_trace,
        )
        if card_utf8_bytes(card) <= budget:
            return card

    task_id = _clean_utf8(task.get("task_id") or "").strip()
    seq_str = _format_seq(task.get("seq"))
    status = _clean_utf8(task.get("status") or "queued")
    visual = _status_visual(status)
    title = _escape_plain(_clean_utf8(task.get("title") or "").strip() or task_id, 36) or "未命名任务"
    header_title = f"[#{seq_str}] {title}" if seq_str else title
    return _minimal_guaranteed_card(
        header_color=visual.header_template,
        title=header_title,
        body_text=f"**状态**：{_escape_md(visual.label, 24)} | `{_inline_code(task_id, 40)}`（内容超长已精简）",
        max_card_bytes=budget,
    )


def overview_priority(task: Mapping[str, Any]) -> int:
    """Return priority tier for overview board sorting (lower renders higher)."""
    st = str(task.get("status") or "queued")
    if st in WAITING_GATE_STATUSES:
        return 0
    if st == "running":
        return 1
    if st not in TERMINAL_STATUSES:
        return 2
    return 3


def _overview_item_detail(item: Mapping[str, Any], *, max_chars: int) -> str:
    st = _clean_utf8(item.get("status") or "queued")
    exe = _inline_code(item.get("executor") or "default", 24)
    model = _inline_code(item.get("model") or "", 24)
    runner = f"`{exe}` / `{model}`" if model else f"`{exe}`"

    extra = ""
    if st == "waiting_approval":
        pa = item.get("pending_approval") if isinstance(item.get("pending_approval"), Mapping) else {}
        raw_cmd = _clean_utf8(pa.get("command") or "")
        norm_cmd = raw_cmd.replace("\r\n", "\n").replace("\r", "\n").strip()
        redacted_cmd = redact_display_secrets(norm_cmd)
        reason = _clean_utf8(pa.get("reason") or "").strip()
        upstream_flag = pa.get("command_truncated")
        raw_cmd_len = _positive_int(pa.get("command_length"))
        is_trunc = (
            upstream_flag is True
            or (raw_cmd_len is not None and raw_cmd_len > len(raw_cmd))
            or (upstream_flag is None and len(raw_cmd) >= _LEGACY_SERVER_CMD_CAP)
        )
        is_literal_safe = (
            bool(redacted_cmd)
            and "\n" not in redacted_cmd
            and "`" not in redacted_cmd
            and "[scrub failed:" not in redacted_cmd.lower()
            and not is_trunc
            and len(redacted_cmd) <= max_chars
        )
        if is_literal_safe:
            extra = f"待批命令 `{_inline_code(redacted_cmd, max_chars)}`"
        elif redacted_cmd and "[scrub failed:" not in redacted_cmd.lower():
            first_line = redacted_cmd.splitlines()[0].strip()
            extra = f"命令摘要（请核对完整命令）：{_escape_md(first_line, max_chars)}"
        elif reason:
            extra = f"待审批：{_escape_md(reason, max_chars)}"
        else:
            extra = "等待人工审批确认（请核对完整命令）"
    elif st == "waiting_answer":
        pq = extract_pending_question(item, None) or {}
        q = _clean_utf8(pq.get("question") or "").strip()
        extra = f"提问：{_escape_md(q, max_chars)}" if q else "等待你的回复"
    elif st == "queued":
        qpos = _positive_int(item.get("queue_position"))
        # Left column shows queue position when started_at is None; avoid repeating it in right column
        extra = "等待空闲执行槽位" if (qpos and item.get("started_at") is None) else (
            f"队列第 {qpos} 位" if qpos else "等待执行槽位"
        )
    elif st == "completed":
        summ = _clean_utf8(item.get("summary") or "").strip()
        extra = _escape_md(summ, max_chars) if summ else "已完成交付"
    elif st in ("failed", "interrupted"):
        err = _clean_utf8(item.get("error") or "").strip()
        extra = f"报错 `{_inline_code(err, max_chars)}`" if err else "执行异常结束"
    elif st == "cancelled":
        extra = "已取消"
    else:
        prog = item.get("progress") if isinstance(item.get("progress"), Mapping) else {}
        cur = _clean_utf8(prog.get("current") or "").strip()
        done = prog.get("done")
        total = prog.get("total")
        ratio = (
            f"{done}/{total} 步"
            if isinstance(total, int)
            and not isinstance(total, bool)
            and total > 0
            and isinstance(done, int)
            and not isinstance(done, bool)
            else ""
        )
        if cur and ratio:
            extra = f"{ratio} | {_escape_md(cur, max_chars)}"
        elif cur:
            extra = _escape_md(cur, max_chars)
        elif ratio:
            extra = ratio

    return f"{runner} | {extra}" if extra else runner


def render_overview_card(
    tasks: Sequence[Mapping[str, Any]],
    *,
    mode: BridgeMode = "push",
    brand_name: str = BRAND_NAME,
    now: float | None = None,
    max_items: int = DEFAULT_MAX_OVERVIEW_ITEMS,
    max_card_bytes: int = DEFAULT_MAX_CARD_BYTES,
) -> dict[str, Any]:
    """Render a multi-task two-tone overview card strictly bounded within ``max_card_bytes``."""
    budget = _validate_max_card_bytes(max_card_bytes)
    ts = _resolve_now(now)
    safe_brand = _escape_plain(brand_name or BRAND_NAME, 32) or BRAND_NAME
    effective_max_items = max(1, safe_int(max_items, DEFAULT_MAX_OVERVIEW_ITEMS))
    ordered = sorted(tasks, key=overview_priority)
    active = [t for t in ordered if str(t.get("status") or "") not in TERMINAL_STATUSES]
    finished = [t for t in ordered if str(t.get("status") or "") in TERMINAL_STATUSES]
    waiting = [t for t in active if str(t.get("status") or "") in WAITING_GATE_STATUSES]

    if waiting:
        header_color = "orange"
    elif active:
        header_color = "blue"
    elif any(str(t.get("status") or "") in ("failed", "interrupted") for t in finished[:effective_max_items]):
        header_color = "red"
    elif finished:
        header_color = "green"
    else:
        header_color = "grey"

    capped = ordered[:effective_max_items] if ordered else []
    mode_label = "全交互长连接" if mode == "interactive" else "纯推送进度卡"
    updated_hhmmss = dt.datetime.fromtimestamp(ts).strftime("%H:%M:%S")

    def _build(cap_items: int, title_len: int, detail_len: int, *, use_blocks: bool) -> dict[str, Any]:
        elements: list[dict[str, Any]] = []
        shown = capped[:cap_items]
        if not shown:
            if use_blocks:
                elements.append(
                    _split_block(
                        left_bg="grey-200",
                        right_bg="grey-50",
                        left_md="**空闲**\n0 项",
                        right_elements=[
                            {
                                "tag": "markdown",
                                "content": "<text_tag color='neutral'>暂无任务</text_tag> **当前没有跟踪中的后台任务**",
                            }
                        ],
                        left_padding="8px 6px",
                        right_padding="8px 12px",
                        right_vertical_align="center",
                    )
                )
            else:
                elements.append({"tag": "markdown", "content": "当前暂无跟踪中的后台任务。"})
        elif use_blocks:
            for item in shown:
                seq_str = _format_seq(item.get("seq"))
                st = _clean_utf8(item.get("status") or "queued")
                vis = _status_visual(st)
                raw_ttl = (
                    _clean_utf8(item.get("title") or "").strip()
                    or _clean_utf8(item.get("task_id") or "").strip()
                    or "未命名任务"
                )
                ttl = _escape_inline_heading(raw_ttl, title_len) or "未命名任务"
                qpos = _positive_int(item.get("queue_position"))
                elap = format_duration(_compute_elapsed(item, now=ts))
                left_top = f"**#{seq_str}**" if seq_str else "**任务**"
                left_sub = f"队列 #{qpos}" if st == "queued" and qpos and item.get("started_at") is None else elap
                detail_line = _overview_item_detail(item, max_chars=detail_len)
                right_md = (
                    f"<text_tag color='{vis.tag_color}'>{_escape_md(vis.label, 16)}</text_tag> **{ttl}**\n"
                    f"{detail_line}"
                )
                elements.append(
                    _split_block(
                        left_bg=vis.left_bg,
                        right_bg=vis.right_bg,
                        left_md=f"{left_top}\n{left_sub}",
                        right_elements=[{"tag": "markdown", "content": right_md}],
                        left_padding="8px 6px",
                        right_padding="8px 12px",
                        right_vertical_align="center",
                    )
                )
        else:
            lines: list[str] = []
            for item in shown:
                seq_str = _format_seq(item.get("seq"))
                st = _clean_utf8(item.get("status") or "queued")
                vis = _status_visual(st)
                raw_ttl = (
                    _clean_utf8(item.get("title") or "").strip()
                    or _clean_utf8(item.get("task_id") or "").strip()
                    or "未命名任务"
                )
                ttl = _escape_inline_heading(raw_ttl, title_len) or "未命名任务"
                exe = _inline_code(item.get("executor") or "default", 20)
                elap = format_duration(_compute_elapsed(item, now=ts))
                prefix = f"#{seq_str} " if seq_str else ""
                lines.append(f"- **{prefix}{ttl}** [{_escape_md(vis.label, 16)}] `{exe}` {elap}")
            elements.append({"tag": "markdown", "content": "\n".join(lines)})

        omitted = len(ordered) - len(shown)
        if omitted > 0:
            elements.append({
                "tag": "markdown",
                "content": f"<font color='grey'>另有 {omitted} 个任务未展示（共 {len(ordered)} 个）</font>",
                "text_size": "notation",
            })

        footer = f"<font color='grey'>{_escape_md(safe_brand, 32)} 总览 | {mode_label} | 更新于 {updated_hhmmss}</font>"
        elements.append({"tag": "markdown", "content": footer, "text_size": "notation"})

        header: dict[str, Any] = {
            "template": header_color,
            "title": {"tag": "plain_text", "content": f"{safe_brand} 后台任务总览"},
            "subtitle": {
                "tag": "plain_text",
                "content": f"进行中 {len(active)} | 待响应 {len(waiting)} | 近期结束 {len(finished)}",
            },
        }
        if waiting and use_blocks:
            header["text_tag_list"] = [
                {
                    "tag": "text_tag",
                    "text": {"tag": "plain_text", "content": f"{len(waiting)} 项待处理"},
                    "color": "orange",
                }
            ]
        return {
            "schema": "2.0",
            "config": {"update_multi": True, "width_mode": "fill"},
            "header": header,
            "body": {
                "direction": "vertical",
                "vertical_spacing": "8px",
                "padding": "12px 12px 12px 12px",
                "elements": elements,
            },
        }

    profiles = (
        (effective_max_items, 48, 72, True),
        (min(6, effective_max_items), 34, 48, True),
        (min(3, effective_max_items), 24, 30, True),
        (min(3, effective_max_items), 22, 24, False),
        (1, 20, 20, False),
    )
    for cap_n, t_len, d_len, use_blocks in profiles:
        card = _build(cap_n, t_len, d_len, use_blocks=use_blocks)
        if card_utf8_bytes(card) <= budget:
            return card
    return _minimal_guaranteed_card(
        header_color=header_color,
        title=f"{safe_brand} 总览",
        body_text=f"进行中 {len(active)} | 待响应 {len(waiting)} | 近期结束 {len(finished)}",
        max_card_bytes=budget,
    )
