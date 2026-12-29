"""Centralized branding, status presentation, and protocol limits for Feishu card bridge.

Keeping package/display identifiers here makes future project renames a
single-location update.
"""

from __future__ import annotations

from dataclasses import dataclass

# Centralized branding / packaging identifiers (easy to update on rename)
BRAND_NAME: str = "dispatchd"
PACKAGE_NAME: str = "dispatchd"
EXTRA_NAME: str = "feishu"
CLI_SUBCOMMAND: str = "feishu-bridge"
ENV_PREFIX: str = "DISPATCHD_"

# Feishu Card JSON 2.0 protocol bounds (Feishu hard cap is 30 KB for interactive cards)
FEISHU_HARD_CARD_BYTES: int = 30_720
DEFAULT_MAX_CARD_BYTES: int = 24_576
MIN_CARD_BYTES: int = 1_024

# Bridge scheduling, throttling, and memory-bounding defaults
DEFAULT_THROTTLE_SECONDS: float = 1.8
MIN_THROTTLE_SECONDS: float = 0.5
MAX_THROTTLE_SECONDS: float = 30.0
DEFAULT_HEARTBEAT_SECONDS: float = 15.0
DEFAULT_COMPLETED_TTL_SECONDS: float = 300.0
DEFAULT_MAX_RETAINED_COMPLETED: int = 128
DEFAULT_MAX_IGNORED_TERMINAL: int = 2_048
DEFAULT_MAX_TRACE_NODES_PER_TASK: int = 80
DEFAULT_RECENT_TRACE_LINES: int = 6
DEFAULT_MAX_OVERVIEW_ITEMS: int = 10
DEFAULT_MAX_CONCURRENT_UPDATES: int = 4

# HTTP / SSE / callback bounds
DEFAULT_API_TIMEOUT_SECONDS: float = 8.0
DEFAULT_SSE_READ_TIMEOUT_SECONDS: float = 45.0  # 3x dispatchd's 15s keepalive interval
DEFAULT_CONTROL_TIMEOUT_SECONDS: float = 1.5  # Strict bound well under Feishu's 3s callback deadline
DEFAULT_SSE_RECONNECT_MIN: float = 1.0
DEFAULT_SSE_RECONNECT_MAX: float = 30.0
CALLBACK_DEDUPE_TTL_SECONDS: float = 300.0
CALLBACK_DEDUPE_MAX_ENTRIES: int = 1_024

# Feishu API base domains
FEISHU_DOMAIN_CN: str = "https://open.feishu.cn"
LARK_DOMAIN_GLOBAL: str = "https://open.larksuite.com"


@dataclass(frozen=True)
class StatusVisual:
    """Two-tone Card JSON 2.0 palette and semantic badge styling per task status.

    ``left_bg`` and ``right_bg`` use official Feishu Card JSON 2.0 semantic tint
    tokens (verified against Feishu CardKit schema validation) so left narrow
    anchor columns pair with lighter right content columns in both light and
    dark Feishu themes.
    """

    label: str
    header_template: str
    left_bg: str
    right_bg: str
    tag_color: str
    left_kicker: str


STATUS_VISUALS: dict[str, StatusVisual] = {
    "waiting_deps": StatusVisual("等待前置任务", "wathet", "wathet-100", "wathet-50", "wathet", "待前置"),
    "queued": StatusVisual("排队中", "wathet", "wathet-100", "wathet-50", "wathet", "排队中"),
    "running": StatusVisual("运行中", "blue", "blue-100", "blue-50", "blue", "运行中"),
    "waiting_approval": StatusVisual("等待审批", "orange", "orange-100", "orange-50", "orange", "待审批"),
    "waiting_answer": StatusVisual("等待回复", "orange", "yellow-100", "yellow-50", "orange", "待回复"),
    "pausing": StatusVisual("暂停中", "grey", "grey-200", "grey-50", "neutral", "暂停中"),
    "paused": StatusVisual("已暂停", "grey", "grey-200", "grey-50", "neutral", "已暂停"),
    "cancelling": StatusVisual("取消中", "grey", "grey-200", "grey-50", "neutral", "取消中"),
    "completed": StatusVisual("已完成", "green", "green-100", "green-50", "green", "已完成"),
    "failed": StatusVisual("执行失败", "red", "red-100", "red-50", "red", "已失败"),
    "cancelled": StatusVisual("已取消", "grey", "grey-200", "grey-50", "neutral", "已取消"),
    "interrupted": StatusVisual("已中断", "red", "red-100", "red-50", "red", "已中断"),
}

DEFAULT_STATUS_VISUAL = StatusVisual("未知状态", "grey", "grey-200", "grey-50", "neutral", "状态")

# Status -> (Chinese display label, Feishu Card JSON 2.0 header.template color)
STATUS_META: dict[str, tuple[str, str]] = {
    status: (vis.label, vis.header_template) for status, vis in STATUS_VISUALS.items()
}

# Execution trajectory node status -> (Chinese display label, inline <text_tag> color)
TRACE_STATUS_VISUALS: dict[str, tuple[str, str]] = {
    "running": ("执行中", "blue"),
    "done": ("完成", "green"),
    "failed": ("失败", "red"),
    "denied": ("拒绝", "orange"),
    "interrupted": ("中断", "red"),
    "pending": ("待执行", "wathet"),
    "skipped": ("已跳过", "neutral"),
}

WAITING_GATE_STATUSES: frozenset[str] = frozenset({"waiting_approval", "waiting_answer"})
TERMINAL_STATUSES: frozenset[str] = frozenset({"completed", "failed", "cancelled", "interrupted"})
ACTIVE_STATUSES: frozenset[str] = frozenset({
    "waiting_deps",
    "queued",
    "running",
    "waiting_approval",
    "waiting_answer",
    "pausing",
    "paused",
    "cancelling",
})

# Feishu OpenAPI IM v1 error code taxonomy (verified against official create/patch error tables)
RETRYABLE_FEISHU_CODES: frozenset[int] = frozenset({
    99991400,  # request trigger frequency limit
    230020,  # bot rate limit
    230049,  # message is still being sent / not yet ready for update
})
AUTH_ERROR_FEISHU_CODES: frozenset[int] = frozenset({
    10003,  # invalid app_id or app_secret
    10014,  # invalid app_secret
    230006,  # bot capability disabled
    230018,  # group settings prohibit bot operation
    230027,  # missing permission scope
    99991663,  # invalid tenant access token / credentials
    99991664,  # invalid app token
    99991672,  # missing app permission
})
OVERSIZED_FEISHU_CODES: frozenset[int] = frozenset({
    230025,  # message content exceeds size limit
    200860,  # card content exceeds limit
})
GONE_MESSAGE_FEISHU_CODES: frozenset[int] = frozenset({
    230002,  # message not found / bot not in chat
    230011,  # message withdrawn or deleted
    230031,  # message exceeds 14-day update window
    230110,  # message deleted
})
