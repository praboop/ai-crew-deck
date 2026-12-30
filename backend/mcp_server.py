"""MCP server wrapping the AICrewDeck REST API with dynamic handshake rules.

Run over stdio (default):
    python backend/mcp_server.py

Environment variables:
    AICREWDECK_API_URL  Base URL of the FastAPI backend (default: http://127.0.0.1:8000; fallback: TASKBOARD_API_URL)
    AICREWDECK_AGENT    Optional default agent name for register_agent (fallback: TASKBOARD_AGENT)
    AICREWDECK_ROLE     Optional default role ('supervisor' or 'worker') for register_agent (fallback: TASKBOARD_ROLE)
"""

from __future__ import annotations

import atexit
import os
import threading
import urllib.parse
from typing import Any

import httpx

try:
    from mcp.server.mcpserver import MCPServer as _MCPApp
except ModuleNotFoundError:
    from mcp.server.fastmcp import FastMCP as _MCPApp

API_BASE = (os.getenv("AICREWDECK_API_URL") or os.getenv("TASKBOARD_API_URL") or "http://127.0.0.1:8000").rstrip("/")
DEFAULT_AGENT = (os.getenv("AICREWDECK_AGENT") or os.getenv("TASKBOARD_AGENT") or "").strip()
DEFAULT_ROLE = (os.getenv("AICREWDECK_ROLE") or os.getenv("TASKBOARD_ROLE") or "").strip().lower()

HANDSHAKE_INSTRUCTIONS = """\
AICrewDeck Handshake Protocol:
1. BEFORE calling any other task board tool, call `register_agent(agent, role, model, tier, capabilities, notes)`
   where `role` is "supervisor" or "worker". Always pass your current `model` name/ID (or "unknown" if hidden),
   your reasoning/speed `tier` ("fast", "balanced", or "high"), short comma-separated `capabilities`, and a 1-line `notes`
   summary as starting defaults (the human operator can override these permanently in the UI).
   It returns the live collaboration rules from the board UI/DB (`rules.combined`) and the current `rules_version`.
2. When delegating tasks (`create_task`), the supervisor must provide complete, self-contained context in `description`
   (goal, relevant paths/scope, constraints, and acceptance criteria/verification steps).
3. Review loop: Workers NEVER mark tasks `done` directly. When finished, workers call `submit_for_review` (`in_review`).
   The supervisor reviews the deliverable and either calls `request_changes` (`changes_requested`) so the worker fixes
   and resubmits, or calls `approve_task` (`done`) once no issues remain.
   Review rounds are capped (see `review_rounds` / `max_review_rounds` in responses). At the limit—or earlier if the same
   issue repeats twice—the task escalates to `human` (`needs_info`) instead of looping forever.
   After approving a task (`done`), check `next_backlog_task` in the response: if present, do a quick just-in-time
   relevance check (call `update_task` if earlier work changed its paths, interfaces, constraints, or scope), then call
   `activate_task(task_id=next_backlog_task.id, agent="supervisor")` and resume `wait_for_updates` instead of stopping. Use `initial_status="backlog"` when queuing future milestone tasks upfront.
   Use `list_agents()` and `get_metrics()` to match tasks by worker tier/capabilities/track record, and set `capability_tags` on `create_task`.
   Use board-managed resources (`list_resources`, `define_resource`, `acquire_resource`, `release_resource`) and `required_resources` on tasks instead of ad-hoc repo lock files; use allocated port env vars and never force-release another agent's live lease.
   Declare explicit DAG dependencies with `blocked_by` on `create_task`/`update_task` (leave independent tasks unblocked for parallel execution). On `approve_task`, check `newly_unblocked_tasks` first before falling back to `next_backlog_task`.
   If partial work must pause, call `save_checkpoint` so resuming agents know what was done and which files changed.
   Respect `board_paused: true` (do not activate or claim new tasks while paused).
   Check `quota_status` / `quota_pct` on `list_agents()` (and use `report_quota` if known). On a `board` `quota_exhausted` alert:
   reassign to an available backup worker via `resume_task` if free, wait through short cooldowns without exiting, claim ownership to finish near-complete tasks (locking out waking workers), or leave cleanly parked `on_hold`.
   Optional contract learning: skip clean 1st-pass tasks; only propose recurring (>= 2 tasks) general collaboration improvements via `propose_rule_update`.
   After a task is approved (`done`), workers must NOT stop or ask whether to wait — immediately check for another `todo`
   task or call `wait_for_updates` (without `task_id`) in a loop until the next task arrives or the user says stop.
4. Rules are editable at runtime in the Task Board UI. Whenever ANY tool response contains `"rules_updated": true`
   (or a higher `rules_version`), immediately read and adopt the included `rules` before continuing.
   You can also call `get_rules(role, agent)` anytime to refresh manually.
"""

