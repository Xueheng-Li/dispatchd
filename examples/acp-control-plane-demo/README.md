# Single-Session ACP CLI vs `dispatchd` Control Plane Demo

This runnable offline demonstration contrasts **direct single-session stdio ACP
invocation** (typical of lightweight CLI wrappers) against **`dispatchd`'s
headless multi-agent control plane** driving the exact same ACP worker script.

## What the Comparison Proves

| Capability | Direct Single-Session ACP CLI | `dispatchd` Control Plane |
|:--|:--|:--|
| Prerequisite DAG handoff (`depends_on`) | None (caller must poll and glue manually) | Automatic handoff from parent summary to child prompt |
| Deterministic approval gate | Pass-through or coarse trust mode | Shell-tokenized 3-tier gate (`allow` / `hard_deny` / `ask` with `gate_version`) |
| Mid-run steering | None during in-flight turn | `steer()` queues or delivers without losing turns |
| Completion callbacks & SSE | Stdio NDJSON only | Signed HMAC-SHA256 webhooks + `/v1/events` SSE |
| State persistence across planned restart | Lost when wrapper exits | Atomic SQLite WAL ledger + exit-75 one-shot hot restart |

## Run Offline

```bash
python examples/acp-control-plane-demo/demo_compare.py
```

The script emits a structured JSON comparison summary against a real subprocess
stdio JSON-RPC 2.0 ACP agent:

- **Live measured checks**: prerequisite DAG handoff, shell-tokenized 3-tier
  approval gate + audit ledger, mid-run steering, cryptographically verified
  HMAC-SHA256 webhook deliveries, live `EventBus` SSE event capture, and
  fresh SQLite WAL reopen verification.
- **In-process simulation**: planned exit-75 marker creation via `SelfRestart`
  (real subprocess exit-code `75` termination is verified separately in
  `tests/test_integrations_and_templates.py`).
- **Illustrative baseline**: direct single-session ACP invocation omits a
  central scheduler, DAG queue, webhook gateway, and persistent ledger.
