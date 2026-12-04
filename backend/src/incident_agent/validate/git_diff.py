"""Read-only local Git diff & commit change analyzer for Aegis Validate."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Optional

from ..models import GitChangeSummary


def _run_git(repo_root: Path, args: list[str]) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _parse_numstat(output: str | None) -> tuple[list[str], int, int]:
    files: list[str] = []
    ins_total = 0
    del_total = 0
    if not output:
        return files, ins_total, del_total
    for line in output.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        raw_ins, raw_del, path = parts[0].strip(), parts[1].strip(), parts[2].strip()
        if raw_ins.isdigit():
            ins_total += int(raw_ins)
        if raw_del.isdigit():
            del_total += int(raw_del)
        norm = path.replace("\\", "/")
        if norm and norm not in files:
            files.append(norm)
    return files, ins_total, del_total


def analyze_git_changes(
    repo_root: str | Path | None = None,
    *,
    base_ref: Optional[str] = None,
    target_ref: str = "HEAD",
    max_commits: int = 5,
    include_working_tree: bool = True,
) -> GitChangeSummary:
    """Inspect modified files, diff line magnitude, and commit history safely."""
    root = Path(repo_root) if repo_root else Path(__file__).resolve().parents[4]
    head_sha = _run_git(root, ["rev-parse", "--short", "HEAD"])
    if not head_sha:
        return GitChangeSummary(repo_root=str(root), base_ref=base_ref)

    resolved_base = base_ref
    if resolved_base is None:
        prev = _run_git(root, ["rev-parse", "--short", "HEAD~1"])
        resolved_base = "HEAD~1" if prev else None

    changed_files: list[str] = []
    insertions = 0
    deletions = 0

    if resolved_base:
        diff_out = _run_git(root, ["diff", "--numstat", f"{resolved_base}..{target_ref}"])
        f_list, ins, dels = _parse_numstat(diff_out)
        changed_files.extend(f_list)
        insertions += ins
        deletions += dels

    if include_working_tree:
        wt_out = _run_git(root, ["diff", "--numstat", "HEAD"])
        f_list, ins, dels = _parse_numstat(wt_out)
        for path in f_list:
            if path not in changed_files:
                changed_files.append(path)
        insertions += ins
        deletions += dels

    log_out = _run_git(root, ["log", f"-n{max_commits}", "--oneline"])
    recent_commits = [line.strip() for line in (log_out or "").splitlines() if line.strip()]

    components: list[str] = []
    for path in changed_files:
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 2 and parts[-2] not in components:
            components.append(parts[-2])

    return GitChangeSummary(
        repo_root=str(root),
        base_ref=resolved_base,
        head_sha=head_sha,
        changed_files=changed_files,
        changed_components=components,
        insertions=insertions,
        deletions=deletions,
        change_magnitude=insertions + deletions,
        recent_commits=recent_commits,
    )
