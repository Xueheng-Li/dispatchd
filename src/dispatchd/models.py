"""Core 12-state Task data model, ID generator, and report truncation helpers."""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import secrets
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field, fields
from typing import Any

from .limits import sanitize_reasoning_effort

logger = logging.getLogger("dispatchd.models")

RUNNING = ("running", "waiting_approval", "waiting_answer")
ACTIVE = ("running", "waiting_approval", "waiting_answer", "cancelling", "pausing")
UNFINISHED = (
    "waiting_deps",
    "queued",
    "running",
    "waiting_approval",
    "waiting_answer",
    "cancelling",
    "pausing",
    "paused",
)
STEERABLE = ("running", "waiting_answer")
PAUSABLE = ("queued", "running", "waiting_approval", "waiting_answer")
TERMINAL = ("completed", "failed", "cancelled", "interrupted")
RETRYABLE = ("failed", "interrupted", "cancelled")

MAX_STEPS = 200
MAX_CHILDREN = 30
REPORT_MAX_BYTES = 64 * 1024

SUMMARY_FIELDS = (
    "task_id",
    "seq",
    "title",
    "status",
    "conversation_id",
    "conversation_title",
    "eta_minutes",
    "created_at",
    "started_at",
    "finished_at",
    "updated_at",
    "progress",
    "pending_approval",
    "pending_question",
    "summary",
    "queue_position",
    "error",
    "model",
    "source",
    "schedule_id",
    "executor",
    "reasoning_effort",
)
DETAIL_EXTRA = (
    "brief",
    "preauth",
    "steps",
    "files",
    "report_markdown",
    "questions",
    "hidden_at",
    "butler_requests",
)

LINK_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
RESERVED_LINK_KEYS = frozenset({"voice", "phone"})
LINKS_MAX_BYTES = 4096
LINKS_MAX_KEYS = 8

_ISSUED: dict[str, set[str]] = {}
_ISSUED_KEEP = 1024
_ISSUED_LOCK = threading.Lock()
_SUFFIX_SPACE = 1 << 16
_RANDOM_TRIES = 16


class TaskIdExhausted(RuntimeError):
    """Raised when all 65,536 hex suffixes for a single timestamp second are exhausted."""


def is_hidden(t: Any) -> bool:
    """Return True when a terminal task has been soft-deleted from default listings."""
    return getattr(t, "hidden_at", None) is not None and getattr(t, "status", None) in TERMINAL


def cancelled_before_start(t: Any) -> bool:
    """Return True if a task was cancelled before any execution attempt began."""
    if getattr(t, "status", None) != "cancelled":
        return False
    if (
        getattr(t, "run_id", None)
        or getattr(t, "run_input", None) is not None
        or getattr(t, "run_create_first_at", None) is not None
        or getattr(t, "prev_run_ids", None)
    ):
        return False
    if (
        getattr(t, "progress", None)
        or getattr(t, "files", None)
        or getattr(t, "report_markdown", None)
        or getattr(t, "submitted_summary", None)
        or getattr(t, "submitted_report", None)
        or getattr(t, "report_html_rel", None)
        or getattr(t, "submitted_report_html_rel", None)
    ):
        return False
    return not any(s.get("kind") == "plan" for s in (getattr(t, "steps", None) or ()))


