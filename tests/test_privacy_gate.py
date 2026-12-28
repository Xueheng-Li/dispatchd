"""Automated eight-category privacy & secret leak regression gate for dispatchd."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def _load_scanner():
    script = REPO / "scripts" / "privacy_scan.py"
    spec = importlib.util.spec_from_file_location("privacy_scan", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_repo_passes_eight_category_privacy_scan_with_zero_findings() -> None:
    scanner = _load_scanner()
    report = scanner.scan_repo(REPO, check_git=True)
    assert report["ok"] is True, f"Privacy findings detected: {report['findings']}"
    assert report["finding_count"] == 0
    assert report["categories_checked"] == 8
    assert report["files_scanned"] >= 20


def test_scanner_catches_synthetic_leaks_across_all_eight_categories(tmp_path: Path) -> None:
    scanner = _load_scanner()
    workspace = tmp_path / "sample_repo"
    workspace.mkdir()

    # Optional private literal rules file (purely synthetic, never real personal data)
    extra_rules = tmp_path / "private_rules.json"
    extra_rules.write_text(
        json.dumps({
            "1_personal_and_family_names": ["SyntheticOwnerName"],
            "2_private_domains_and_org": ["private-relay.internal"],
            "3_private_profile_hardcodes": ["synthetic-profile-id"],
            "7_personal_devices_and_voices": ["synthetic_voice_sample"],
        }),
        encoding="utf-8",
    )

    # Construct synthetic test fixtures dynamically so this test file itself stays clean.
    samples = {
        "cat1.txt": "Prepared for SyntheticOwnerName",
        "cat2.txt": "contact: faculty@sample" + ".edu.cn or https://private-relay.internal",
        "cat3.txt": "profile = synthetic-profile-id",
        "cat4.txt": "path = " + "/Users/" + "alice" + "/workspace",
        "cat5.txt": "email = alice@" + "outlook.com",
        "cat6.txt": "host = " + "192.168." + "50.10",
        "cat7.txt": "voice = synthetic_voice_sample",
        "cat8.txt": "HTTP_" + "PROXY=http://127.0.0.1:" + "9999",
    }
    for fname, body in samples.items():
        (workspace / fname).write_text(body, encoding="utf-8")

    report = scanner.scan_repo(workspace, check_git=False, rules_file=extra_rules)
    assert report["ok"] is False
    hit_categories = {f["category"] for f in report["findings"]}
    assert len(hit_categories) == 8, f"Expected all 8 categories detected, got {sorted(hit_categories)}"


def test_scanner_check_git_catches_deleted_secret_in_commit_diff(tmp_path: Path) -> None:
    git_bin = shutil.which("git")
    if not git_bin:
        pytest.skip("git executable not available on PATH")
    scanner = _load_scanner()
    repo = tmp_path / "hist_repo"
    repo.mkdir()
    subprocess.run([git_bin, "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(
        [git_bin, "-C", str(repo), "config", "user.name", "Test Bot"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [git_bin, "-C", str(repo), "config", "user.email", "bot@example.invalid"],
        check=True,
        capture_output=True,
    )
    f = repo / "leak.txt"
    f.write_text("internal=" + "192.168." + "88.9\n", encoding="utf-8")
    subprocess.run([git_bin, "-C", str(repo), "add", "leak.txt"], check=True, capture_output=True)
    subprocess.run([git_bin, "-C", str(repo), "commit", "-m", "add"], check=True, capture_output=True)
    # Delete the leaked file in a second commit; --check-git must still catch it in git patch history.
    f.unlink()
    subprocess.run([git_bin, "-C", str(repo), "rm", "leak.txt"], check=True, capture_output=True)
    subprocess.run([git_bin, "-C", str(repo), "commit", "-m", "remove"], check=True, capture_output=True)

    rep_work = scanner.scan_repo(repo, check_git=False)
    assert rep_work["ok"] is True
    rep_git = scanner.scan_repo(repo, check_git=True)
    assert rep_git["ok"] is False
    assert any(item["category"] == "6_private_lan_and_overlay_ips" for item in rep_git["findings"])


def test_scanner_respects_gitignore_and_catches_force_staged_leaks(tmp_path: Path) -> None:
    git_bin = shutil.which("git")
    if not git_bin:
        pytest.skip("git executable not available on PATH")
    scanner = _load_scanner()
    repo = tmp_path / "git_ignore_repo"
    repo.mkdir()
    subprocess.run([git_bin, "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    (repo / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    (repo / "clean.py").write_text("print('ok')\n", encoding="utf-8")

    # Ignored .venv/ with synthetic private path must not cause false positives
    venv_script = repo / ".venv" / "bin" / "tool"
    venv_script.parent.mkdir(parents=True)
    venv_script.write_text("#!/home/" + "alice" + "/project/.venv/bin/python\n", encoding="utf-8")

    rep_clean = scanner.scan_repo(repo, check_git=False)
    assert rep_clean["ok"] is True, f"Ignored .venv should be skipped: {rep_clean['findings']}"

    # Unignored leak must still be caught
    unignored = repo / "leak_untracked.txt"
    unignored.write_text("ip=" + "192.168." + "10.20\n", encoding="utf-8")
    rep_unignored = scanner.scan_repo(repo, check_git=False)
    assert rep_unignored["ok"] is False
    assert any(f["source"] == "leak_untracked.txt" for f in rep_unignored["findings"])
    unignored.unlink()

    # Force-staged ignored file (`git add -f`) must still be caught via --cached
    subprocess.run([git_bin, "-C", str(repo), "add", "-f", ".venv/bin/tool"], check=True, capture_output=True)
    rep_staged = scanner.scan_repo(repo, check_git=False)
    assert rep_staged["ok"] is False
    assert any(f["category"] == "4_personal_directories" for f in rep_staged["findings"])


def test_scanner_non_git_fallback_uses_relative_skip_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scanner = _load_scanner()
    # Ancestor directory named "build" must NOT cause the entire workspace to be skipped
    workspace = tmp_path / "build" / "sample_repo"
    workspace.mkdir(parents=True)
    (workspace / "src.txt").write_text("email = bob@" + "gmail.com\n", encoding="utf-8")
    # Worktree-style .git pointer file must be skipped in fallback walk
    (workspace / ".git").write_text("gitdir: /home/" + "alice" + "/repo/.git/worktrees/wt1\n", encoding="utf-8")
    venv_file = workspace / ".venv" / "METADATA"
    venv_file.parent.mkdir(parents=True)
    venv_file.write_text("email = pkg@" + "outlook.com\n", encoding="utf-8")

    # Force fallback even though a .git file exists
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    report = scanner.scan_repo(workspace, check_git=False)
    assert report["files_scanned"] == 1
    assert report["ok"] is False
    assert [f["source"] for f in report["findings"]] == ["src.txt"]


def test_scanner_check_git_allows_contributor_header_emails_and_catches_leaks(tmp_path: Path) -> None:
    git_bin = shutil.which("git")
    if not git_bin:
        pytest.skip("git executable not available on PATH")
    scanner = _load_scanner()
    repo = tmp_path / "contrib_repo"
    repo.mkdir()
    subprocess.run([git_bin, "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(
        [git_bin, "-C", str(repo), "config", "user.name", "External Contributor"],
        check=True,
        capture_output=True,
    )
    # Construct synthetic emails dynamically so this test file itself stays clean.
    subprocess.run(
        [git_bin, "-C", str(repo), "config", "user.email", "contributor@" + "gmail.com"],
        check=True,
        capture_output=True,
    )
    env = os.environ.copy()
    env["GIT_COMMITTER_NAME"] = "Institutional Maintainer"
    env["GIT_COMMITTER_EMAIL"] = "maintainer@sample" + ".edu.cn"

    app = repo / "app.py"
    app.write_text("print('hello')\n", encoding="utf-8")
    subprocess.run([git_bin, "-C", str(repo), "add", "app.py"], check=True, capture_output=True)
    subprocess.run(
        [git_bin, "-C", str(repo), "commit", "-m", "feat: clean contributor commit"],
        check=True,
        capture_output=True,
        env=env,
    )

    rep_clean = scanner.scan_repo(repo, check_git=True)
    assert rep_clean["ok"] is True, f"Author/committer header emails should pass: {rep_clean['findings']}"
    assert rep_clean["finding_count"] == 0

    # Leaks inside commit messages must still be caught.
    app.write_text("print('updated')\n", encoding="utf-8")
    subprocess.run([git_bin, "-C", str(repo), "add", "app.py"], check=True, capture_output=True)
    subprocess.run(
        [git_bin, "-C", str(repo), "commit", "-m", "docs: contact leak@" + "gmail.com"],
        check=True,
        capture_output=True,
        env=env,
    )
    rep_msg = scanner.scan_repo(repo, check_git=True)
    assert rep_msg["ok"] is False
    assert any(item["category"] == "5_usernames_emails_labels" for item in rep_msg["findings"])

    # Leaks in patch diffs (even when later removed) must also still be caught.
    secret_file = repo / "temp.txt"
    secret_file.write_text("dir=" + "/Users/" + "alice" + "/workspace\n", encoding="utf-8")
    subprocess.run([git_bin, "-C", str(repo), "add", "temp.txt"], check=True, capture_output=True)
    subprocess.run(
        [git_bin, "-C", str(repo), "commit", "-m", "chore: add temp"],
        check=True,
        capture_output=True,
        env=env,
    )
    secret_file.unlink()
    subprocess.run([git_bin, "-C", str(repo), "rm", "temp.txt"], check=True, capture_output=True)
    subprocess.run(
        [git_bin, "-C", str(repo), "commit", "-m", "chore: remove temp"],
        check=True,
        capture_output=True,
        env=env,
    )
    rep_diff = scanner.scan_repo(repo, check_git=True)
    assert rep_diff["ok"] is False
    assert any(item["category"] == "4_personal_directories" for item in rep_diff["findings"])
