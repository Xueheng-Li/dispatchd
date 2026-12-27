"""Pure standard-library executor CLI (``dispatchd-cli``) for low-frequency reporting.

Design principles:
1. Zero third-party dependencies for millisecond startup; works offline for
   ``--help``, ``catalog``, and ``tool list/help``.
2. Online calls authenticate strictly via the per-task ``0600`` runtime token
   file (``DISPATCHD_CLI_AUTH_FILE``) against loopback HTTP only
   (``127.0.0.1`` / ``localhost``), bypassing outbound proxies.
3. Resident safety-boundary tools (``submit_report``, ``ask_user``,
   ``credential_use``, ``push_qr_login``) remain on the executor MCP surface.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_URL = "http://127.0.0.1:8420/v1/cli/exec"

OFFLINE_CATALOG: dict[str, dict[str, str]] = {
    "report_progress": {
        "domain": "progress",
        "action": "update",
        "summary": "Update task step progress and estimated remaining minutes",
        "usage": "dispatchd-cli progress update --done N --total M [--current TEXT] [--plan JSON_OR_CSV] [--note TEXT] [--remaining-minutes F]",
    },
    "report_file": {
        "domain": "file",
        "action": "report",
        "summary": "Register an existing artifact file on the current task",
        "usage": "dispatchd-cli file report --path /abs/path [--description TEXT] [--deliverable true|false]",
    },
    "wait_answer": {
        "domain": "ask",
        "action": "wait",
        "summary": "Wait for the owner's response to a pending ask_user question (max 50s)",
        "usage": "dispatchd-cli ask wait [--timeout-seconds N]",
    },
    "get_report": {
        "domain": "report",
        "action": "get",
        "summary": "Read the persisted markdown report for the current task",
        "usage": "dispatchd-cli report get [--round N]",
    },
    "task_status": {
        "domain": "task",
        "action": "status",
        "summary": "Inspect status and metadata for the current task",
        "usage": "dispatchd-cli task status",
    },
    "get_credential_meta": {
        "domain": "cred",
        "action": "get",
        "summary": "Look up non-secret credential metadata by handle or system name",
        "usage": "dispatchd-cli cred get --system NAME",
    },
}


def validate_loopback_url(url: str) -> str:
    """Permit only loopback HTTP URLs so runtime task tokens never leave the host."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "http" or host not in ("127.0.0.1", "localhost"):
        raise ValueError(f"dispatchd-cli only connects to loopback HTTP endpoints, refused: {url}")
    return url


def load_auth(auth_file: str | None = None) -> tuple[str, str, str]:
    """Load ``(url, token, task_id)`` from the per-task runtime auth file or env."""
    path_str = (auth_file or "").strip() or os.environ.get("DISPATCHD_CLI_AUTH_FILE", "").strip()
    if path_str:
        p = Path(path_str)
        url = ""
        token = ""
        task_id = ""
        if p.is_file() and not p.is_symlink():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    url = str(data.get("url") or "").strip()
                    token = str(data.get("token") or "").strip()
                    task_id = str(data.get("task_id") or "").strip()
            except (OSError, ValueError):
                pass
        return url or DEFAULT_URL, token, task_id
    return (
        os.environ.get("DISPATCHD_CLI_URL", "").strip() or DEFAULT_URL,
        os.environ.get("DISPATCHD_CLI_TOKEN", "").strip(),
        os.environ.get("DISPATCHD_CLI_TASK_ID", "").strip(),
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so runtime bearer tokens can never leak off-host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"refusing HTTP redirect ({code}) to prevent bearer token leakage",
            headers,
            fp,
        )


def http_json(
    method: str,
    url: str,
    *,
    token: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 65.0,
) -> tuple[int, dict[str, Any]]:
    try:
        url = validate_loopback_url(url)
    except ValueError as exc:
        return 400, {"ok": False, "error": "invalid_url", "message": str(exc)}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return int(resp.status), json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw.strip() else {"ok": False, "error": f"http_{exc.code}"}
        except ValueError:
            body = {"ok": False, "error": f"http_{exc.code}", "message": raw[:400]}
        return int(exc.code), body
    except urllib.error.URLError as exc:
        return 503, {"ok": False, "error": "unreachable", "message": f"cannot reach dispatchd: {exc.reason}"}


