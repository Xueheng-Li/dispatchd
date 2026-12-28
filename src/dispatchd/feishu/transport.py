"""Feishu REST card transport (create + in-place PATCH) backed by lark-oapi.

``lark_oapi`` is imported lazily inside ``LarkSdkTransport`` so core
``dispatchd`` and offline tests never require the optional ``[feishu]`` extra.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import random
import threading
import uuid as uuid_lib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from .cards import serialize_card_json
from .config import FeishuTarget
from .constants import (
    AUTH_ERROR_FEISHU_CODES,
    EXTRA_NAME,
    FEISHU_DOMAIN_CN,
    GONE_MESSAGE_FEISHU_CODES,
    OVERSIZED_FEISHU_CODES,
    PACKAGE_NAME,
    RETRYABLE_FEISHU_CODES,
)

logger = logging.getLogger("dispatchd.feishu.transport")


@dataclass(frozen=True)
class SendCardResult:
    ok: bool
    message_id: str | None = None
    status_code: int = 0
    code: int | None = None
    msg: str = ""
    retryable: bool = False
    retry_after: float | None = None
    auth_error: bool = False
    oversized: bool = False


@dataclass(frozen=True)
class PatchCardResult:
    ok: bool
    message_id: str = ""
    status_code: int = 0
    code: int | None = None
    msg: str = ""
    retryable: bool = False
    retry_after: float | None = None
    auth_error: bool = False
    permanent_gone: bool = False
    oversized: bool = False


@runtime_checkable
class FeishuCardTransport(Protocol):
    """Minimal transport interface for sending and in-place patching Feishu cards."""

    async def send_card(
        self,
        target: FeishuTarget,
        card: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> SendCardResult: ...

    async def patch_card(
        self,
        message_id: str,
        card: Mapping[str, Any],
    ) -> PatchCardResult: ...


def derive_message_uuid(key: str) -> str:
    """Derive a deterministic <=50-char UUID string for Feishu message create deduplication."""
    return str(uuid_lib.uuid5(uuid_lib.NAMESPACE_URL, f"dispatchd-feishu:{key}"))


def import_lark_oapi() -> Any:
    """Lazily import ``lark_oapi``, raising a clear install hint only when the top-level package is absent."""
    try:
        return importlib.import_module("lark_oapi")
    except ModuleNotFoundError as exc:
        if exc.name == "lark_oapi":
            raise ImportError(
                f'Feishu integration requires optional dependency lark-oapi. Install with: '
                f'pip install "{PACKAGE_NAME}[{EXTRA_NAME}]"'
            ) from exc
        raise


def _parse_retry_after(headers: Mapping[str, Any] | None) -> float | None:
    if not isinstance(headers, Mapping):
        return None
    for key in ("x-ogw-ratelimit-reset", "X-Ogw-Ratelimit-Reset", "Retry-After", "retry-after"):
        val = headers.get(key)
        if val is not None:
            try:
                sec = float(str(val).strip())
                if sec >= 0:
                    return min(sec, 60.0)
            except ValueError:
                continue
    return None


def _extract_raw_status_and_headers(resp: Any) -> tuple[int, dict[str, Any]]:
    raw = getattr(resp, "raw", None)
    status_code = int(getattr(raw, "status_code", 0) or 0)
    raw_headers = getattr(raw, "headers", None)
    headers = dict(raw_headers) if isinstance(raw_headers, Mapping) else {}
    return status_code, headers


def _classify_sdk_exception(exc: Exception) -> tuple[bool, bool, int | None, str]:
    """Classify ``lark_oapi`` exceptions into ``(auth_error, retryable, code, safe_msg)``."""
    exc_name = type(exc).__name__
    raw_code = getattr(exc, "code", None)
    code = raw_code if isinstance(raw_code, int) and not isinstance(raw_code, bool) else None
    if exc_name in (
        "ObtainAccessTokenException",
        "AccessTokenException",
        "ClientAssertionException",
        "NoAuthorizationException",
        "AccessDeniedException",
    ):
        # Token acquisition errors from invalid app credentials or permissions are permanent auth failures,
        # unless the server explicitly returned a transient rate-limit / 5xx code.
        if code in RETRYABLE_FEISHU_CODES or (isinstance(code, int) and 500 <= code < 600):
            return False, True, code, f"{exc_name}: temporary server error (code={code})"
        return True, False, code, f"{exc_name}: credential or permission error (code={code})"
    return False, True, code, f"network error ({exc_name})"


class LarkSdkTransport:
    """Production Feishu REST transport using official ``lark-oapi`` IM v1 create + PATCH."""

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        domain: str = FEISHU_DOMAIN_CN,
        max_retries: int = 2,
        base_backoff: float = 0.8,
        client_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._app_id = str(app_id).strip()
        self._app_secret = str(app_secret).strip()
        self._domain = str(domain or FEISHU_DOMAIN_CN).rstrip("/")
        self._max_retries = max(0, int(max_retries))
        self._base_backoff = max(0.05, float(base_backoff))
        self._client_factory = client_factory
        self._client: Any = None
        self._lark: Any = None
        self._sdk_lock = threading.Lock()

    def _ensure_sdk(self) -> tuple[Any, Any]:
        if self._client is not None and self._lark is not None:
            return self._lark, self._client
        with self._sdk_lock:
            if self._client is not None and self._lark is not None:
                return self._lark, self._client
            lark = import_lark_oapi()
            client = (
                self._client_factory()
                if self._client_factory is not None
                else (
                    # Keep SDK logging at WARNING so tokens/credentials are never logged at INFO/DEBUG.
                    lark.Client.builder()
                    .app_id(self._app_id)
                    .app_secret(self._app_secret)
                    .domain(self._domain)
                    .log_level(lark.LogLevel.WARNING)
                    .build()
                )
            )
            self._lark = lark
            self._client = client
            return self._lark, self._client

    def _send_once_sync(self, target: FeishuTarget, card_json: str, msg_uuid: str | None) -> SendCardResult:
        _lark, client = self._ensure_sdk()
        from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

        body_builder = (
            CreateMessageRequestBody.builder()
            .receive_id(target.receive_id)
            .msg_type("interactive")
            .content(card_json)
        )
        if msg_uuid:
            body_builder = body_builder.uuid(msg_uuid[:50])
        req = (
            CreateMessageRequest.builder()
            .receive_id_type(target.receive_id_type)
            .request_body(body_builder.build())
            .build()
        )
        try:
            resp = client.im.v1.message.create(req)
        except Exception as exc:  # noqa: BLE001
            auth_err, retryable, code, safe_msg = _classify_sdk_exception(exc)
            return SendCardResult(ok=False, code=code, msg=safe_msg, retryable=retryable, auth_error=auth_err)

        status_code, headers = _extract_raw_status_and_headers(resp)
        code = getattr(resp, "code", None)
        code_int = code if isinstance(code, int) and not isinstance(code, bool) else None
        msg = str(getattr(resp, "msg", "") or "")
        if callable(getattr(resp, "success", None)) and resp.success():
            data = getattr(resp, "data", None)
            mid = str(getattr(data, "message_id", "") or "").strip()
            if not mid:
                return SendCardResult(
                    ok=False,
                    status_code=status_code,
                    code=code_int,
                    msg="Feishu returned success without data.message_id",
                    retryable=False,
                )
            return SendCardResult(ok=True, message_id=mid, status_code=status_code or 200, code=0, msg="ok")

        retry_after = _parse_retry_after(headers)
        auth_err = status_code in (401, 403) or (code_int in AUTH_ERROR_FEISHU_CODES)
        oversized = code_int in OVERSIZED_FEISHU_CODES
        retryable = (not auth_err) and (not oversized) and (
            status_code in (429, 500, 502, 503, 504) or (code_int in RETRYABLE_FEISHU_CODES)
        )
        return SendCardResult(
            ok=False,
            status_code=status_code,
            code=code_int,
            msg=msg[:240],
            retryable=retryable,
            retry_after=retry_after,
            auth_error=auth_err,
            oversized=oversized,
        )

    def _patch_once_sync(self, message_id: str, card_json: str) -> PatchCardResult:
        _lark, client = self._ensure_sdk()
        from lark_oapi.api.im.v1 import PatchMessageRequest, PatchMessageRequestBody

        req = (
            PatchMessageRequest.builder()
            .message_id(message_id)
            .request_body(PatchMessageRequestBody.builder().content(card_json).build())
            .build()
        )
        try:
            resp = client.im.v1.message.patch(req)
        except Exception as exc:  # noqa: BLE001
            auth_err, retryable, code, safe_msg = _classify_sdk_exception(exc)
            return PatchCardResult(
                ok=False,
                message_id=message_id,
                code=code,
                msg=safe_msg,
                retryable=retryable,
                auth_error=auth_err,
            )

        status_code, headers = _extract_raw_status_and_headers(resp)
        code = getattr(resp, "code", None)
        code_int = code if isinstance(code, int) and not isinstance(code, bool) else None
        msg = str(getattr(resp, "msg", "") or "")
        if callable(getattr(resp, "success", None)) and resp.success():
            return PatchCardResult(ok=True, message_id=message_id, status_code=status_code or 200, code=0, msg="ok")

        retry_after = _parse_retry_after(headers)
        auth_err = status_code in (401, 403) or (code_int in AUTH_ERROR_FEISHU_CODES)
        oversized = code_int in OVERSIZED_FEISHU_CODES
        gone = code_int in GONE_MESSAGE_FEISHU_CODES
        retryable = (not auth_err) and (not gone) and (not oversized) and (
            status_code in (429, 500, 502, 503, 504) or (code_int in RETRYABLE_FEISHU_CODES)
        )
        return PatchCardResult(
            ok=False,
            message_id=message_id,
            status_code=status_code,
            code=code_int,
            msg=msg[:240],
            retryable=retryable,
            retry_after=retry_after,
            auth_error=auth_err,
            permanent_gone=gone,
            oversized=oversized,
        )

    async def send_card(
        self,
        target: FeishuTarget,
        card: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> SendCardResult:
        card_json = serialize_card_json(card)
        msg_uuid = derive_message_uuid(idempotency_key) if idempotency_key else None
        last = SendCardResult(ok=False, msg="not attempted")
        for attempt in range(self._max_retries + 1):
            last = await asyncio.to_thread(self._send_once_sync, target, card_json, msg_uuid)
            if last.ok or not last.retryable or attempt >= self._max_retries:
                return last
            delay = last.retry_after if last.retry_after is not None else self._base_backoff * (2**attempt)
            delay = max(0.05, delay * (0.85 + 0.3 * random.random()))
            logger.warning(
                "Feishu send_card retry %d/%d in %.2fs (status=%s code=%s)",
                attempt + 1,
                self._max_retries,
                delay,
                last.status_code,
                last.code,
            )
            await asyncio.sleep(delay)
        return last

    async def patch_card(
        self,
        message_id: str,
        card: Mapping[str, Any],
    ) -> PatchCardResult:
        card_json = serialize_card_json(card)
        last = PatchCardResult(ok=False, message_id=message_id, msg="not attempted")
        for attempt in range(self._max_retries + 1):
            last = await asyncio.to_thread(self._patch_once_sync, message_id, card_json)
            if last.ok or not last.retryable or attempt >= self._max_retries:
                return last
            delay = last.retry_after if last.retry_after is not None else self._base_backoff * (2**attempt)
            delay = max(0.05, delay * (0.85 + 0.3 * random.random()))
            logger.warning(
                "Feishu patch_card retry %d/%d in %.2fs (status=%s code=%s)",
                attempt + 1,
                self._max_retries,
                delay,
                last.status_code,
                last.code,
            )
            await asyncio.sleep(delay)
        return last
