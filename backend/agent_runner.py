"""Persistent CLI runner for an AICrewDeck worker.

Features:
  - Zero idle LLM turns: holds server-side long-poll (`GET /api/inbox?wait=60`).
  - Live output streaming: mirrors CLI stdout/stderr to the terminal AND streams
    batches to `POST /api/tasks/{id}/activity` (in-memory UI ring buffer).
  - Automatic git checkpointing: snapshots `git status` before each run and, on
    Ctrl+C / crash / incomplete exit, saves modified files + `git diff --stat`
    and sets the task `on_hold` so resuming agents & supervisors know exact state.
  - Graceful Pause/Resume: respects `board_paused` from UI without killing a
    running task mid-write.
  - Profile defaults: sends optional `--model`, `--tier`, `--capabilities`,
    `--notes` on handshake (auto-detects `--model` from `--cmd` if present).
    Operator edits in the UI override these defaults permanently.

Placeholders supported in `--cmd` (or `AICREWDECK_AGENT_CMD` / `TASKBOARD_AGENT_CMD` env var):
  - `{prompt}`       inline prompt text
  - `{prompt_file}`  path to a temporary UTF-8 file containing the prompt (auto-deleted)
  - `{workspace}`    resolved path to `--workspace`
  (If neither `{prompt}` nor `{prompt_file}` is present, the prompt is piped via stdin.)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx


def _configure_stdio_utf8() -> None:
    """Ensure Unicode CLI output (•, —, ↑, ↓, ✓) never crashes Windows cp1252 consoles."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


_configure_stdio_utf8()


class _SingleInstanceLock:
    """OS-level non-blocking per-(api, agent) lock preventing duplicate runners.

    Automatically released by the OS on process exit or crash (no stale lock issues).
    """

    def __init__(self, api_base: str, agent_name: str) -> None:
        safe_agent = re.sub(r"[^A-Za-z0-9._-]+", "-", agent_name.strip()) or "worker"
        api_hash = hashlib.sha256(api_base.rstrip("/").lower().encode("utf-8")).hexdigest()[:8]
        self.path = Path(tempfile.gettempdir()) / f"aicrewdeck-runner-{safe_agent}-{api_hash}.lock"
        self._fd: int | None = None

    def acquire(self) -> tuple[bool, str]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR)
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                # Ensure at least 1 byte exists at offset 0 for byte-range locking (PID lives at offset 1+).
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"L")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            existing_pid = ""
            try:
                os.lseek(fd, 1 if os.name == "nt" else 0, os.SEEK_SET)
                existing_pid = os.read(fd, 64).decode("utf-8", errors="ignore").strip()
            except OSError:
                pass
            os.close(fd)
            return False, existing_pid

        try:
            if os.name == "nt":
                os.ftruncate(fd, 1)
                os.lseek(fd, 1, os.SEEK_SET)
            else:
                os.ftruncate(fd, 0)
                os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, f"{os.getpid()}\n".encode("utf-8"))
        except OSError:
            pass
        self._fd = fd
        return True, str(os.getpid())

    def release(self) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass

    def __enter__(self) -> "_SingleInstanceLock":
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


DEFAULT_API_URL = (os.getenv("AICREWDECK_API_URL") or os.getenv("TASKBOARD_API_URL") or "http://127.0.0.1:8000").rstrip("/")
DEFAULT_CMD = (os.getenv("AICREWDECK_AGENT_CMD") or os.getenv("TASKBOARD_AGENT_CMD") or "").strip()
ACTIONABLE_KINDS = {"delegate", "answer", "review_feedback"}
_MAX_HASH_BYTES = 5 * 1024 * 1024
_DEFAULT_QUOTA_COOLDOWN_SEC = 300
_PROBE_BACKOFF_SEC = (300, 300, 900, 1800)  # 5m -> 5m -> 15m -> 30m (then park & wait for Resume Now)
_PING_PROMPT = (
    "Health check probe: reply strictly with PONG. "
    "Do not read files, run shell commands, or call any MCP tools."
)
_QUOTA_PATTERNS = [
    re.compile(r"\bresource_exhausted\b", re.IGNORECASE),
    re.compile(r"\btoo many requests\b", re.IGNORECASE),
    re.compile(r"\brate[_ -]?limit(?:ed| exceeded| reached)?\b", re.IGNORECASE),
    re.compile(
        r"\b(?:ai\s+)?(?:quota|credits?|usage limit|billing limit|token limit|daily limit|weekly limit)\b.{0,45}\b(?:exhaust\w*|exceed\w*|reach\w*|deplet\w*|empty|out|insufficient|zero|none|ran out|used up)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:exhaust\w*|exceed\w*|reach\w*|deplet\w*|insufficient|out of|no more|ran out of)\b.{0,45}\b(?:ai\s+)?(?:quota|credits?|balance|funds|allowance|tokens?)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bbilling\b.{0,30}\b(?:disabled|error|exceed\w*|limit|required|unpaid)\b", re.IGNORECASE),
    re.compile(r"\b(?:http|status|code|error)\s*[:=]?\s*429\b", re.IGNORECASE),
    re.compile(r"\b429\s+(?:too many|rate|quota|limit)\b", re.IGNORECASE),
    re.compile(r"\bcredit balance is too low\b", re.IGNORECASE),
]
_RETRY_HINT_RE = re.compile(
    r"(?:retry[- ]after|retry in|resets? in|try again in|available in|wait)\s*[:=]?\s*(?:(\d+)\s*(?:h|hr|hrs|hour|hours))?\s*(?:(\d+)\s*(?:m|min|mins|minute|minutes))?\s*(?:(\d+)\s*(?:s|sec|secs|second|seconds))?",
    re.IGNORECASE,
)
_RETRY_BARE_SEC_RE = re.compile(r"\bretry[- ]after\s*[:=]\s*(\d+)\b", re.IGNORECASE)
_JSON_RETRY_NUM_RE = re.compile(
    r'"(?:retry_after|retry_after_seconds|retryAfter|retryAfterSeconds)"\s*:\s*(\d+(?:\.\d+)?)',
    re.IGNORECASE,
)
_JSON_RETRY_ISO_RE = re.compile(
    r'"(?:retry_at|reset_at|resets_at|retryAt|resetAt|resetsAt)"\s*:\s*"([^"]+)"',
    re.IGNORECASE,
)
_TEXT_RETRY_ISO_RE = re.compile(
    r"(?:retry[- ]after|retry at|resets? at|available at)\s*[:=]?\s*(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2}))",
    re.IGNORECASE,
)
_NON_RETRYABLE_RE = re.compile(r'"retryable"\s*:\s*false', re.IGNORECASE)


_console_streamer: "_ActivityStreamer | None" = None


