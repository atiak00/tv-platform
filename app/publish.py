"""Safe git publish helper for TV-Platform configuration changes.

Security guarantees:
- Strictly whitelists only config/countries.json and config/channels_config.json (never `git add .`).
- Refuses to proceed if any unrelated file is modified/untracked in the working tree.
- Scans changed config files for local paths (/Users/...) or home LAN IPs before staging.
- Commits first, then `git fetch origin main` + `git rebase origin/main`.
- On rebase conflict, runs `git rebase --abort` and `git reset --soft HEAD~1` to leave tree clean.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
ALLOWED_PUBLISH_FILES = (
    "config/countries.json",
    "config/channels_config.json",
)
PRIVACY_RE = re.compile(r"(/Users/|192\.168\.[0-9]+\.[0-9]+|10\.0\.[0-9]+\.[0-9]+)")


def _run_cmd(args: list[str], cwd: Path, *, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        shell=False,
        check=False,
    )


def _parse_porcelain_paths(output: str) -> list[str]:
    paths: list[str] = []
    for raw_line in (output or "").splitlines():
        if len(raw_line) < 4:
            continue
        path_part = raw_line[3:].strip()
        if " -> " in path_part:
            old_p, new_p = path_part.split(" -> ", 1)
            paths.append(old_p.strip().strip('"'))
            paths.append(new_p.strip().strip('"'))
        else:
            paths.append(path_part.strip('"'))
    return paths


def _check_privacy(files: list[str], repo_dir: Path) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    for rel_path in files:
        full_path = repo_dir / rel_path
        if not full_path.exists() or not full_path.is_file():
            continue
        content = full_path.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(content.splitlines(), start=1):
            match = PRIVACY_RE.search(line)
            if match:
                violations.append({"file": rel_path, "line": lineno, "match": match.group(0)})
    return violations


def publish_config_changes(
    *,
    trigger_workflow: bool = True,
    commit_message: Optional[str] = None,
    repo_dir: Path = ROOT_DIR,
    remote: str = "origin",
    branch: str = "main",
    workflow_file: str = "update-playlists.yml",
) -> dict[str, Any]:
    """Safely commit, rebase, push allowed config files, and optionally trigger Actions."""
    # 1. Inspect working tree strictly
    status_proc = _run_cmd(["git", "status", "--porcelain"], repo_dir)
    if status_proc.returncode != 0:
        return {
            "ok": False,
            "error": "git_status_failed",
            "detail": (status_proc.stderr or status_proc.stdout).strip(),
        }

    dirty_paths = _parse_porcelain_paths(status_proc.stdout)
    allowed_set = set(ALLOWED_PUBLISH_FILES)
    unrelated = sorted({p for p in dirty_paths if p not in allowed_set})
    if unrelated:
        return {
            "ok": False,
            "error": "dirty_worktree",
            "dirty_files": unrelated,
            "detail": (
                "Çalışma ağacında izin verilmeyen/ilgisiz değişiklikler var. "
                "Yayınlamadan önce bunları temizleyin veya ayrı commit edin: "
                + ", ".join(unrelated)
            ),
        }

    changed_allowed = [p for p in ALLOWED_PUBLISH_FILES if p in dirty_paths]
    if not changed_allowed:
        return {
            "ok": True,
            "changed": False,
            "files": [],
            "workflow_triggered": False,
            "message": "Yayınlanacak yeni yapılandırma değişikliği yok.",
        }

    # 2. Privacy check before staging
    violations = _check_privacy(changed_allowed, repo_dir)
    if violations:
        return {
            "ok": False,
            "error": "privacy_violation",
            "violations": violations,
            "detail": "Gizlilik kontrolü başarısız: yapılandırma dosyasında yerel yol veya ev ağı IP'si bulundu.",
        }

    # 3. Stage ONLY whitelisted files (never `git add .`)
    add_proc = _run_cmd(["git", "add", "--", *changed_allowed], repo_dir)
    if add_proc.returncode != 0:
        return {
            "ok": False,
            "error": "git_add_failed",
            "detail": (add_proc.stderr or add_proc.stdout).strip(),
        }

    # 4. Commit BEFORE fetch/rebase so rebase conflict cleanly rolls back via reset --soft HEAD~1
    msg = (commit_message or "Update country configuration").strip()
    commit_proc = _run_cmd(["git", "commit", "-m", msg], repo_dir)
    if commit_proc.returncode != 0:
        _run_cmd(["git", "reset", "HEAD", "--", *changed_allowed], repo_dir)
        return {
            "ok": False,
            "error": "git_commit_failed",
            "detail": (commit_proc.stderr or commit_proc.stdout).strip(),
        }

    # 5. Fetch and rebase against remote/branch
    fetch_proc = _run_cmd(["git", "fetch", remote, branch], repo_dir, timeout=60.0)
    if fetch_proc.returncode != 0:
        _run_cmd(["git", "reset", "--soft", "HEAD~1"], repo_dir)
        return {
            "ok": False,
            "error": "git_fetch_failed",
            "detail": (fetch_proc.stderr or fetch_proc.stdout).strip(),
        }

    rebase_proc = _run_cmd(["git", "rebase", f"{remote}/{branch}"], repo_dir, timeout=60.0)
    if rebase_proc.returncode != 0:
        _run_cmd(["git", "rebase", "--abort"], repo_dir)
        _run_cmd(["git", "reset", "--soft", "HEAD~1"], repo_dir)
        return {
            "ok": False,
            "error": "rebase_conflict",
            "detail": "Uzak depo ile çakışma oluştu; değişiklikler güvenle geri alındı (reset --soft).",
        }

    # 6. Push to remote/branch
    push_proc = _run_cmd(["git", "push", remote, branch], repo_dir, timeout=60.0)
    if push_proc.returncode != 0:
        return {
            "ok": False,
            "error": "git_push_failed",
            "detail": (push_proc.stderr or push_proc.stdout).strip(),
        }

    # 7. Optionally trigger GitHub Actions workflow
    workflow_triggered = False
    workflow_detail = ""
    if trigger_workflow:
        gh_proc = _run_cmd(["gh", "workflow", "run", workflow_file, "--ref", branch], repo_dir, timeout=30.0)
        if gh_proc.returncode == 0:
            workflow_triggered = True
            workflow_detail = (gh_proc.stdout or "").strip()
        else:
            workflow_detail = (gh_proc.stderr or gh_proc.stdout).strip()

    return {
        "ok": True,
        "changed": True,
        "files": changed_allowed,
        "commit_message": msg,
        "workflow_triggered": workflow_triggered,
        "workflow_detail": workflow_detail,
        "message": (
            "Yapılandırma GitHub'a gönderildi ve playlist güncelleme akışı tetiklendi."
            if workflow_triggered
            else "Yapılandırma GitHub'a gönderildi."
        ),
    }
