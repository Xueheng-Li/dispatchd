"""Centralized branding, status presentation, and protocol limits for Feishu card bridge.

Keeping package/display identifiers here makes future project renames a
single-location update.
"""

from __future__ import annotations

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

# Status -> (Chinese display label, Feishu Card JSON 2.0 header.template color)
STATUS_META: dict[str, tuple[str, str]] = {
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
