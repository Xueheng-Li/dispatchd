#!/usr/bin/env python3
"""Hardened Feishu & Slack interactive approval card bridge for dispatchd.

Security properties:
- Fail-closed HMAC-SHA256 verification on ``POST /hooks/dispatchd`` (empty
  secret rejected unless explicit dev-only ``allow_unsigned=True``).
- Replay-window and delivery deduplication on webhooks and chat callbacks.
- Feishu Card JSON 2.0 callback buttons (``behaviors: [{"type": "callback"}]``)
  plus support for Feishu AES-256-CBC encrypted callback envelopes.
- Explicit operator & workspace/tenant authorization allowlists on both
  ``/callbacks/feishu`` and ``/callbacks/slack``, requiring both ``approval_id``
  and integer ``gate_version`` bound to an issued approval card.
- Isolated per-provider forwarding with redirect blocking, ``trust_env=False``,
  provider error detection, and bounded acknowledgement timeouts.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

MAX_BODY_BYTES = 256 * 1024
ALLOWED_SLACK_ACTIONS: frozenset[str] = frozenset({"dispatchd_approve_once", "dispatchd_deny_gate"})


@dataclass
class BridgeConfig:
    dispatchd_url: str = "http://127.0.0.1:8420"
    dispatchd_server_key: str = ""
    webhook_secret: str = ""
    allow_unsigned: bool = False
    feishu_app_webhook_url: str = ""
    feishu_verification_token: str = ""
    feishu_encrypt_key: str = ""
    allowed_feishu_users: frozenset[str] = field(default_factory=frozenset)
    allowed_feishu_tenants: frozenset[str] = field(default_factory=frozenset)
    slack_webhook_url: str = ""
    slack_signing_secret: str = ""
    allowed_slack_users: frozenset[str] = field(default_factory=frozenset)
    allowed_slack_teams: frozenset[str] = field(default_factory=frozenset)
    max_skew_seconds: int = 300
    approval_timeout_seconds: float = 2.5
    require_issued_gate: bool = True
    capture_cards: bool = False
    max_captured: int = 100
    captured_cards: list[dict[str, Any]] = field(default_factory=list)
    issued_gates: dict[tuple[str, str], int] = field(default_factory=dict)
    _seen_deliveries: dict[str, float] = field(default_factory=dict)
    _seen_callbacks: dict[str, float] = field(default_factory=dict)


def _prune_seen(store: dict[str, float], ttl: int, now: float) -> None:
    cutoff = now - max(60, ttl * 2)
    stale = [k for k, ts in store.items() if ts < cutoff]
    for k in stale:
        store.pop(k, None)


def _escape_md(text: str) -> str:
    return re.sub(r"([\\`*_\[\]()~>#+=|{}.!-])", r"\\\1", str(text or ""))


def _escape_slack(text: str) -> str:
    return str(text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("`", "'")


def _validate_http_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"invalid webhook URL (expected http/https): {url!r}")
    return url


def sign_dispatchd_webhook(secret: str, timestamp: str, body: bytes) -> str:
    msg = f"{timestamp}.".encode("utf-8") + body
    return "sha256=" + hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def verify_dispatchd_signature(
    secret: str,
    timestamp: str,
    body: bytes,
    signature: str,
    *,
    allow_unsigned: bool = False,
    now: float | None = None,
    max_skew_seconds: int = 300,
) -> tuple[bool, str]:
    if not secret:
        if allow_unsigned:
            return True, "unsigned_dev_mode"
        return False, "DISPATCHD_WEBHOOK_SECRET is required (fail-closed)"
    if not timestamp or not timestamp.isascii() or not timestamp.isdigit():
        return False, "missing or invalid X-Dispatchd-Timestamp"
    ts_int = int(timestamp)
    cur = time.time() if now is None else now
    if abs(cur - ts_int) > max_skew_seconds:
        return False, "webhook timestamp outside replay window"
    expected = sign_dispatchd_webhook(secret, timestamp, body)
    if not signature or not hmac.compare_digest(signature, expected):
        return False, "invalid X-Dispatchd-Signature"
    return True, "ok"


def sign_slack_request(signing_secret: str, timestamp: str, raw_body: bytes) -> str:
    base = b"v0:" + timestamp.encode("utf-8") + b":" + raw_body
    return "v0=" + hmac.new(signing_secret.encode("utf-8"), base, hashlib.sha256).hexdigest()


def verify_slack_signature(
    signing_secret: str,
    timestamp: str,
    raw_body: bytes,
    signature: str,
    *,
    now: float | None = None,
    max_skew_seconds: int = 300,
) -> tuple[bool, str]:
    if not signing_secret:
        return False, "SLACK_SIGNING_SECRET is not configured"
    if not timestamp or not timestamp.isascii() or not timestamp.isdigit():
        return False, "missing or invalid X-Slack-Request-Timestamp"
    cur = time.time() if now is None else now
    if abs(cur - int(timestamp)) > max_skew_seconds:
        return False, "slack timestamp outside replay window"
    expected = sign_slack_request(signing_secret, timestamp, raw_body)
    if not signature or not hmac.compare_digest(signature, expected):
        return False, "invalid X-Slack-Signature"
    return True, "ok"


def decrypt_feishu_envelope(encrypt_b64: str, encrypt_key: str) -> dict[str, Any]:
    """Decrypt a Feishu AES-256-CBC callback envelope (SHA-256(encrypt_key) + 16B IV)."""
    from cryptography.hazmat.primitives import padding as sym_padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    raw = base64.b64decode(encrypt_b64)
    if len(raw) < 32:
        raise ValueError("encrypted payload too short")
    iv, ct = raw[:16], raw[16:]
    key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = decryptor.update(ct) + decryptor.finalize()
    unpadder = sym_padding.PKCS7(128).unpadder()
    plain = unpadder.update(padded) + unpadder.finalize()
    decoded = json.loads(plain.decode("utf-8"))
    if not isinstance(decoded, dict):
        raise ValueError("decrypted Feishu payload must be a JSON object")
    return decoded


def verify_feishu_callback(
    body: dict[str, Any],
    *,
    raw_body: bytes,
    headers: dict[str, str],
    verification_token: str,
    encrypt_key: str = "",
    now: float | None = None,
    max_skew_seconds: int = 300,
) -> tuple[bool, str, dict[str, Any]]:
    """Verify Feishu signature/replay window, decrypt envelope if encrypted, and verify token."""
    if not encrypt_key and not verification_token:
        return False, "Feishu callback verification is not configured", {}

    cur = time.time() if now is None else now
    if encrypt_key:
        ts = headers.get("x-lark-request-timestamp", "")
        nonce = headers.get("x-lark-request-nonce", "")
        sig = headers.get("x-lark-signature", "")
        if not (ts and nonce and sig):
            return False, "missing Feishu signature headers", {}
        if not ts.isascii() or not ts.isdigit():
            return False, "invalid x-lark-request-timestamp", {}
        if abs(cur - int(ts)) > max_skew_seconds:
            return False, "Feishu callback timestamp outside replay window", {}
        digest = hashlib.sha256((ts + nonce + encrypt_key).encode("utf-8") + raw_body).hexdigest()
        if not hmac.compare_digest(sig, digest):
            return False, "invalid Feishu signature", {}

    effective = body
    if "encrypt" in body:
        if not encrypt_key:
            return False, "encrypted Feishu callback received without FEISHU_ENCRYPT_KEY", {}
        enc_val = body.get("encrypt")
        if not isinstance(enc_val, str) or not enc_val:
            return False, "invalid encrypted Feishu payload", {}
        try:
            effective = decrypt_feishu_envelope(enc_val, encrypt_key)
        except Exception:  # noqa: BLE001
            return False, "failed to decrypt Feishu callback envelope", {}

    if verification_token:
        hdr = effective.get("header")
        hdr_token = hdr.get("token") if isinstance(hdr, dict) else None
        got = str(effective.get("token") or hdr_token or "")
        if not got or not hmac.compare_digest(got, verification_token):
            return False, "invalid Feishu verification token", {}
    return True, "ok", effective


def build_feishu_approval_card(data: dict[str, Any]) -> dict[str, Any]:
    """Build a Feishu Card JSON 2.0 interactive approval card (requires Feishu App Bot)."""
    task_id = str(data.get("task_id") or "")
    seq = data.get("seq")
    title = str(data.get("title") or task_id)
    gate = data.get("gate") if isinstance(data.get("gate"), dict) else {}
    approval_id = str(gate.get("approval_id") or "")
    gate_version = gate.get("gate_version")
    command = str(gate.get("command") or "").replace("`", "'")
    reason = _escape_md(str(gate.get("reason") or "Approval required"))
    base_val = {
        "task_id": task_id,
        "approval_id": approval_id,
        "gate_version": gate_version,
    }
    return {
        "msg_type": "interactive",
        "card": {
            "schema": "2.0",
            "header": {
                "template": "orange",
                "title": {"tag": "plain_text", "content": f"Approval Required [#{seq}] {title}"},
            },
            "body": {
                "elements": [
                    {
                        "tag": "markdown",
                        "content": (
                            f"**Task**: `{task_id}`\n"
                            f"**Command**: `{command}`\n"
                            f"**Reason**: {reason}\n"
                            f"**Gate Version**: `{gate_version}`"
                        ),
                    },
                    {
                        "tag": "column_set",
                        "flex_mode": "none",
                        "columns": [
                            {
                                "tag": "column",
                                "width": "auto",
                                "elements": [
                                    {
                                        "tag": "button",
                                        "type": "primary",
                                        "text": {"tag": "plain_text", "content": "Approve Once"},
                                        "behaviors": [
                                            {"type": "callback", "value": {**base_val, "choice": "once"}}
                                        ],
                                    }
                                ],
                            },
                            {
                                "tag": "column",
                                "width": "auto",
                                "elements": [
                                    {
                                        "tag": "button",
                                        "type": "danger",
                                        "text": {"tag": "plain_text", "content": "Deny"},
                                        "behaviors": [
                                            {"type": "callback", "value": {**base_val, "choice": "deny"}}
                                        ],
                                    }
                                ],
                            },
                        ],
                    },
                ]
            },
        },
    }


def build_slack_approval_blocks(data: dict[str, Any]) -> dict[str, Any]:
    task_id = str(data.get("task_id") or "")
    seq = data.get("seq")
    title = str(data.get("title") or task_id)
    gate = data.get("gate") if isinstance(data.get("gate"), dict) else {}
    approval_id = str(gate.get("approval_id") or "")
    gate_version = gate.get("gate_version")
    command = _escape_slack(str(gate.get("command") or ""))
    reason = _escape_slack(str(gate.get("reason") or "Approval required"))
    base_val = {
        "task_id": task_id,
        "approval_id": approval_id,
        "gate_version": gate_version,
    }
    return {
        "text": f"Approval required for [#{seq}] {title}: {command}",
        "blocks": [
            {
                "type": "header",
                "text": {"type": "plain_text", "text": f"Approval Required [#{seq}] {title}"[:150]},
            },
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*Task ID:*\n`{_escape_slack(task_id)}`"},
                    {"type": "mrkdwn", "text": f"*Gate Version:*\n`{gate_version}`"},
                ],
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"*Command:*\n```{command}```\n*Reason:* {reason}"},
            },
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "action_id": "dispatchd_approve_once",
                        "style": "primary",
                        "text": {"type": "plain_text", "text": "Approve Once"},
                        "value": json.dumps({**base_val, "choice": "once"}, separators=(",", ":")),
                    },
                    {
                        "type": "button",
                        "action_id": "dispatchd_deny_gate",
                        "style": "danger",
                        "text": {"type": "plain_text", "text": "Deny"},
                        "value": json.dumps({**base_val, "choice": "deny"}, separators=(",", ":")),
                    },
                ],
            },
        ],
    }


def build_status_cards(event_type: str, data: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    seq = data.get("seq")
    title = str(data.get("title") or data.get("task_id") or "")
    if event_type == "task.needs_answer":
        q = data.get("question") if isinstance(data.get("question"), dict) else {}
        q_text = str(q.get("question") or "")[:300]
        q_default = str(q.get("default") or "")[:120]
        q_id = str(q.get("question_id") or "")
        headline = f"[#{seq}] Question for {title}"
        detail_md = f"**Question**: {_escape_md(q_text)}\n**Default**: `{q_default}`\n**Question ID**: `{q_id}`"
        detail_slack = (
            f"*{_escape_slack(headline)}*\n{_escape_slack(q_text)}\n"
            f"*Default:* `{_escape_slack(q_default)}` | *Question ID:* `{_escape_slack(q_id)}`"
        )
        template = "blue"
    else:
        status = str(data.get("status") or event_type.removeprefix("task."))
        detail = str(data.get("summary") or data.get("error") or "")[:300]
        headline = f"[#{seq}] {title} ({status})"
        detail_md = _escape_md(detail or status)
        detail_slack = f"*{_escape_slack(headline)}*\n{_escape_slack(detail)}"
        template = "green" if status == "completed" else "red"

    feishu = {
        "msg_type": "interactive",
        "card": {
            "schema": "2.0",
            "header": {
                "template": template,
                "title": {"tag": "plain_text", "content": headline[:150]},
            },
            "body": {"elements": [{"tag": "markdown", "content": detail_md}]},
        },
    }
    slack = {
        "text": headline,
        "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": detail_slack}}],
    }
    return feishu, slack


def _extract_gate_value(value: Any) -> tuple[bool, str, dict[str, Any]]:
    if not isinstance(value, dict):
        return False, "action value must be an object", {}
    task_id = str(value.get("task_id") or "").strip()
    choice = str(value.get("choice") or "").strip()
    approval_id = str(value.get("approval_id") or "").strip()
    raw_ver = value.get("gate_version")
    if not task_id or choice not in ("once", "deny") or not approval_id:
        return False, "task_id, approval_id, and valid choice ('once'|'deny') are required", {}
    if isinstance(raw_ver, bool) or not isinstance(raw_ver, int) or raw_ver < 1:
        return False, "integer gate_version >= 1 is required", {}
    return True, "ok", {
        "task_id": task_id,
        "choice": choice,
        "approval_id": approval_id,
        "gate_version": raw_ver,
    }


async def _resolve_dispatchd_approval(cfg: BridgeConfig, value: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    ok, err, clean = _extract_gate_value(value)
    if not ok:
        return 400, {"ok": False, "error": err}
    if cfg.require_issued_gate:
        expected_ver = cfg.issued_gates.get((clean["task_id"], clean["approval_id"]))
        if expected_ver is None or expected_ver != clean["gate_version"]:
            return 403, {"ok": False, "error": "callback does not match an issued approval card"}

    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if cfg.dispatchd_server_key:
        headers["Authorization"] = f"Bearer {cfg.dispatchd_server_key}"
    url = f"{cfg.dispatchd_url.rstrip('/')}/v1/tasks/{urllib.parse.quote(clean['task_id'], safe='')}/approval"
    try:
        async with httpx.AsyncClient(
            timeout=cfg.approval_timeout_seconds,
            trust_env=False,
            follow_redirects=False,
        ) as client:
            resp = await client.post(
                url,
                headers=headers,
                json={
                    "choice": clean["choice"],
                    "approval_id": clean["approval_id"],
                    "gate_version": clean["gate_version"],
                },
            )
    except httpx.HTTPError as exc:
        return 502, {"ok": False, "error": f"dispatchd unreachable: {exc}"}
    try:
        payload = resp.json()
    except ValueError:
        payload = {"text": resp.text[:300]}
    return resp.status_code, payload


async def _forward_provider(name: str, url: str, payload: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    try:
        _validate_http_url(url)
    except ValueError as exc:
        return False, {"error": str(exc)}
    try:
        async with httpx.AsyncClient(timeout=8.0, trust_env=False, follow_redirects=False) as client:
            resp = await client.post(url, json=payload)
    except httpx.HTTPError as exc:
        return False, {"error": str(exc)}
    if not (200 <= resp.status_code < 300):
        return False, {"status": resp.status_code, "body": resp.text[:200]}
    if name == "feishu":
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if isinstance(body, dict) and body.get("code") not in (None, 0):
            return False, {"status": resp.status_code, "feishu_code": body.get("code"), "msg": body.get("msg")}
    return True, {"status": resp.status_code}


def create_bridge_app(cfg: BridgeConfig) -> FastAPI:
    app = FastAPI(title="dispatchd chat approval bridge", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.cfg = cfg

    async def _read_bounded_body(request: Request) -> tuple[bytes | None, JSONResponse | None]:
        raw = await request.body()
        if len(raw) > MAX_BODY_BYTES:
            return None, JSONResponse({"ok": False, "error": "request body too large"}, status_code=413)
        return raw, None

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "cards_received": len(cfg.captured_cards)}

    @app.post("/hooks/dispatchd")
    async def hooks_dispatchd(request: Request) -> JSONResponse:
        raw, err_resp = await _read_bounded_body(request)
        if err_resp is not None or raw is None:
            return err_resp or JSONResponse({"ok": False, "error": "invalid_body"}, status_code=400)
        ts = request.headers.get("x-dispatchd-timestamp", "")
        sig = request.headers.get("x-dispatchd-signature", "")
        ok, reason = verify_dispatchd_signature(
            cfg.webhook_secret,
            ts,
            raw,
            sig,
            allow_unsigned=cfg.allow_unsigned,
            max_skew_seconds=cfg.max_skew_seconds,
        )
        if not ok:
            return JSONResponse({"ok": False, "error": reason}, status_code=401)
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
        if not isinstance(doc, dict):
            return JSONResponse({"ok": False, "error": "webhook payload must be a JSON object"}, status_code=400)

        now = time.time()
        _prune_seen(cfg._seen_deliveries, cfg.max_skew_seconds, now)
        delivery_key = hashlib.sha256(f"{ts}.".encode("utf-8") + raw).hexdigest()
        if delivery_key in cfg._seen_deliveries:
            return JSONResponse({"ok": True, "duplicate": True})

        event_type = str(doc.get("event") or request.headers.get("x-dispatchd-event") or "")
        data = doc.get("data") if isinstance(doc.get("data"), dict) else {}

        if event_type == "task.needs_approval":
            gate = data.get("gate") if isinstance(data.get("gate"), dict) else {}
            tid = str(data.get("task_id") or "")
            aid = str(gate.get("approval_id") or "")
            gver = gate.get("gate_version")
            if tid and aid and isinstance(gver, int) and not isinstance(gver, bool):
                cfg.issued_gates[(tid, aid)] = gver
            feishu_card = build_feishu_approval_card(data)
            slack_card = build_slack_approval_blocks(data)
        else:
            feishu_card, slack_card = build_status_cards(event_type, data)

        if cfg.capture_cards:
            cfg.captured_cards.append({
                "event": event_type,
                "data": data,
                "feishu_card": feishu_card,
                "slack_card": slack_card,
            })
            if len(cfg.captured_cards) > cfg.max_captured:
                del cfg.captured_cards[: len(cfg.captured_cards) - cfg.max_captured]

        forwarded: dict[str, Any] = {}
        any_failed = False
        if cfg.feishu_app_webhook_url:
            f_ok, f_info = await _forward_provider("feishu", cfg.feishu_app_webhook_url, feishu_card)
            forwarded["feishu"] = {"ok": f_ok, **f_info}
            if not f_ok:
                any_failed = True
        if cfg.slack_webhook_url:
            s_ok, s_info = await _forward_provider("slack", cfg.slack_webhook_url, slack_card)
            forwarded["slack"] = {"ok": s_ok, **s_info}
            if not s_ok:
                any_failed = True

        if not any_failed:
            cfg._seen_deliveries[delivery_key] = now
            return JSONResponse({"ok": True, "event": event_type, "forwarded": forwarded})
        return JSONResponse({"ok": False, "event": event_type, "forwarded": forwarded}, status_code=502)

    @app.post("/callbacks/feishu")
    async def callbacks_feishu(request: Request) -> JSONResponse:
        raw, err_resp = await _read_bounded_body(request)
        if err_resp is not None or raw is None:
            return err_resp or JSONResponse({"ok": False, "error": "invalid_body"}, status_code=400)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "callback payload must be a JSON object"}, status_code=400)

        headers = {k.lower(): v for k, v in request.headers.items()}
        ok, reason, effective = verify_feishu_callback(
            body,
            raw_body=raw,
            headers=headers,
            verification_token=cfg.feishu_verification_token,
            encrypt_key=cfg.feishu_encrypt_key,
            max_skew_seconds=cfg.max_skew_seconds,
        )
        if not ok:
            return JSONResponse({"ok": False, "error": reason}, status_code=401)
        if effective.get("type") == "url_verification" and effective.get("challenge"):
            return JSONResponse({"challenge": effective["challenge"]})

        # Enforce operator and optional tenant authorization (fail-closed if allowlist is empty)
        ev_obj = effective.get("event") if isinstance(effective.get("event"), dict) else {}
        op_obj = ev_obj.get("operator") if isinstance(ev_obj.get("operator"), dict) else {}
        actor_id = str(
            op_obj.get("open_id")
            or op_obj.get("user_id")
            or effective.get("open_id")
            or effective.get("user_id")
            or ""
        ).strip()
        if not cfg.allowed_feishu_users or actor_id not in cfg.allowed_feishu_users:
            return JSONResponse({"ok": False, "error": "unauthorized Feishu operator"}, status_code=403)
        hdr_obj = effective.get("header") if isinstance(effective.get("header"), dict) else {}
        tenant_key = str(hdr_obj.get("tenant_key") or effective.get("tenant_key") or "").strip()
        if cfg.allowed_feishu_tenants and tenant_key not in cfg.allowed_feishu_tenants:
            return JSONResponse({"ok": False, "error": "unauthorized Feishu tenant"}, status_code=403)

        cb_id = str(hdr_obj.get("event_id") or headers.get("x-lark-request-nonce") or "").strip()
        now = time.time()
        _prune_seen(cfg._seen_callbacks, cfg.max_skew_seconds, now)
        if cb_id and cb_id in cfg._seen_callbacks:
            return JSONResponse({"toast": {"type": "warning", "content": "Duplicate callback ignored"}})

        action = effective.get("action") if isinstance(effective.get("action"), dict) else ev_obj.get("action")
        val = action.get("value") if isinstance(action, dict) else None
        if not isinstance(val, dict):
            return JSONResponse({"ok": False, "error": "missing_action_value"}, status_code=400)

        status_code, res = await _resolve_dispatchd_approval(cfg, val)
        if status_code == 200:
            if cb_id:
                cfg._seen_callbacks[cb_id] = now
            return JSONResponse({
                "toast": {"type": "success", "content": f"Gate resolved: {val.get('choice')}"},
                "result": res,
            })
        if status_code == 409:
            return JSONResponse(
                {"toast": {"type": "warning", "content": "Approval gate already resolved or stale version"}, "result": res},
                status_code=200,
            )
        if status_code in (400, 403):
            return JSONResponse({"ok": False, "result": res}, status_code=status_code)
        return JSONResponse({"ok": False, "status": status_code, "result": res}, status_code=502)

    @app.post("/callbacks/slack")
    async def callbacks_slack(request: Request) -> JSONResponse:
        raw, err_resp = await _read_bounded_body(request)
        if err_resp is not None or raw is None:
            return err_resp or JSONResponse({"ok": False, "error": "invalid_body"}, status_code=400)
        ts = request.headers.get("x-slack-request-timestamp", "")
        sig = request.headers.get("x-slack-signature", "")
        ok, reason = verify_slack_signature(
            cfg.slack_signing_secret, ts, raw, sig, max_skew_seconds=cfg.max_skew_seconds
        )
        if not ok:
            return JSONResponse({"ok": False, "error": reason}, status_code=401)
        try:
            parsed_form = urllib.parse.parse_qs(raw.decode("utf-8"))
        except UnicodeDecodeError:
            return JSONResponse({"ok": False, "error": "invalid_encoding"}, status_code=400)
        payload_list = parsed_form.get("payload")
        if not payload_list:
            return JSONResponse({"ok": False, "error": "missing_payload_field"}, status_code=400)
        try:
            payload = json.loads(payload_list[0])
        except ValueError:
            return JSONResponse({"ok": False, "error": "invalid_slack_payload"}, status_code=400)
        if not isinstance(payload, dict) or payload.get("type") != "block_actions":
            return JSONResponse({"ok": False, "error": "unsupported Slack interaction type"}, status_code=400)

        user_obj = payload.get("user") if isinstance(payload.get("user"), dict) else {}
        team_obj = payload.get("team") if isinstance(payload.get("team"), dict) else {}
        actor_id = str(user_obj.get("id") or "").strip()
        team_id = str(team_obj.get("id") or "").strip()
        if not cfg.allowed_slack_users or actor_id not in cfg.allowed_slack_users:
            return JSONResponse({"ok": False, "error": "unauthorized Slack operator"}, status_code=403)
        if cfg.allowed_slack_teams and team_id not in cfg.allowed_slack_teams:
            return JSONResponse({"ok": False, "error": "unauthorized Slack workspace"}, status_code=403)

        actions = payload.get("actions")
        if not isinstance(actions, list) or not actions or not isinstance(actions[0], dict):
            return JSONResponse({"ok": False, "error": "missing Slack action"}, status_code=400)
        action = actions[0]
        if str(action.get("action_id") or "") not in ALLOWED_SLACK_ACTIONS:
            return JSONResponse({"ok": False, "error": "unexpected Slack action_id"}, status_code=400)
        try:
            action_val = json.loads(str(action.get("value") or ""))
        except ValueError:
            return JSONResponse({"ok": False, "error": "invalid Slack action value"}, status_code=400)

        status_code, res = await _resolve_dispatchd_approval(cfg, action_val)
        if status_code == 200:
            return JSONResponse({
                "replace_original": True,
                "text": f"Approval gate resolved: {action_val.get('choice')}",
                "result": res,
            })
        if status_code == 409:
            return JSONResponse({
                "replace_original": False,
                "text": "Approval gate already resolved or stale gate_version.",
                "result": res,
            })
        if status_code in (400, 403):
            return JSONResponse({"ok": False, "result": res}, status_code=status_code)
        return JSONResponse({"ok": False, "status": status_code, "result": res}, status_code=502)

    return app


def _csv_set(raw: str) -> frozenset[str]:
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def load_config_from_env(*, allow_unsigned: bool = False) -> BridgeConfig:
    return BridgeConfig(
        dispatchd_url=os.environ.get("DISPATCHD_URL", "http://127.0.0.1:8420"),
        dispatchd_server_key=os.environ.get("DISPATCHD_SERVER_KEY", ""),
        webhook_secret=os.environ.get("DISPATCHD_WEBHOOK_SECRET", ""),
        allow_unsigned=allow_unsigned,
        feishu_app_webhook_url=os.environ.get("FEISHU_APP_WEBHOOK_URL", ""),
        feishu_verification_token=os.environ.get("FEISHU_VERIFICATION_TOKEN", ""),
        feishu_encrypt_key=os.environ.get("FEISHU_ENCRYPT_KEY", ""),
        allowed_feishu_users=_csv_set(os.environ.get("ALLOWED_FEISHU_USERS", "")),
        allowed_feishu_tenants=_csv_set(os.environ.get("ALLOWED_FEISHU_TENANTS", "")),
        slack_webhook_url=os.environ.get("SLACK_WEBHOOK_URL", ""),
        slack_signing_secret=os.environ.get("SLACK_SIGNING_SECRET", ""),
        allowed_slack_users=_csv_set(os.environ.get("ALLOWED_SLACK_USERS", "")),
        allowed_slack_teams=_csv_set(os.environ.get("ALLOWED_SLACK_TEAMS", "")),
    )


def main(argv: list[str] | None = None) -> int:
    import uvicorn

    parser = argparse.ArgumentParser(description="Run Feishu/Slack interactive approval card bridge for dispatchd.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8430)
    parser.add_argument(
        "--allow-unsigned",
        action="store_true",
        help="Dev-only: allow unsigned /hooks/dispatchd requests when DISPATCHD_WEBHOOK_SECRET is unset",
    )
    ns = parser.parse_args(argv)
    cfg = load_config_from_env(allow_unsigned=ns.allow_unsigned)
    if not cfg.webhook_secret and not cfg.allow_unsigned:
        raise SystemExit("Refusing to start without DISPATCHD_WEBHOOK_SECRET (pass --allow-unsigned for local dev only).")
    app = create_bridge_app(cfg)
    uvicorn.run(app, host=ns.host, port=ns.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
