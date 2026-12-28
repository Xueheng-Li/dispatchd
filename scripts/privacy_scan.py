#!/usr/bin/env python3
"""Eight-category privacy and private-environment leak scanner for dispatchd.

Scans working/tracked text files and git history (commit messages and full
patch diffs, excluding Git author/committer header emails so external PR
contributors and GitHub merge commits are not blocked) across eight structural
and operator-configurable categories without embedding any real personal strings
or private host identifiers in the public repository:

1. Personal and family names/honorifics (via operator-private --rules-file)
2. Institutional email domains and private domains
3. Private host profile/service identifiers (via operator-private --rules-file)
4. Hardcoded personal absolute directory paths (``/Users/<name>/``, ``/home/<name>/``)
5. Personal email addresses on consumer mail providers
6. Private RFC 1918 LAN and overlay IPv4 addresses (RFC 5737 documentation ranges allowed)
7. Personal hardware labels and private voice identifiers (via operator-private --rules-file)
8. Hardcoded proxy environment assignments pointing at loopback ports

Operators can pass ``--rules-file /path/to/private-terms.json`` (or set
``DISPATCHD_PRIVACY_RULES``) to enforce additional local literal blocklists
before publishing without committing private strings to the public repo.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".eggs",
    "htmlcov",
    "dist",
    "build",
    "tmp",
})
SKIP_FILES: frozenset[str] = frozenset({".git"})

CATEGORIES: tuple[str, ...] = (
    "1_personal_and_family_names",
    "2_private_domains_and_org",
    "3_private_profile_hardcodes",
    "4_personal_directories",
    "5_usernames_emails_labels",
    "6_private_lan_and_overlay_ips",
    "7_personal_devices_and_voices",
    "8_local_proxy_ports_and_nodes",
)

# Purely structural public regex rules (zero private or host-specific literals).
_STRUCTURAL_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "2_private_domains_and_org",
        "institutional_email_domain",
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.(?:edu(?:\.[a-z]{2})?|ac\.[a-z]{2})\b", re.I),
    ),
    (
        "4_personal_directories",
        "hardcoded_user_home_path",
        re.compile(r"/(?:Users|home)/(?!runner\b|ubuntu\b|user\b|operator\b|example\b)[A-Za-z0-9._-]+/"),
    ),
    (
        "5_usernames_emails_labels",
        "personal_email_address",
        re.compile(
            r"\b[A-Za-z0-9._%+-]+@(?!example\.(?:com|org|net|invalid|test)\b|dispatchd\.invalid\b|users\.noreply\.github\.com\b)"
            r"(?:outlook\.com|gmail\.com|icloud\.com|qq\.com|163\.com|foxmail\.com)\b",
            re.I,
        ),
    ),
    (
        "6_private_lan_and_overlay_ips",
        "rfc1918_private_ipv4",
        re.compile(
            r"\b(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
            r"172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3})\b"
        ),
    ),
    (
        "8_local_proxy_ports_and_nodes",
        "hardcoded_loopback_proxy_url",
        re.compile(
            r"\b(?:HTTP_PROXY|HTTPS_PROXY|ALL_PROXY|ACP_PROXY_URL)\s*[:=]\s*['\"]?"
            r"(?:https?|socks5h?)://(?:127\.0\.0\.1|localhost):\d{2,5}\b",
            re.I,
        ),
    ),
)


def load_extra_rules(rules_file: Path | None) -> dict[str, tuple[str, ...]]:
    """Load optional operator-private literal blocklist JSON ``{category: [terms...]}``."""
    target = rules_file
    if target is None:
        env_p = os.environ.get("DISPATCHD_PRIVACY_RULES", "").strip()
        if env_p:
            target = Path(env_p).expanduser()
    if target is None or not target.is_file():
        return {}
    raw = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError("privacy rules file must contain a JSON object mapping category -> list[str]")
    out: dict[str, tuple[str, ...]] = {}
    for cat, terms in raw.items():
        if isinstance(terms, list):
            out[str(cat)] = tuple(str(t) for t in terms if str(t).strip())
    return out


def _scan_text(
    text: str,
    source: str,
    extra_literals: Mapping[str, tuple[str, ...]],
) -> list[dict[str, object]]:
    findings: list[dict[str, object]] = []
    for cat, rule_name, pat in _STRUCTURAL_RULES:
        for match in pat.finditer(text):
            line_no = text.count("\n", 0, match.start()) + 1
            findings.append({
                "category": cat,
                "source": source,
                "line": line_no,
                "rule": rule_name,
            })
    lower_text = text.lower()
    for cat, terms in extra_literals.items():
        for idx, term in enumerate(terms):
            if term.lower() in lower_text:
                line_no = 1
                for ln, line in enumerate(text.splitlines(), 1):
                    if term.lower() in line.lower():
                        line_no = ln
                        break
                findings.append({
                    "category": cat,
                    "source": source,
                    "line": line_no,
                    "rule": f"extra_literal#{idx}",
                })
    return findings


def _iter_repo_files(root: Path) -> list[Path]:
    """Enumerate files to scan, aligning with ``.gitignore`` inside Git repos.

    When *root* is a Git checkout (``.git`` exists) and ``git`` is available,
    uses ``git ls-files -z --cached --others --exclude-standard`` so ignored
    local artifacts (such as ``.venv/``) do not cause false positives while
    unignored files and force-staged (``git add -f``) files are still scanned.
    Falls back to a pruned ``os.walk`` filtered by ``SKIP_DIRS`` for non-Git
    directories or when ``git`` is unavailable.
    """
    if (root / ".git").exists():
        git_bin = shutil.which("git")
        if git_bin:
            try:
                proc = subprocess.run(
                    [git_bin, "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                    capture_output=True,
                    check=False,
                )
            except OSError:
                proc = None
            if proc is not None and proc.returncode == 0:
                rel_paths = sorted({
                    chunk.decode("utf-8", errors="surrogateescape")
                    for chunk in proc.stdout.split(b"\x00")
                    if chunk
                })
                out: list[Path] = []
                for rel in rel_paths:
                    p = root / rel
                    if p.name in SKIP_FILES or p.is_symlink() or not p.is_file():
                        continue
                    out.append(p)
                return out

    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in SKIP_DIRS and not d.endswith(".egg-info")
        )
        base = Path(dirpath)
        for fname in sorted(filenames):
            if fname in SKIP_FILES:
                continue
            p = base / fname
            if p.is_symlink() or not p.is_file():
                continue
            files.append(p)
    return files


def scan_repo(
    repo_root: Path,
    *,
    check_git: bool = False,
    rules_file: Path | None = None,
) -> dict[str, object]:
    root = repo_root.expanduser().resolve()
    extra = load_extra_rules(rules_file)
    findings: list[dict[str, object]] = []
    files_scanned = 0

    for path in _iter_repo_files(root):
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue
        text = raw.decode("utf-8", errors="ignore")
        rel = path.relative_to(root).as_posix().encode("utf-8", errors="replace").decode("utf-8")
        files_scanned += 1
        findings.extend(_scan_text(text, rel, extra))

    git_commits_scanned = 0
    if check_git and (root / ".git").exists():
        # Scan commit messages and full patch diffs (excluding Git author/committer header
        # emails); use ASCII record-separator framing constructed dynamically so the
        # delimiter never appears in this file's own source.
        sep = chr(30) + "DISPATCHD_GIT_REC" + chr(31)
        git_bin = shutil.which("git") or "git"
        proc = subprocess.run(
            [
                git_bin,
                "-C",
                str(root),
                "log",
                "--all",
                "-p",
                "--no-color",
                f"--format={sep}%n%H%n%B",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            chunks = [c for c in proc.stdout.split(sep) if c.strip()]
            git_commits_scanned = len(chunks)
            for chunk in chunks:
                first_line = chunk.strip().splitlines()[0]
                findings.extend(_scan_text(chunk, f"git:{first_line[:12]}", extra))

    structural_cats = sorted({cat for cat, _rule, _pat in _STRUCTURAL_RULES})
    active_cats = sorted(set(structural_cats) | set(extra))
    return {
        "ok": len(findings) == 0,
        "repo": str(root),
        "files_scanned": files_scanned,
        "git_commits_scanned": git_commits_scanned,
        "categories_checked": len(CATEGORIES),
        "structural_categories_checked": len(structural_cats),
        "active_categories_checked": len(active_cats),
        "extra_rule_categories": sorted(extra),
        "finding_count": len(findings),
        "findings": findings,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan dispatchd repo for eight privacy leak categories.")
    parser.add_argument("--repo", default=".", help="Repository root path")
    parser.add_argument("--check-git", action="store_true", help="Also scan git commit messages and full patch diffs")
    parser.add_argument("--rules-file", default=None, help="Optional JSON file with extra private literal rules")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output")
    ns = parser.parse_args(argv)
    rf = Path(ns.rules_file).expanduser() if ns.rules_file else None
    report = scan_repo(Path(ns.repo), check_git=ns.check_git, rules_file=rf)
    if ns.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if report["ok"] else "FAIL"
        print(
            f"[privacy_scan] {status}: scanned {report['files_scanned']} files, "
            f"{report['git_commits_scanned']} commits, findings={report['finding_count']}"
        )
        for item in report["findings"]:  # type: ignore[union-attr]
            print(f"  - {item['category']} @ {item['source']}:{item['line']} ({item['rule']})")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