def _parse_bool(val: str | None) -> bool | None:
    if val is None:
        return None
    low = val.strip().lower()
    if low in ("true", "1", "yes", "on"):
        return True
    if low in ("false", "0", "no", "off"):
        return False
    raise argparse.ArgumentTypeError("boolean flag must be true or false")


def _parse_plan(raw: str | None) -> list[str] | None:
    if raw is None or not raw.strip():
        return None
    s = raw.strip()
    if s.startswith("["):
        arr = json.loads(s)
        if not isinstance(arr, list):
            raise ValueError("--plan must be a JSON array or comma-separated list")
        return [str(x) for x in arr]
    return [x.strip() for x in s.split(",") if x.strip()]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="dispatchd-cli",
        description="Zero-dependency executor CLI for low-frequency dispatchd reporting.",
    )
    p.add_argument("--auth-file", default=None, help="Path to 0600 per-task cli_auth.json")
    p.add_argument("--task-id", dest="global_task_id", default=None, help="Optional explicit task_id")
    sub = p.add_subparsers(dest="domain", required=True)

    p_cat = sub.add_parser("catalog", help="List offline command catalog")
    p_cat.add_argument("--json", action="store_true", dest="as_json")

    p_tool = sub.add_parser("tool", help="Discover and invoke CLI tools")
    t_sub = p_tool.add_subparsers(dest="action", required=True)
    p_tl = t_sub.add_parser("list", help="List available CLI tools")
    p_tl.add_argument("--json", action="store_true", dest="as_json")
    p_tl.add_argument("--offline", action="store_true")
    p_th = t_sub.add_parser("help", help="Inspect one CLI tool")
    p_th.add_argument("name")
    p_th.add_argument("--offline", action="store_true")
    p_tc = t_sub.add_parser("call", help="Invoke a tool by name with JSON args")
    p_tc.add_argument("name")
    p_tc.add_argument("--args-json", default="{}")

    p_prog = sub.add_parser("progress", help="Update task progress")
    pr_sub = p_prog.add_subparsers(dest="action", required=True)
    p_pu = pr_sub.add_parser("update", help="Update completed/total steps")
    p_pu.add_argument("--done", type=int, required=True)
    p_pu.add_argument("--total", type=int, required=True)
    p_pu.add_argument("--current", default=None)
    p_pu.add_argument("--plan", default=None)
    p_pu.add_argument("--note", default=None)
    p_pu.add_argument("--remaining-minutes", type=float, default=None)

    p_file = sub.add_parser("file", help="Register artifact files")
    f_sub = p_file.add_subparsers(dest="action", required=True)
    p_fr = f_sub.add_parser("report", help="Register an output file")
    p_fr.add_argument("--path", required=True)
    p_fr.add_argument("--description", default=None)
    p_fr.add_argument("--deliverable", type=_parse_bool, default=None)

    p_ask = sub.add_parser("ask", help="Wait for owner answer")
    a_sub = p_ask.add_subparsers(dest="action", required=True)
    p_aw = a_sub.add_parser("wait", help="Wait for answer to pending ask_user")
    p_aw.add_argument("--timeout-seconds", type=int, default=None)

    p_rep = sub.add_parser("report", help="Inspect persisted report")
    r_sub = p_rep.add_subparsers(dest="action", required=True)
    p_rg = r_sub.add_parser("get", help="Fetch report markdown")
    p_rg.add_argument("--round", type=int, default=None, dest="round_no")

    p_task = sub.add_parser("task", help="Inspect current task")
    tk_sub = p_task.add_subparsers(dest="action", required=True)
    tk_sub.add_parser("status", help="Show current task status")

    p_cred = sub.add_parser("cred", help="Query non-secret credential metadata")
    c_sub = p_cred.add_subparsers(dest="action", required=True)
    p_cg = c_sub.add_parser("get", help="Get credential metadata by handle/system")
    p_cg.add_argument("--system", required=True)

    return p