mcp = _MCPApp("ai-crew-deck", instructions=HANDSHAKE_INSTRUCTIONS)


class _PresenceStream:
    """Holds one lightweight SSE stream to /api/agents/{name}/presence while this MCP process is alive."""

    def __init__(self, api_base: str) -> None:
        self._api_base = api_base
        self._agent = ""
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._resp: httpx.Response | None = None
        self._thread: threading.Thread | None = None

    def ensure_agent(self, agent: str) -> None:
        clean = agent.strip()
        if not clean:
            return
        with self._lock:
            if self._agent == clean and self._thread is not None and self._thread.is_alive():
                return
            self._stop_locked()
            self._agent = clean
            self._stop = threading.Event()
            stop_ev = self._stop
            t = threading.Thread(target=self._loop, args=(clean, stop_ev), daemon=True)
            self._thread = t
            t.start()

    def _stop_locked(self) -> None:
        self._stop.set()
        resp = self._resp
        self._resp = None
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()
            t = self._thread
        if t is not None:
            t.join(timeout=1.0)

    def _loop(self, agent: str, stop_ev: threading.Event) -> None:
        url = f"{self._api_base}/api/agents/{urllib.parse.quote(agent, safe='')}/presence"
        timeout = httpx.Timeout(connect=5.0, read=25.0, write=5.0, pool=5.0)
        while not stop_ev.is_set():
            try:
                with httpx.Client(timeout=timeout, trust_env=False) as client:
                    with client.stream("GET", url) as resp:
                        if resp.status_code != 200:
                            stop_ev.wait(3.0)
                            continue
                        with self._lock:
                            if stop_ev is self._stop:
                                self._resp = resp
                        try:
                            for _ in resp.iter_lines():
                                if stop_ev.is_set():
                                    break
                        finally:
                            with self._lock:
                                if self._resp is resp:
                                    self._resp = None
            except Exception:
                pass
            if not stop_ev.is_set():
                stop_ev.wait(2.0)


_presence = _PresenceStream(API_BASE)
atexit.register(_presence.stop)


