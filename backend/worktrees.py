"""Managed git worktree harness for parallel isolated agent execution.

All managed worktrees live inside a sibling directory next to `repo_root`:
    <repo_root.parent>/<repo_root.name>-worktrees/<m{milestone}-{task_number}>

Path traversal outside the managed root is strictly rejected.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any


class WorktreeError(Exception):
    """Raised when a managed git worktree operation fails."""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "worktree_error",
        conflict: bool = False,
        detail: str = "",
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.conflict = conflict
        self.detail = detail or message


def _run_git(cwd: Path, args: list[str], timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _slug(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip()).strip("-.")
    return cleaned or "task"


def managed_worktrees_root(repo_root: Path) -> Path:
    root = repo_root.resolve()
    return root.parent / f"{root.name}-worktrees"


def default_branch_name(milestone_number: int, task_number: str) -> str:
    return f"task/m{milestone_number}/{_slug(task_number)}"


def default_worktree_path(repo_root: Path, milestone_number: int, task_number: str) -> Path:
    return managed_worktrees_root(repo_root) / f"m{milestone_number}-{_slug(task_number)}"


def _ensure_within(target: Path, parent: Path) -> Path:
    resolved_target = target.resolve()
    resolved_parent = parent.resolve()
    if resolved_target == resolved_parent:
        raise WorktreeError(
            f"Refusing to operate on managed root itself: {resolved_target}",
            reason="invalid_path",
        )
    try:
        resolved_target.relative_to(resolved_parent)
    except ValueError as exc:
        raise WorktreeError(
            f"Worktree path '{resolved_target}' is outside managed root '{resolved_parent}'.",
            reason="invalid_path",
        ) from exc
    return resolved_target


def _validate_repo(repo_root_str: str) -> Path:
    if not repo_root_str or not repo_root_str.strip():
        raise WorktreeError("Milestone repo_root is not configured.", reason="missing_repo_root")
    repo_root = Path(repo_root_str.strip()).resolve()
    if not repo_root.exists():
        raise WorktreeError(f"repo_root does not exist: {repo_root}", reason="missing_repo_root")
    res = _run_git(repo_root, ["rev-parse", "--show-toplevel"])
    if res.returncode != 0:
        raise WorktreeError(
            f"repo_root is not a git repository: {repo_root} ({res.stderr.strip()})",
            reason="not_git_repo",
        )
    return repo_root


def _branch_exists(repo_root: Path, branch: str) -> bool:
    res = _run_git(repo_root, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"])
    return res.returncode == 0


def _current_branch(repo_root: Path) -> str:
    res = _run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
    return res.stdout.strip() if res.returncode == 0 else ""


def _rev_parse(repo_root: Path, ref: str) -> str:
    res = _run_git(repo_root, ["rev-parse", ref])
    if res.returncode != 0:
        raise WorktreeError(
            f"Git ref '{ref}' not found in {repo_root}: {res.stderr.strip()}",
            reason="missing_ref",
        )
    return res.stdout.strip()


def _is_dirty(path: Path) -> bool:
    res = _run_git(path, ["status", "--porcelain"])
    if res.returncode != 0:
        return True
    return bool(res.stdout.strip())


def _copy_gitignored_files(repo_root: Path, wt_path: Path, copy_files: list[str]) -> list[str]:
    copied: list[str] = []
    for raw in copy_files:
        rel = raw.strip().replace("\\", "/").lstrip("/")
        if not rel or ".." in rel.split("/"):
            continue
        src = (repo_root / rel).resolve()
        dst = (wt_path / rel).resolve()
        try:
            src.relative_to(repo_root)
            dst.relative_to(wt_path)
        except ValueError:
            continue
        if not src.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_file() and not dst.exists():
            shutil.copy2(src, dst)
            copied.append(rel)
        elif src.is_dir() and not dst.exists():
            shutil.copytree(src, dst)
            copied.append(rel)
    return copied


def _parse_worktree_list(repo_root: Path) -> list[dict[str, Any]]:
    res = _run_git(repo_root, ["worktree", "list", "--porcelain"])
    if res.returncode != 0:
        return []
    entries: list[dict[str, Any]] = []
    cur: dict[str, Any] = {}
    for line in res.stdout.splitlines():
        if not line.strip():
            if cur:
                entries.append(cur)
                cur = {}
            continue
        if line.startswith("worktree "):
            cur["path"] = str(Path(line[9:].strip()).resolve())
        elif line.startswith("HEAD "):
            cur["head"] = line[5:].strip()
        elif line.startswith("branch "):
            b = line[7:].strip()
            cur["branch"] = b.removeprefix("refs/heads/")
        elif line == "detached":
            cur["detached"] = True
        elif line == "bare":
            cur["bare"] = True
    if cur:
        entries.append(cur)
    return entries


def create_worktree(
    *,
    repo_root_str: str,
    integration_branch: str,
    milestone_number: int,
    task_number: str,
    copy_files: list[str] | None = None,
    existing_path: str | None = None,
    existing_branch: str | None = None,
    existing_base_commit: str | None = None,
) -> dict[str, Any]:
    """Create or reuse an isolated per-task git worktree in the sibling managed root."""
    repo_root = _validate_repo(repo_root_str)
    base_branch = integration_branch.strip()
    if not base_branch:
        raise WorktreeError(
            "Milestone integration_branch is not configured.",
            reason="missing_integration_branch",
        )
    if not _branch_exists(repo_root, base_branch):
        raise WorktreeError(
            f"Integration branch '{base_branch}' does not exist in {repo_root}.",
            reason="missing_integration_branch",
        )

    managed_root = managed_worktrees_root(repo_root)
    managed_root.mkdir(parents=True, exist_ok=True)

    branch = existing_branch or default_branch_name(milestone_number, task_number)
    wt_path = Path(existing_path).resolve() if existing_path else default_worktree_path(repo_root, milestone_number, task_number)
    _ensure_within(wt_path, managed_root)

    # Reuse if already registered and present on disk
    registered = {Path(e["path"]).resolve(): e for e in _parse_worktree_list(repo_root) if "path" in e}
    if wt_path in registered and wt_path.exists():
        base_commit = existing_base_commit or _rev_parse(repo_root, base_branch)
        head_commit = _rev_parse(wt_path, "HEAD")
        return {
            "worktree_path": str(wt_path),
            "worktree_branch": registered[wt_path].get("branch", branch),
            "base_commit": base_commit,
            "head_commit": head_commit,
            "worktree_status": "active",
            "reused": True,
            "copied_files": [],
        }

    # Prune stale git worktree records if folder was removed manually
    _run_git(repo_root, ["worktree", "prune"])
    base_commit = existing_base_commit or _rev_parse(repo_root, base_branch)

    if _branch_exists(repo_root, branch):
        res = _run_git(repo_root, ["worktree", "add", str(wt_path), branch])
    else:
        res = _run_git(repo_root, ["worktree", "add", "-b", branch, str(wt_path), base_branch])

    if res.returncode != 0:
        raise WorktreeError(
            f"git worktree add failed for {branch} at {wt_path}: {res.stderr.strip() or res.stdout.strip()}",
            reason="worktree_add_failed",
            detail=(res.stderr.strip() or res.stdout.strip())[:1000],
        )

    copied = _copy_gitignored_files(repo_root, wt_path, copy_files or [])
    head_commit = _rev_parse(wt_path, "HEAD")
    return {
        "worktree_path": str(wt_path),
        "worktree_branch": branch,
        "base_commit": base_commit,
        "head_commit": head_commit,
        "worktree_status": "active",
        "reused": False,
        "copied_files": copied,
    }


def list_worktrees(
    *,
    repo_root_str: str,
    integration_branch: str = "",
) -> list[dict[str, Any]]:
    repo_root = _validate_repo(repo_root_str)
    managed_root = managed_worktrees_root(repo_root).resolve()
    out: list[dict[str, Any]] = []
    for entry in _parse_worktree_list(repo_root):
        p = Path(entry["path"]).resolve()
        try:
            p.relative_to(managed_root)
        except ValueError:
            continue
        dirty = _is_dirty(p) if p.exists() else False
        ahead = 0
        behind = 0
        if integration_branch and entry.get("branch") and _branch_exists(repo_root, integration_branch):
            cnt = _run_git(repo_root, ["rev-list", "--left-right", "--count", f"{integration_branch}...{entry['branch']}"])
            if cnt.returncode == 0:
                parts = cnt.stdout.strip().split()
                if len(parts) == 2:
                    behind, ahead = int(parts[0]), int(parts[1])
        out.append(
            {
                "path": str(p),
                "branch": entry.get("branch", ""),
                "head": entry.get("head", ""),
                "exists": p.exists(),
                "dirty": dirty,
                "ahead": ahead,
                "behind": behind,
            }
        )
    return out


def sync_worktree(
    *,
    repo_root_str: str,
    integration_branch: str,
    worktree_path: str,
) -> dict[str, Any]:
    """Rebase the task worktree onto the latest integration_branch (aborts cleanly on conflict)."""
    repo_root = _validate_repo(repo_root_str)
    managed_root = managed_worktrees_root(repo_root)
    wt_path = _ensure_within(Path(worktree_path), managed_root)
    if not wt_path.exists():
        raise WorktreeError(f"Worktree does not exist on disk: {wt_path}", reason="missing_worktree")
    if not _branch_exists(repo_root, integration_branch):
        raise WorktreeError(
            f"Integration branch '{integration_branch}' does not exist.",
            reason="missing_integration_branch",
        )
    if _is_dirty(wt_path):
        raise WorktreeError(
            f"Worktree '{wt_path}' has uncommitted changes. Commit or stash them before syncing.",
            reason="dirty_worktree",
        )

    res = _run_git(wt_path, ["rebase", integration_branch], timeout=60.0)
    if res.returncode != 0:
        conflict_detail = (res.stdout.strip() + "\n" + res.stderr.strip()).strip()[:1200]
        _run_git(wt_path, ["rebase", "--abort"])
        raise WorktreeError(
            f"Rebase conflict while syncing '{wt_path.name}' onto '{integration_branch}'.",
            reason="merge_conflict",
            conflict=True,
            detail=conflict_detail,
        )

    new_base = _rev_parse(repo_root, integration_branch)
    head_commit = _rev_parse(wt_path, "HEAD")
    return {
        "ok": True,
        "worktree_path": str(wt_path),
        "base_commit": new_base,
        "head_commit": head_commit,
    }


def merge_worktree_ff(
    *,
    repo_root_str: str,
    integration_branch: str,
    worktree_path: str,
    branch: str,
) -> dict[str, Any]:
    """Rebase task branch onto integration_branch, then fast-forward merge into repo_root."""
    repo_root = _validate_repo(repo_root_str)
    managed_root = managed_worktrees_root(repo_root)
    wt_path = _ensure_within(Path(worktree_path), managed_root)
    if not wt_path.exists():
        raise WorktreeError(f"Worktree does not exist on disk: {wt_path}", reason="missing_worktree")
    if not _branch_exists(repo_root, integration_branch):
        raise WorktreeError(
            f"Integration branch '{integration_branch}' does not exist.",
            reason="missing_integration_branch",
        )
    if _is_dirty(wt_path):
        raise WorktreeError(
            f"Task worktree '{wt_path.name}' has uncommitted changes. Worker must commit all changes on '{branch}' before approval/merge.",
            reason="dirty_worktree",
        )

    cur_branch = _current_branch(repo_root)
    if cur_branch != integration_branch:
        raise WorktreeError(
            f"Main repo ({repo_root}) is on branch '{cur_branch}', expected '{integration_branch}'. Switch it before merging.",
            reason="wrong_branch",
        )
    if _is_dirty(repo_root):
        raise WorktreeError(
            f"Main repo ({repo_root}) has uncommitted changes on '{integration_branch}'. Clean/commit it before merging '{branch}'.",
            reason="dirty_integration_repo",
        )

    # Ensure linear history: rebase task branch onto latest integration_branch first.
    rebase = _run_git(wt_path, ["rebase", integration_branch], timeout=60.0)
    if rebase.returncode != 0:
        conflict_detail = (rebase.stdout.strip() + "\n" + rebase.stderr.strip()).strip()[:1200]
        _run_git(wt_path, ["rebase", "--abort"])
        raise WorktreeError(
            f"Rebase conflict merging '{branch}' into '{integration_branch}'. Ask the worker to run worktree_sync, resolve conflicts, re-verify, and re-submit.",
            reason="merge_conflict",
            conflict=True,
            detail=conflict_detail,
        )

    head_commit = _rev_parse(wt_path, "HEAD")
    int_commit = _rev_parse(repo_root, integration_branch)
    if head_commit == int_commit:
        return {
            "ok": True,
            "merged": False,
            "already_up_to_date": True,
            "head_commit": head_commit,
            "integration_branch": integration_branch,
        }

    merge = _run_git(repo_root, ["merge", "--ff-only", branch], timeout=30.0)
    if merge.returncode != 0:
        detail = (merge.stdout.strip() + "\n" + merge.stderr.strip()).strip()[:1200]
        raise WorktreeError(
            f"Fast-forward merge failed for '{branch}' into '{integration_branch}'.",
            reason="ff_merge_failed",
            detail=detail,
        )

    return {
        "ok": True,
        "merged": True,
        "already_up_to_date": False,
        "head_commit": _rev_parse(repo_root, integration_branch),
        "integration_branch": integration_branch,
    }


def remove_worktree(
    *,
    repo_root_str: str,
    worktree_path: str,
    branch: str | None = None,
    integration_branch: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Safely remove a managed worktree (refuses if dirty or unmerged unless force=True)."""
    repo_root = _validate_repo(repo_root_str)
    managed_root = managed_worktrees_root(repo_root)
    wt_path = _ensure_within(Path(worktree_path), managed_root)

    if wt_path.exists() and not force and _is_dirty(wt_path):
        raise WorktreeError(
            f"Worktree '{wt_path.name}' has uncommitted changes. Refusing to remove without force=true.",
            reason="dirty_worktree",
        )

    if branch and _branch_exists(repo_root, branch) and not force and integration_branch and _branch_exists(repo_root, integration_branch):
        anc = _run_git(repo_root, ["merge-base", "--is-ancestor", branch, integration_branch])
        if anc.returncode != 0:
            raise WorktreeError(
                f"Branch '{branch}' is not merged into '{integration_branch}'. Refusing to remove without force=true.",
                reason="unmerged_branch",
            )

    if wt_path.exists():
        rm_args = ["worktree", "remove"]
        if force:
            rm_args.append("--force")
        rm_args.append(str(wt_path))
        res = _run_git(repo_root, rm_args)
        if res.returncode != 0:
            raise WorktreeError(
                f"git worktree remove failed for '{wt_path}': {res.stderr.strip() or res.stdout.strip()}",
                reason="worktree_remove_failed",
                detail=(res.stderr.strip() or res.stdout.strip())[:1000],
            )
    _run_git(repo_root, ["worktree", "prune"])

    branch_deleted = False
    if branch and _branch_exists(repo_root, branch):
        flag = "-D" if force else "-d"
        bd = _run_git(repo_root, ["branch", flag, branch])
        branch_deleted = bd.returncode == 0

    return {
        "ok": True,
        "worktree_path": str(wt_path),
        "branch": branch,
        "branch_deleted": branch_deleted,
    }