def log(level: str, message: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    formatted = f"{ts} [{level}] {message}"
    stream = sys.stderr if level == "ERROR" else sys.stdout
    print(formatted, file=stream, flush=True)
    if _console_streamer is not None:
        _console_streamer.push(formatted)


def _extract_model_from_cmd(cmd_template: str) -> str:
    try:
        parts = shlex.split(cmd_template, posix=(os.name != "nt"))
    except ValueError:
        return ""
    for i, part in enumerate(parts):
        if part == "--model" and i + 1 < len(parts):
            val = parts[i + 1].strip()
            if val and not val.startswith("{") and not val.startswith("<"):
                return val
        if part.startswith("--model="):
            val = part.split("=", 1)[1].strip()
            if val and not val.startswith("{") and not val.startswith("<"):
                return val
    return ""


def _git_repo_info(workspace: Path) -> tuple[str, str] | None:
    """Return (repo_root, current_branch) if workspace is inside a git repo on a named branch."""
    try:
        top = subprocess.run(
            ["git", "-C", str(workspace), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if top.returncode != 0:
            return None
        br = subprocess.run(
            ["git", "-C", str(workspace), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if br.returncode != 0:
            return None
        branch = br.stdout.strip()
        if not branch or branch == "HEAD":
            return None
        return str(Path(top.stdout.strip()).resolve()), branch
    except Exception:
        return None


def _auto_enable_milestone_worktrees(
    client: httpx.Client,
    *,
    milestone_number: int,
    workspace: Path,
    copy_files: str,
) -> None:
    """Auto-enable per_task worktrees when a git-backed milestone has not been configured yet."""
    if milestone_number <= 0:
        return
    info = _git_repo_info(workspace)
    if not info:
        log("INFO", f"Workspace '{workspace}' is not on a named git branch; skipping worktree auto-enable.")
        return
    repo_root, branch = info
    try:
        ms_list = client.get("/api/milestones", timeout=10.0).json().get("milestones", [])
        ms = next((m for m in ms_list if m.get("number") == milestone_number), None)
        if not ms:
            return
        # Only auto-enable if never configured (repo_root empty); respect explicit UI override to 'off'.
        if ms.get("repo_root"):
            log(
                "INFO",
                f"Milestone M{milestone_number} worktree_mode={ms.get('worktree_mode')} "
                f"(repo={ms.get('repo_root')}, branch={ms.get('integration_branch')}).",
            )
            return
        resp = client.patch(
            f"/api/milestones/{milestone_number}/worktree",
            json={
                "worktree_mode": "per_task",
                "repo_root": repo_root,
                "integration_branch": branch,
                "worktree_copy_files": copy_files or None,
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        sibling = Path(repo_root).parent / f"{Path(repo_root).name}-worktrees"
        log(
            "INFO",
            f"Auto-enabled per_task worktrees for M{milestone_number} "
            f"(branch={branch}, sibling={sibling}).",
        )
    except Exception as exc:
        log("WARN", f"Could not auto-enable worktrees for M{milestone_number}: {exc}")


def _git_status_map(workspace: Path) -> dict[str, str]:
    """Return {path: status_code} from `git status --porcelain`, or {} if not a git repo."""
    try:
        res = subprocess.run(
            ["git", "-C", str(workspace), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if res.returncode != 0:
            return {}
        out: dict[str, str] = {}
        for line in res.stdout.splitlines():
            if len(line) >= 4:
                code = line[:2].strip()
                path = line[3:].strip().strip('"')
                if " -> " in path:
                    path = path.split(" -> ", 1)[1].strip().strip('"')
                out[path] = code
        return out
    except Exception:
        return {}


def _git_diff_stat(workspace: Path) -> str:
    try:
        res = subprocess.run(
            ["git", "-C", str(workspace), "diff", "--stat"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if res.returncode != 0:
            return ""
        return res.stdout.strip()[:4000]
    except Exception:
        return ""


def _sha256_file(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        if path.stat().st_size > _MAX_HASH_BYTES:
            return None
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _git_dirty_hashes(workspace: Path) -> tuple[dict[str, str], dict[str, str | None]]:
    """Return (status_map, sha256_hashes) for dirty/untracked files in git workspace."""
    status_map = _git_status_map(workspace)
    hashes: dict[str, str | None] = {}
    for rel_path in status_map:
        hashes[rel_path] = _sha256_file(workspace / rel_path)
    return status_map, hashes


def _diff_changed_files(
    before_status: dict[str, str],
    after_status: dict[str, str],
    before_hashes: dict[str, str | None] | None = None,
    after_hashes: dict[str, str | None] | None = None,
) -> list[str]:
    changed: set[str] = set()
    for p, code in after_status.items():
        if before_status.get(p) != code:
            changed.add(p)
        elif before_hashes is not None and after_hashes is not None:
            if before_hashes.get(p) != after_hashes.get(p):
                changed.add(p)
    for p in before_status:
        if p not in after_status:
            # File was reverted/removed from dirty set during this run.
            changed.add(p)
    return sorted(changed)


def _parse_retry_until(text: str) -> str | None:
    """Parse deterministic retry/reset timestamp from JSON fields, ISO timestamps, or duration hints."""
    now = datetime.now(timezone.utc)
    max_sec = 7 * 24 * 3600

    for pat in (_JSON_RETRY_ISO_RE, _TEXT_RETRY_ISO_RE):
        m_iso = pat.search(text)
        if m_iso:
            dt = _parse_iso_utc(m_iso.group(1))
            if dt and dt > now:
                delta = min((dt - now).total_seconds(), max_sec)
                return (now + timedelta(seconds=max(15.0, delta))).isoformat()

    m_jnum = _JSON_RETRY_NUM_RE.search(text)
    if m_jnum:
        sec = max(15.0, min(float(m_jnum.group(1)), float(max_sec)))
        return (now + timedelta(seconds=sec)).isoformat()

    m_bare = _RETRY_BARE_SEC_RE.search(text)
    if m_bare:
        sec = max(15, min(int(m_bare.group(1)), max_sec))
        return (now + timedelta(seconds=sec)).isoformat()

    for m in _RETRY_HINT_RE.finditer(text):
        hrs, mins, secs = m.group(1), m.group(2), m.group(3)
        if not (hrs or mins or secs):
            continue
        total = int(hrs or 0) * 3600 + int(mins or 0) * 60 + int(secs or 0)
        if total > 0:
            sec = max(15, min(total, max_sec))
            return (now + timedelta(seconds=sec)).isoformat()
    return None


def _detect_quota_exhaustion(lines: list[str]) -> tuple[bool, str, str | None, bool]:
    """Detect quota/credit/429 exhaustion.

    Returns (is_quota, matched_line, unavailable_until_iso_or_none, has_deterministic_retry).
    When no deterministic retry timestamp is found, returns (True, line, fallback_iso, False).
    """
    matched_line = ""
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped:
            continue
        for pat in _QUOTA_PATTERNS:
            if pat.search(stripped):
                matched_line = stripped[:600]
                break
        if matched_line:
            break
    if not matched_line:
        return False, "", None, False

    joined = "\n".join(lines)
    det_until = _parse_retry_until(joined)
    if det_until is not None:
        return True, matched_line, det_until, True

    fallback = (datetime.now(timezone.utc) + timedelta(seconds=_DEFAULT_QUOTA_COOLDOWN_SEC)).isoformat()
    return True, matched_line, fallback, False


def _probe_worker_cli(
    args: argparse.Namespace,
    workspace: Path,
) -> tuple[bool, bool, str | None, bool, str]:
    """Run a tiny ping -> pong probe without loading task context or burning max_runs_per_task.

    Returns (healthy, interrupted, parsed_until_iso, has_deterministic_until, detail).
    """
    needs_file = "{prompt_file}" in args.cmd
    tmp_path = ""
    if needs_file:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".md", delete=False
        ) as tf:
            tf.write(_PING_PROMPT)
            tmp_path = tf.name

    proc: subprocess.Popen[str] | None = None
    lines: list[str] = []
    try:
        cmd, use_stdin = _substitute_cmd(
            args.cmd, prompt=_PING_PROMPT, workspace=workspace, prompt_file=tmp_path
        )
        log("INFO", "Sending lightweight quota probe (ping -> pong)...")
        proc = subprocess.Popen(
            cmd,
            cwd=str(workspace),
            stdin=subprocess.PIPE if use_stdin else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        if use_stdin and proc.stdin is not None:
            try:
                proc.stdin.write(_PING_PROMPT)
                proc.stdin.close()
            except OSError:
                pass
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.append(line.rstrip("\r\n"))
        rc = proc.wait()
        is_quota, q_line, q_until, has_det = _detect_quota_exhaustion(lines[-60:])
        if is_quota:
            return False, False, (q_until if has_det else None), has_det, q_line
        combined = "\n".join(lines[-20:])
        if rc == 0 and re.search(r"\bpong\b", combined, re.IGNORECASE):
            return True, False, None, False, "PONG"
        tail = lines[-1][:240] if lines else f"probe rc={rc}"
        return False, False, None, False, tail
    except KeyboardInterrupt:
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                proc.kill()
        return False, True, None, False, "interrupted"
    except Exception as exc:
        return False, False, None, False, str(exc)[:240]
    finally:
        if tmp_path:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except OSError:
                pass


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


SUPERVISOR_ACTIONABLE_KINDS = {"review_request", "question", "answer", "error"}


def _is_supervisor_actionable(msg: dict[str, Any], agent_name: str = "") -> bool:
    kind = (msg.get("kind") or "").strip().lower()
    sender = (msg.get("from_agent") or "").strip().lower()
    recipient = (msg.get("to_agent") or "").strip().lower()
    if sender == "human" or kind in SUPERVISOR_ACTIONABLE_KINDS:
        return True
    if kind == "delegate" and agent_name and recipient == agent_name.strip().lower():
        return True
    if kind == "status":
        body_low = (msg.get("body") or "").lower()
        if sender == "board" or "on_hold" in body_low:
            return True
    return False


def _format_dm_block(direct_messages: list[dict[str, Any]] | None, agent: str) -> str:
    if not direct_messages:
        return ""
    dm_lines = [
        f"- [DM #{m.get('id', '?')}"
        + (f" reply_to=#{m['reply_to_id']}" if m.get("reply_to_id") else "")
        + f"] {m.get('from_agent', 'human')} -> {m.get('to_agent', agent)}: {m.get('body', '')}"
        for m in direct_messages
    ]
    return (
        "## Direct Messages from Human (Read First)\n"
        + "\n".join(dm_lines)
        + "\n*(Reply in the SAME thread using `send_direct_message(to_agent=\"human\", reply_to_id=<dm_id>, body=\"...\")` — do NOT reply as an unrelated task message.)*\n\n"
    )


def build_supervisor_prompt(
    *,
    agent: str,
    workspace: Path,
    trigger_kind: str,
    trigger_body: str,
    rules_text: str,
    cycle_num: int,
    approvals_in_cycle: int,
    rotate_every: int,
    task: dict[str, Any] | None = None,
    queue_summary: str = "",
    direct_messages: list[dict[str, Any]] | None = None,
) -> str:
    dm_block = _format_dm_block(direct_messages, agent)
    cycle_label = (
        f"Cycle #{cycle_num} ({approvals_in_cycle}/{rotate_every} approvals before rotation)"
        if rotate_every > 0
        else f"Cycle #{cycle_num} (fresh context per turn)"
    )

    task_block = ""
    if task is not None:
        wt_info = ""
        if task.get("worktree_path") or task.get("worktree_branch"):
            wt_info = f"- Worktree: `{task.get('worktree_path') or '(none)'}` (branch: `{task.get('worktree_branch') or '(none)'}`)\n"
        dep_info = ""
        if task.get("blocked_by_numbers"):
            dep_info = f"- Blocked by: {', '.join(task['blocked_by_numbers'])}\n"
        res_info = ""
        if task.get("required_resources"):
            res_info = f"- Required resources: {', '.join(task['required_resources'])}\n"
        messages = task.get("messages", [])
        hist = "\n".join(
            f"- [#{m['id']} {m['kind']}] {m['from_agent']} -> {m['to_agent']}: {m['body']}"
            for m in messages[-8:]
        ) or "(no prior messages)"
        task_block = (
            f"## Active Task\n"
            f"- Task ID: {task['id']} (`M{task['milestone_number']}/{task['task_number']}`)\n"
            f"- Title: {task['title']}\n"
            f"- Status: {task['status']} | Assigned: {task.get('assigned_agent') or 'unassigned'}\n"
            f"- Review rounds: {task.get('review_rounds', 0)}/{task.get('max_review_rounds', 5)}\n"
            f"{wt_info}{dep_info}{res_info}"
            f"{_format_checkpoint_block(task.get('checkpoint'))}"
            f"## Recent Conversation\n{hist}\n\n"
        )

    queue_block = f"## Queue Snapshot\n{queue_summary}\n\n" if queue_summary else ""
    return (
        f"You are `{agent}` (role=`supervisor`) operating in workspace `{workspace}` via `ai-crew-deck` MCP tools.\n"
        f"This invocation is driven by an outer zero-idle runner ({cycle_label}).\n"
        f"Handle THIS event completely and exit the turn (do NOT loop on `wait_for_updates`).\n\n"
        f"{dm_block}"
        f"## Trigger ({trigger_kind})\n"
        f"{trigger_body}\n\n"
        f"{task_block}"
        f"{queue_block}"
        f"## What to do now\n"
        f"1. Call `register_agent(agent=\"{agent}\", role=\"supervisor\")` (already registered by runner, or skip if not needed) and inspect live state via `get_board()` / `get_metrics()` / `list_agents()` as needed.\n"
        f"2. Handle the trigger above per protocol rules (review diffs carefully, answer questions, resolve `board` alerts/conflicts, act on `direct_messages`, or activate ready `backlog` tasks).\n"
        f"3. Keep messages concise. Once handled (no further action pending in this turn), exit cleanly so the runner waits at zero token cost.\n\n"
        f"## Live AICrewDeck Protocol Rules\n"
        f"{rules_text}\n"
    )


def _format_checkpoint_block(checkpoint: dict[str, Any] | None) -> str:
    if not checkpoint:
        return ""
    lines = ["## Prior Checkpoint (Resume From Here)"]
    if checkpoint.get("reason"):
        lines.append(f"- Reason paused: {checkpoint['reason']}")
    if checkpoint.get("summary"):
        lines.append(f"- Summary: {checkpoint['summary']}")
    files = checkpoint.get("files_modified") or []
    if files:
        lines.append(f"- Files modified ({len(files)}): {', '.join(files[:20])}")
    if checkpoint.get("diff_stat"):
        lines.append(f"- Diff stat:\n{checkpoint['diff_stat']}")
    return "\n".join(lines) + "\n\n"


def build_prompt(
    *,
    agent: str,
    workspace: Path,
    task: dict[str, Any],
    trigger_kind: str,
    trigger_body: str,
    rules_text: str,
    direct_messages: list[dict[str, Any]] | None = None,
    leases: list[dict[str, Any]] | None = None,
) -> str:
    messages = task.get("messages", [])
    history_lines = []
    for m in messages[-12:]:
        history_lines.append(
            f"- [#{m['id']} {m['kind']}] {m['from_agent']} -> {m['to_agent']}: {m['body']}"
        )
    history_block = "\n".join(history_lines) if history_lines else "(no prior messages)"
    checkpoint_block = _format_checkpoint_block(task.get("checkpoint"))

    action_hint = {
        "delegate": (
            f"1. Call `claim_task(task_id={task['id']}, agent=\"{agent}\")`.\n"
            f"2. Perform the task in `{workspace}`, run verification checks, and post brief `status` updates.\n"
            f"3. If anything is ambiguous, save a quick `save_checkpoint` if partial work was done, call `ask_question(task_id={task['id']}, from_agent=\"{agent}\", to_agent=\"{task['source_agent']}\", question=\"...\")`, and stop this turn so the runner wakes you when the answer arrives.\n"
            f"4. When finished, call `submit_for_review(task_id={task['id']}, agent=\"{agent}\", summary=\"...\")` (do NOT mark `done`) and end this turn—the runner will automatically wait for review feedback or the next task."
        ),
        "resume": (
            f"1. Call `claim_task(task_id={task['id']}, agent=\"{agent}\", note=\"Resuming from saved checkpoint.\")` if status is `on_hold`.\n"
            f"2. Inspect the prior checkpoint and modified files listed above, continue the remaining work in `{workspace}`, and run verification checks.\n"
            f"3. Call `submit_for_review(task_id={task['id']}, agent=\"{agent}\", summary=\"...\")` (do NOT mark `done`) and end this turn."
        ),
        "answer": (
            f"1. Continue task {task['id']} in `{workspace}` using the supervisor's answer below (and any checkpoint above).\n"
            f"2. Finish the work and run verification checks.\n"
            f"3. Call `submit_for_review(task_id={task['id']}, agent=\"{agent}\", summary=\"...\")` (do NOT mark `done`) and end this turn—the runner will automatically wait for review."
        ),
        "review_feedback": (
            f"1. Call `claim_task(task_id={task['id']}, agent=\"{agent}\", note=\"Addressing review feedback.\")` if status is `changes_requested`.\n"
            f"2. Address every requested item in `{workspace}` and re-run verification checks.\n"
            f"3. Call `submit_for_review(task_id={task['id']}, agent=\"{agent}\", summary=\"...\")` with what you updated (do NOT mark `done`) and end this turn—the runner will automatically wait for re-review."
        ),
    }.get(trigger_kind, "Continue the task and call `submit_for_review` when complete.")

    wt_block = ""
    if task.get("worktree_path") and task.get("worktree_branch"):
        wt_block = (
            f"## Isolated Worktree\n"
            f"- Worktree path (cwd): `{task['worktree_path']}`\n"
            f"- Branch: `{task['worktree_branch']}`\n"
            f"- Base commit: `{task.get('base_commit') or 'unknown'}`\n"
            f"- **Important:** Edit strictly inside `{task['worktree_path']}` and commit all changes on `{task['worktree_branch']}` before calling `submit_for_review`.\n\n"
        )

    dm_block = ""
    if direct_messages:
        dm_lines = [
            f"- [DM #{m.get('id', '?')}"
            + (f" reply_to=#{m['reply_to_id']}" if m.get("reply_to_id") else "")
            + f"] {m.get('from_agent', 'human')} -> {m.get('to_agent', agent)}: {m.get('body', '')}"
            for m in direct_messages
        ]
        dm_block = "## Direct Messages from Human (Read First)\n" + "\n".join(dm_lines) + "\n\n"

    res_block = ""
    if leases:
        r_lines = ["## Allocated Resources"]
        for lease in leases:
            env_map = lease.get("env") or {}
            if env_map:
                pairs = ", ".join(f"{k}={v}" for k, v in env_map.items())
                r_lines.append(f"- `{lease['resource_name']}` (port pool): {pairs} *(already set in env)*")
            else:
                exp = lease.get("expires_at") or "no expiry"
                r_lines.append(f"- `{lease['resource_name']}` (exclusive lease, expires: {exp})")
        res_block = "\n".join(r_lines) + "\n\n"

    return (
        f"You are worker `{agent}` operating in workspace `{workspace}` via the `ai-crew-deck` MCP tools.\n"
        f"This invocation is triggered by an outer runner script that handles waiting between turns.\n"
        f"Handle THIS single event and then exit the turn (do NOT loop on `wait_for_updates`).\n\n"
        f"{dm_block}"
        f"## Task\n"
        f"- Task ID: {task['id']}\n"
        f"- Milestone: M{task['milestone_number']} ({task.get('milestone_title', '')})\n"
        f"- Task #: {task['task_number']}\n"
        f"- Title: {task['title']}\n"
        f"- Source agent: {task['source_agent']}\n"
        f"- Current status: {task['status']}\n"
        f"- Review rounds: {task.get('review_rounds', 0)}/{task.get('max_review_rounds', 5)}\n"
        f"- Description:\n{task.get('description', '')}\n\n"
        f"{wt_block}"
        f"{res_block}"
        f"{checkpoint_block}"
        f"## Trigger ({trigger_kind})\n"
        f"{trigger_body}\n\n"
        f"## Recent Conversation\n"
        f"{history_block}\n\n"
        f"## What to do now\n"
        f"{action_hint}\n\n"
        f"## Live AICrewDeck Protocol Rules\n"
        f"{rules_text}\n"
    )


def _substitute_cmd(
    template: str, *, prompt: str, workspace: Path, prompt_file: str
) -> tuple[list[str], bool]:
    parts = shlex.split(template, posix=(os.name != "nt"))
    if os.name == "nt":
        # Windows shlex.split(posix=False) retains surrounding quotes on tokens.
        parts = [
            p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in ('"', "'") else p
            for p in parts
        ]
    uses_prompt_placeholder = "{prompt}" in template or "{prompt_file}" in template
    cmd = [
        p.replace("{prompt}", prompt)
        .replace("{prompt_file}", prompt_file)
        .replace("{workspace}", str(workspace))
        for p in parts
    ]
    return cmd, not uses_prompt_placeholder


class _ActivityStreamer:
    """Batches stdout/stderr lines and posts them to /api/tasks/{id}/activity without blocking."""

    def __init__(self, api_base: str, task_id: int, *, url: str | None = None, flush_interval: float = 0.6) -> None:
        self._url = url or f"{api_base}/api/tasks/{task_id}/activity"
        self._flush_interval = flush_interval
        self._lock = threading.Lock()
        self._pending: list[str] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def push(self, line: str) -> None:
        with self._lock:
            self._pending.append(line.rstrip("\r\n"))

    def _flush(self, client: httpx.Client) -> None:
        with self._lock:
            if not self._pending:
                return
            batch = self._pending[:50]
            del self._pending[:50]
        try:
            client.post(self._url, json={"lines": batch}, timeout=3.0)
        except Exception:
            pass

    def _loop(self) -> None:
        with httpx.Client(trust_env=False) as c:
            while not self._stop.is_set():
                self._flush(c)
                self._stop.wait(self._flush_interval)
            # Drain remaining lines cleanly
            for _ in range(5):
                with self._lock:
                    if not self._pending:
                        break
                self._flush(c)

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)


def _kill_proc_tree(proc: subprocess.Popen[str]) -> None:
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            return
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass


def _report_agent_busy(
    api_base: str,
    agent: str,
    *,
    busy: bool,
    task_id: int = 0,
    task_number: str = "",
    trigger: str = "",
) -> None:
    """Best-effort ephemeral busy/idle signal for the UI AgentStrip (zero DB writes)."""
    try:
        httpx.post(
            f"{api_base}/api/agents/{urllib.parse.quote(agent, safe='')}/state",
            json={
                "busy": busy,
                "task_id": task_id if task_id > 0 else None,
                "task_number": task_number,
                "trigger": trigger,
            },
            timeout=1.0,
        )
    except Exception:
        pass


def invoke_worker_cli(
    args: argparse.Namespace,
    api_base: str,
    task_id: int,
    workspace: Path,
    prompt: str,
    extra_env: dict[str, str] | None = None,
    task_number: str = "",
    trigger: str = "",
) -> tuple[int, bool, list[str]]:
    """Run the configured CLI streaming live output. Returns (returncode, was_interrupted, recent_lines)."""
    needs_file = "{prompt_file}" in args.cmd
    tmp_path = ""
    if needs_file:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".md", delete=False
        ) as tf:
            tf.write(prompt)
            tmp_path = tf.name

    interrupted = False
    recent_lines: deque[str] = deque(maxlen=60)
    streamer: _ActivityStreamer | None = None
    proc: subprocess.Popen[str] | None = None
    reported_busy = False
    try:
        cmd, use_stdin = _substitute_cmd(
            args.cmd, prompt=prompt, workspace=workspace, prompt_file=tmp_path
        )
        if args.dry_run:
            display_cmd = [
                part.replace(prompt, "<prompt>") if prompt in part else part
                for part in cmd
            ]
            log("INFO", f"[dry-run] cwd={workspace}")
            log("INFO", f"[dry-run] cmd={display_cmd} | stdin={'<prompt>' if use_stdin else 'none'}")
            print("--- PROMPT ---\n" + prompt + "\n--- END PROMPT ---", flush=True)
            return 0, False, []

        exe = cmd[0]
        if not shutil.which(exe) and not Path(exe).exists():
            log(
                "ERROR",
                f"executable '{exe}' not found on PATH. Install your agent CLI and sign in, or pass the full path in --cmd.",
            )
            return 127, False, [f"executable '{exe}' not found on PATH"]

        log("INFO", f"Launching: {exe} (cwd={workspace})")
        _report_agent_busy(
            api_base,
            args.agent,
            busy=True,
            task_id=task_id,
            task_number=task_number,
            trigger=trigger,
        )
        reported_busy = True
        if task_id > 0:
            streamer = _ActivityStreamer(api_base, task_id)
            streamer.start()
            streamer.push(f"[runner] Launching {exe} for task #{task_id}...")

        child_env = {**os.environ, **(extra_env or {})} if extra_env else None
        proc = subprocess.Popen(
            cmd,
            cwd=str(workspace),
            env=child_env,
            stdin=subprocess.PIPE if use_stdin else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        timed_out_flag = threading.Event()
        timeout_sec = max(0, int(getattr(args, "cmd_timeout", 0) or 0))
        timer: threading.Timer | None = None
        if timeout_sec > 0:
            def _on_timeout() -> None:
                timed_out_flag.set()
                log("WARN", f"Command timed out after {timeout_sec}s on task #{task_id}; terminating process tree (pid={proc.pid}).")
                _kill_proc_tree(proc)

            timer = threading.Timer(timeout_sec, _on_timeout)
            timer.daemon = True
            timer.start()

        try:
            if use_stdin and proc.stdin is not None:
                try:
                    proc.stdin.write(prompt)
                    proc.stdin.close()
                except OSError:
                    pass

            assert proc.stdout is not None
            out_q: queue.Queue[str | None] = queue.Queue()

            def _drain_stdout(pipe: Any) -> None:
                try:
                    for raw_line in pipe:
                        out_q.put(raw_line)
                except Exception:
                    pass
                finally:
                    out_q.put(None)

            reader_t = threading.Thread(target=_drain_stdout, args=(proc.stdout,), daemon=True)
            reader_t.start()

            eof = False
            post_exit_deadline: float | None = None
            while not eof:
                try:
                    line = out_q.get(timeout=0.25)
                except queue.Empty:
                    if timed_out_flag.is_set() or proc.poll() is not None:
                        if post_exit_deadline is None:
                            post_exit_deadline = time.monotonic() + 2.0
                        elif time.monotonic() >= post_exit_deadline:
                            # Detached child (e.g. Gradle/ADB daemon) kept stdout handle open.
                            break
                    continue
                if line is None:
                    eof = True
                    break
                print(line, end="", flush=True)
                recent_lines.append(line.rstrip("\r\n"))
                if streamer is not None:
                    streamer.push(line)
                if _console_streamer is not None:
                    _console_streamer.push(line)

            try:
                rc = proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                _kill_proc_tree(proc)
                rc = proc.poll() if proc.poll() is not None else 124
        finally:
            if timer is not None:
                timer.cancel()

        if timed_out_flag.is_set():
            msg_to = f"[runner] CLI timed out after {timeout_sec}s and was terminated."
            recent_lines.append(msg_to)
            if streamer is not None:
                streamer.push(msg_to)
            return 124, False, list(recent_lines)
        if streamer is not None:
            streamer.push(f"[runner] CLI exited with code {rc}.")
        level = "INFO" if rc == 0 else "WARN"
        log(level, f"CLI exited with code {rc}")
        return rc, False, list(recent_lines)
    except KeyboardInterrupt:
        interrupted = True
        log("WARN", "Interrupted by Ctrl+C while running CLI.")
        if streamer:
            streamer.push("[runner] Interrupted by Ctrl+C.")
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                proc.kill()
        return 130, True, list(recent_lines)
    except Exception as exc:
        log("ERROR", f"Failed running CLI: {exc}")
        if streamer:
            streamer.push(f"[runner] Error: {exc}")
        return 1, False, list(recent_lines) + [str(exc)]
    finally:
        if reported_busy:
            _report_agent_busy(api_base, args.agent, busy=False)
        if streamer:
            streamer.stop()
        if tmp_path:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except OSError:
                pass


def fetch_inbox_interruptible(
    client: httpx.Client,
    *,
    agent: str,
    since_id: int,
    wait_sec: int,
) -> dict[str, Any]:
    """Run blocking long-poll on a daemon thread so Ctrl+C exits within ~0.2s on Windows."""
    done = threading.Event()
    result: dict[str, Any] = {}
    error: list[BaseException] = []

    def _worker() -> None:
        try:
            resp = client.get(
                "/api/inbox",
                params={"agent": agent, "since_id": since_id, "wait": wait_sec},
                timeout=wait_sec + 15.0,
            )
            resp.raise_for_status()
            result["data"] = resp.json()
        except BaseException as exc:
            error.append(exc)
        finally:
            done.set()

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    while not done.wait(timeout=0.2):
        pass
    if error:
        raise error[0]
    return result["data"]


def fetch_task_detail(client: httpx.Client, task_id: int, agent: str) -> dict[str, Any]:
    resp = client.get(f"/api/tasks/{task_id}", params={"agent": agent}, timeout=15.0)
    resp.raise_for_status()
    return resp.json()


def is_board_paused(client: httpx.Client) -> bool:
    try:
        resp = client.get("/api/settings", timeout=5.0)
        resp.raise_for_status()
        return bool(resp.json().get("board_paused", False))
    except Exception:
        return False


def _wait_for_pause_wakeup(client: httpx.Client, agent_name: str, wait_sec: int = 60) -> None:
    """Sleep on server-side long-poll until hub.notify_all() (Resume) or timeout.

    Uses a high sentinel since_id so unrelated inbox messages never cause busy-spinning,
    while keeping last_seen_at fresh for the UI's live presence dot.
    """
    t0 = time.monotonic()
    try:
        fetch_inbox_interruptible(
            client,
            agent=agent_name,
            since_id=2_000_000_000,
            wait_sec=wait_sec,
        )
    except KeyboardInterrupt:
        raise
    except Exception:
        time.sleep(2.0)
        return
    # Guard against immediate return (e.g., if rules_updated is stale on server).
    if time.monotonic() - t0 < 0.5:
        time.sleep(2.0)


def wait_until_unpaused(client: httpx.Client, agent_name: str = "") -> None:
    if not is_board_paused(client):
        return
    log("INFO", "Board is paused — holding cleanly until resumed in UI...")
    while is_board_paused(client):
        if agent_name:
            _wait_for_pause_wakeup(client, agent_name)
        else:
            time.sleep(2.0)
    log("INFO", "Board resumed! Continuing...")


def _get_agent_state(client: httpx.Client, agent_name: str) -> dict[str, Any] | None:
    try:
        resp = client.get("/api/agents", timeout=5.0)
        resp.raise_for_status()
        for a in resp.json().get("agents", []):
            if a.get("name") == agent_name:
                return a
    except Exception:
        return None
    return None


def _agent_quota_cleared(client: httpx.Client, agent_name: str) -> bool:
    a = _get_agent_state(client, agent_name)
    if not a:
        return False
    return a.get("quota_status") == "ok" and not a.get("unavailable_until")


def _is_agent_paused(client: httpx.Client, agent_name: str) -> bool:
    a = _get_agent_state(client, agent_name)
    return bool(a.get("paused")) if a else False


def _wait_while_agent_paused(client: httpx.Client, agent_name: str) -> bool:
    """Wait via server-side long-poll while this specific agent is paused. Returns True if it waited."""
    if not _is_agent_paused(client, agent_name):
        return False
    log("INFO", f"Agent '{agent_name}' is paused — holding cleanly until resumed in UI...")
    while _is_agent_paused(client, agent_name):
        _wait_for_pause_wakeup(client, agent_name)
    log("INFO", f"Agent '{agent_name}' resumed! Re-checking board status for relevant tasks...")
    return True


def _write_pending_checkpoint_fallback(
    api_base: str,
    payload: dict[str, Any],
) -> None:
    """Persist an on_hold checkpoint to temp storage when the server is unreachable during teardown."""
    try:
        agent = str(payload.get("agent") or "worker")
        digest = hashlib.sha256(f"{api_base}|{agent}".encode("utf-8")).hexdigest()[:16]
        target = Path(tempfile.gettempdir()) / f"aicrewdeck_pending_checkpoint_{digest}.json"
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, target)
        log("INFO", f"Saved fallback checkpoint file for task #{payload.get('task_id')}: {target.name}")
    except Exception as exc:
        log("WARN", f"Failed writing fallback checkpoint file: {exc}")


def _save_auto_checkpoint(
    client: httpx.Client,
    *,
    task_id: int,
    agent: str,
    workspace: Path,
    before_git: dict[str, str],
    before_hashes: dict[str, str | None],
    reason: str,
    summary: str,
    set_on_hold: bool,
) -> list[str]:
    after_git, after_hashes = _git_dirty_hashes(workspace)
    changed_files = _diff_changed_files(before_git, after_git, before_hashes, after_hashes)
    diff_stat = _git_diff_stat(workspace)
    payload = {
        "agent": agent,
        "summary": summary,
        "files_modified": changed_files,
        "diff_stat": diff_stat,
        "reason": reason,
        "set_on_hold": set_on_hold,
    }
    try:
        client.post(
            f"/api/tasks/{task_id}/checkpoint",
            json=payload,
            timeout=10.0,
        )
        log(
            "INFO",
            f"Saved checkpoint for task #{task_id} (on_hold={set_on_hold}, {len(changed_files)} file(s) changed in run).",
        )
    except Exception as exc:
        log("WARN", f"Could not post checkpoint for task #{task_id} ({exc}); writing local fallback.")
        _write_pending_checkpoint_fallback(str(client.base_url).rstrip("/"), {"task_id": task_id, **payload})
    return changed_files


def _report_quota_exhausted(
    client: httpx.Client,
    *,
    task_id: int,
    agent: str,
    workspace: Path,
    before_git: dict[str, str],
    before_hashes: dict[str, str | None],
    rc: int,
    quota_note: str,
    unavailable_until: str | None,
) -> None:
    after_git, after_hashes = _git_dirty_hashes(workspace)
    changed_files = _diff_changed_files(before_git, after_git, before_hashes, after_hashes)
    diff_stat = _git_diff_stat(workspace)
    try:
        resp = client.post(
            f"/api/tasks/{task_id}/quota-exhausted",
            json={
                "agent": agent,
                "summary": (
                    f"Worker CLI exited with quota/credit exhaustion (rc={rc}). "
                    f"Staying alive and waiting to auto-resume after cooldown."
                ),
                "reason": f"quota_exhausted (rc={rc})",
                "unavailable_until": unavailable_until,
                "quota_note": quota_note,
                "files_modified": changed_files,
                "diff_stat": diff_stat,
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        avail = resp.json().get("available_workers", [])
        avail_names = ", ".join(w.get("name", "?") for w in avail) or "none"
        log(
            "WARN",
            f"Quota exhaustion reported for task #{task_id} "
            f"(retry at {unavailable_until or 'unknown'}, {len(changed_files)} file(s) changed, backup workers: {avail_names}).",
        )
    except Exception as exc:
        log("WARN", f"Could not report quota exhaustion for task #{task_id}; falling back to checkpoint: {exc}")
        _save_auto_checkpoint(
            client,
            task_id=task_id,
            agent=agent,
            workspace=workspace,
            before_git=before_git,
            before_hashes=before_hashes,
            reason=f"quota_exhausted (rc={rc})",
            summary=quota_note or f"Worker CLI exited with code {rc} (quota exhausted).",
            set_on_hold=True,
        )


def _resolve_task_workspace(
    client: httpx.Client,
    task: dict[str, Any],
    agent: str,
    default_workspace: Path,
    *,
    no_worktrees: bool = False,
    copy_files: str = "",
) -> tuple[Path | None, dict[str, Any]]:
    """Return (effective_workspace, task). Auto-enables & creates per-task worktree when unconfigured."""
    wt_path = task.get("worktree_path")
    if wt_path and task.get("worktree_status") in ("active", "conflict"):
        p = Path(wt_path)
        if p.exists():
            return p, task
    try:
        ms_num = int(task.get("milestone_number") or 0)
        ms_list = client.get("/api/milestones", timeout=10.0).json().get("milestones", [])
        ms = next((m for m in ms_list if m.get("number") == ms_num), None)
        if ms and not ms.get("repo_root") and not no_worktrees and ms_num > 0:
            _auto_enable_milestone_worktrees(
                client,
                milestone_number=ms_num,
                workspace=default_workspace,
                copy_files=copy_files,
            )
            ms_list = client.get("/api/milestones", timeout=10.0).json().get("milestones", [])
            ms = next((m for m in ms_list if m.get("number") == ms_num), None)
        if ms and ms.get("worktree_mode") == "per_task":
            resp = client.post(
                f"/api/tasks/{task['id']}/worktree",
                json={"agent": agent},
                timeout=30.0,
            )
            resp.raise_for_status()
            data = resp.json()
            updated_task = data.get("task") or task
            wt = data.get("worktree") or {}
            created_path = wt.get("worktree_path") or updated_task.get("worktree_path")
            if created_path:
                action = "Reusing" if wt.get("reused") else "Created"
                log("INFO", f"{action} task worktree: {created_path} (branch={updated_task.get('worktree_branch')})")
                return Path(created_path), updated_task
    except Exception as exc:
        log("ERROR", f"Failed to prepare isolated worktree for task #{task['id']}: {exc}")
        return None, task
    return default_workspace, task


def process_event(
    client: httpx.Client,
    args: argparse.Namespace,
    api_base: str,
    workspace: Path,
    *,
    task_id: int,
    trigger_kind: str,
    trigger_body: str,
    rules_text: str,
    run_counts: dict[int, int],
    direct_messages: list[dict[str, Any]] | None = None,
) -> tuple[bool, bool, dict[str, Any] | None]:
    """Handle one actionable event. Returns (cli_invoked, interrupted, cooldown_info)."""
    wait_until_unpaused(client, args.agent)
    task = fetch_task_detail(client, task_id, args.agent)
    if args.milestone > 0 and task.get("milestone_number") != args.milestone:
        log(
            "INFO",
            f"Skipping M{task.get('milestone_number')}/{task['task_number']} "
            f"(filtered to --milestone {args.milestone}).",
        )
        return False, False, None

    runs = run_counts.get(task_id, 0)
    if args.max_runs_per_task > 0 and runs >= args.max_runs_per_task:
        log(
            "WARN",
            f"Safety cap reached ({runs}/{args.max_runs_per_task} runs) on "
            f"M{task['milestone_number']}/{task['task_number']}; escalating to human.",
        )
        if not args.dry_run:
            client.post(
                f"/api/tasks/{task_id}/messages",
                json={
                    "from_agent": args.agent,
                    "to_agent": "human",
                    "kind": "question",
                    "body": (
                        f"Runner safety limit ({runs}/{args.max_runs_per_task} CLI invocations) reached "
                        f"for {task['task_number']}. Paused for human review."
                    ),
                },
                timeout=15.0,
            )
        return False, False, None

    if not args.dry_run:
        effective_workspace, task = _resolve_task_workspace(
            client,
            task,
            args.agent,
            workspace,
            no_worktrees=getattr(args, "no_worktrees", False),
            copy_files=getattr(args, "copy_files", ""),
        )
        if effective_workspace is None:
            log("ERROR", f"Skipping M{task['milestone_number']}/{task['task_number']} because isolated worktree setup failed.")
            return False, False, None
    else:
        effective_workspace = Path(task["worktree_path"]) if task.get("worktree_path") else workspace

    # Pre-flight acquire required resources BEFORE launching CLI (zero wasted tokens if busy).
    req_resources = task.get("required_resources") or []
    acquired_leases: list[dict[str, Any]] = []
    lease_env: dict[str, str] = {}
    if req_resources and not args.dry_run:
        for res_name in req_resources:
            try:
                r = client.post(
                    f"/api/resources/{urllib.parse.quote(res_name, safe='')}/acquire",
                    json={"agent": args.agent, "task_id": task_id, "note": f"runner {task['task_number']}"},
                    timeout=10.0,
                )
            except Exception as exc:
                log("WARN", f"Could not acquire resource '{res_name}' for task #{task_id}: {exc}")
                for prev_l in acquired_leases:
                    try:
                        client.post(
                            f"/api/resources/{urllib.parse.quote(prev_l['resource_name'], safe='')}/release",
                            json={"agent": args.agent, "task_id": task_id},
                            timeout=5.0,
                        )
                    except Exception:
                        pass
                return False, False, None
            if r.status_code == 409:
                detail = ""
                try:
                    detail = r.json().get("detail", "resource busy")
                except Exception:
                    detail = r.text
                log("INFO", f"Deferring M{task['milestone_number']}/{task['task_number']} (0 tokens spent) — {detail}")
                for prev_l in acquired_leases:
                    try:
                        client.post(
                            f"/api/resources/{urllib.parse.quote(prev_l['resource_name'], safe='')}/release",
                            json={"agent": args.agent, "task_id": task_id},
                            timeout=5.0,
                        )
                    except Exception:
                        pass
                return False, False, None
            if r.status_code >= 400:
                log("ERROR", f"Resource '{res_name}' error ({r.status_code}): {r.text}")
                for prev_l in acquired_leases:
                    try:
                        client.post(
                            f"/api/resources/{urllib.parse.quote(prev_l['resource_name'], safe='')}/release",
                            json={"agent": args.agent, "task_id": task_id},
                            timeout=5.0,
                        )
                    except Exception:
                        pass
                return False, False, None
            lease_obj = r.json().get("lease") or {}
            acquired_leases.append(lease_obj)
            for k, v in (lease_obj.get("env") or {}).items():
                lease_env[str(k)] = str(v)

    rev_used = task.get("review_rounds", 0)
    rev_max = task.get("max_review_rounds")
    rev_tag = f" | rev {rev_used}/{rev_max}" if rev_max else ""
    log(
        "INFO",
        f"Handling M{task['milestone_number']}/{task['task_number']} "
        f"({task['title']}) — trigger={trigger_kind}{rev_tag} | run {runs + 1}/{args.max_runs_per_task or '∞'}",
    )
    prompt = build_prompt(
        agent=args.agent,
        workspace=effective_workspace,
        task=task,
        trigger_kind=trigger_kind,
        trigger_body=trigger_body,
        rules_text=rules_text,
        direct_messages=direct_messages,
        leases=acquired_leases or None,
    )
    run_counts[task_id] = runs + 1

    before_git, before_hashes = _git_dirty_hashes(effective_workspace) if not args.dry_run else ({}, {})
    try:
        rc, interrupted, recent_lines = invoke_worker_cli(
            args,
            api_base,
            task_id,
            effective_workspace,
            prompt,
            extra_env=lease_env or None,
            task_number=task.get("task_number", ""),
            trigger=trigger_kind,
        )
    finally:
        # Release exclusive leases immediately after CLI exits so nothing stays stuck after a turn.
        for lease_obj in acquired_leases:
            if not (lease_obj.get("ports") or lease_obj.get("env")):
                try:
                    client.post(
                        f"/api/resources/{urllib.parse.quote(lease_obj['resource_name'], safe='')}/release",
                        json={"agent": args.agent, "task_id": task_id},
                        timeout=5.0,
                    )
                except Exception:
                    pass
    cooldown_info: dict[str, Any] | None = None

    if not args.dry_run:
        # Check current status after CLI exit to decide whether to auto-hold & checkpoint.
        try:
            post_task = fetch_task_detail(client, task_id, args.agent)
            post_status = post_task.get("status", "")
        except Exception:
            post_status = ""

        if interrupted:
            _save_auto_checkpoint(
                client,
                task_id=task_id,
                agent=args.agent,
                workspace=effective_workspace,
                before_git=before_git,
                before_hashes=before_hashes,
                reason="worker_interrupted (Ctrl+C)",
                summary="Worker was interrupted manually mid-task. Resume from modified files and conversation history.",
                set_on_hold=True,
            )
        elif rc != 0:
            is_quota, quota_line, unavailable_until, has_det = _detect_quota_exhaustion(recent_lines)
            if is_quota:
                _report_quota_exhausted(
                    client,
                    task_id=task_id,
                    agent=args.agent,
                    workspace=effective_workspace,
                    before_git=before_git,
                    before_hashes=before_hashes,
                    rc=rc,
                    quota_note=quota_line,
                    unavailable_until=unavailable_until,
                )
                cooldown_info = {
                    "task_id": task_id,
                    "unavailable_until": unavailable_until,
                    "has_deterministic_until": has_det,
                    "probe_count": 0,
                    "parked": False,
                }
            else:
                _save_auto_checkpoint(
                    client,
                    task_id=task_id,
                    agent=args.agent,
                    workspace=effective_workspace,
                    before_git=before_git,
                    before_hashes=before_hashes,
                    reason=f"worker_exited (rc={rc})",
                    summary=f"Worker CLI exited with non-zero status {rc} before submitting for review.",
                    set_on_hold=True,
                )
        elif post_status == "in_progress":
            _save_auto_checkpoint(
                client,
                task_id=task_id,
                agent=args.agent,
                workspace=effective_workspace,
                before_git=before_git,
                before_hashes=before_hashes,
                reason="worker_exited_in_progress",
                summary="Worker CLI exited while task was still in_progress (without calling ask_question or submit_for_review).",
                set_on_hold=True,
            )
        elif post_status == "needs_info":
            # Save modified files alongside the worker's question without changing needs_info.
            _save_auto_checkpoint(
                client,
                task_id=task_id,
                agent=args.agent,
                workspace=effective_workspace,
                before_git=before_git,
                before_hashes=before_hashes,
                reason="waiting_for_supervisor",
                summary="Worker paused waiting for answer to its question.",
                set_on_hold=False,
            )

    return True, interrupted, cooldown_info


def _scan_and_process_queued(
    client: httpx.Client,
    args: argparse.Namespace,
    api_base: str,
    workspace: Path,
    *,
    rules_text: str,
    run_counts: dict[int, int],
    handled_task_ids: set[int],
    stop_if_paused: bool = True,
) -> tuple[bool, bool, dict[str, Any] | None, int | None]:
    """Scan board for queued tasks assigned to this agent (skipping done/failed/reassigned)."""
    any_ran = False
    current_tid: int | None = None
    for status in ("changes_requested", "on_hold", "todo", "needs_info"):
        params: dict[str, Any] = {"status": status, "assigned_agent": args.agent}
        if args.milestone > 0:
            params["milestone_number"] = args.milestone
        queued = client.get("/api/tasks", params=params, timeout=15.0).json().get("tasks", [])
        for t in queued:
            # If agent got paused mid-scan, only continue finishing changes_requested tasks.
            if stop_if_paused and status != "changes_requested" and _is_agent_paused(client, args.agent):
                return any_ran, False, None, current_tid
            detail = fetch_task_detail(client, t["id"], args.agent)
            msgs = detail.get("messages", [])
            last_msg = msgs[-1] if msgs else {"kind": "delegate", "body": detail.get("description", "")}
            if status == "needs_info":
                # Only auto-resume needs_info if an answer arrived after the question.
                if last_msg.get("kind") != "answer":
                    continue
                trig_kind = "answer"
            elif status == "changes_requested":
                trig_kind = "review_feedback"
            elif status == "on_hold":
                trig_kind = "resume"
            else:
                trig_kind = "delegate"

            current_tid = t["id"]
            ran, interrupted, cooldown_info = process_event(
                client,
                args,
                api_base,
                workspace,
                task_id=t["id"],
                trigger_kind=trig_kind,
                trigger_body=last_msg.get("body", ""),
                rules_text=rules_text,
                run_counts=run_counts,
            )
            if ran:
                any_ran = True
                handled_task_ids.add(t["id"])
            if cooldown_info:
                return any_ran, interrupted, cooldown_info, current_tid
            if interrupted:
                return any_ran, True, None, current_tid
            if ran and args.once:
                return any_ran, False, None, current_tid
    return any_ran, False, None, current_tid


def _build_supervisor_queue_snapshot(client: httpx.Client, milestone: int) -> tuple[str, list[dict[str, Any]]]:
    params: dict[str, Any] = {}
    if milestone > 0:
        params["milestone_number"] = milestone
    tasks = client.get("/api/tasks", params=params, timeout=15.0).json().get("tasks", [])
    interesting = [
        t for t in tasks
        if t.get("status") in ("in_review", "needs_info", "on_hold") or t.get("is_ready")
    ]
    if not interesting:
        return "(no pending reviews, questions, holds, or ready backlog tasks)", []
    lines = []
    for t in interesting[:15]:
        tag = "READY" if t.get("is_ready") else t["status"]
        lines.append(f"- [#{t['id']} {t['task_number']}] ({tag}) {t['title']} — assigned: {t.get('assigned_agent') or 'unassigned'}")
    return "\n".join(lines), interesting


def _run_supervisor_loop(
    client: httpx.Client,
    args: argparse.Namespace,
    api_base: str,
    workspace: Path,
    *,
    wait_sec: int,
    rules_version: int,
    rules_text: str,
    cursor: int,
) -> int:
    rotate_every = max(0, int(getattr(args, "rotate_every", 3) or 0))
    cycle_num = 1
    approvals_in_cycle = 0
    total_approvals = 0
    pending_direct: list[dict[str, Any]] = []

    def _run_turn(
        *,
        trigger_kind: str,
        trigger_body: str,
        task_id: int = 0,
        dms: list[dict[str, Any]] | None = None,
    ) -> tuple[bool, bool]:
        nonlocal cycle_num, approvals_in_cycle, total_approvals
        if _is_agent_paused(client, args.agent):
            log("INFO", f"Supervisor '{args.agent}' is paused — deferring {trigger_kind}.")
            return False, False
        task_obj = fetch_task_detail(client, task_id, args.agent) if task_id > 0 else None
        if task_obj and args.milestone > 0 and task_obj.get("milestone_number") != args.milestone:
            return False, False
        pre_status = task_obj.get("status", "") if task_obj else ""
        q_summary, _ = _build_supervisor_queue_snapshot(client, args.milestone)
        prompt = build_supervisor_prompt(
            agent=args.agent,
            workspace=workspace,
            trigger_kind=trigger_kind,
            trigger_body=trigger_body,
            rules_text=rules_text,
            cycle_num=cycle_num,
            approvals_in_cycle=approvals_in_cycle,
            rotate_every=rotate_every,
            task=task_obj,
            queue_summary=q_summary,
            direct_messages=dms,
        )
        log(
            "INFO",
            f"Supervisor turn (cycle #{cycle_num}, {approvals_in_cycle}/{rotate_every or '∞'} approvals) "
            f"— trigger={trigger_kind}" + (f" task=#{task_id}" if task_id > 0 else ""),
        )
        rc, interrupted, recent_lines = invoke_worker_cli(
            args,
            api_base,
            task_id,
            workspace,
            prompt,
            task_number=(task_obj or {}).get("task_number", ""),
            trigger=trigger_kind,
        )
        if not args.dry_run and rc == 0:
            # Verify recovery only after an actual clean CLI turn succeeds.
            try:
                ags = client.get("/api/agents", timeout=5.0).json().get("agents", [])
                me = next((a for a in ags if a.get("name") == args.agent), None)
                if me and (me.get("quota_status") == "exhausted" or me.get("unavailable_until")):
                    client.post(f"/api/agents/{args.agent}/resume", json={}, timeout=5.0)
            except Exception:
                pass
        elif not args.dry_run and rc != 0:
            is_quota, quota_line, until_ts, _ = _detect_quota_exhaustion(recent_lines)
            if is_quota:
                log("WARN", f"Supervisor quota exhausted (retry at {until_ts or 'unknown'}): {quota_line[:160]}")
                try:
                    client.post(
                        f"/api/agents/{args.agent}/quota",
                        json={
                            "quota_status": "exhausted",
                            "unavailable_until": until_ts,
                            "quota_note": quota_line[:600],
                        },
                        timeout=5.0,
                    )
                except Exception:
                    pass
        if not args.dry_run and task_id > 0:
            try:
                post_status = fetch_task_detail(client, task_id, args.agent).get("status", "")
            except Exception:
                post_status = ""
            if pre_status != "done" and post_status == "done":
                approvals_in_cycle += 1
                total_approvals += 1
                log("INFO", f"Task #{task_id} approved ({approvals_in_cycle}/{rotate_every or '∞'} in cycle #{cycle_num}, {total_approvals} total).")
                if rotate_every > 0 and approvals_in_cycle >= rotate_every:
                    log(
                        "INFO",
                        f"[ROTATE] Reached {rotate_every} approved task(s) — rotating to fresh supervisor cycle #{cycle_num + 1} (0 carried context).",
                    )
                    cycle_num += 1
                    approvals_in_cycle = 0
        return True, interrupted

    # Startup scan: handle queued reviews / questions / holds / ready backlog tasks immediately.
    if _wait_while_agent_paused(client, args.agent):
        board = client.get("/api/board", timeout=15.0).json()
        cursor = max(cursor, int(board.get("last_message_id", cursor)))

    q_summary, pending_tasks = _build_supervisor_queue_snapshot(client, args.milestone)
    if pending_tasks:
        first = pending_tasks[0]
        ran, intr = _run_turn(
            trigger_kind="startup_scan",
            trigger_body=f"Startup scan found {len(pending_tasks)} task(s) needing supervisor attention.",
            task_id=int(first["id"]),
        )
        if intr or (ran and args.once):
            return 0

    log(
        "INFO",
        f"Supervisor listening (since_id={cursor}, wait={wait_sec}s, rotate_every={rotate_every or 'per-turn'})... Ctrl+C to stop.",
    )
    while True:
        try:
            wait_until_unpaused(client, args.agent)
            if _is_agent_paused(client, args.agent):
                _wait_while_agent_paused(client, args.agent)
                board_tail = int(client.get("/api/board", timeout=15.0).json().get("last_message_id", cursor))
                cursor = max(cursor, board_tail)
                continue

            data = fetch_inbox_interruptible(
                client,
                agent=args.agent,
                since_id=cursor,
                wait_sec=wait_sec,
            )
        except KeyboardInterrupt:
            log("INFO", "Stopped.")
            return 0
        except Exception as exc:
            log("WARN", f"Connection error ({exc}); retrying in 2s...")
            time.sleep(2.0)
            continue

        if data.get("rules_updated") and data.get("rules"):
            rules_version = data["rules_version"]
            rules_text = data["rules"]["combined"]
            log("INFO", f"Reloaded live protocol rules v{rules_version}.")

        cursor = max(cursor, int(data.get("last_id", cursor)))
        for dm in data.get("direct_messages", []) or []:
            pending_direct.append(dm)
            log("INFO", f"Direct message received from {dm.get('from_agent', 'human')}: {str(dm.get('body', ''))[:160]}")

        messages = data.get("messages", [])
        actionable = [m for m in messages if _is_supervisor_actionable(m, args.agent)]

        if actionable:
            for msg in actionable:
                ran, intr = _run_turn(
                    trigger_kind=msg.get("kind", "status"),
                    trigger_body=msg.get("body", ""),
                    task_id=int(msg["task_id"]),
                    dms=pending_direct or None,
                )
                if ran:
                    pending_direct.clear()
                if intr or (ran and args.once):
                    return 0
        elif pending_direct:
            # Wake supervisor immediately when human leaves a direct message (even with no task event).
            ran, intr = _run_turn(
                trigger_kind="direct_message",
                trigger_body="New direct message(s) received from human.",
                task_id=0,
                dms=pending_direct,
            )
            if ran:
                pending_direct.clear()
            if intr or (ran and args.once):
                return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Long-polling CLI runner that executes --cmd only when work arrives."
    )
    parser.add_argument(
        "--workspace",
        "--repo",
        dest="workspace",
        required=True,
        help="Target workspace or repository directory.",
    )
    parser.add_argument(
        "--role",
        default="worker",
        choices=["worker", "supervisor"],
        help="Agent role for this runner (default: worker). Use 'supervisor' for auto-rotating headless review turns.",
    )
    parser.add_argument(
        "--agent",
        default="",
        help="Agent name (defaults to 'worker-1' for worker, 'supervisor' for supervisor).",
    )
    parser.add_argument(
        "--rotate-every",
        type=int,
        default=3,
        help="For --role supervisor: rotate cycle counter after N approved tasks (0 = fresh cycle every turn, default: 3).",
    )
    parser.add_argument("--api", default=DEFAULT_API_URL, help="Task Board API base URL.")
    parser.add_argument(
        "--cmd",
        default=DEFAULT_CMD,
        help="Command template with {prompt}, {prompt_file}, and {workspace} (or set TASKBOARD_AGENT_CMD). Pipes prompt on stdin if neither prompt placeholder is used.",
    )
    parser.add_argument("--model", default="", help="Optional model default sent on registration (auto-detected from --cmd if omitted).")
    parser.add_argument("--tier", default="", choices=["", "fast", "balanced", "high"], help="Optional tier default (fast|balanced|high).")
    parser.add_argument("--capabilities", default="", help="Optional comma-separated capability tags (e.g. 'backend,tests,docs').")
    parser.add_argument("--notes", default="", help="Optional 1-line notes/strengths default for the UI profile catalog.")
    parser.add_argument(
        "--milestone",
        type=int,
        default=0,
        help="Only process tasks in this milestone number (0 = all).",
    )
    parser.add_argument("--wait", type=int, default=60, help="Long-poll timeout in seconds (default: 60).")
    parser.add_argument(
        "--max-runs-per-task",
        type=int,
        default=8,
        help="Safety cap on CLI invocations per task in this session (0 = unlimited, default: 8).",
    )
    parser.add_argument(
        "--from-beginning",
        action="store_true",
        help="Start inbox cursor at since_id=0 instead of latest.",
    )
    parser.add_argument("--once", action="store_true", help="Exit after handling one actionable event.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print generated command and prompt without executing --cmd.",
    )
    parser.add_argument(
        "--no-worktrees",
        action="store_true",
        help="Disable auto-enabling per_task git worktrees for --milestone.",
    )
    parser.add_argument(
        "--copy-files",
        default="",
        help="Comma-separated gitignored relative files to copy when auto-enabling worktrees (e.g. '.env,local.properties').",
    )
    parser.add_argument(
        "--cmd-timeout",
        type=int,
        default=0,
        help="Optional per-invocation timeout in seconds (0 = unlimited). Kills hung child process trees and checkpoints on_hold.",
    )
    args = parser.parse_args()
    if not args.agent.strip():
        args.agent = "supervisor" if args.role == "supervisor" else "worker-1"

    if not args.cmd:
        parser.error("Provide --cmd \"...\" or set the AICREWDECK_AGENT_CMD environment variable.")

    workspace = Path(args.workspace).resolve()
    if not workspace.exists():
        log("ERROR", f"Workspace path does not exist: {workspace}")
        return 2

    api_base = args.api.rstrip("/")
    wait_sec = max(1, min(args.wait, 120))
    model_default = args.model.strip() or _extract_model_from_cmd(args.cmd)

    lock: _SingleInstanceLock | None = None
    if not args.dry_run:
        lock = _SingleInstanceLock(api_base, args.agent)
        ok, holder_pid = lock.acquire()
        if not ok:
            pid_info = f" (pid={holder_pid})" if holder_pid else ""
            log(
                "ERROR",
                f"Another runner for agent '{args.agent}' against {api_base} is already running{pid_info}. Exiting.",
            )
            return 1

    def _handle_stop_signal(signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt(f"Received signal {signum}")

    for sig_name in ("SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_stop_signal)
            except (ValueError, OSError):
                pass

    global _console_streamer
    presence: _PresenceStream | None = None
    if not args.dry_run:
        presence = _PresenceStream(api_base, args.agent)
        presence.start()
        _console_streamer = _ActivityStreamer(
            api_base,
            0,
            url=f"{api_base}/api/agents/{urllib.parse.quote(args.agent, safe='')}/console",
            flush_interval=0.4,
        )
        _console_streamer.start()
    try:
        return _run_main_loop(args, api_base, workspace, wait_sec, model_default)
    finally:
        if _console_streamer is not None:
            _console_streamer.stop()
            _console_streamer = None
        if presence is not None:
            presence.stop()
        if lock is not None:
            lock.release()


class _PresenceStream:
    """Keeps a lightweight SSE connection open to /api/agents/{name}/presence for instant UI online/offline status."""

    def __init__(self, api_base: str, agent: str) -> None:
        self._url = f"{api_base}/api/agents/{urllib.parse.quote(agent, safe='')}/presence"
        self._stop = threading.Event()
        self._resp: httpx.Response | None = None
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            resp = self._resp
            self._resp = None
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass
        self._thread.join(timeout=1.5)

    def _loop(self) -> None:
        timeout = httpx.Timeout(connect=5.0, read=25.0, write=5.0, pool=5.0)
        while not self._stop.is_set():
            try:
                with httpx.Client(timeout=timeout, trust_env=False) as client:
                    with client.stream("GET", self._url) as resp:
                        if resp.status_code != 200:
                            self._stop.wait(3.0)
                            continue
                        with self._lock:
                            self._resp = resp
                        try:
                            for _ in resp.iter_lines():
                                if self._stop.is_set():
                                    break
                        finally:
                            with self._lock:
                                if self._resp is resp:
                                    self._resp = None
            except Exception:
                pass
            if not self._stop.is_set():
                self._stop.wait(2.0)


def _run_main_loop(
    args: argparse.Namespace,
    api_base: str,
    workspace: Path,
    wait_sec: int,
    model_default: str,
) -> int:
    with httpx.Client(base_url=api_base, timeout=wait_sec + 15.0, trust_env=False) as client:
        # 1. Handshake registration -> pull live worker rules & prepopulate profile defaults
        while True:
            try:
                reg = client.post(
                    "/api/agents/register",
                    json={
                        "name": args.agent,
                        "role": args.role,
                        "model": model_default or None,
                        "tier": args.tier or None,
                        "capabilities": args.capabilities or None,
                        "notes": args.notes or None,
                        "consume_direct": False,
                    },
                    timeout=5.0,
                )
                reg.raise_for_status()
                reg_data = reg.json()
                break
            except KeyboardInterrupt:
                log("INFO", "Stopped.")
                return 0
            except Exception as exc:
                log("WARN", f"Waiting for Task Board API at {api_base} ({exc}); retrying in 2s...")
                try:
                    time.sleep(2.0)
                except KeyboardInterrupt:
                    log("INFO", "Stopped.")
                    return 0

        rules_version = reg_data["rules_version"]
        rules_text = reg_data["rules"]["combined"]
        agent_info = reg_data.get("agent", {})
        log(
            "INFO",
            f"Registered '{args.agent}' (role={args.role}, rules v{rules_version}, "
            f"model={agent_info.get('model') or 'default'}, tier={agent_info.get('tier') or 'unset'}) "
            f"| workspace={workspace} | api={api_base}",
        )

        if args.role == "supervisor":
            if args.from_beginning:
                sup_cursor = 0
            else:
                board = client.get("/api/board", timeout=15.0).json()
                sup_cursor = int(board.get("last_message_id", 0))
            return _run_supervisor_loop(
                client,
                args,
                api_base,
                workspace,
                wait_sec=wait_sec,
                rules_version=rules_version,
                rules_text=rules_text,
                cursor=sup_cursor,
            )

        # Auto-enable per_task isolated sibling worktrees for git-backed milestones (unless opted out).
        if not args.no_worktrees and not args.dry_run and args.milestone > 0:
            _auto_enable_milestone_worktrees(
                client,
                milestone_number=args.milestone,
                workspace=workspace,
                copy_files=args.copy_files,
            )

        # Initialize cursor at current board tail unless --from-beginning is set.
        if args.from_beginning:
            cursor = 0
        else:
            board = client.get("/api/board", timeout=15.0).json()
            cursor = int(board.get("last_message_id", 0))

        # 2. Pick up any already-queued tasks (changes_requested, on_hold, todo, or answered needs_info).
        run_counts: dict[int, int] = {}
        handled_task_ids_on_boot: set[int] = set()
        pending_cooldown: dict[str, Any] | None = None
        current_task_id: int | None = None
        pending_direct: list[dict[str, Any]] = []
        deferred_for_resources: set[int] = set()

        if _wait_while_agent_paused(client, args.agent):
            board = client.get("/api/board", timeout=15.0).json()
            cursor = max(cursor, int(board.get("last_message_id", cursor)))

        ran_boot, interrupted_boot, cd_boot, current_task_id = _scan_and_process_queued(
            client,
            args,
            api_base,
            workspace,
            rules_text=rules_text,
            run_counts=run_counts,
            handled_task_ids=handled_task_ids_on_boot,
        )
        if cd_boot:
            pending_cooldown = cd_boot
        if interrupted_boot:
            return 0
        if ran_boot and args.once and not cd_boot:
            return 0

        # 3. Persistent long-poll loop (zero idle LLM turns; respects board pause, per-agent pause & cooldowns).
        log("INFO", f"Listening for tasks/feedback (since_id={cursor}, wait={wait_sec}s)... Ctrl+C to stop.")
        while True:
            try:
                wait_until_unpaused(client, args.agent)
                # If agent is paused and has NO active current task, wait cleanly and resync board on resume.
                if current_task_id is None and _is_agent_paused(client, args.agent):
                    _wait_while_agent_paused(client, args.agent)
                    board_tail = int(client.get("/api/board", timeout=15.0).json().get("last_message_id", cursor))
                    ran_r, intr_r, cd_r, current_task_id = _scan_and_process_queued(
                        client,
                        args,
                        api_base,
                        workspace,
                        rules_text=rules_text,
                        run_counts=run_counts,
                        handled_task_ids=handled_task_ids_on_boot,
                    )
                    cursor = max(cursor, board_tail)
                    if cd_r:
                        pending_cooldown = cd_r
                    if intr_r:
                        return 0
                    if ran_r and args.once and not cd_r:
                        return 0
                    continue

                poll_wait = wait_sec
                if pending_cooldown is not None:
                    cd_tid = pending_cooldown["task_id"]
                    until_dt = _parse_iso_utc(pending_cooldown.get("unavailable_until"))
                    now_utc = datetime.now(timezone.utc)
                    remaining = (until_dt - now_utc).total_seconds() if until_dt else 0.0
                    cleared_early = _agent_quota_cleared(client, args.agent)
                    parked = bool(pending_cooldown.get("parked"))

                    if cleared_early:
                        cd_task = fetch_task_detail(client, cd_tid, args.agent)
                        pending_cooldown = None
                        if (
                            cd_task.get("status") == "on_hold"
                            and cd_task.get("assigned_agent") == args.agent
                            and not _is_agent_paused(client, args.agent)
                        ):
                            log(
                                "INFO",
                                f"Operator/board cleared cooldown — resuming M{cd_task['milestone_number']}/{cd_task['task_number']}...",
                            )
                            current_task_id = cd_tid
                            ran, interrupted, next_cd = process_event(
                                client,
                                args,
                                api_base,
                                workspace,
                                task_id=cd_tid,
                                trigger_kind="resume",
                                trigger_body="Operator/board cleared cooldown — resuming from saved checkpoint.",
                                rules_text=rules_text,
                                run_counts=run_counts,
                            )
                            if next_cd:
                                pending_cooldown = next_cd
                            if interrupted:
                                return 0
                            if ran and args.once and not next_cd:
                                return 0
                            continue
                        else:
                            if current_task_id == cd_tid and cd_task.get("status") in ("done", "failed"):
                                current_task_id = None
                            elif cd_task.get("assigned_agent") != args.agent:
                                current_task_id = None
                            log(
                                "INFO",
                                f"Skipping auto-resume of M{cd_task['milestone_number']}/{cd_task['task_number']} "
                                f"(status={cd_task.get('status')}, assigned_agent={cd_task.get('assigned_agent')}, "
                                f"paused={_is_agent_paused(client, args.agent)}).",
                            )
                    elif parked:
                        poll_wait = wait_sec
                    elif remaining <= 0:
                        cd_task = fetch_task_detail(client, cd_tid, args.agent)
                        if (
                            cd_task.get("status") != "on_hold"
                            or cd_task.get("assigned_agent") != args.agent
                            or _is_agent_paused(client, args.agent)
                        ):
                            if current_task_id == cd_tid and cd_task.get("status") in ("done", "failed"):
                                current_task_id = None
                            elif cd_task.get("assigned_agent") != args.agent:
                                current_task_id = None
                            pending_cooldown = None
                            log(
                                "INFO",
                                f"Skipping probe/resume of M{cd_task['milestone_number']}/{cd_task['task_number']} "
                                f"(status={cd_task.get('status')}, assigned_agent={cd_task.get('assigned_agent')}, "
                                f"paused={_is_agent_paused(client, args.agent)}).",
                            )
                        else:
                            healthy, p_intr, next_det_until, has_det, p_detail = _probe_worker_cli(args, workspace)
                            if p_intr:
                                return 0
                            if healthy:
                                log(
                                    "INFO",
                                    f"Quota probe returned PONG — clearing cooldown and resuming M{cd_task['milestone_number']}/{cd_task['task_number']}...",
                                )
                                try:
                                    client.post(f"/api/agents/{args.agent}/resume", timeout=5.0)
                                except Exception:
                                    pass
                                pending_cooldown = None
                                current_task_id = cd_tid
                                ran, interrupted, next_cd = process_event(
                                    client,
                                    args,
                                    api_base,
                                    workspace,
                                    task_id=cd_tid,
                                    trigger_kind="resume",
                                    trigger_body="Quota probe returned PONG — resuming from saved checkpoint.",
                                    rules_text=rules_text,
                                    run_counts=run_counts,
                                )
                                if next_cd:
                                    pending_cooldown = next_cd
                                if interrupted:
                                    return 0
                                if ran and args.once and not next_cd:
                                    return 0
                                continue
                            else:
                                p_count = int(pending_cooldown.get("probe_count", 0)) + 1
                                if has_det and next_det_until:
                                    pending_cooldown["unavailable_until"] = next_det_until
                                    pending_cooldown["probe_count"] = p_count
                                    log("WARN", f"Probe #{p_count} still exhausted; deterministic retry at {next_det_until}.")
                                    try:
                                        client.post(
                                            f"/api/agents/{args.agent}/quota",
                                            json={
                                                "quota_status": "exhausted",
                                                "unavailable_until": next_det_until,
                                                "quota_note": p_detail[:600],
                                            },
                                            timeout=5.0,
                                        )
                                    except Exception:
                                        pass
                                elif p_count >= len(_PROBE_BACKOFF_SEC):
                                    pending_cooldown["parked"] = True
                                    pending_cooldown["probe_count"] = p_count
                                    pending_cooldown["unavailable_until"] = None
                                    log(
                                        "WARN",
                                        f"Quota probe stopped after {p_count} attempts ({p_detail}). "
                                        f"Staying alive and waiting for Resume Agent / Resume Now in UI.",
                                    )
                                    try:
                                        client.post(
                                            f"/api/agents/{args.agent}/quota",
                                            json={
                                                "quota_status": "exhausted",
                                                "unavailable_until": None,
                                                "quota_note": f"Auto-probe paused after {p_count} attempts: {p_detail}"[:600],
                                            },
                                            timeout=5.0,
                                        )
                                        client.post(
                                            f"/api/tasks/{cd_tid}/messages",
                                            json={
                                                "from_agent": "board",
                                                "to_agent": "human",
                                                "kind": "question",
                                                "body": (
                                                    f"Worker '{args.agent}' is still quota-exhausted after {p_count} lightweight "
                                                    f"probes on {cd_task['task_number']}. Auto-probing paused to avoid noise; "
                                                    f"click Resume Agent / Resume Now once quota is restored."
                                                ),
                                            },
                                            timeout=10.0,
                                        )
                                    except Exception:
                                        pass
                                else:
                                    backoff = _PROBE_BACKOFF_SEC[p_count]
                                    new_until = (datetime.now(timezone.utc) + timedelta(seconds=backoff)).isoformat()
                                    pending_cooldown["probe_count"] = p_count
                                    pending_cooldown["unavailable_until"] = new_until
                                    log(
                                        "WARN",
                                        f"Probe #{p_count} failed ({p_detail}); next ping probe in {backoff // 60}m ({new_until}).",
                                    )
                                    try:
                                        client.post(
                                            f"/api/agents/{args.agent}/quota",
                                            json={
                                                "quota_status": "exhausted",
                                                "unavailable_until": new_until,
                                                "quota_note": p_detail[:600],
                                            },
                                            timeout=5.0,
                                        )
                                    except Exception:
                                        pass
                    else:
                        poll_wait = min(wait_sec, max(1, int(math.ceil(remaining))))
                        log(
                            "INFO",
                            f"Waiting for quota cooldown on task #{cd_tid} "
                            f"({int(math.ceil(remaining))}s remaining; polling {poll_wait}s for Resume Now / takeover)...",
                        )

                data = fetch_inbox_interruptible(
                    client,
                    agent=args.agent,
                    since_id=cursor,
                    wait_sec=poll_wait,
                )
            except KeyboardInterrupt:
                log("INFO", "Stopped.")
                return 0
            except Exception as exc:
                log("WARN", f"Connection error ({exc}); waiting for API to come back...")
                while True:
                    try:
                        time.sleep(2.0)
                        h = client.get("/api/health", timeout=3.0)
                        h.raise_for_status()
                        log("INFO", f"Reconnected! Listening for tasks/feedback (since_id={cursor}, wait={wait_sec}s)...")
                        break
                    except KeyboardInterrupt:
                        log("INFO", "Stopped.")
                        return 0
                    except Exception:
                        continue
                continue

            if data.get("rules_updated") and data.get("rules"):
                rules_version = data["rules_version"]
                rules_text = data["rules"]["combined"]
                log("INFO", f"Reloaded live protocol rules v{rules_version}.")

            cursor = max(cursor, int(data.get("last_id", cursor)))
            for dm in data.get("direct_messages", []) or []:
                pending_direct.append(dm)
                log("INFO", f"Direct message queued for next turn from {dm.get('from_agent', 'human')}: {str(dm.get('body', ''))[:160]}")
            messages = data.get("messages", [])
            if not messages and deferred_for_resources and not _is_agent_paused(client, args.agent):
                ran_w, intr_w, cd_w, cur_w = _scan_and_process_queued(
                    client,
                    args,
                    api_base,
                    workspace,
                    rules_text=rules_text,
                    run_counts=run_counts,
                    handled_task_ids=handled_task_ids_on_boot,
                )
                if ran_w:
                    deferred_for_resources.clear()
                    current_task_id = cur_w
                if cd_w:
                    pending_cooldown = cd_w
                if intr_w:
                    return 0
                if ran_w and args.once and not cd_w:
                    return 0
            for msg in messages:
                kind = msg.get("kind", "")
                tid = msg["task_id"]
                m_label = f"M{msg['milestone_number']}/{msg['task_number']}"
                if kind in ACTIONABLE_KINDS or (msg.get("from_agent") or "").strip().lower() == "human":
                    if tid in handled_task_ids_on_boot and kind == "delegate":
                        handled_task_ids_on_boot.discard(tid)
                        continue
                    # While paused, only continue events for the current active task (finish it, then pause).
                    if _is_agent_paused(client, args.agent):
                        if kind == "delegate" or (current_task_id is not None and tid != current_task_id):
                            log(
                                "INFO",
                                f"Agent '{args.agent}' is paused — deferring new {kind} on {m_label} until resumed.",
                            )
                            continue
                    if pending_cooldown and pending_cooldown.get("task_id") == tid:
                        pending_cooldown = None
                    try:
                        current_task_id = tid
                        ran, interrupted, cooldown_info = process_event(
                            client,
                            args,
                            api_base,
                            workspace,
                            task_id=tid,
                            trigger_kind=kind,
                            trigger_body=msg.get("body", ""),
                            rules_text=rules_text,
                            run_counts=run_counts,
                            direct_messages=pending_direct or None,
                        )
                        if ran:
                            pending_direct.clear()
                            deferred_for_resources.discard(tid)
                        elif not interrupted and not cooldown_info:
                            t_chk = fetch_task_detail(client, tid, args.agent)
                            if t_chk.get("required_resources"):
                                deferred_for_resources.add(tid)
                    except KeyboardInterrupt:
                        log("INFO", "Stopped.")
                        return 0
                    if cooldown_info:
                        pending_cooldown = cooldown_info
                    if interrupted:
                        return 0
                    if ran and args.once and not cooldown_info:
                        return 0
                elif kind == "result":
                    if current_task_id == tid:
                        current_task_id = None
                    if _is_agent_paused(client, args.agent):
                        log("INFO", f"{m_label} approved by {msg['from_agent']}! Agent is paused — holding until resumed.")
                    else:
                        log("INFO", f"{m_label} approved by {msg['from_agent']}! Returning to wait loop...")
                elif kind == "error":
                    if current_task_id == tid:
                        current_task_id = None
                    log("INFO", f"{m_label} {msg['from_agent']} (error): {msg.get('body', '')[:120]}")
                else:
                    log("INFO", f"{m_label} {msg['from_agent']} ({kind}): {msg.get('body', '')[:120]}")


if __name__ == "__main__":
    raise SystemExit(main())
