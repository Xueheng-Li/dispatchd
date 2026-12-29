"""Optional Feishu dynamic progress card bridge plugin (``dispatchd[feishu]``).

Communicates strictly with ``dispatchd``'s public HTTP REST + SSE ``/v1/events``
API and keeps ``lark-oapi`` lazily imported so core ``dispatchd`` remains free
of chat-SDK dependencies.
"""

from __future__ import annotations

import asyncio
import logging
import signal
from typing import Any

from .bridge import FeishuProgressBridge, TaskCardState
from .cards import (
    card_utf8_bytes,
    format_duration,
    redact_display_secrets,
    render_overview_card,
    render_task_card,
    serialize_card_json,
)
from .client import DispatchdApiClient, DispatchdAuthError, DispatchdControlClient, parse_sse_lines
from .config import BridgeMode, CardMode, FeishuBridgeConfig, FeishuTarget, load_feishu_bridge_config, resolve_feishu_domain
from .constants import (
    BRAND_NAME,
    CLI_SUBCOMMAND,
    DEFAULT_MAX_CARD_BYTES,
    DEFAULT_THROTTLE_SECONDS,
    STATUS_META,
    STATUS_VISUALS,
    StatusVisual,
)
from .transport import FeishuCardTransport, LarkSdkTransport, PatchCardResult, SendCardResult, derive_message_uuid
from .ws_listener import CardActionDispatcher, LarkWsCardListener

__all__ = [
    "BRAND_NAME",
    "BridgeMode",
    "CLI_SUBCOMMAND",
    "CardActionDispatcher",
    "CardMode",
    "DEFAULT_MAX_CARD_BYTES",
    "DEFAULT_THROTTLE_SECONDS",
    "DispatchdApiClient",
    "DispatchdAuthError",
    "DispatchdControlClient",
    "FeishuBridgeConfig",
    "FeishuCardTransport",
    "FeishuProgressBridge",
    "FeishuTarget",
    "LarkSdkTransport",
    "LarkWsCardListener",
    "PatchCardResult",
    "STATUS_META",
    "STATUS_VISUALS",
    "SendCardResult",
    "StatusVisual",
    "TaskCardState",
    "card_utf8_bytes",
    "derive_message_uuid",
    "format_duration",
    "load_feishu_bridge_config",
    "parse_sse_lines",
    "redact_display_secrets",
    "render_overview_card",
    "render_task_card",
    "resolve_feishu_domain",
    "run_feishu_bridge",
    "serialize_card_json",
]


async def run_feishu_bridge(config: FeishuBridgeConfig) -> int:
    """Start the Feishu live progress card bridge until interrupted."""
    bridge = FeishuProgressBridge(config)
    loop = asyncio.get_running_loop()

    def _on_signal() -> None:
        bridge.request_stop()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, _on_signal)
            except (NotImplementedError, RuntimeError):
                # Windows event loops do not support add_signal_handler; KeyboardInterrupt handles Ctrl+C.
                pass

    try:
        await bridge.run()
    except (DispatchdAuthError, RuntimeError) as exc:
        logging.getLogger("dispatchd.feishu").error("%s", exc)
        return 1
    except KeyboardInterrupt:
        await bridge.aclose()
    if bridge.auth_halted:
        logging.getLogger("dispatchd.feishu").error("Feishu bridge stopped due to permanent Feishu auth/scope error")
        return 1
    return 0