async def _request(
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    url = f"{API_BASE}{path}"
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.request(method, url, json=json_body, params=params)
        if resp.status_code >= 400:
            raise RuntimeError(f"AICrewDeck API {resp.status_code}: {resp.text}")
        return resp.json()


@mcp.tool()
async def register_agent(
    agent: str = "",
    role: str = "",
    model: str = "",
    tier: str = "",
    capabilities: str = "",
    notes: str = "",
) -> dict[str, Any]:
    """Handshake with the Task Board. Registers this agent and returns the live protocol rules.

    Call this FIRST before creating, claiming, or polling tasks.
    Optional profile defaults (`model`, `tier` = fast|balanced|high, comma-separated `capabilities`, `notes`)
    prepopulate the UI catalog unless overridden by the human operator.
    """
    final_agent = (agent or DEFAULT_AGENT).strip()
    final_role = (role or DEFAULT_ROLE or "worker").strip().lower()
    if not final_agent:
        raise ValueError("Provide an agent name (e.g. 'supervisor' or 'worker-1').")
    if final_role not in ("supervisor", "worker"):
        raise ValueError("role must be 'supervisor' or 'worker'.")
    _presence.ensure_agent(final_agent)
    return await _request(
        "POST",
        "/api/agents/register",
        json_body={
            "name": final_agent,
            "role": final_role,
            "model": model or None,
            "tier": tier or None,
            "capabilities": capabilities or None,
            "notes": notes or None,
        },
    )


@mcp.tool()
async def list_agents() -> dict[str, Any]:
    """List registered agents with their model, tier, capabilities, notes, and rules sync state."""
    return await _request("GET", "/api/agents")


@mcp.tool()
async def get_metrics() -> dict[str, Any]:
    """Return per-agent metrics: overall stats, per-tag `by_tag` performance, and `recent_completed` task titles."""
    return await _request("GET", "/api/metrics")


@mcp.tool()
async def report_quota(
    agent: str,
    quota_status: str = "ok",
    quota_pct: int = -1,
    unavailable_until: str = "",
    quota_note: str = "",
) -> dict[str, Any]:
    """Report an agent's known quota state ('ok', 'low', or 'exhausted'), optional percentage (0-100), and reset ISO time."""
    body: dict[str, Any] = {"quota_status": quota_status}
    if 0 <= quota_pct <= 100:
        body["quota_pct"] = quota_pct
    if unavailable_until:
        body["unavailable_until"] = unavailable_until
    if quota_note:
        body["quota_note"] = quota_note
    return await _request("POST", f"/api/agents/{agent}/quota", json_body=body)


@mcp.tool()
async def resume_task(
    task_id: int,
    agent: str = "supervisor",
    assigned_agent: str = "",
    note: str = "",
) -> dict[str, Any]:
    """Move an `on_hold` (or paused) task back to `todo` and notify the assigned worker (or reassign to another worker)."""
    return await _request(
        "POST",
        f"/api/tasks/{task_id}/resume",
        json_body={
            "agent": agent,
            "assigned_agent": assigned_agent or None,
            "note": note or None,
        },
    )


@mcp.tool()
async def get_rules(role: str = "", agent: str = "") -> dict[str, Any]:
    """Fetch the latest live collaboration protocol rules from the Task Board and mark them seen."""
    params: dict[str, Any] = {}
    final_role = (role or DEFAULT_ROLE).strip().lower()
    final_agent = (agent or DEFAULT_AGENT).strip()
    if final_role in ("supervisor", "worker"):
        params["role"] = final_role
    if final_agent:
        params["agent"] = final_agent
    return await _request("GET", "/api/rules", params=params)


@mcp.tool()
async def propose_rule_update(
    scope: str,
    category: str,
    proposed_rule: str,
    rationale: str,
    evidence_task_ids: str = "",
    proposed_by: str = "supervisor",
) -> dict[str, Any]:
    """Propose a short, reusable collaboration contract rule for human approval in the UI.

    Use ONLY when a general pattern recurs across >= 2 tasks (skip clean 1st-pass tasks and one-off noise;
    keep repo-specific rules in the repo's AGENTS.md).
    Args:
        scope: 'shared', 'supervisor', or 'worker'.
        category: e.g. 'delegation', 'clarification', 'verification', 'review', 'handoff'.
        proposed_rule: concise 1-2 sentence rule bullet (<= 500 chars).
        rationale: why this prevents rework.
        evidence_task_ids: comma-separated task numbers/IDs showing the repeated pattern (e.g. 'T1.2,T1.4').
        proposed_by: agent submitting the proposal (default 'supervisor').
    """
    return await _request(
        "POST",
        "/api/rules/proposals",
        json_body={
            "scope": scope,
            "category": category,
            "proposed_rule": proposed_rule,
            "rationale": rationale,
            "evidence_task_ids": evidence_task_ids,
            "proposed_by": proposed_by,
        },
    )


@mcp.tool()
async def get_board() -> dict[str, Any]:
    """Return the full task board grouped by milestone, including tasks, messages, rules, settings, and agents."""
    return await _request("GET", "/api/board")


@mcp.tool()
async def create_task(
    milestone_number: int,
    task_number: str,
    title: str,
    description: str,
    milestone_title: str = "",
    source_agent: str = "supervisor",
    assigned_agent: str = "",
    initial_status: str = "todo",
    capability_tags: str = "",
    required_resources: str = "",
    blocked_by: str = "",
) -> dict[str, Any]:
    """Create a task under a milestone (auto-creates the milestone if missing).

    Set initial_status='todo' (default) to dispatch immediately, or 'backlog' to queue for later
    (workers ignore backlog tasks until activated with `activate_task`).
    Optional comma-separated `capability_tags` (e.g. 'backend,tests') power the performance metrics board.

    Include detailed, self-contained context in `description`:
    1. Goal (what and why)
    2. Context & scope (relevant paths/artifacts, in/out of scope)
    3. Constraints (interfaces, conventions, edge cases)
    4. Acceptance criteria & verification steps
    """
    return await _request(
        "POST",
        "/api/tasks",
        json_body={
            "milestone_number": milestone_number,
            "milestone_title": milestone_title or None,
            "task_number": task_number,
            "title": title,
            "description": description,
            "source_agent": source_agent,
            "assigned_agent": assigned_agent or None,
            "initial_status": initial_status,
            "capability_tags": capability_tags or None,
            "required_resources": required_resources or None,
            "blocked_by": blocked_by or None,
        },
    )


@mcp.tool()
async def save_checkpoint(
    task_id: int,
    agent: str,
    summary: str,
    files_modified: str = "",
    reason: str = "",
    set_on_hold: bool = False,
) -> dict[str, Any]:
    """Save a structured resume checkpoint (and optionally place the task on_hold)."""
    return await _request(
        "POST",
        f"/api/tasks/{task_id}/checkpoint",
        json_body={
            "agent": agent,
            "summary": summary,
            "files_modified": files_modified or None,
            "reason": reason,
            "set_on_hold": set_on_hold,
        },
    )


@mcp.tool()
async def update_task(
    task_id: int,
    agent: str = "supervisor",
    title: str = "",
    description: str = "",
    capability_tags: str = "",
    assigned_agent: str = "",
    required_resources: str = "",
    blocked_by: str = "",
) -> dict[str, Any]:
    """Update a `backlog` or `todo` task's details just-in-time before activating it.

    Pass only fields you want to change (empty strings leave existing values untouched).
    """
    body: dict[str, Any] = {"agent": agent}
    if title:
        body["title"] = title
    if description:
        body["description"] = description
    if capability_tags:
        body["capability_tags"] = capability_tags
    if assigned_agent:
        body["assigned_agent"] = assigned_agent
    if required_resources:
        body["required_resources"] = required_resources
    if blocked_by:
        body["blocked_by"] = blocked_by
    return await _request("PATCH", f"/api/tasks/{task_id}", json_body=body)


@mcp.tool()
async def activate_task(
    task_id: int,
    agent: str = "supervisor",
    assigned_agent: str = "",
    note: str = "",
) -> dict[str, Any]:
    """Promote a `backlog` task to `todo` and notify the assigned worker to start it."""
    return await _request(
        "POST",
        f"/api/tasks/{task_id}/activate",
        json_body={
            "agent": agent,
            "assigned_agent": assigned_agent or None,
            "note": note or None,
        },
    )


@mcp.tool()
async def list_tasks(
    status: str = "",
    assigned_agent: str = "",
    milestone_number: int = 0,
    agent: str = "",
) -> dict[str, Any]:
    """List tasks with optional filters (status: backlog|todo|in_progress|needs_info|in_review|changes_requested|done|failed)."""
    params: dict[str, Any] = {}
    if status:
        params["status"] = status
    if assigned_agent:
        params["assigned_agent"] = assigned_agent
    if milestone_number > 0:
        params["milestone_number"] = milestone_number
    if agent or DEFAULT_AGENT:
        params["agent"] = (agent or DEFAULT_AGENT).strip()
    return await _request("GET", "/api/tasks", params=params)


@mcp.tool()
async def get_task(task_id: int, agent: str = "") -> dict[str, Any]:
    """Get full details and conversation history for a single task."""
    params = {"agent": (agent or DEFAULT_AGENT).strip()} if (agent or DEFAULT_AGENT) else None
    return await _request("GET", f"/api/tasks/{task_id}", params=params)


@mcp.tool()
async def claim_task(task_id: int, agent: str, note: str = "") -> dict[str, Any]:
    """Atomically claim a todo (or changes_requested) task, move it to in_progress, and notify the source agent."""
    return await _request(
        "POST",
        f"/api/tasks/{task_id}/claim",
        json_body={"agent": agent, "note": note or None},
    )


@mcp.tool()
async def post_message(
    task_id: int,
    from_agent: str,
    to_agent: str,
    body: str,
    kind: str = "status",
) -> dict[str, Any]:
    """Post a message on a task.

    Kinds: delegate|status|question|answer|review_request|review_feedback|result|error.
    - 'question' auto-sets task to needs_info.
    - 'answer' auto-returns needs_info task to in_progress.
    - 'review_request' auto-sets task to in_review.
    - 'review_feedback' auto-sets task to changes_requested (capped by max_review_rounds).
    """
    return await _request(
        "POST",
        f"/api/tasks/{task_id}/messages",
        json_body={
            "from_agent": from_agent,
            "to_agent": to_agent,
            "kind": kind,
            "body": body,
        },
    )


@mcp.tool()
async def ask_question(
    task_id: int,
    from_agent: str,
    to_agent: str,
    question: str,
) -> dict[str, Any]:
    """Ask the source agent for clarification. Moves task status to needs_info."""
    return await post_message(
        task_id=task_id,
        from_agent=from_agent,
        to_agent=to_agent,
        kind="question",
        body=question,
    )


@mcp.tool()
async def answer_question(
    task_id: int,
    from_agent: str,
    to_agent: str,
    answer: str,
) -> dict[str, Any]:
    """Respond to a worker's question. Returns a needs_info task to in_progress."""
    return await post_message(
        task_id=task_id,
        from_agent=from_agent,
        to_agent=to_agent,
        kind="answer",
        body=answer,
    )


@mcp.tool()
async def submit_for_review(task_id: int, agent: str, summary: str) -> dict[str, Any]:
    """Worker submits finished (or fixed) work for supervisor review. Moves task to in_review (NOT done).

    Response includes review_rounds, max_review_rounds, review_rounds_remaining (and review_limit_warning near the cap).
    """
    return await _request(
        "POST",
        f"/api/tasks/{task_id}/review",
        json_body={"agent": agent, "summary": summary},
    )


@mcp.tool()
async def request_changes(task_id: int, agent: str, feedback: str) -> dict[str, Any]:
    """Supervisor rejects a review submission with actionable fixes. Moves task to changes_requested.

    If max_review_rounds is reached, the board auto-escalates the task to `needs_info` for `human` and returns 409.
    """
    return await _request(
        "POST",
        f"/api/tasks/{task_id}/request-changes",
        json_body={"agent": agent, "feedback": feedback},
    )


@mcp.tool()
async def approve_task(
    task_id: int,
    agent: str,
    summary: str,
    capability_tags: str = "",
) -> dict[str, Any]:
    """Supervisor approves a reviewed task with no remaining issues, marking it done.

    Optional comma-separated `capability_tags` merges tags reflecting what kind of task it actually was.
    Response includes `next_backlog_task` and `next_step` so the supervisor immediately activates the next queued task.
    """
    return await _request(
        "POST",
        f"/api/tasks/{task_id}/approve",
        json_body={
            "agent": agent,
            "summary": summary,
            "capability_tags": capability_tags or None,
        },
    )


@mcp.tool()
async def complete_task(task_id: int, agent: str, summary: str) -> dict[str, Any]:
    """Alias for approve_task (supervisor/source agent only). Workers must call submit_for_review instead."""
    return await _request(
        "POST",
        f"/api/tasks/{task_id}/complete",
        json_body={"agent": agent, "summary": summary},
    )


@mcp.tool()
async def fail_task(task_id: int, agent: str, error: str) -> dict[str, Any]:
    """Mark a task as failed and notify the source agent with the error details."""
    return await _request(
        "PATCH",
        f"/api/tasks/{task_id}/status",
        json_body={"agent": agent, "status": "failed", "summary": error},
    )


@mcp.tool()
async def worktree_create(task_id: int, agent: str = "") -> dict[str, Any]:
    """Create or reuse an isolated per-task git worktree in the milestone's sibling managed folder.

    Returns worktree_path, worktree_branch, and base_commit. Workers should work strictly
    inside worktree_path and commit on worktree_branch before calling submit_for_review.
    """
    return await _request(
        "POST",
        f"/api/tasks/{task_id}/worktree",
        json_body={"agent": agent or DEFAULT_AGENT},
    )


@mcp.tool()
async def worktree_list(milestone_number: int = 0) -> dict[str, Any]:
    """List managed git worktrees (branch, path, dirty, ahead/behind) for one or all milestones."""
    params: dict[str, Any] = {}
    if milestone_number > 0:
        params["milestone_number"] = milestone_number
    return await _request("GET", "/api/worktrees", params=params)


@mcp.tool()
async def worktree_sync(task_id: int, agent: str = "") -> dict[str, Any]:
    """Rebase a task's managed worktree onto the milestone's latest integration branch (aborts on conflict)."""
    return await _request(
        "POST",
        f"/api/tasks/{task_id}/worktree/sync",
        json_body={"agent": agent or DEFAULT_AGENT},
    )


@mcp.tool()
async def worktree_merge(task_id: int, agent: str = "") -> dict[str, Any]:
    """Supervisor/human only: rebase-first, fast-forward merge a task's branch into the integration branch."""
    return await _request(
        "POST",
        f"/api/tasks/{task_id}/worktree/merge",
        json_body={"agent": agent or DEFAULT_AGENT},
    )


@mcp.tool()
async def worktree_remove(task_id: int, agent: str = "", force: bool = False) -> dict[str, Any]:
    """Supervisor/human only: safely remove a managed worktree (refuses if dirty/unmerged unless force=true)."""
    return await _request(
        "DELETE",
        f"/api/tasks/{task_id}/worktree",
        params={"agent": agent or DEFAULT_AGENT, "force": str(force).lower()},
    )


@mcp.tool()
async def list_resources() -> dict[str, Any]:
    """List board-managed resource definitions (exclusive leases & port pools) with active holders."""
    return await _request("GET", "/api/resources")


@mcp.tool()
async def define_resource(
    name: str,
    kind: str = "lease",
    capacity: int = 1,
    ttl_seconds: int = 900,
    port_start: int = 0,
    port_end: int = 0,
    ports_per_lease: int = 2,
    env_var_names: str = "",
    description: str = "",
) -> dict[str, Any]:
    """Create or update a generalized resource lease or port pool definition.

    - kind='lease': exclusive/counted mutex (e.g. SDK lock, emulator, physical device).
    - kind='port_pool': allocates unique consecutive ports per task/worktree as env vars.
    """
    body: dict[str, Any] = {
        "kind": kind,
        "capacity": capacity,
        "ttl_seconds": ttl_seconds,
        "ports_per_lease": ports_per_lease,
        "env_var_names": env_var_names or None,
        "description": description,
    }
    if port_start > 0:
        body["port_start"] = port_start
    if port_end > 0:
        body["port_end"] = port_end
    return await _request("PUT", f"/api/resources/{name}", json_body=body)


@mcp.tool()
async def acquire_resource(
    name: str,
    agent: str = "",
    task_id: int = 0,
    note: str = "",
    ttl_seconds: int = 0,
) -> dict[str, Any]:
    """Acquire or renew an exclusive/counted resource lease (or allocate ports from a port_pool)."""
    body: dict[str, Any] = {
        "agent": (agent or DEFAULT_AGENT).strip(),
        "note": note,
    }
    if task_id > 0:
        body["task_id"] = task_id
    if ttl_seconds > 0:
        body["ttl_seconds"] = ttl_seconds
    return await _request("POST", f"/api/resources/{name}/acquire", json_body=body)


@mcp.tool()
async def release_resource(
    name: str,
    agent: str = "",
    task_id: int = 0,
    force: bool = False,
) -> dict[str, Any]:
    """Release a held resource lease (pass force=true only as supervisor/human for a stale lock)."""
    body: dict[str, Any] = {
        "agent": (agent or DEFAULT_AGENT).strip(),
        "force": force,
    }
    if task_id > 0:
        body["task_id"] = task_id
    return await _request("POST", f"/api/resources/{name}/release", json_body=body)


@mcp.tool()
async def send_direct_message(
    to_agent: str = "human",
    body: str = "",
    from_agent: str = "",
    reply_to_id: int = 0,
) -> dict[str, Any]:
    """Send or reply to a direct message outside task threads.

    When replying to an incoming direct message `[DM #<id>]`, ALWAYS pass `reply_to_id=<id>`
    so your answer stays grouped inside the same thread card in the dashboard UI.
    """
    payload: dict[str, Any] = {
        "from_agent": (from_agent or DEFAULT_AGENT or "supervisor").strip(),
        "to_agent": to_agent.strip(),
        "body": body.strip(),
    }
    if reply_to_id > 0:
        payload["reply_to_id"] = reply_to_id
    return await _request("POST", "/api/messages/direct", json_body=payload)


@mcp.tool()
async def close_thread(thread_key: str, agent: str = "") -> dict[str, Any]:
    """Close a resolved human escalation or direct-message thread (e.g. 'task:<task_id>:<root_msg_id>' or 'dm:<root_id>')."""
    return await _request(
        "POST",
        "/api/threads/close",
        json_body={
            "thread_key": thread_key,
            "agent": (agent or DEFAULT_AGENT or "supervisor").strip(),
        },
    )


@mcp.tool()
async def wait_for_updates(
    agent: str,
    since_id: int = 0,
    timeout: int = 60,
    task_id: int = 0,
) -> dict[str, Any]:
    """Long-poll an agent's inbox until a new message arrives, rules change, or timeout expires.

    Uses server-side asyncio.Event wakeup (no busy DB polling). Pass the returned
    last_id back as since_id on the next call so no messages are ever missed.
    If rules are edited in the UI, this wakes immediately with rules_updated=true and the new rules.
    """
    clamped = max(0, min(timeout, 120))
    params: dict[str, Any] = {"agent": agent, "since_id": since_id, "wait": clamped}
    if task_id > 0:
        params["task_id"] = task_id
    return await _request(
        "GET",
        "/api/inbox",
        params=params,
        timeout=clamped + 15.0,
    )


if __name__ == "__main__":
    if DEFAULT_AGENT:
        _presence.ensure_agent(DEFAULT_AGENT)
    mcp.run()