def normalize_links(value: Any) -> dict[str, dict[str, Any]]:
    """Validate and deep-copy opaque extension links attached to a Task."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("links must be a JSON object")
    if len(value) > LINKS_MAX_KEYS:
        raise ValueError(f"links cannot contain more than {LINKS_MAX_KEYS} keys")
    out: dict[str, dict[str, Any]] = {}
    for k, v in value.items():
        if not isinstance(k, str) or not LINK_KEY_RE.match(k) or k in RESERVED_LINK_KEYS:
            raise ValueError(f"invalid link key: {str(k)[:40]}")
        if not isinstance(v, dict):
            raise ValueError(f"links.{k} must be an object")
        out[k] = v
    try:
        raw = json.dumps(out, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise ValueError("links must be JSON serializable") from exc
    if len(raw.encode("utf-8")) > LINKS_MAX_BYTES:
        raise ValueError(f"links exceeds {LINKS_MAX_BYTES} bytes")
    return json.loads(raw)


def new_task_id(now: float | None = None) -> str:
    """Generate a collision-free task ID of the form ``t-YYYYMMDD-HHMMSS-xxxx``."""
    ts = dt.datetime.fromtimestamp(now or time.time())
    prefix = f"t-{ts:%Y%m%d-%H%M%S}"
    with _ISSUED_LOCK:
        used = _ISSUED.pop(prefix, None)
        if used is None:
            used = set()
        _ISSUED[prefix] = used
        while len(_ISSUED) > _ISSUED_KEEP:
            _ISSUED.pop(next(iter(_ISSUED)))
        if len(used) >= _SUFFIX_SPACE:
            raise TaskIdExhausted(f"task ID space exhausted for {prefix}")
        suffix = secrets.token_hex(2)
        for _ in range(_RANDOM_TRIES):
            if suffix not in used:
                break
            suffix = secrets.token_hex(2)
        else:
            if suffix in used:
                start = int(suffix, 16)
                for k in range(1, _SUFFIX_SPACE):
                    cand = f"{(start + k) % _SUFFIX_SPACE:04x}"
                    if cand not in used:
                        suffix = cand
                        break
        used.add(suffix)
    return f"{prefix}-{suffix}"


def new_step_id() -> str:
    return f"s-{uuid.uuid4().hex[:8]}"


def new_steer(text: str) -> dict[str, str]:
    return {"id": f"m-{uuid.uuid4().hex[:10]}", "text": text}


def new_idem_key(task_id: str) -> str:
    return f"dispatchd-task-{task_id}-{uuid.uuid4().hex[:8]}"


_RESUME_CLI_BY_RUNNER: dict[str, str] = {
    "claude_code": "claude --resume",
    "codex": "codex resume",
    "gemini": "gemini --resume",
    "opencode": "opencode --session",
    "codebuddy": "codebuddy --resume",
}


@dataclass
class Task:
    """Core persistent record for a scheduled background agent task."""

    task_id: str
    seq: int
    title: str
    brief: str
    status: str = "queued"
    conversation_id: str | None = None
    conversation_title: str | None = None
    eta_minutes: float | None = None
    preauth: list[str] = field(default_factory=list)
    workdir: str | None = None
    model: str | None = None
    provider: str | None = None
    executor: str | None = None
    reasoning_effort: str | None = None
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    updated_at: float | None = None
    progress: dict[str, Any] | None = None
    pending_approval: dict[str, Any] | None = None
    pending_question: dict[str, Any] | None = None
    questions: list[dict[str, Any]] = field(default_factory=list)
    summary: str | None = None
    error: str | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)
    files: list[dict[str, Any]] = field(default_factory=list)
    plan: list[dict[str, Any]] = field(default_factory=list)
    report_markdown: str | None = None
    report_format: str = "markdown"
    report_outline: list[str] = field(default_factory=list)
    report_chars: int = 0
    report_html_rel: str | None = None
    report_html_bytes: int = 0
    butler_id: str | None = None
    session_id: str | None = None
    run_id: str | None = None
    steer_queue: list[dict[str, str]] = field(default_factory=list)
    run_idem_key: str | None = None
    run_input: str | None = None
    run_instructions: str | None = None
    run_input_steer_ids: list[str] = field(default_factory=list)
    run_create_first_at: float | None = None
    approval_step_id: str | None = None
    question_step_id: str | None = None
    submitted_summary: str | None = None
    submitted_report: str | None = None
    submitted_report_format: str | None = None
    submitted_report_html_rel: str | None = None
    submitted_report_outline: list[str] = field(default_factory=list)
    submitted_report_chars: int = 0
    submitted_report_html_bytes: int = 0
    output: str | None = None
    retry_of: str | None = None
    followup_moves: dict[str, str] = field(default_factory=dict)
    approval_request_id: str | None = None
    approval_execution_generation: int | None = None
    start_pending_since: float | None = None
    start_pending_step_id: str | None = None
    start_stuck: bool = False
    standing_approvals: int = 0
    judge_approvals: int = 0
    instruction_approvals: dict[str, dict[str, Any]] = field(default_factory=dict)
    prev_run_ids: list[str] = field(default_factory=list)
    paused_at: float | None = None
    resume_after_pause: bool = False
    pause_notes: list[str] = field(default_factory=list)
    schedule_id: str | None = None
    source: str | None = None
    links: dict[str, dict[str, Any]] = field(default_factory=dict)
    hidden_at: float | None = None
    pool: str | None = None
    result: dict[str, Any] | None = None
    rounds: list[dict[str, Any]] = field(default_factory=list)
    session_from: dict[str, Any] | None = None
    native: dict[str, Any] | None = None
    dialog: list[dict[str, Any]] = field(default_factory=list)
    temp_writes: dict[str, float] = field(default_factory=dict)
    butler_requests: list[dict[str, Any]] = field(default_factory=list)
    lineage: dict[str, Any] | None = None
    quota_wait: dict[str, Any] | None = None
    session_ui: bool | None = None
    depends_on: list[str] = field(default_factory=list)
    dependency_block: str | None = None
    deps_ready_at: float | None = None
    dependency_context_at: int | None = None
    effect_class: str | None = None
    base_commit: str | None = None
    mandates: dict[str, dict[str, Any]] = field(default_factory=dict)
    report_mode: str | None = None
    report_observation: dict[str, Any] | None = None
    replaces_task_id: str | None = None
    outcome: str | None = None
    hard_goal: dict[str, Any] | None = None
    delivery_receipts: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    delivery_harness_state: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def instruction_brief(self) -> str:
        """Return only the task's own instructions, excluding appended upstream handoff."""
        return self.brief[: self.dependency_context_at]

    @property
    def round_no(self) -> int:
        return len(self.rounds) if self.rounds else 1

    @property
    def continues_session(self) -> bool:
        return (
            bool(self.session_from)
            and not (self.session_from or {}).get("fallback")
            and bool(self.session_id)
            and self.session_id != f"task-{self.task_id}"
        )

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Task:
        names = {f.name for f in fields(cls)}
        t = cls(**{k: v for k, v in d.items() if k in names})
        t.steer_queue = [
            m if isinstance(m, dict) else new_steer(str(m))
            for m in (t.steer_queue or [])
        ]
        if not isinstance(t.links, dict):
            t.links = {}
        elif t.links:
            try:
                t.links = normalize_links(t.links)
            except ValueError:
                logger.warning("invalid links on task %s; loading empty", t.task_id)
                t.links = {}
        if t.hidden_at is not None and (
            isinstance(t.hidden_at, bool) or not isinstance(t.hidden_at, (int, float))
        ):
            t.hidden_at = None
        if t.approval_execution_generation is not None and type(t.approval_execution_generation) is not int:
            t.approval_execution_generation = None
        if t.pool not in (None, "interactive", "background"):
            t.pool = None
        if t.result is not None and not isinstance(t.result, dict):
            t.result = None
        t.rounds = [r for r in t.rounds if isinstance(r, dict)] if isinstance(t.rounds, list) else []
        if t.session_from is not None and not isinstance(t.session_from, dict):
            t.session_from = None
        if t.native is not None and not isinstance(t.native, dict):
            t.native = None
        t.dialog = [x for x in t.dialog if isinstance(x, dict)] if isinstance(t.dialog, list) else []
        if not isinstance(t.instruction_approvals, dict):
            t.instruction_approvals = {}
        if not isinstance(t.temp_writes, dict):
            t.temp_writes = {}
        else:
            t.temp_writes = {
                str(k): float(v)
                for k, v in t.temp_writes.items()
                if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool)
            }
        if not isinstance(t.butler_requests, list):
            t.butler_requests = []
        else:
            t.butler_requests = [
                x for x in t.butler_requests if isinstance(x, dict) and x.get("request_id")
            ]
        if t.lineage is not None and not isinstance(t.lineage, dict):
            t.lineage = None
        if t.quota_wait is not None and not isinstance(t.quota_wait, dict):
            t.quota_wait = None
        if t.outcome is not None:
            oc = str(t.outcome).strip().lower() if isinstance(t.outcome, str) else ""
            t.outcome = (
                oc if oc in ("completed", "partial_metric", "blocked_external", "infeasible_proven") else None
            )
        if t.hard_goal is not None and not isinstance(t.hard_goal, dict):
            t.hard_goal = None
        if not isinstance(t.delivery_receipts, dict):
            t.delivery_receipts = {}
        if not isinstance(t.delivery_harness_state, dict):
            t.delivery_harness_state = {}
        if t.report_format not in ("html", "markdown"):
            t.report_format = "markdown"
        t.report_outline = _clean_outline(t.report_outline)
        t.report_chars = _clean_nonneg_int(t.report_chars)
        t.report_html_bytes = _clean_nonneg_int(t.report_html_bytes)
        t.reasoning_effort = sanitize_reasoning_effort(t.reasoning_effort)
        return t

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def touch(self) -> None:
        self.updated_at = time.time()

    def summary_dict(self, queue_position: int | None = None) -> dict[str, Any]:
        d = {k: getattr(self, k) for k in SUMMARY_FIELDS if k != "queue_position"}
        d["queue_position"] = queue_position if self.status == "queued" else None
        if self.rounds:
            d["round"] = self.round_no
        if self.retry_of:
            d["retry_of"] = self.retry_of
        return _copy(d)

    def detail_dict(self, queue_position: int | None = None, *, compact: bool = False) -> dict[str, Any]:
        d = self.summary_dict(queue_position)
        for k in DETAIL_EXTRA:
            d[k] = _copy(getattr(self, k))
        d.update(
            _report_meta_view(
                fmt=self.report_format,
                html_rel=self.report_html_rel,
                outline=self.report_outline,
                chars=self.report_chars,
                html_bytes=self.report_html_bytes,
                report_markdown=self.report_markdown,
            )
        )
        if self.rounds:
            d["rounds"] = [round_view(r, compact=compact) for r in self.rounds]
            cur = d["rounds"][-1]
            if self.status not in TERMINAL:
                cur.update(
                    {
                        "status": self.status,
                        "model": self.model,
                        "reasoning_effort": self.reasoning_effort,
                        "started_at": self.started_at,
                        "finished_at": None,
                        "summary": None,
                        "report_markdown": None,
                        "report_format": "markdown",
                        "has_report_html": False,
                        "report_outline": [],
                        "report_chars": 0,
                        "report_html_bytes": 0,
                        "error": None,
                    }
                )
        if self.workdir:
            d["workdir"] = self.workdir
        nv = self.native if isinstance(self.native, dict) else None
        if nv and nv.get("session_id"):
            cwd = str(nv.get("cwd") or "")
            runner = str(nv.get("runner") or "acp")
            cli = _RESUME_CLI_BY_RUNNER.get(runner)
            d["native"] = {
                "runner": runner,
                "session_id": nv["session_id"],
                "cwd": cwd,
                "resume_command": f"cd {cwd} && {cli} {nv['session_id']}" if (cwd and cli) else None,
            }
        if compact:
            d["steps"] = d["steps"][-10:]
            if d["report_markdown"] and len(d["report_markdown"]) > 3000:
                d["report_markdown"] = d["report_markdown"][:3000] + "... (truncated)"
        return d

    def _in_round(self, s: dict[str, Any]) -> bool:
        return int(s.get("round") or 1) == self.round_no

    def plan_steps(self) -> list[dict[str, Any]]:
        return [s for s in self.steps if s.get("kind") == "plan" and self._in_round(s)]

    def current_plan_step(self) -> dict[str, Any] | None:
        for s in self.steps:
            if s.get("kind") == "plan" and s.get("status") == "running" and self._in_round(s):
                return s
        return None

    def add_step(
        self,
        kind: str,
        name: str,
        *,
        status: str = "running",
        detail: str | None = None,
        nest: bool = True,
    ) -> dict[str, Any]:
        step: dict[str, Any] = {
            "id": new_step_id(),
            "name": name,
            "kind": kind,
            "status": status,
            "started_at": time.time(),
            "duration": None,
            "detail": detail,
            "children": [],
        }
        if self.rounds:
            step["round"] = self.round_no
        parent = self.current_plan_step() if nest and kind != "plan" else None
        if parent is not None:
            parent["children"].append(step)
            if len(parent["children"]) > MAX_CHILDREN:
                del parent["children"][: len(parent["children"]) - MAX_CHILDREN]
        else:
            self.steps.append(step)
        self.trim_steps()
        return step

    def all_steps(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for s in self.steps:
            out.append(s)
            out.extend(s.get("children") or [])
        return out

    def trim_steps(self) -> None:
        while len(self.all_steps()) > MAX_STEPS:
            idx = next((i for i, s in enumerate(self.steps) if s.get("kind") != "plan"), None)
            if idx is not None:
                self.steps.pop(idx)
                continue
            parent = next((s for s in self.steps if s.get("children")), None)
            if parent is None:
                self.steps.pop(0)
            else:
                parent["children"].pop(0)

    def close_open_steps(self, final: str) -> None:
        now = time.time()
        for s in self.all_steps():
            if s.get("status") == "running":
                s["status"] = "done" if final == "completed" else "failed"
                if s.get("duration") is None and s.get("started_at"):
                    s["duration"] = round(now - s["started_at"], 1)
            elif s.get("status") == "pending":
                s["status"] = "skipped"


def _clean_nonneg_int(v: Any) -> int:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return 0
    return max(0, int(v))


def _clean_outline(v: Any) -> list[str]:
    if not isinstance(v, list):
        return []
    out: list[str] = []
    for item in v:
        if isinstance(item, str):
            s = item.strip()[:60]
            if s:
                out.append(s)
        if len(out) >= 6:
            break
    return out


_HEADING_RE = re.compile(r"^#{1,3}\s+(.+?)\s*$", re.M)


def _extract_markdown_meta(md: str) -> dict[str, Any]:
    outline = [m.group(1).strip()[:60] for m in _HEADING_RE.finditer(md)][:6]
    return {"outline": outline, "chars": len(md.strip())}


def _report_meta_view(
    *,
    fmt: Any,
    html_rel: Any,
    outline: Any,
    chars: Any,
    html_bytes: Any,
    report_markdown: Any,
) -> dict[str, Any]:
    clean_fmt = fmt if fmt in ("html", "markdown") else "markdown"
    has_html = clean_fmt == "html" and isinstance(html_rel, str) and bool(html_rel.strip())
    out_list = _clean_outline(outline)
    char_cnt = _clean_nonneg_int(chars)
    md = report_markdown if isinstance(report_markdown, str) else ""
    if (not out_list or char_cnt <= 0) and md.strip():
        meta = _extract_markdown_meta(md)
        if not out_list:
            out_list = list(meta["outline"])
        if char_cnt <= 0:
            char_cnt = int(meta["chars"])
    return {
        "report_format": clean_fmt,
        "has_report_html": has_html,
        "report_outline": out_list[:6],
        "report_chars": char_cnt,
        "report_html_bytes": _clean_nonneg_int(html_bytes) if has_html else 0,
    }


def round_view(r: dict[str, Any], *, compact: bool = False) -> dict[str, Any]:
    keys = (
        "round",
        "message",
        "model",
        "reasoning_effort",
        "via",
        "requested_at",
        "started_at",
        "finished_at",
        "status",
        "summary",
        "report_markdown",
        "error",
    )
    d = {k: _copy(r.get(k)) for k in keys}
    raw_rep = d.get("report_markdown")
    d.update(
        _report_meta_view(
            fmt=r.get("report_format"),
            html_rel=r.get("report_html_rel"),
            outline=r.get("report_outline"),
            chars=r.get("report_chars"),
            html_bytes=r.get("report_html_bytes"),
            report_markdown=raw_rep,
        )
    )
    if compact and isinstance(raw_rep, str) and len(raw_rep) > 1500:
        d["report_markdown"] = raw_rep[:1500] + "... (truncated)"
    return d


def _copy(v: Any) -> Any:
    if isinstance(v, dict):
        return {k: _copy(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_copy(x) for x in v]
    return v


_SENTENCE_END = re.compile(r"(?<=[。！？!?；;])|(?<=\.)\s+|\n+")


def first_sentences(text: str, n: int = 3, max_chars: int = 300) -> str:
    """Extract the first *n* sentences from prose, stripping markdown prefixes."""
    text = re.sub(r"^[#>*\-\s]+", "", (text or "").strip(), flags=re.M)
    parts = [p.strip() for p in _SENTENCE_END.split(text) if p and p.strip()]
    out = "".join(
        p if re.search(r"[。！？!?；;.]$", p) else p + ("。" if re.search(r"[\u4e00-\u9fff]", p) else ". ")
        for p in parts[:n]
    ).strip()
    return out[:max_chars]


_FENCE_LINE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*([^`\s]*)[^`]*$")
_TAIL_OMIT_MARKER = "\n\n... [middle omitted; full report preserved on disk in report.md] ...\n\n"


def _fence_state_at(text: str) -> tuple[str, int] | None:
    fence: tuple[str, int] | None = None
    for line in text.splitlines():
        m = _FENCE_LINE_RE.match(line)
        if not m:
            continue
        ch, flen, info = m.group(1)[0], len(m.group(1)), m.group(2)
        if fence is None:
            fence = (ch, flen)
        elif ch == fence[0] and flen >= fence[1] and not info:
            fence = None
    return fence


def truncate_bytes(text: str, limit: int = REPORT_MAX_BYTES) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    suffix = "\n\n... [report truncated at 64 KB]"
    return raw[: limit - len(suffix.encode("utf-8"))].decode("utf-8", errors="ignore") + suffix


def truncate_preserving_tail(text: str, limit: int = REPORT_MAX_BYTES) -> str:
    """Truncate long markdown while preserving head, tail conclusions, and code fences."""
    if not text or limit <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    marker = _TAIL_OMIT_MARKER
    marker_b = marker.encode("utf-8")
    if limit <= len(marker_b) + 32:
        return truncate_bytes(text, limit)
    fence_reserve = 24
    budget = limit - len(marker_b) - fence_reserve
    if budget < 32:
        return truncate_bytes(text, limit)
    tail_budget = min(15 * 1024, max(budget // 4, 16))
    head_budget = budget - tail_budget

    head = raw[:head_budget].decode("utf-8", errors="ignore")
    if "\n" in head:
        nl = head.rfind("\n")
        if nl > len(head) // 2:
            head = head[:nl]

    tail_start_byte = len(raw) - tail_budget
    tail = raw[tail_start_byte:].decode("utf-8", errors="ignore")
    if tail_start_byte > 0 and raw[tail_start_byte - 1 : tail_start_byte] != b"\n":
        nl = tail.find("\n")
        if 0 <= nl < len(tail) - 1:
            tail = tail[nl + 1 :]

    if "```" in text or "~~~" in text:
        head_fence = _fence_state_at(head)
        if head_fence is not None:
            f_ch, f_len = head_fence
            close_fence = "\n" + (f_ch * min(f_len, 8))
            if len((head + close_fence).encode("utf-8")) <= head_budget + fence_reserve // 2:
                head = head + close_fence
        prefix_bytes = len(raw) - len(tail.encode("utf-8"))
        tail_prefix = raw[: max(0, prefix_bytes)].decode("utf-8", errors="ignore")
        tail_fence = _fence_state_at(tail_prefix)
        if tail_fence is not None:
            f_ch, f_len = tail_fence
            open_fence = (f_ch * min(f_len, 8)) + "\n"
            if len((open_fence + tail).encode("utf-8")) <= tail_budget + fence_reserve // 2:
                tail = open_fence + tail

    out = head + marker + tail
    out_b = out.encode("utf-8")
    if len(out_b) > limit:
        excess = len(out_b) - limit
        h_raw = head.encode("utf-8")
        head = h_raw[: max(0, len(h_raw) - excess)].decode("utf-8", errors="ignore")
        out = head + marker + tail
    return out
