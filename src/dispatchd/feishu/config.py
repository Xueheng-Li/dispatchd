"""Configuration dataclasses and environment loader for dispatchd Feishu bridge."""

from __future__ import annotations

import os
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from .constants import (
    BRAND_NAME,
    DEFAULT_API_TIMEOUT_SECONDS,
    DEFAULT_COMPLETED_TTL_SECONDS,
    DEFAULT_CONTROL_TIMEOUT_SECONDS,
    DEFAULT_HEARTBEAT_SECONDS,
    DEFAULT_MAX_CARD_BYTES,
    DEFAULT_MAX_CONCURRENT_UPDATES,
    DEFAULT_MAX_RETAINED_COMPLETED,
    DEFAULT_RECENT_TRACE_LINES,
    DEFAULT_SSE_RECONNECT_MAX,
    DEFAULT_SSE_RECONNECT_MIN,
    DEFAULT_THROTTLE_SECONDS,
    FEISHU_DOMAIN_CN,
    FEISHU_HARD_CARD_BYTES,
    LARK_DOMAIN_GLOBAL,
    MAX_THROTTLE_SECONDS,
    MIN_CARD_BYTES,
    MIN_THROTTLE_SECONDS,
)

BridgeMode = Literal["push", "interactive"]
CardMode = Literal["per_task", "overview"]
ReceiveIdType = Literal["open_id", "chat_id"]


@dataclass(frozen=True)
class FeishuTarget:
    """Feishu destination chat or user DM target."""

    receive_id: str
    receive_id_type: ReceiveIdType

    def __post_init__(self) -> None:
        rid = str(self.receive_id or "").strip()
        if not rid:
            raise ValueError("Feishu target receive_id cannot be empty")
        if self.receive_id_type not in ("open_id", "chat_id"):
            raise ValueError(f"unsupported receive_id_type: {self.receive_id_type!r}")
        object.__setattr__(self, "receive_id", rid)


def _csv_set(raw: str | None) -> frozenset[str]:
    if not raw:
        return frozenset()
    return frozenset(item.strip() for item in str(raw).split(",") if item.strip())


def _parse_float(raw: str | float | None, default: float, *, name: str) -> float:
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid numeric value for {name}: {raw!r}") from exc


def resolve_feishu_domain(raw: str | None) -> str:
    """Resolve short aliases ('feishu', 'lark') or validate a strict HTTPS origin."""
    val = str(raw or "feishu").strip()
    low = val.lower()
    if low in ("", "feishu", "cn"):
        return FEISHU_DOMAIN_CN
    if low in ("lark", "global", "intl"):
        return LARK_DOMAIN_GLOBAL
    parsed = urllib.parse.urlparse(val)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError(f"invalid FEISHU_DOMAIN (must use https:// origin): {val!r}")
    if parsed.username or parsed.password:
        raise ValueError("FEISHU_DOMAIN cannot contain embedded credentials")
    if parsed.query or parsed.fragment or (parsed.path and parsed.path != "/"):
        raise ValueError("FEISHU_DOMAIN must be an origin without path, query, or fragment")
    return f"https://{parsed.netloc}"


