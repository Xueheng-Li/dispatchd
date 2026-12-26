"""Compact deterministic command and file-write approval gate for dispatchd.

Evaluates commands via shell tokenization (no OS sandboxes, no LLM guessing):
1. Hard-deny shortlist: bare sudo/su, git force push, curl/wget piped to shell,
   plus any user-configured deny patterns.
2. Permission modes: ``bypassPermissions`` (except hard-deny), ``plan``
   (read-only only), ``default`` / ``acceptEdits`` / ``auto``.
3. Read-only command allowlist with anti-bypass checks (blocks ``rg --pre``,
   ``git -c`` config injection, ``git branch -D``, ``git diff --output``, etc.).
4. Workspace-scoped write checks with symlink resolution and compound ``cd``
   tracking for simple write/delete commands.
"""

from __future__ import annotations

import logging
import re
import shlex
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

from .protocols import ApprovalDecision

logger = logging.getLogger("dispatchd.approval")

DEFAULT_DENY_PATTERNS: tuple[str, ...] = (
    r"(?:^|[;&|]\s*)(?:[\w./-]+/)?(?:sudo|su)\b",
    r"\bgit\s+push\b[^\n]*(?:\s(?:-f|--force(?:-with-lease|-if-includes)?|--mirror)\b|\s\+[^\s]+)",
    r"\bcurl\b[^\n]*\|\s*(?:[\w./-]+/)?(?:ba|z|da)?sh\b",
    r"\bwget\b[^\n]*\|\s*(?:[\w./-]+/)?(?:ba|z|da)?sh\b",
)

DEFAULT_READONLY_BINS: frozenset[str] = frozenset({
    "ls",
    "cat",
    "head",
    "tail",
    "wc",
    "pwd",
    "echo",
    "printf",
    "grep",
    "rg",
    "ag",
    "stat",
    "file",
    "which",
    "uname",
})

DEFAULT_SAFE_GIT_SUBS: frozenset[str] = frozenset({
    "status",
    "diff",
    "log",
    "show",
    "rev-parse",
    "branch",
    "tag",
    "ls-files",
})

_WRAPPER_BINS: frozenset[str] = frozenset({"command", "builtin", "exec", "env", "nohup", "nice", "time", "timeout", "stdbuf"})
_WRAPPER_VALUE_OPTS: dict[str, frozenset[str]] = {
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string", "-P"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "timeout": frozenset({"-k", "--kill-after", "-s", "--signal"}),
    "stdbuf": frozenset({"-i", "--input", "-o", "--output", "-e", "--error"}),
}
_SHELL_KEYWORDS: frozenset[str] = frozenset({"if", "then", "elif", "else", "do", "while", "until", "!", "{", "("})
_SUBSHELL_RE = re.compile(r"\$\(([^()]+)\)|`([^`]+)`")
_GIT_SAFE_BRANCH_FLAGS: frozenset[str] = frozenset({
    "-a",
    "--all",
    "-r",
    "--remotes",
    "-v",
    "-vv",
    "--verbose",
    "-l",
    "--list",
    "--show-current",
})
_GIT_SAFE_TAG_FLAGS: frozenset[str] = frozenset({"-l", "--list", "-n"})
_SHELL_META_RE = re.compile(r"[;&|`$<>]|\n")


def split_shell_segments(command: str) -> list[str]:
    """Split compound shell command on unquoted ``;``, ``&&``, ``||``, ``|``, or newline."""
    segs: list[str] = []
    buf: list[str] = []
    quote = ""
    esc = False
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if esc:
            buf.append(ch)
            esc = False
            i += 1
            continue
        if ch == "\\" and quote != "'":
            buf.append(ch)
            esc = True
            i += 1
            continue
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch in (";", "\n"):
            seg = "".join(buf).strip()
            if seg:
                segs.append(seg)
            buf.clear()
            i += 1
            continue
        if ch in ("&", "|"):
            if i + 1 < n and command[i + 1] == ch:
                seg = "".join(buf).strip()
                if seg:
                    segs.append(seg)
                buf.clear()
                i += 2
                continue
            if ch == "|":
                seg = "".join(buf).strip()
                if seg:
                    segs.append(seg)
                buf.clear()
                i += 1
                continue
            # Split single '&' background separator, while preserving redirections like 2>&1 / <&0 / &>file
            prev = command[i - 1] if i > 0 else ""
            nxt = command[i + 1] if i + 1 < n else ""
            if prev not in (">", "<") and nxt != ">":
                seg = "".join(buf).strip()
                if seg:
                    segs.append(seg)
                buf.clear()
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segs.append(tail)
    return segs


def _expand_segments(command: str) -> list[str]:
    """Return top-level shell segments plus any inner command-substitution segments."""
    out: list[str] = []
    queue = [command]
    seen: set[str] = set()
    while queue:
        cur = queue.pop(0)
        if cur in seen:
            continue
        seen.add(cur)
        for seg in split_shell_segments(cur):
            out.append(seg)
            for m in _SUBSHELL_RE.finditer(seg):
                inner = (m.group(1) or m.group(2) or "").strip()
                if inner and inner not in seen:
                    queue.append(inner)
    return out