def _drop_none(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


def main(argv: list[str] | None = None) -> int:
    if os.name == "nt":
        for stream in (sys.stdout, sys.stderr):
            reconf = getattr(stream, "reconfigure", None)
            if callable(reconf):
                try:
                    reconf(encoding="utf-8", errors="replace")
                except Exception:  # noqa: BLE001
                    pass
    parser = build_parser()
    ns = parser.parse_args(argv)

    if ns.domain == "catalog":
        if ns.as_json:
            print(json.dumps(OFFLINE_CATALOG, ensure_ascii=False, indent=2))
        else:
            for name, meta in OFFLINE_CATALOG.items():
                print(f"  {meta['domain']:10s} {meta['action']:10s} ({name}) - {meta['summary']}")
        return 0

    url, token, bound_tid = load_auth(ns.auth_file)
    task_id = ns.global_task_id or bound_tid

    if ns.domain == "tool" and ns.action == "list":
        if ns.offline or not token:
            if ns.as_json:
                print(json.dumps({"ok": True, "offline": True, "tools": OFFLINE_CATALOG}, ensure_ascii=False, indent=2))
            else:
                for name, meta in OFFLINE_CATALOG.items():
                    print(f"{name}: {meta['summary']}")
            return 0
        status, body = http_json("GET", f"{url.rstrip('/')}/tools", token=token)
        print(json.dumps(body, ensure_ascii=False, indent=2))
        return 0 if status < 400 else 1

    if ns.domain == "tool" and ns.action == "help":
        meta = OFFLINE_CATALOG.get(ns.name)
        if meta is None:
            print(json.dumps({"ok": False, "error": "tool_not_found", "name": ns.name}, ensure_ascii=False))
            return 1
        print(json.dumps({"ok": True, "tool": {"name": ns.name, **meta}}, ensure_ascii=False, indent=2))
        return 0

    tool_name = ""
    args: dict[str, Any] = {}
    try:
        if ns.domain == "tool" and ns.action == "call":
            tool_name = ns.name
            parsed_args = json.loads(ns.args_json)
            if not isinstance(parsed_args, dict):
                raise ValueError("--args-json must decode to a JSON object")
            args = parsed_args
        elif ns.domain == "progress" and ns.action == "update":
            tool_name = "report_progress"
            args = _drop_none({
                "task_id": task_id or None,
                "done": ns.done,
                "total": ns.total,
                "current": ns.current,
                "plan": _parse_plan(ns.plan),
                "note": ns.note,
                "remaining_minutes": ns.remaining_minutes,
            })
        elif ns.domain == "file" and ns.action == "report":
            tool_name = "report_file"
            args = _drop_none({
                "task_id": task_id or None,
                "path": ns.path,
                "description": ns.description,
                "deliverable": ns.deliverable,
            })
        elif ns.domain == "ask" and ns.action == "wait":
            tool_name = "wait_answer"
            args = _drop_none({"task_id": task_id or None, "timeout_seconds": ns.timeout_seconds})
        elif ns.domain == "report" and ns.action == "get":
            tool_name = "get_report"
            args = _drop_none({"task_id": task_id or None, "round_no": ns.round_no})
        elif ns.domain == "task" and ns.action == "status":
            tool_name = "task_status"
            args = _drop_none({"task_id": task_id or None})
        elif ns.domain == "cred" and ns.action == "get":
            tool_name = "get_credential_meta"
            args = {"handle_or_system": ns.system}
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": "invalid_arguments", "message": str(exc)}, ensure_ascii=False))
        return 1

    status, body = http_json("POST", url, token=token, payload={"tool": tool_name, "arguments": args})
    print(json.dumps(body, ensure_ascii=False, indent=2))
    return 0 if status < 400 and body.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