@dataclass
class FeishuBridgeConfig:
    """Runtime settings for the Feishu live progress card bridge.

    ``mode`` defaults to ``"push"`` so users sharing an existing Hermes Feishu
    App ID never open a competing WebSocket long connection against Hermes.
    """

    dispatchd_url: str = "http://127.0.0.1:8420"
    dispatchd_server_key: str = ""
    app_id: str = ""
    app_secret: str = ""
    target: FeishuTarget | None = None
    mode: BridgeMode = "push"
    card_mode: CardMode = "per_task"
    allowed_feishu_users: frozenset[str] = field(default_factory=frozenset)
    allowed_feishu_tenants: frozenset[str] = field(default_factory=frozenset)
    throttle_seconds: float = DEFAULT_THROTTLE_SECONDS
    heartbeat_seconds: float = DEFAULT_HEARTBEAT_SECONDS
    completed_ttl_seconds: float = DEFAULT_COMPLETED_TTL_SECONDS
    max_retained_completed: int = DEFAULT_MAX_RETAINED_COMPLETED
    max_trace_lines: int = DEFAULT_RECENT_TRACE_LINES
    max_card_bytes: int = DEFAULT_MAX_CARD_BYTES
    attach_existing_active: bool = True
    state_file: Path | None = None
    brand_name: str = BRAND_NAME
    feishu_domain: str = "feishu"
    control_timeout_seconds: float = DEFAULT_CONTROL_TIMEOUT_SECONDS
    api_timeout_seconds: float = DEFAULT_API_TIMEOUT_SECONDS
    sse_reconnect_min: float = DEFAULT_SSE_RECONNECT_MIN
    sse_reconnect_max: float = DEFAULT_SSE_RECONNECT_MAX
    max_concurrent_updates: int = DEFAULT_MAX_CONCURRENT_UPDATES

    def resolved_domain(self) -> str:
        return resolve_feishu_domain(self.feishu_domain)

    def validate(self, *, require_credentials: bool = True, require_target: bool = True) -> None:
        parsed = urllib.parse.urlparse(self.dispatchd_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"invalid dispatchd URL: {self.dispatchd_url!r}")
        if self.mode not in ("push", "interactive"):
            raise ValueError(f"unsupported Feishu bridge mode {self.mode!r}; expected 'push' or 'interactive'")
        if self.card_mode not in ("per_task", "overview"):
            raise ValueError(f"unsupported card_mode {self.card_mode!r}; expected 'per_task' or 'overview'")
        if self.mode == "interactive" and self.card_mode == "overview":
            raise ValueError(
                "card_mode='overview' is a read-only summary board and cannot be combined with mode='interactive'; "
                "use --mode push --card-mode overview or --mode interactive --card-mode per_task"
            )
        if not (MIN_THROTTLE_SECONDS <= self.throttle_seconds <= MAX_THROTTLE_SECONDS):
            raise ValueError(
                f"throttle_seconds must be between {MIN_THROTTLE_SECONDS} and {MAX_THROTTLE_SECONDS}, "
                f"got {self.throttle_seconds}"
            )
        if self.heartbeat_seconds < 0:
            raise ValueError(f"heartbeat_seconds must be >= 0, got {self.heartbeat_seconds}")
        if self.completed_ttl_seconds < 0:
            raise ValueError(f"completed_ttl_seconds must be >= 0, got {self.completed_ttl_seconds}")
        if self.max_retained_completed < 0:
            raise ValueError(f"max_retained_completed must be >= 0, got {self.max_retained_completed}")
        if not (MIN_CARD_BYTES <= self.max_card_bytes <= FEISHU_HARD_CARD_BYTES):
            raise ValueError(
                f"max_card_bytes must be between {MIN_CARD_BYTES} and {FEISHU_HARD_CARD_BYTES}, "
                f"got {self.max_card_bytes}"
            )
        if self.max_concurrent_updates < 1:
            raise ValueError(f"max_concurrent_updates must be >= 1, got {self.max_concurrent_updates}")
        resolve_feishu_domain(self.feishu_domain)
        if require_credentials:
            if not str(self.app_id or "").strip():
                raise ValueError("FEISHU_APP_ID (--app-id) is required")
            if not str(self.app_secret or "").strip():
                raise ValueError("FEISHU_APP_SECRET (--app-secret) is required")
        if require_target and self.target is None:
            raise ValueError("one of FEISHU_CHAT_ID (--chat-id) or FEISHU_OPEN_ID (--open-id) is required")


