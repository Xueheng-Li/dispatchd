# Feishu / Slack Webhook + Interactive Approval Cards (5-Minute Quickstart)

Connect `dispatchd` to **Feishu / Lark** or **Slack** so authorized operators
receive completion alerts and **interactive approval cards** with clickable
**Approve Once** and **Deny** buttons protected by `gate_version` optimistic
locking and operator allowlists.

> **Important Feishu bot note**: Feishu custom group webhooks
> (`open-apis/bot/v2/hook/...`) are notification-only and do not send
> interactive button callbacks. Interactive approval cards require a **Feishu
> App Bot** (Card JSON 2.0 `behaviors: [{"type": "callback"}]` + configured
> card callback URL, optionally with `FEISHU_ENCRYPT_KEY` AES-256-CBC callback
> encryption).

## Architecture

```
  dispatchd (127.0.0.1:8420)
     │
     │  1. Signed Webhook (X-Dispatchd-Timestamp + X-Dispatchd-Signature)
     │     event: task.needs_approval / task.needs_answer / task.completed
     ▼
  bridge_server.py (127.0.0.1:8430)
     │
     ├──► Renders Feishu Card JSON 2.0 (column_set + callback buttons)
     ├──► Renders Slack Block Kit Interactive Message (blocks=[...])
     │
     │  2. Authorized operator clicks Approve / Deny in Feishu or Slack
     │     POST /callbacks/feishu  (signature/token + optional decrypt + operator allowlist)
     │     POST /callbacks/slack   (v0 HMAC-SHA256 + block_actions + operator allowlist)
     ▼
  POST http://127.0.0.1:8420/v1/tasks/{task_id}/approval
  {"choice": "once"|"deny", "approval_id": "...", "gate_version": N}
```

## Step 1: Start `dispatchd` with Signed Webhooks

Generate strong local secrets and start `dispatchd` with
[dispatchd.webhook.example.yaml](dispatchd.webhook.example.yaml):

**macOS / Linux:**

```bash
export DISPATCHD_SERVER_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export DISPATCHD_WEBHOOK_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
dispatchd serve --config examples/chat-webhook-cards/dispatchd.webhook.example.yaml
```

**Windows (PowerShell):**

```powershell
$env:DISPATCHD_SERVER_KEY = python -c "import secrets; print(secrets.token_urlsafe(32))"
$env:DISPATCHD_WEBHOOK_SECRET = python -c "import secrets; print(secrets.token_urlsafe(32))"
dispatchd serve --config examples\chat-webhook-cards\dispatchd.webhook.example.yaml
```

## Step 2: Start the Chat Approval Card Bridge

The bridge **fails closed** if `DISPATCHD_WEBHOOK_SECRET` is unset or if
operator allowlists (`ALLOWED_FEISHU_USERS` / `ALLOWED_SLACK_USERS`) are empty.
Do not expose `/hooks/dispatchd` to the public internet; only expose the
callback routes (`/callbacks/feishu`, `/callbacks/slack`) behind TLS if needed.

```bash
export DISPATCHD_URL="http://127.0.0.1:8420"
# Reuse the same DISPATCHD_SERVER_KEY and DISPATCHD_WEBHOOK_SECRET exported in Step 1

# Feishu App Bot callback verification & operator allowlist
export FEISHU_VERIFICATION_TOKEN="replace-with-feishu-verification-token"
export FEISHU_ENCRYPT_KEY="replace-with-feishu-encrypt-key"
export ALLOWED_FEISHU_USERS="ou_replace_with_operator_open_id"
export ALLOWED_FEISHU_TENANTS="replace-with-tenant-key"

# Slack Interactivity verification & operator allowlist
export SLACK_SIGNING_SECRET="replace-with-slack-signing-secret"
export ALLOWED_SLACK_USERS="U_REPLACE_WITH_OPERATOR_ID"
export ALLOWED_SLACK_TEAMS="T_REPLACE_WITH_TEAM_ID"

python examples/chat-webhook-cards/bridge_server.py --host 127.0.0.1 --port 8430
```

## Step 3: Verify Locally (Offline End-to-End Self-Test)

Run the bundled self-test, which starts both a real `dispatchd` daemon (with a
mock ACP agent requesting tool permissions) and `bridge_server.py`:

- Rejects unsigned and tampered `X-Dispatchd-Signature` payloads with HTTP `401`.
- Verifies AES-256-CBC encrypted Feishu `url_verification` handshake.
- Rejects unauthorized operator clicks with HTTP `403`.
- Clicks **Approve Once** via Feishu Card JSON 2.0 callback, checks stale replay
  conflict protection, and verifies signed `task.completed` delivery.
- Clicks **Deny** via signed Slack `v0=` `block_actions` callback on a second
  task and verifies `reject_once` propagation.

```bash
python examples/chat-webhook-cards/verify_webhook_cards.py --self-test
```