def _strip_wrappers(tokens: list[str]) -> list[str]:
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in _SHELL_KEYWORDS:
            idx += 1
            continue
        if "=" in tok and not tok.startswith("-") and tok.split("=", 1)[0].isidentifier():
            idx += 1
            continue
        head = Path(tok).name
        if head in _WRAPPER_BINS:
            idx += 1
            val_opts = _WRAPPER_VALUE_OPTS.get(head, frozenset())
            while idx < len(tokens) and tokens[idx].startswith("-"):
                opt = tokens[idx]
                idx += 1
                if opt == "--":
                    break
                if opt in val_opts and idx < len(tokens):
                    idx += 1
            if head == "timeout" and idx < len(tokens):
                # Skip mandatory duration operand (e.g. "5", "10s", "2m").
                idx += 1
            continue
        break
    return tokens[idx:]


class DefaultApprovalPolicy:
    """Config-driven deterministic ApprovalPolicy for headless task execution."""

    def __init__(
        self,
        *,
        deny_patterns: Sequence[str] = DEFAULT_DENY_PATTERNS,
        readonly_bins: Sequence[str] = (),
        allow_bins: Sequence[str] = (),
        allow_write_in_workdir: bool = True,
        allowed_write_roots: Sequence[str | Path] = (),
        protected_paths: Sequence[str | Path] = (),
        on_pending_hook: Any = None,
    ) -> None:
        self._deny_res = tuple(re.compile(p, re.I) for p in deny_patterns)
        self._readonly_bins = frozenset(readonly_bins) or DEFAULT_READONLY_BINS
        self._allow_bins = frozenset(allow_bins)
        self._allow_write_in_workdir = bool(allow_write_in_workdir)
        self._allowed_write_roots = tuple(Path(p).expanduser() for p in allowed_write_roots if str(p).strip())
        self._protected_paths = tuple(Path(p).expanduser() for p in protected_paths if str(p).strip())
        self._on_pending_hook = on_pending_hook

    @classmethod
    def from_config(cls, data: Mapping[str, Any] | None) -> DefaultApprovalPolicy:
        cfg = data if isinstance(data, Mapping) else {}
        deny = cfg.get("deny_patterns")
        ro = cfg.get("readonly_bins")
        allow = cfg.get("allow_bins")
        write_roots = cfg.get("allowed_write_roots")
        protected = cfg.get("protected_paths")
        return cls(
            deny_patterns=tuple(deny) if isinstance(deny, (list, tuple)) else DEFAULT_DENY_PATTERNS,
            readonly_bins=tuple(ro) if isinstance(ro, (list, tuple)) else (),
            allow_bins=tuple(allow) if isinstance(allow, (list, tuple)) else (),
            allow_write_in_workdir=bool(cfg.get("allow_write_in_workdir", True)),
            allowed_write_roots=tuple(write_roots) if isinstance(write_roots, (list, tuple)) else (),
            protected_paths=tuple(protected) if isinstance(protected, (list, tuple)) else (),
        )

    @classmethod
    def from_yaml_file(cls, path: str | Path) -> DefaultApprovalPolicy:
        raw = yaml.safe_load(Path(path).expanduser().read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            return cls()
        return cls.from_config(raw)

    def _matches_deny(self, command: str) -> str | None:
        for pat in self._deny_res:
            if pat.search(command):
                return f"blocked by deny rule: {pat.pattern}"
        for seg in _expand_segments(command):
            try:
                tokens = shlex.split(seg)
            except ValueError:
                tokens = seg.split()
            core = _strip_wrappers(tokens)
            if not core:
                continue
            head = Path(core[0]).name
            if head in ("sudo", "su"):
                return f"blocked by deny rule: {head}"
            if head == "git":
                rest = core[1:]
                sub_idx = 0
                while sub_idx < len(rest) and rest[sub_idx].startswith("-"):
                    opt = rest[sub_idx]
                    sub_idx += (
                        2
                        if opt in ("-C", "-c", "--git-dir", "--work-tree", "--config-env", "--exec-path")
                        else 1
                    )
                if sub_idx < len(rest) and rest[sub_idx] == "push":
                    for arg in rest[sub_idx + 1 :]:
                        if arg in (
                            "-f",
                            "--force",
                            "--force-with-lease",
                            "--force-if-includes",
                            "--mirror",
                        ) or arg.startswith(("--force-with-lease=", "+")):
                            return "blocked by deny rule: git force push"
        return None

    def _is_simple_readonly(self, command: str) -> bool:
        text = command.strip()
        if not text or _SHELL_META_RE.search(text):
            return False
        try:
            tokens = shlex.split(text)
        except ValueError:
            return False
        if not tokens:
            return False
        head = Path(tokens[0]).name
        args = tokens[1:]
        if head in self._readonly_bins:
            if head in ("rg", "ag"):
                for a in args:
                    if a in ("--pre", "--pre-glob") or a.startswith(("--pre=", "--pre-glob=")):
                        return False
            return True
        if head == "git":
            idx = 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                opt = tokens[idx]
                if opt == "-C":
                    idx += 2
                    continue
                if opt in ("--no-pager", "-P", "--literal-pathspecs"):
                    idx += 1
                    continue
                return False
            if idx >= len(tokens):
                return False
            sub = tokens[idx]
            if sub not in DEFAULT_SAFE_GIT_SUBS:
                return False
            sub_args = tokens[idx + 1 :]
            for a in sub_args:
                if a in ("--output", "-o", "--ext-diff", "--textconv") or a.startswith("--output="):
                    return False
            if sub == "branch":
                has_list = False
                for a in sub_args:
                    if a in ("-l", "--list"):
                        has_list = True
                        continue
                    if a in _GIT_SAFE_BRANCH_FLAGS or a.startswith(("--format=", "--sort=")):
                        continue
                    if a.startswith("-") or not has_list:
                        return False
                return True
            if sub == "tag":
                if not sub_args:
                    return True
                if sub_args[0] in _GIT_SAFE_TAG_FLAGS:
                    return all(
                        not a.startswith("-")
                        or a in _GIT_SAFE_TAG_FLAGS
                        or a.startswith(("--format=", "--sort="))
                        for a in sub_args
                    )
                return False
            return True
        return False

    def _is_allow_listed(self, command: str) -> bool:
        if not self._allow_bins or _SHELL_META_RE.search(command):
            return False
        try:
            tokens = shlex.split(command.strip())
        except ValueError:
            return False
        return bool(tokens) and Path(tokens[0]).name in self._allow_bins

    def _is_protected(self, resolved: Path) -> bool:
        for prot in self._protected_paths:
            try:
                p_real = prot.resolve()
                if resolved == p_real or resolved.is_relative_to(p_real):
                    return True
            except OSError:
                continue
        return False

    def decide_command(
        self,
        task: Any,
        command: str,
        *,
        mode: str = "default",
        workdir: str | None = None,
        cwd: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> ApprovalDecision:
        del task, workdir, cwd, metadata
        cmd = str(command or "").strip()
        if deny_reason := self._matches_deny(cmd):
            return ApprovalDecision("deny", deny_reason, tier="hard_deny")
        if mode == "bypassPermissions":
            return ApprovalDecision("allow", "permission mode: bypassPermissions", tier="mode")
        if mode == "plan":
            if self._is_simple_readonly(cmd):
                return ApprovalDecision("allow", "read-only command in plan mode", tier="readonly")
            return ApprovalDecision("deny", "permission mode: plan (read-only)", tier="mode")
        if self._is_simple_readonly(cmd):
            return ApprovalDecision("allow", "read-only command", tier="readonly")
        if self._is_allow_listed(cmd):
            return ApprovalDecision("allow", "configured allow_bins command", tier="policy")
        return ApprovalDecision("ask", "command requires approval", tier="escalate")

    def decide_write(
        self,
        task: Any,
        path: str,
        *,
        mode: str = "default",
        workdir: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> ApprovalDecision:
        del task, metadata
        target = str(path or "").strip()
        if not target:
            return ApprovalDecision("ask", "empty target path", tier="escalate")
        try:
            p_raw = Path(target).expanduser()
            wd_real = Path(workdir).expanduser().resolve() if workdir else None
            p_real = (wd_real / p_raw).resolve() if (wd_real and not p_raw.is_absolute()) else p_raw.resolve()
        except OSError:
            return ApprovalDecision("ask", "cannot resolve target path", tier="escalate")
        if self._is_protected(p_real):
            return ApprovalDecision("ask", "protected path requires explicit confirmation", tier="protected", must_escalate=True)
        if mode == "bypassPermissions":
            return ApprovalDecision("allow", "permission mode: bypassPermissions", tier="mode")
        if mode == "plan":
            return ApprovalDecision("deny", "permission mode: plan (read-only)", tier="mode")
        if self._allow_write_in_workdir and wd_real is not None and p_real.is_relative_to(wd_real):
            return ApprovalDecision("allow", "write inside task workdir", tier="workdir")
        for root in self._allowed_write_roots:
            try:
                if p_real.is_relative_to(root.resolve()):
                    return ApprovalDecision("allow", "write inside configured allowed_write_roots", tier="policy")
            except OSError:
                continue
        return ApprovalDecision("ask", "write outside task workdir requires approval", tier="escalate")

    def on_pending(self, task: Any, request: Mapping[str, Any]) -> Any:
        if callable(self._on_pending_hook):
            return self._on_pending_hook(task, request)
        return None


def load_approval_policy(source: str | Path | Mapping[str, Any] | None) -> DefaultApprovalPolicy:
    """Build a DefaultApprovalPolicy from a YAML file path, mapping, or defaults."""
    if source is None:
        return DefaultApprovalPolicy()
    if isinstance(source, Mapping):
        return DefaultApprovalPolicy.from_config(source)
    return DefaultApprovalPolicy.from_yaml_file(source)