def load_feishu_bridge_config(
    *,
    environ: Mapping[str, str] | None = None,
    dispatchd_url: str | None = None,
    dispatchd_server_key: str | None = None,
    app_id: str | None = None,
    app_secret: str | None = None,
    chat_id: str | None = None,
    open_id: str | None = None,
    mode: str | None = None,
    card_mode: str | None = None,
    allowed_users: str | None = None,
    allowed_tenants: str | None = None,
    throttle_seconds: float | None = None,
    heartbeat_seconds: float | None = None,
    state_file: str | Path | None = None,
    brand_name: str | None = None,
    feishu_domain: str | None = None,
    attach_existing_active: bool | None = None,
) -> FeishuBridgeConfig:
    """Build a ``FeishuBridgeConfig`` from explicit CLI overrides and environment variables."""
    env = os.environ if environ is None else environ

    cli_chat = str(chat_id or "").strip()
    cli_open = str(open_id or "").strip()
    if cli_chat and cli_open:
        raise ValueError("specify only one of --chat-id or --open-id")

    target: FeishuTarget | None = None
    if cli_open:
        target = FeishuTarget(cli_open, "open_id")
    elif cli_chat:
        target = FeishuTarget(cli_chat, "chat_id")
    else:
        env_chat = str(env.get("FEISHU_CHAT_ID") or "").strip()
        env_open = str(env.get("FEISHU_OPEN_ID") or "").strip()
        if env_chat and env_open:
            raise ValueError(
                "both FEISHU_CHAT_ID and FEISHU_OPEN_ID are set; unset one or pass --chat-id / --open-id explicitly"
            )
        if env_open:
            target = FeishuTarget(env_open, "open_id")
        elif env_chat:
            target = FeishuTarget(env_chat, "chat_id")

    raw_mode = str(mode or env.get("DISPATCHD_FEISHU_MODE") or "push").strip().lower()
    raw_card_mode = str(card_mode or env.get("DISPATCHD_FEISHU_CARD_MODE") or "per_task").strip().lower()
    raw_state = state_file if state_file is not None else (env.get("DISPATCHD_FEISHU_STATE_FILE") or "").strip()
    resolved_state = Path(raw_state).expanduser() if raw_state else None

    if attach_existing_active is None:
        raw_attach = str(env.get("DISPATCHD_FEISHU_ATTACH_EXISTING") or "true").strip().lower()
        attach_flag = raw_attach not in ("0", "false", "no", "off")
    else:
        attach_flag = bool(attach_existing_active)

    return FeishuBridgeConfig(
        dispatchd_url=str(dispatchd_url or env.get("DISPATCHD_URL") or "http://127.0.0.1:8420").strip(),
        dispatchd_server_key=str(
            dispatchd_server_key if dispatchd_server_key is not None else (env.get("DISPATCHD_SERVER_KEY") or "")
        ).strip(),
        app_id=str(app_id or env.get("FEISHU_APP_ID") or "").strip(),
        app_secret=str(app_secret or env.get("FEISHU_APP_SECRET") or "").strip(),
        target=target,
        mode=raw_mode,  # type: ignore[arg-type]
        card_mode=raw_card_mode,  # type: ignore[arg-type]
        allowed_feishu_users=_csv_set(
            allowed_users if allowed_users is not None else env.get("ALLOWED_FEISHU_USERS")
        ),
        allowed_feishu_tenants=_csv_set(
            allowed_tenants if allowed_tenants is not None else env.get("ALLOWED_FEISHU_TENANTS")
        ),
        throttle_seconds=_parse_float(
            throttle_seconds if throttle_seconds is not None else env.get("DISPATCHD_FEISHU_THROTTLE_SECONDS"),
            DEFAULT_THROTTLE_SECONDS,
            name="throttle_seconds",
        ),
        heartbeat_seconds=_parse_float(
            heartbeat_seconds if heartbeat_seconds is not None else env.get("DISPATCHD_FEISHU_HEARTBEAT_SECONDS"),
            DEFAULT_HEARTBEAT_SECONDS,
            name="heartbeat_seconds",
        ),
        attach_existing_active=attach_flag,
        state_file=resolved_state,
        brand_name=str(brand_name or env.get("DISPATCHD_BRAND_NAME") or BRAND_NAME).strip() or BRAND_NAME,
        feishu_domain=str(feishu_domain or env.get("FEISHU_DOMAIN") or "feishu").strip(),
    )
