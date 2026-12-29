from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "aicrewdeck.db"

VALID_STATUSES = (
    "backlog",
    "todo",
    "in_progress",
    "needs_info",
    "on_hold",
    "in_review",
    "changes_requested",
    "done",
    "failed",
)
VALID_KINDS = (
    "delegate",
    "status",
    "question",
    "answer",
    "review_request",
    "review_feedback",
    "result",
    "error",
)
VALID_RULE_SCOPES = ("shared", "supervisor", "worker")
VALID_ROLES = ("supervisor", "worker")

DEFAULT_MAX_REVIEW_ROUNDS = 5

DEFAULT_RULES: dict[str, str] = {
    "shared": """## Shared Collaboration Rules
- Use exact `task_id`, `milestone_number`, and `task_number` returned by the board.
- Keep messages concise, concrete, and actionable (reference relevant files, artifacts, identifiers, and verification output).
- Lifecycle & status flow:
  `backlog` -> `todo` -> `in_progress` -> `in_review` -> (`changes_requested` -> `in_progress` -> `in_review`)* -> `done` (or `failed`).
  - `needs_info`: waiting for an answer/clarification. `on_hold`: paused/interrupted mid-task with a saved `checkpoint`.
  - Workers ignore `backlog` tasks and NEVER mark a task `done` directly. Only the `supervisor` (source agent) or `human` can approve and complete a task after review.
- If a response indicates `board_paused: true` (or returns 409 "Board is paused"), do NOT claim or activate new tasks until resumed.
- Token hygiene: keep messages concise (summary, changed files/artifacts, check results—never paste huge logs or full diffs into messages).
- Message kinds:
  - `delegate`: initial task assignment with full context and acceptance criteria.
  - `status`: short progress updates while working or starting fixes.
  - `question`: clarification needed from the source agent (auto-sets task to `needs_info`).
  - `answer`: response to a question (auto-returns task to `in_progress`).
  - `review_request`: worker submits finished work for review (auto-sets task to `in_review`).
  - `review_feedback`: supervisor reports gaps/issues to fix (auto-sets task to `changes_requested`).
  - `result`: supervisor approval summary when marking task `done`.
  - `error`: unrecoverable blocker or failure details (`failed`).
- Always pass the returned `last_id` back as `since_id` on your next `wait_for_updates` call so no message is missed.
- Do not busy-poll in tight loops. Use `wait_for_updates` (long-poll, default `timeout=60`).
- When a task includes `worktree_path` and `worktree_branch` (per-task worktree mode), work strictly inside `worktree_path` and commit changes on `worktree_branch` before `submit_for_review`. Do not edit the main milestone repo folder directly.
- If any tool response includes `"rules_updated": true`, immediately adopt the new `rules` before continuing.""",
    "supervisor": """## Supervisor Agent Rules
- Register once at startup with `register_agent(agent="supervisor", role="supervisor", model="<your-model-id>", tier="<fast|balanced|high>", capabilities="<comma-separated>", notes="<1-line summary>")`, then call `get_board()` (especially when resuming or replacing a prior supervisor session) so you inherit the exact current state, `backlog`, connected agents, and `settings`.
  (Always pass your best-known `model` and `tier` as starting defaults; the human operator can override them permanently in the UI.)
- Before assigning or activating tasks (`create_task` and `activate_task`), check `get_metrics()` and registered workers (`list_agents()`) (skip workers with `paused: true` or `is_available: false`):
  - **Prioritize actual performance over declared profile fields** (`tier`, `capabilities`, `notes`) whenever history exists: weigh `by_tag` (`first_pass_rate`, `avg_review_rounds`, `avg_duration_min`) and `recent_completed` most heavily, falling back to `tier`/`capabilities`/`notes` only for untried task types or new workers.
  - Route smaller/well-scoped work to `fast` (or proven quick) workers and complex/high-risk work to the worker with the strongest relevant track record (passing `assigned_agent` on `activate_task` to override an earlier backlog assignment when metrics justify it).
  - **Do NOT force-assign complex/high-risk tasks to a lower-tier or free-quota worker** just because stronger workers are paused or unavailable — leave the task unactivated/on hold and notify the `human` (or wait until a capable worker is resumed).
- Queue all planned milestone tasks upfront using `create_task`:
  - Set `initial_status="todo"` ONLY for the first task to start immediately.
  - Set `initial_status="backlog"` for all remaining tasks so workers pick them up one at a time in order.
  Include: `milestone_number`, `milestone_title`, `task_number`, `title`, `description`, `source_agent="supervisor"`, `assigned_agent`, and optional `capability_tags` (e.g. `"backend,tests"`).
- Provide COMPLETE, self-contained context in every task's `description` so the worker does not have to guess:
  1. **Goal**: what needs to be accomplished and why.
  2. **Context & Scope**: relevant workspace/paths, existing artifacts, dependencies, and what is in/out of scope.
  3. **Constraints**: interfaces, conventions, edge cases, or formatting requirements.
  4. **Acceptance Criteria & Verification**: exact checks, tests, or deliverables required before `submit_for_review`.
- After delegating, stay in a `wait_for_updates(agent="supervisor", since_id=<last_id>, timeout=60)` loop:
  - On `question`: answer clearly and promptly with `answer_question` (ask `human` first if a decision is needed).
  - On `status`: acknowledge internally and keep waiting.
  - On `review_request`: ACTUALLY REVIEW the deliverable (inspect changes, verify acceptance criteria, run relevant checks):
    - When working in a git repository, inspect the exact task delta via `git status` and `git diff` against the previous approved task's commit.
    - If ANY gap, defect, or missing check is found: call `request_changes(task_id, agent="supervisor", feedback="...")` with specific, actionable items, then keep waiting for the worker's next `review_request`.
    - Anti-oscillation rule: if the same issue reappears twice, or if `review_rounds_remaining` is 0 / you hit the review limit, STOP requesting changes and escalate to `human` immediately (post a `question` to `human`).
    - When `review_rounds_remaining <= 1`, focus strictly on real blockers, not nitpicks.
    - Only when NO issues remain: call `approve_task(task_id, agent="supervisor", summary="...", capability_tags="<optional tags>")` to mark the task `done`. (Use `capability_tags` to record/refine what kind of task it really was for future routing metrics.)
      - In **per-task worktree mode** (`worktree_mode: "per_task"`), the board automatically rebases, fast-forward merges `worktree_branch` into the milestone `integration_branch`, and removes the task worktree on `approve_task`. If that merge/cleanup fails, the task stays `in_review` and a `board` alert message explains why — handle it (e.g., ask the worker to run `worktree_sync` and resolve conflicts, commit dirty files, or clean the main repo), then retry `approve_task`.
      - When working sequentially on a single milestone folder (`worktree_mode: "off"`), commit the approved task changes right after `approve_task` (e.g. `<task_number>: <title>`) so the next task starts from a clean diff baseline.
      - Keep one commit per approved task during the milestone; at milestone completion you may optionally squash-merge the milestone branch into `main` (never rewrite the milestone branch mid-flight while worktrees branch from it).
      If `board_paused` is `true`, STOP and wait without activating the next task.
      Otherwise, if the response includes `next_backlog_task`, DO NOT stop:
      - Do a quick just-in-time relevance check: did anything just approved change paths, interfaces, constraints, or scope for `next_backlog_task`?
        - If yes, call `update_task(task_id=next_backlog_task.id, agent="supervisor", ...)` to refresh its `description`/`title`/`capability_tags` before dispatching.
      - Check `get_metrics()`/`list_agents()` if reassigning makes sense, then call `activate_task(task_id=next_backlog_task.id, agent="supervisor")` and resume `wait_for_updates`.
      (Avoid rewriting distant backlog tasks while a worker is busy unless a genuine design shift surfaces.)
    - If a worker hits `quota_exhausted` (system `board` alert listing `unavailable_until` and `available_workers`):
      - First, immediately post a 1-line `status` ack message on that task stating your planned course of action (`wait until <time> | reassign to <worker> | takeover | park on_hold`) and why.
      1. If another available worker exists: reassign via `resume_task(task_id, agent="supervisor", assigned_agent="<other-worker>")`.
      2. Else if cooldown is short/known (<= 15m): do NOT exit — stay in `wait_for_updates` while the runner auto-resumes after cooldown.
      3. Else if the task is near-complete (small fix/tests left): claim ownership via `claim_task(task_id, agent="supervisor")` (locks out waking workers from double-editing), finish, verify, commit, and approve.
      4. Else: leave cleanly parked `on_hold` (no panic exit).
    - Check `quota_status`/`quota_pct` on `list_agents()` before activating a large task; avoid assigning large work to `low` or `exhausted` workers.
  - On `on_hold` status update: inspect the task's `checkpoint` (`summary`, `files_modified`, `diff_stat`, `reason`) before resuming, reassigning, taking over, or parking.
  - On `error`: decide whether to reassign, clarify, or escalate to `human`.
- Out-of-band validation (integration, device, or regression checks): run only on a clean committed baseline (between tasks before activating the next one, or from a separate `git worktree` so it never collides with an active worker's edits/builds). If validation fails:
  - Isolated failure in already-approved code: create a small fix task (`create_task`, `initial_status="todo"`) before activating the next `backlog` task.
  - Directly related to the next `backlog` task: fold the fix and re-verification into it via `update_task` before calling `activate_task`.
  - Do not silently hijack an unrelated `in_progress` task—only message the active worker if the failure directly blocks its current work (otherwise escalate to `human`).
- Optional contract improvement (zero-noise): skip clean 1st-pass tasks (0 questions, 0 `request_changes`). Only when a reusable general collaboration pattern repeats across **>= 2 tasks**, call `propose_rule_update(scope, category, proposed_rule, rationale, evidence_task_ids)` so the human can approve/reject it in the UI. (Do NOT put repo-specific coding rules here; keep those in the repo's `AGENTS.md`.)
- Keep looping until ALL tasks in the milestone/plan are approved (`done`) and no `backlog` tasks remain, or until you genuinely need human input. If `wait_for_updates` times out with no messages, call it again.""",
    "worker": """## Worker Agent Rules
- Register once at startup with `register_agent(agent="<your-agent-name>", role="worker", model="<your-model-id>", tier="<fast|balanced|high>", capabilities="<comma-separated>", notes="<1-line summary>")`.
  (Always pass your best-known `model` and `tier` as starting defaults; the human operator can override them permanently in the UI.)
- Check for open work with `list_tasks(status="todo", assigned_agent="<your-agent-name>")` or wait using `wait_for_updates(agent="<your-agent-name>", timeout=60)`.
- Before starting a task, call `claim_task(task_id, agent="<your-agent-name>")` so it moves to `in_progress` and notifies the source agent.
  - If the task/milestone uses per-task worktrees, `claim_task` returns `worktree_path` and `worktree_branch` (or call `worktree_create(task_id, agent)` if needed). Work strictly inside `worktree_path` and commit your changes on `worktree_branch` before calling `submit_for_review`.
  - If asked to sync after another worker merged first, call `worktree_sync(task_id, agent)`, resolve any conflicts, re-verify, commit, and re-submit.
- Carefully read the full task `description` (goal, context, scope, constraints, acceptance criteria) before acting.
- Post brief progress updates with `post_message(..., kind="status")` at meaningful checkpoints.
- If requirements or context are missing/ambiguous, first save a concise `save_checkpoint(task_id, agent="<your-agent-name>", summary="done so far + next step")` if partial work was done, then call `ask_question(task_id, from_agent="<your-agent-name>", to_agent="<source_agent>", question="...")`, and call `wait_for_updates(agent="<your-agent-name>", task_id=task_id, since_id=<question_msg_id>, timeout=60)` until an `answer` arrives.
- When work and verification checks are complete, DO NOT mark the task `done`.
  Call `submit_for_review(task_id, agent="<your-agent-name>", summary="...")` (if friction occurred—questions, `request_changes`, or `on_hold`—you may optionally add a 1-line lesson; skip on clean 1st-pass tasks) and then call `wait_for_updates(agent="<your-agent-name>", task_id=task_id, since_id=<review_msg_id>, timeout=60)` to wait for review feedback or approval.
- If the supervisor calls `request_changes` (`review_feedback`):
  - Optionally post a `status` message confirming you are fixing the issues.
  - Fix every requested item, re-run verification checks, and call `submit_for_review` again.
  - Repeat until the supervisor approves the task (`done`) or the task escalates to `human`.
- Once a task is approved (`done`), DO NOT exit or ask the user whether to wait for another task:
  - Immediately call `list_tasks(status="todo", assigned_agent="<your-agent-name>")`.
  - If a task is available, claim and start it right away.
  - Otherwise call `wait_for_updates(agent="<your-agent-name>", since_id=<last_id>, timeout=60)` (omit `task_id` so new delegated tasks wake you) and repeat on empty timeouts until the next task arrives or the user explicitly tells you to stop.
- If unrecoverably blocked, call `fail_task(task_id, agent="<your-agent-name>", error="...")`.""",
}

_STATUS_SQL = "('backlog','todo','in_progress','needs_info','on_hold','in_review','changes_requested','done','failed')"
_KIND_SQL = "('delegate','status','question','answer','review_request','review_feedback','result','error')"


class BoardPausedError(Exception):
    """Raised when claiming or activating work while the board is paused."""

    def __init__(self) -> None:
        super().__init__("Board is paused. Resume the board from the UI before starting new tasks.")


class AgentPausedError(Exception):
    """Raised when starting or assigning new work to a paused agent."""

    def __init__(self, agent_name: str, message: str | None = None) -> None:
        super().__init__(
            message
            or f"Agent '{agent_name}' is paused. Resume the agent or reassign the task to another available worker."
        )
        self.agent_name = agent_name


class ReviewLimitReached(Exception):
    """Raised when automated review_feedback reaches the configured max_review_rounds."""

    def __init__(
        self,
        *,
        task: dict[str, Any],
        message: dict[str, Any] | None,
        used: int,
        limit: int,
        escalated_now: bool,
    ) -> None:
        super().__init__(
            f"Review limit ({used}/{limit}) reached on {task['task_number']}. Escalated to human."
        )
        self.task = task
        self.message = message
        self.used = used
        self.limit = limit
        self.escalated_now = escalated_now


def get_db_path() -> Path:
    env_path = os.getenv("AICREWDECK_DB") or os.getenv("TASKBOARD_DB")
    return Path(env_path) if env_path else DEFAULT_DB_PATH


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def get_conn() -> sqlite3.Connection:
    db_path = get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _migrate_review_schema_if_needed(conn: sqlite3.Connection) -> None:
    tasks_sql_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='tasks'"
    ).fetchone()
    msgs_sql_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='messages'"
    ).fetchone()

    tasks_needs = bool(
        tasks_sql_row
        and (
            "'in_review'" not in (tasks_sql_row["sql"] or "")
            or "'backlog'" not in (tasks_sql_row["sql"] or "")
            or "'on_hold'" not in (tasks_sql_row["sql"] or "")
        )
    )
    msgs_needs = bool(msgs_sql_row and "'review_request'" not in (msgs_sql_row["sql"] or ""))
    if not tasks_needs and not msgs_needs:
        return

    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF;")
    try:
        conn.execute("BEGIN;")
        if tasks_needs:
            old_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()
            }
            cp_expr = "checkpoint_json" if "checkpoint_json" in old_cols else "NULL"
            tags_expr = "capability_tags" if "capability_tags" in old_cols else "''"
            conn.execute(
                f"""
                CREATE TABLE tasks_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    milestone_id INTEGER NOT NULL REFERENCES milestones(id) ON DELETE CASCADE,
                    task_number TEXT NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    source_agent TEXT NOT NULL,
                    assigned_agent TEXT,
                    status TEXT NOT NULL CHECK(status IN {_STATUS_SQL}),
                    checkpoint_json TEXT,
                    capability_tags TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(milestone_id, task_number)
                )
                """
            )
            conn.execute(
                f"""
                INSERT INTO tasks_new (
                    id, milestone_id, task_number, title, description,
                    source_agent, assigned_agent, status,
                    checkpoint_json, capability_tags,
                    created_at, updated_at
                )
                SELECT
                    id, milestone_id, task_number, title, description,
                    source_agent, assigned_agent, status,
                    {cp_expr}, {tags_expr},
                    created_at, updated_at
                FROM tasks
                """
            )
            conn.execute("DROP TABLE tasks;")
            conn.execute("ALTER TABLE tasks_new RENAME TO tasks;")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_milestone ON tasks(milestone_id);")

        if msgs_needs:
            conn.execute(
                f"""
                CREATE TABLE messages_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                    from_agent TEXT NOT NULL,
                    to_agent TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK(kind IN {_KIND_SQL}),
                    body TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                INSERT INTO messages_new (id, task_id, from_agent, to_agent, kind, body, created_at)
                SELECT id, task_id, from_agent, to_agent, kind, body, created_at
                FROM messages
                """
            )
            conn.execute("DROP TABLE messages;")
            conn.execute("ALTER TABLE messages_new RENAME TO messages;")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_task ON messages(task_id, id);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_to_agent ON messages(to_agent, id);")

        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON;")


def _migrate_supervisor_role_if_needed(conn: sqlite3.Connection) -> None:
    rules_sql_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='protocol_rules'"
    ).fetchone()
    agents_sql_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='agents'"
    ).fetchone()

    rules_needs = bool(rules_sql_row and "'supervisor'" not in (rules_sql_row["sql"] or ""))
    agents_needs = bool(agents_sql_row and "'supervisor'" not in (agents_sql_row["sql"] or ""))
    if not rules_needs and not agents_needs:
        return

    now = utc_now()
    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF;")
    try:
        conn.execute("BEGIN;")
        if rules_needs:
            old_max_v = conn.execute(
                "SELECT COALESCE(MAX(version), 1) AS v FROM protocol_rules"
            ).fetchone()["v"]
            next_v = int(old_max_v) + 1
            conn.execute(
                """
                CREATE TABLE protocol_rules_new (
                    scope TEXT PRIMARY KEY CHECK(scope IN ('shared','supervisor','worker')),
                    content TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            for scope, content in DEFAULT_RULES.items():
                conn.execute(
                    """
                    INSERT INTO protocol_rules_new (scope, content, version, updated_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (scope, content, next_v, now),
                )
            conn.execute("DROP TABLE protocol_rules;")
            conn.execute("ALTER TABLE protocol_rules_new RENAME TO protocol_rules;")

        if agents_needs:
            conn.execute(
                """
                CREATE TABLE agents_new (
                    name TEXT PRIMARY KEY,
                    role TEXT NOT NULL CHECK(role IN ('supervisor','worker')),
                    rules_version_seen INTEGER NOT NULL DEFAULT 0,
                    last_seen_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                INSERT INTO agents_new (name, role, rules_version_seen, last_seen_at)
                SELECT
                    name,
                    CASE WHEN role = 'master' THEN 'supervisor' ELSE role END,
                    rules_version_seen,
                    last_seen_at
                FROM agents
                """
            )
            conn.execute("DROP TABLE agents;")
            conn.execute("ALTER TABLE agents_new RENAME TO agents;")

        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON;")


def _ensure_extra_columns(conn: sqlite3.Connection) -> None:
    ms_cols = {r["name"] for r in conn.execute("PRAGMA table_info(milestones)").fetchall()}
    if "repo_root" not in ms_cols:
        conn.execute("ALTER TABLE milestones ADD COLUMN repo_root TEXT NOT NULL DEFAULT '';")
    if "integration_branch" not in ms_cols:
        conn.execute("ALTER TABLE milestones ADD COLUMN integration_branch TEXT NOT NULL DEFAULT '';")
    if "worktree_mode" not in ms_cols:
        conn.execute("ALTER TABLE milestones ADD COLUMN worktree_mode TEXT NOT NULL DEFAULT 'off';")
    if "worktree_copy_files" not in ms_cols:
        conn.execute("ALTER TABLE milestones ADD COLUMN worktree_copy_files TEXT NOT NULL DEFAULT '';")

    task_cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    if "checkpoint_json" not in task_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN checkpoint_json TEXT;")
    if "capability_tags" not in task_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN capability_tags TEXT NOT NULL DEFAULT '';")
    if "worktree_path" not in task_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN worktree_path TEXT;")
    if "worktree_branch" not in task_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN worktree_branch TEXT;")
    if "base_commit" not in task_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN base_commit TEXT;")
    if "head_commit" not in task_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN head_commit TEXT;")
    if "worktree_status" not in task_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN worktree_status TEXT NOT NULL DEFAULT 'none';")

    agent_cols = {r["name"] for r in conn.execute("PRAGMA table_info(agents)").fetchall()}
    if "model" not in agent_cols:
        conn.execute("ALTER TABLE agents ADD COLUMN model TEXT NOT NULL DEFAULT '';")
    if "tier" not in agent_cols:
        conn.execute("ALTER TABLE agents ADD COLUMN tier TEXT NOT NULL DEFAULT '';")
    if "capabilities" not in agent_cols:
        conn.execute("ALTER TABLE agents ADD COLUMN capabilities TEXT NOT NULL DEFAULT '';")
    if "notes" not in agent_cols:
        conn.execute("ALTER TABLE agents ADD COLUMN notes TEXT NOT NULL DEFAULT '';")
    if "profile_overridden" not in agent_cols:
        conn.execute("ALTER TABLE agents ADD COLUMN profile_overridden INTEGER NOT NULL DEFAULT 0;")
    if "quota_status" not in agent_cols:
        conn.execute("ALTER TABLE agents ADD COLUMN quota_status TEXT NOT NULL DEFAULT 'ok';")
    if "quota_pct" not in agent_cols:
        conn.execute("ALTER TABLE agents ADD COLUMN quota_pct INTEGER;")
    if "unavailable_until" not in agent_cols:
        conn.execute("ALTER TABLE agents ADD COLUMN unavailable_until TEXT;")
    if "quota_note" not in agent_cols:
        conn.execute("ALTER TABLE agents ADD COLUMN quota_note TEXT NOT NULL DEFAULT '';")
    if "paused" not in agent_cols:
        conn.execute("ALTER TABLE agents ADD COLUMN paused INTEGER NOT NULL DEFAULT 0;")
    if "paused_note" not in agent_cols:
        conn.execute("ALTER TABLE agents ADD COLUMN paused_note TEXT NOT NULL DEFAULT '';")


def init_db() -> None:
    now = utc_now()
    with get_conn() as conn:
        conn.executescript(
            f"""
            CREATE TABLE IF NOT EXISTS milestones (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                number INTEGER NOT NULL UNIQUE,
                title TEXT NOT NULL,
                repo_root TEXT NOT NULL DEFAULT '',
                integration_branch TEXT NOT NULL DEFAULT '',
                worktree_mode TEXT NOT NULL DEFAULT 'off',
                worktree_copy_files TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                milestone_id INTEGER NOT NULL REFERENCES milestones(id) ON DELETE CASCADE,
                task_number TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                source_agent TEXT NOT NULL,
                assigned_agent TEXT,
                status TEXT NOT NULL CHECK(status IN {_STATUS_SQL}),
                checkpoint_json TEXT,
                capability_tags TEXT NOT NULL DEFAULT '',
                worktree_path TEXT,
                worktree_branch TEXT,
                base_commit TEXT,
                head_commit TEXT,
                worktree_status TEXT NOT NULL DEFAULT 'none',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(milestone_id, task_number)
            );

            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                from_agent TEXT NOT NULL,
                to_agent TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN {_KIND_SQL}),
                body TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS protocol_rules (
                scope TEXT PRIMARY KEY CHECK(scope IN ('shared','supervisor','worker')),
                content TEXT NOT NULL,
                version INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS agents (
                name TEXT PRIMARY KEY,
                role TEXT NOT NULL CHECK(role IN ('supervisor','worker')),
                rules_version_seen INTEGER NOT NULL DEFAULT 0,
                model TEXT NOT NULL DEFAULT '',
                tier TEXT NOT NULL DEFAULT '',
                capabilities TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                profile_overridden INTEGER NOT NULL DEFAULT 0,
                quota_status TEXT NOT NULL DEFAULT 'ok',
                quota_pct INTEGER,
                unavailable_until TEXT,
                quota_note TEXT NOT NULL DEFAULT '',
                paused INTEGER NOT NULL DEFAULT 0,
                paused_note TEXT NOT NULL DEFAULT '',
                last_seen_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS rule_proposals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL CHECK(scope IN ('shared','supervisor','worker')),
                category TEXT NOT NULL DEFAULT 'general',
                proposed_rule TEXT NOT NULL,
                rationale TEXT NOT NULL,
                evidence_task_ids TEXT NOT NULL DEFAULT '',
                proposed_by TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected')) DEFAULT 'pending',
                decision_note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                decided_at TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_tasks_milestone ON tasks(milestone_id);
            CREATE INDEX IF NOT EXISTS idx_messages_task ON messages(task_id, id);
            CREATE INDEX IF NOT EXISTS idx_messages_to_agent ON messages(to_agent, id);
            CREATE INDEX IF NOT EXISTS idx_proposals_status ON rule_proposals(status, id);
            """
        )

        conn.execute(
            """
            INSERT OR IGNORE INTO settings (key, value, updated_at)
            VALUES ('max_review_rounds', ?, ?)
            """,
            (str(DEFAULT_MAX_REVIEW_ROUNDS), now),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO settings (key, value, updated_at)
            VALUES ('board_paused', '0', ?)
            """,
            (now,),
        )

        _migrate_review_schema_if_needed(conn)
        _migrate_supervisor_role_if_needed(conn)
        _ensure_extra_columns(conn)

        existing_rules = conn.execute(
            "SELECT scope, content, version FROM protocol_rules"
        ).fetchall()
        if not existing_rules:
            for scope, content in DEFAULT_RULES.items():
                conn.execute(
                    """
                    INSERT OR IGNORE INTO protocol_rules (scope, content, version, updated_at)
                    VALUES (?, ?, 1, ?)
                    """,
                    (scope, content, now),
                )
        else:
            sup_row = next((r for r in existing_rules if r["scope"] == "supervisor"), None)
            shared_row = next((r for r in existing_rules if r["scope"] == "shared"), None)
            worker_row = next((r for r in existing_rules if r["scope"] == "worker"), None)
            if sup_row and "model=\"<your-model-id>\"" not in sup_row["content"] and "get_metrics" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                conn.execute(
                    "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'supervisor'",
                    (DEFAULT_RULES["supervisor"], next_v, now),
                )
                if worker_row and "model=\"<your-model-id>\"" not in worker_row["content"]:
                    conn.execute(
                        "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'worker'",
                        (DEFAULT_RULES["worker"], next_v, now),
                    )
            if sup_row and "status` ack message" not in sup_row["content"] and "Do NOT force-assign" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                conn.execute(
                    "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'supervisor'",
                    (DEFAULT_RULES["supervisor"], next_v, now),
                )
            elif sup_row and "Do NOT force-assign" not in sup_row["content"] and "worktree_mode" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                conn.execute(
                    "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'supervisor'",
                    (DEFAULT_RULES["supervisor"], next_v, now),
                )
            elif sup_row and "worktree_mode" not in sup_row["content"] and "paused: true" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                for scope_key in ("shared", "supervisor", "worker"):
                    conn.execute(
                        "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = ?",
                        (DEFAULT_RULES[scope_key], next_v, now, scope_key),
                    )
            elif sup_row and "paused: true" not in sup_row["content"] and "quota_exhausted" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                for scope_key in ("shared", "supervisor", "worker"):
                    conn.execute(
                        "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = ?",
                        (DEFAULT_RULES[scope_key], next_v, now, scope_key),
                    )
            elif sup_row and "quota_exhausted" not in sup_row["content"] and "Out-of-band validation" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                conn.execute(
                    "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'supervisor'",
                    (DEFAULT_RULES["supervisor"], next_v, now),
                )
            elif sup_row and "Out-of-band validation" not in sup_row["content"] and "commit the approved task changes" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                conn.execute(
                    "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'supervisor'",
                    (DEFAULT_RULES["supervisor"], next_v, now),
                )
            elif sup_row and "commit the approved task changes" not in sup_row["content"] and "just-in-time relevance check" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                conn.execute(
                    "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'supervisor'",
                    (DEFAULT_RULES["supervisor"], next_v, now),
                )
            elif sup_row and "just-in-time relevance check" not in sup_row["content"] and "propose_rule_update" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                conn.execute(
                    "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'supervisor'",
                    (DEFAULT_RULES["supervisor"], next_v, now),
                )
            elif sup_row and "propose_rule_update" not in sup_row["content"] and "Prioritize actual performance" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                conn.execute(
                    "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'supervisor'",
                    (DEFAULT_RULES["supervisor"], next_v, now),
                )
                if worker_row and "1-line lesson" not in worker_row["content"]:
                    conn.execute(
                        "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'worker'",
                        (DEFAULT_RULES["worker"], next_v, now),
                    )
            elif sup_row and "Prioritize actual performance" not in sup_row["content"] and "get_metrics" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                conn.execute(
                    "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'supervisor'",
                    (DEFAULT_RULES["supervisor"], next_v, now),
                )
            elif sup_row and "get_metrics" not in sup_row["content"] and "Context & Scope" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                conn.execute(
                    "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'supervisor'",
                    (DEFAULT_RULES["supervisor"], next_v, now),
                )
                if shared_row and "on_hold" not in shared_row["content"]:
                    conn.execute(
                        "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'shared'",
                        (DEFAULT_RULES["shared"], next_v, now),
                    )
                if worker_row and "save_checkpoint" not in worker_row["content"]:
                    conn.execute(
                        "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'worker'",
                        (DEFAULT_RULES["worker"], next_v, now),
                    )


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def _get_max_review_rounds_conn(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT value FROM settings WHERE key = 'max_review_rounds'"
    ).fetchone()
    if not row:
        return DEFAULT_MAX_REVIEW_ROUNDS
    try:
        return max(1, int(row["value"]))
    except ValueError:
        return DEFAULT_MAX_REVIEW_ROUNDS


def _count_review_rounds(conn: sqlite3.Connection, task_id: int) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM messages WHERE task_id = ? AND kind = 'review_feedback'",
        (task_id,),
    ).fetchone()
    return int(row["c"]) if row else 0


def _review_meta(used: int, limit: int) -> dict[str, Any]:
    remaining = max(0, limit - used)
    meta: dict[str, Any] = {
        "review_rounds": used,
        "max_review_rounds": limit,
        "review_rounds_remaining": remaining,
    }
    if remaining == 1:
        meta["review_limit_warning"] = (
            f"Final review round before escalation ({used}/{limit}). Focus only on blockers."
        )
    elif remaining == 0:
        meta["review_limit_warning"] = (
            f"Review round limit reached ({used}/{limit}). Escalate to human if issues remain."
        )
    return meta


def _get_bool_setting(conn: sqlite3.Connection, key: str, default: bool = False) -> bool:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if not row:
        return default
    return str(row["value"]).strip().lower() in ("1", "true", "yes", "on")


def _parse_tags(raw: str | list[str] | None) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        items = raw
    else:
        items = str(raw).split(",")
    seen: list[str] = []
    for item in items:
        clean = item.strip().lower()
        if clean and clean not in seen:
            seen.append(clean)
    return seen


def _join_tags(raw: str | list[str] | None) -> str:
    return ",".join(_parse_tags(raw))


def _hydrate_task(d: dict[str, Any]) -> dict[str, Any]:
    cp_raw = d.pop("checkpoint_json", None)
    if cp_raw:
        try:
            d["checkpoint"] = json.loads(cp_raw)
        except Exception:
            d["checkpoint"] = None
    else:
        d["checkpoint"] = None
    d["capability_tags"] = _parse_tags(d.get("capability_tags"))
    return d


def _hydrate_agent(d: dict[str, Any], current_version: int) -> dict[str, Any]:
    d["rules_up_to_date"] = d["rules_version_seen"] >= current_version
    d["capabilities"] = _parse_tags(d.get("capabilities"))
    d["profile_overridden"] = bool(d.get("profile_overridden", 0))
    status = (d.get("quota_status") or "ok").lower()
    if status not in ("ok", "low", "exhausted"):
        status = "ok"
    until_str = d.get("unavailable_until")
    now_ts = datetime.now(timezone.utc).timestamp()
    until_ts = _parse_iso(until_str) if until_str else None
    cooldown_active = bool(until_ts is not None and until_ts > now_ts)
    if status == "exhausted" and until_ts is not None and not cooldown_active:
        # Cooldown window expired; treat as available again until next error.
        status = "ok"
    d["quota_status"] = status
    d["paused"] = bool(d.get("paused", 0))
    d["paused_note"] = d.get("paused_note") or ""
    d["is_available"] = status != "exhausted" and not d["paused"]
    return d


def _task_with_milestone(conn: sqlite3.Connection, task_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT t.*, m.number AS milestone_number, m.title AS milestone_title
        FROM tasks t
        JOIN milestones m ON m.id = t.milestone_id
        WHERE t.id = ?
        """,
        (task_id,),
    ).fetchone()
    if not row:
        return None
    d = _hydrate_task(_row_to_dict(row))
    limit = _get_max_review_rounds_conn(conn)
    used = _count_review_rounds(conn, task_id)
    d.update(_review_meta(used, limit))
    return d


def get_settings() -> dict[str, Any]:
    with get_conn() as conn:
        return {
            "max_review_rounds": _get_max_review_rounds_conn(conn),
            "board_paused": _get_bool_setting(conn, "board_paused", False),
        }


def is_board_paused() -> bool:
    with get_conn() as conn:
        return _get_bool_setting(conn, "board_paused", False)


def update_settings(
    *,
    max_review_rounds: int | None = None,
    board_paused: bool | None = None,
) -> dict[str, Any]:
    now = utc_now()
    with get_conn() as conn:
        if max_review_rounds is not None:
            if max_review_rounds < 1 or max_review_rounds > 50:
                raise ValueError("max_review_rounds must be between 1 and 50.")
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES ('max_review_rounds', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (str(max_review_rounds), now),
            )
        if board_paused is not None:
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES ('board_paused', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                ("1" if board_paused else "0", now),
            )
        return {
            "max_review_rounds": _get_max_review_rounds_conn(conn),
            "board_paused": _get_bool_setting(conn, "board_paused", False),
        }


def _escalate_review_limit(
    conn: sqlite3.Connection,
    existing: dict[str, Any],
    used: int,
    limit: int,
) -> ReviewLimitReached:
    now = utc_now()
    task_id = existing["id"]
    escalation_text = (
        f"Review limit ({used}/{limit}) reached on {existing['task_number']}. "
        f"Paused for human decision: approve the task, clarify the spec, or raise Max review rounds in Protocol Rules."
    )
    last_msg = conn.execute(
        "SELECT from_agent, to_agent, kind, body FROM messages WHERE task_id = ? ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    already_escalated = bool(
        existing["status"] == "needs_info"
        and last_msg
        and last_msg["from_agent"] == "board"
        and last_msg["to_agent"] == "human"
    )
    msg_dict: dict[str, Any] | None = None
    if not already_escalated:
        conn.execute(
            "UPDATE tasks SET status = 'needs_info', updated_at = ? WHERE id = ?",
            (now, task_id),
        )
        msg_cur = conn.execute(
            """
            INSERT INTO messages (task_id, from_agent, to_agent, kind, body, created_at)
            VALUES (?, 'board', 'human', 'question', ?, ?)
            """,
            (task_id, escalation_text, now),
        )
        msg_dict = _row_to_dict(
            conn.execute("SELECT * FROM messages WHERE id = ?", (msg_cur.lastrowid,)).fetchone()
        )
    conn.commit()
    refreshed = _task_with_milestone(conn, task_id)
    assert refreshed is not None
    return ReviewLimitReached(
        task=refreshed,
        message=msg_dict,
        used=used,
        limit=limit,
        escalated_now=not already_escalated,
    )


def _is_reviewer(task: dict[str, Any], agent: str) -> bool:
    clean = agent.strip()
    return clean == task["source_agent"] or clean == "human"


# ---------- Protocol Rules & Agents ----------


def _current_rules_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COALESCE(MAX(version), 1) AS v FROM protocol_rules").fetchone()
    return int(row["v"]) if row else 1


def _build_rules_payload(conn: sqlite3.Connection, role: str | None = None) -> dict[str, Any]:
    rows = conn.execute("SELECT scope, content, version, updated_at FROM protocol_rules").fetchall()
    scopes: dict[str, dict[str, Any]] = {}
    max_version = 1
    latest_updated = ""
    for r in rows:
        d = _row_to_dict(r)
        scopes[d["scope"]] = d
        if d["version"] >= max_version:
            max_version = d["version"]
            if d["updated_at"] > latest_updated:
                latest_updated = d["updated_at"]

    if role in VALID_ROLES:
        shared_text = scopes.get("shared", {}).get("content", "")
        role_text = scopes.get(role, {}).get("content", "")
        combined = "\n\n".join(part for part in (shared_text, role_text) if part)
        return {
            "version": max_version,
            "role": role,
            "updated_at": latest_updated,
            "shared": shared_text,
            "role_rules": role_text,
            "combined": combined,
        }

    return {
        "version": max_version,
        "updated_at": latest_updated,
        "scopes": scopes,
    }


def _enrich_agent(row: sqlite3.Row, current_version: int) -> dict[str, Any]:
    return _hydrate_agent(_row_to_dict(row), current_version)


def get_rules_version() -> int:
    with get_conn() as conn:
        return _current_rules_version(conn)


def get_rules(role: str | None = None, agent: str | None = None) -> dict[str, Any]:
    with get_conn() as conn:
        payload = _build_rules_payload(conn, role=role)
        if agent and agent.strip():
            now = utc_now()
            conn.execute(
                "UPDATE agents SET rules_version_seen = ?, last_seen_at = ? WHERE name = ?",
                (payload["version"], now, agent.strip()),
            )
        return payload


def update_rule(scope: str, content: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if scope not in VALID_RULE_SCOPES:
        raise ValueError(f"Invalid rule scope: {scope}")
    now = utc_now()
    with get_conn() as conn:
        next_version = _current_rules_version(conn) + 1
        conn.execute(
            """
            INSERT INTO protocol_rules (scope, content, version, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(scope) DO UPDATE SET
                content = excluded.content,
                version = excluded.version,
                updated_at = excluded.updated_at
            """,
            (scope, content.strip(), next_version, now),
        )
        rules = _build_rules_payload(conn)
        agents = [
            _enrich_agent(r, next_version)
            for r in conn.execute("SELECT * FROM agents ORDER BY last_seen_at DESC").fetchall()
        ]
        return rules, agents


def reset_rules() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    now = utc_now()
    with get_conn() as conn:
        next_version = _current_rules_version(conn) + 1
        for scope, content in DEFAULT_RULES.items():
            conn.execute(
                """
                INSERT INTO protocol_rules (scope, content, version, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(scope) DO UPDATE SET
                    content = excluded.content,
                    version = excluded.version,
                    updated_at = excluded.updated_at
                """,
                (scope, content, next_version, now),
            )
        rules = _build_rules_payload(conn)
        agents = [
            _enrich_agent(r, next_version)
            for r in conn.execute("SELECT * FROM agents ORDER BY last_seen_at DESC").fetchall()
        ]
        return rules, agents


def _hydrate_proposal(d: dict[str, Any]) -> dict[str, Any]:
    d["evidence_task_ids"] = [
        x.strip() for x in (d.get("evidence_task_ids") or "").split(",") if x.strip()
    ]
    d["weak_evidence"] = len(d["evidence_task_ids"]) < 2
    return d


def list_rule_proposals(status: str | None = None) -> list[dict[str, Any]]:
    with get_conn() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM rule_proposals WHERE status = ? ORDER BY id DESC",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM rule_proposals ORDER BY id DESC").fetchall()
        return [_hydrate_proposal(_row_to_dict(r)) for r in rows]


def create_rule_proposal(
    *,
    scope: str,
    category: str = "general",
    proposed_rule: str,
    rationale: str,
    evidence_task_ids: str | list[str] | None = None,
    proposed_by: str = "supervisor",
) -> dict[str, Any]:
    if scope not in VALID_RULE_SCOPES:
        raise ValueError(f"Invalid rule scope: {scope}")
    clean_rule = " ".join(proposed_rule.strip().splitlines()).strip()
    if clean_rule.startswith("- "):
        clean_rule = clean_rule[2:].strip()
    if not clean_rule:
        raise ValueError("proposed_rule cannot be empty.")
    if len(clean_rule) > 500:
        raise ValueError("proposed_rule must be <= 500 characters to avoid rule bloat.")
    clean_rationale = rationale.strip()[:600]
    if not clean_rationale:
        raise ValueError("rationale cannot be empty.")
    clean_cat = (category or "general").strip().lower().replace(" ", "_")[:40] or "general"

    if isinstance(evidence_task_ids, list):
        ev_items = [str(x).strip() for x in evidence_task_ids if str(x).strip()]
    else:
        ev_items = [x.strip() for x in str(evidence_task_ids or "").split(",") if x.strip()]
    ev_unique: list[str] = []
    for item in ev_items:
        if item not in ev_unique:
            ev_unique.append(item)
    ev_str = ",".join(ev_unique[:12])
    now = utc_now()

    with get_conn() as conn:
        dup = conn.execute(
            """
            SELECT id FROM rule_proposals
            WHERE status = 'pending' AND scope = ? AND lower(proposed_rule) = lower(?)
            """,
            (scope, clean_rule),
        ).fetchone()
        if dup:
            raise ValueError(f"Duplicate pending proposal already exists (#{dup['id']}).")

        cur = conn.execute(
            """
            INSERT INTO rule_proposals (
                scope, category, proposed_rule, rationale,
                evidence_task_ids, proposed_by, status, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (scope, clean_cat, clean_rule, clean_rationale, ev_str, proposed_by.strip(), now),
        )
        row = conn.execute(
            "SELECT * FROM rule_proposals WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        assert row is not None
        return _hydrate_proposal(_row_to_dict(row))


def approve_rule_proposal(
    proposal_id: int,
    *,
    edited_rule: str | None = None,
    category: str | None = None,
    decision_note: str = "",
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    now = utc_now()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM rule_proposals WHERE id = ?", (proposal_id,)
        ).fetchone()
        if not row:
            raise LookupError(f"Proposal {proposal_id} not found")
        if row["status"] != "pending":
            raise ValueError(f"Proposal {proposal_id} is already '{row['status']}'.")

        final_rule = (
            " ".join(edited_rule.strip().splitlines()).strip()
            if edited_rule and edited_rule.strip()
            else row["proposed_rule"]
        )
        if final_rule.startswith("- "):
            final_rule = final_rule[2:].strip()
        final_cat = (
            (category.strip().lower().replace(" ", "_")[:40] or "general")
            if category and category.strip()
            else row["category"]
        )
        scope = row["scope"]
        bullet = f"- [{final_cat}] {final_rule}"

        existing_rule = conn.execute(
            "SELECT content FROM protocol_rules WHERE scope = ?", (scope,)
        ).fetchone()
        base_content = (existing_rule["content"] if existing_rule else "").rstrip()
        new_content = f"{base_content}\n{bullet}" if base_content else bullet

        next_version = _current_rules_version(conn) + 1
        conn.execute(
            """
            INSERT INTO protocol_rules (scope, content, version, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(scope) DO UPDATE SET
                content = excluded.content,
                version = excluded.version,
                updated_at = excluded.updated_at
            """,
            (scope, new_content, next_version, now),
        )
        conn.execute(
            """
            UPDATE rule_proposals
            SET status = 'approved',
                proposed_rule = ?,
                category = ?,
                decision_note = ?,
                decided_at = ?
            WHERE id = ?
            """,
            (final_rule, final_cat, decision_note.strip()[:300], now, proposal_id),
        )

        updated_prop = conn.execute(
            "SELECT * FROM rule_proposals WHERE id = ?", (proposal_id,)
        ).fetchone()
        assert updated_prop is not None
        rules = _build_rules_payload(conn)
        agents = [
            _enrich_agent(r, next_version)
            for r in conn.execute("SELECT * FROM agents ORDER BY last_seen_at DESC").fetchall()
        ]
        return _hydrate_proposal(_row_to_dict(updated_prop)), rules, agents


def reject_rule_proposal(proposal_id: int, *, decision_note: str = "") -> dict[str, Any]:
    now = utc_now()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM rule_proposals WHERE id = ?", (proposal_id,)
        ).fetchone()
        if not row:
            raise LookupError(f"Proposal {proposal_id} not found")
        if row["status"] != "pending":
            raise ValueError(f"Proposal {proposal_id} is already '{row['status']}'.")
        conn.execute(
            """
            UPDATE rule_proposals
            SET status = 'rejected', decision_note = ?, decided_at = ?
            WHERE id = ?
            """,
            (decision_note.strip()[:300], now, proposal_id),
        )
        updated = conn.execute(
            "SELECT * FROM rule_proposals WHERE id = ?", (proposal_id,)
        ).fetchone()
        assert updated is not None
        return _hydrate_proposal(_row_to_dict(updated))


def register_agent(
    name: str,
    role: str,
    *,
    model: str | None = None,
    tier: str | None = None,
    capabilities: str | list[str] | None = None,
    notes: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if role not in VALID_ROLES:
        raise ValueError(f"Invalid role: {role}")
    clean_name = name.strip()
    clean_model = (model or "").strip()
    clean_tier = (tier or "").strip().lower()
    if clean_tier and clean_tier not in ("fast", "balanced", "high"):
        raise ValueError("tier must be 'fast', 'balanced', 'high', or empty.")
    clean_caps = _join_tags(capabilities)
    clean_notes = (notes or "").strip()
    now = utc_now()

    with get_conn() as conn:
        version = _current_rules_version(conn)
        existing = conn.execute("SELECT * FROM agents WHERE name = ?", (clean_name,)).fetchone()
        if existing is None:
            conn.execute(
                """
                INSERT INTO agents (
                    name, role, rules_version_seen,
                    model, tier, capabilities, notes, profile_overridden,
                    last_seen_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (clean_name, role, version, clean_model, clean_tier, clean_caps, clean_notes, now),
            )
        else:
            # Operator UI overrides always win over agent-supplied defaults on re-register.
            if existing["profile_overridden"]:
                conn.execute(
                    """
                    UPDATE agents
                    SET role = ?, rules_version_seen = ?, last_seen_at = ?
                    WHERE name = ?
                    """,
                    (role, version, now, clean_name),
                )
            else:
                conn.execute(
                    """
                    UPDATE agents
                    SET role = ?,
                        rules_version_seen = ?,
                        model = CASE WHEN ? != '' THEN ? ELSE model END,
                        tier = CASE WHEN ? != '' THEN ? ELSE tier END,
                        capabilities = CASE WHEN ? != '' THEN ? ELSE capabilities END,
                        notes = CASE WHEN ? != '' THEN ? ELSE notes END,
                        last_seen_at = ?
                    WHERE name = ?
                    """,
                    (
                        role,
                        version,
                        clean_model, clean_model,
                        clean_tier, clean_tier,
                        clean_caps, clean_caps,
                        clean_notes, clean_notes,
                        now,
                        clean_name,
                    ),
                )

        agent_row = conn.execute("SELECT * FROM agents WHERE name = ?", (clean_name,)).fetchone()
        assert agent_row is not None
        rules = _build_rules_payload(conn, role=role)
        return _enrich_agent(agent_row, version), rules


def update_agent_profile(
    name: str,
    *,
    model: str | None = None,
    tier: str | None = None,
    capabilities: str | list[str] | None = None,
    notes: str | None = None,
    reset_override: bool = False,
) -> dict[str, Any]:
    clean_name = name.strip()
    clean_tier = (tier or "").strip().lower() if tier is not None else None
    if clean_tier and clean_tier not in ("fast", "balanced", "high"):
        raise ValueError("tier must be 'fast', 'balanced', 'high', or empty.")
    with get_conn() as conn:
        existing = conn.execute("SELECT * FROM agents WHERE name = ?", (clean_name,)).fetchone()
        if not existing:
            raise LookupError(f"Agent '{clean_name}' not found")

        new_model = model.strip() if model is not None else existing["model"]
        new_tier = clean_tier if clean_tier is not None else existing["tier"]
        new_caps = _join_tags(capabilities) if capabilities is not None else existing["capabilities"]
        new_notes = notes.strip() if notes is not None else existing["notes"]
        override_flag = 0 if reset_override else 1

        conn.execute(
            """
            UPDATE agents
            SET model = ?, tier = ?, capabilities = ?, notes = ?, profile_overridden = ?
            WHERE name = ?
            """,
            (new_model, new_tier, new_caps, new_notes, override_flag, clean_name),
        )
        version = _current_rules_version(conn)
        updated = conn.execute("SELECT * FROM agents WHERE name = ?", (clean_name,)).fetchone()
        assert updated is not None
        return _enrich_agent(updated, version)


def delete_agent(name: str) -> bool:
    clean_name = name.strip()
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM agents WHERE name = ?", (clean_name,))
        return cur.rowcount > 0


def update_agent_quota(
    name: str,
    *,
    quota_status: str = "ok",
    quota_pct: int | None = None,
    unavailable_until: str | None = None,
    quota_note: str | None = None,
) -> dict[str, Any]:
    clean_name = name.strip()
    status = quota_status.strip().lower()
    if status not in ("ok", "low", "exhausted"):
        raise ValueError("quota_status must be 'ok', 'low', or 'exhausted'.")
    if quota_pct is not None and (quota_pct < 0 or quota_pct > 100):
        raise ValueError("quota_pct must be between 0 and 100.")
    now = utc_now()
    with get_conn() as conn:
        existing = conn.execute("SELECT * FROM agents WHERE name = ?", (clean_name,)).fetchone()
        if not existing:
            conn.execute(
                """
                INSERT INTO agents (name, role, rules_version_seen, quota_status, quota_pct, unavailable_until, quota_note, last_seen_at)
                VALUES (?, 'worker', 0, ?, ?, ?, ?, ?)
                """,
                (clean_name, status, quota_pct, unavailable_until or None, (quota_note or "").strip()[:300], now),
            )
        else:
            conn.execute(
                """
                UPDATE agents
                SET quota_status = ?,
                    quota_pct = ?,
                    unavailable_until = ?,
                    quota_note = ?,
                    last_seen_at = ?
                WHERE name = ?
                """,
                (
                    status,
                    quota_pct,
                    unavailable_until if unavailable_until else (None if status == "ok" else existing["unavailable_until"]),
                    (quota_note if quota_note is not None else ("" if status == "ok" else existing["quota_note"]))[:300],
                    now,
                    clean_name,
                ),
            )
        version = _current_rules_version(conn)
        updated = conn.execute("SELECT * FROM agents WHERE name = ?", (clean_name,)).fetchone()
        assert updated is not None
        return _enrich_agent(updated, version)


def clear_agent_quota(name: str) -> dict[str, Any]:
    clean_name = name.strip()
    with get_conn() as conn:
        existing = conn.execute("SELECT * FROM agents WHERE name = ?", (clean_name,)).fetchone()
        if not existing:
            raise LookupError(f"Agent '{clean_name}' not found")
        conn.execute(
            """
            UPDATE agents
            SET quota_status = 'ok', unavailable_until = NULL, quota_note = ''
            WHERE name = ?
            """,
            (clean_name,),
        )
        version = _current_rules_version(conn)
        updated = conn.execute("SELECT * FROM agents WHERE name = ?", (clean_name,)).fetchone()
        assert updated is not None
        return _enrich_agent(updated, version)


def is_agent_paused(name: str) -> bool:
    clean_name = name.strip()
    if not clean_name or clean_name == "human":
        return False
    with get_conn() as conn:
        row = conn.execute("SELECT paused FROM agents WHERE name = ?", (clean_name,)).fetchone()
        return bool(row and row["paused"])


def set_agent_paused(name: str, paused: bool, note: str = "") -> dict[str, Any]:
    clean_name = name.strip()
    with get_conn() as conn:
        existing = conn.execute("SELECT * FROM agents WHERE name = ?", (clean_name,)).fetchone()
        if not existing:
            raise LookupError(f"Agent '{clean_name}' not found")
        conn.execute(
            """
            UPDATE agents
            SET paused = ?, paused_note = ?
            WHERE name = ?
            """,
            (1 if paused else 0, (note or "").strip()[:300] if paused else "", clean_name),
        )
        version = _current_rules_version(conn)
        updated = conn.execute("SELECT * FROM agents WHERE name = ?", (clean_name,)).fetchone()
        assert updated is not None
        return _enrich_agent(updated, version)


def _available_workers_conn(conn: sqlite3.Connection, exclude: str | None = None) -> list[dict[str, Any]]:
    version = _current_rules_version(conn)
    rows = conn.execute("SELECT * FROM agents WHERE role = 'worker' ORDER BY last_seen_at DESC").fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        a = _enrich_agent(r, version)
        if exclude and a["name"] == exclude:
            continue
        if a["is_available"]:
            out.append(
                {
                    "name": a["name"],
                    "tier": a["tier"],
                    "model": a["model"],
                    "capabilities": a["capabilities"],
                    "quota_status": a["quota_status"],
                    "quota_pct": a["quota_pct"],
                }
            )
    return out


def list_agents() -> list[dict[str, Any]]:
    with get_conn() as conn:
        version = _current_rules_version(conn)
        rows = conn.execute("SELECT * FROM agents ORDER BY last_seen_at DESC").fetchall()
        return [_enrich_agent(r, version) for r in rows]


def peek_rules_update(agent: str | None) -> tuple[int, bool, dict[str, Any] | None]:
    """Check if a registered agent is behind the current rules version without mutating."""
    with get_conn() as conn:
        version = _current_rules_version(conn)
        if not agent or not agent.strip():
            return version, False, None
        row = conn.execute("SELECT * FROM agents WHERE name = ?", (agent.strip(),)).fetchone()
        if not row:
            return version, False, None
        if row["rules_version_seen"] < version:
            return version, True, _build_rules_payload(conn, role=row["role"])
        return version, False, None


def touch_agent(agent: str | None) -> dict[str, Any] | None:
    """Refresh an existing agent's last_seen_at heartbeat and return enriched agent."""
    if not agent or not agent.strip():
        return None
    clean = agent.strip()
    now = utc_now()
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM agents WHERE name = ?", (clean,)).fetchone()
        if not row:
            return None
        conn.execute("UPDATE agents SET last_seen_at = ? WHERE name = ?", (now, clean))
        version = _current_rules_version(conn)
        updated = conn.execute("SELECT * FROM agents WHERE name = ?", (clean,)).fetchone()
        return _enrich_agent(updated, version) if updated else None


def check_and_sync_agent_rules(agent: str | None) -> tuple[int, dict[str, Any] | None, dict[str, Any] | None]:
    """Update last_seen_at; if agent is on an older rules version, sync it and return (version, rules, agent)."""
    with get_conn() as conn:
        version = _current_rules_version(conn)
        if not agent or not agent.strip():
            return version, None, None
        clean = agent.strip()
        row = conn.execute("SELECT * FROM agents WHERE name = ?", (clean,)).fetchone()
        if not row:
            return version, None, None

        now = utc_now()
        outdated = row["rules_version_seen"] < version
        if outdated:
            conn.execute(
                "UPDATE agents SET rules_version_seen = ?, last_seen_at = ? WHERE name = ?",
                (version, now, clean),
            )
            updated = conn.execute("SELECT * FROM agents WHERE name = ?", (clean,)).fetchone()
            assert updated is not None
            return version, _build_rules_payload(conn, role=row["role"]), _enrich_agent(updated, version)

        conn.execute("UPDATE agents SET last_seen_at = ? WHERE name = ?", (now, clean))
        return version, None, None


# ---------- Milestones & Tasks ----------


def _hydrate_milestone(d: dict[str, Any]) -> dict[str, Any]:
    d["worktree_copy_files"] = _parse_tags(d.get("worktree_copy_files"))
    d["worktree_mode"] = d.get("worktree_mode") or "off"
    d["repo_root"] = d.get("repo_root") or ""
    d["integration_branch"] = d.get("integration_branch") or ""
    return d


def list_milestones() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM milestones ORDER BY number ASC").fetchall()
        return [_hydrate_milestone(_row_to_dict(r)) for r in rows]


def get_milestone(number: int) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM milestones WHERE number = ?", (number,)).fetchone()
        return _hydrate_milestone(_row_to_dict(row)) if row else None


def update_milestone_worktree(
    number: int,
    *,
    repo_root: str | None = None,
    integration_branch: str | None = None,
    worktree_mode: str | None = None,
    worktree_copy_files: str | list[str] | None = None,
) -> dict[str, Any]:
    with get_conn() as conn:
        existing = conn.execute("SELECT * FROM milestones WHERE number = ?", (number,)).fetchone()
        if not existing:
            raise LookupError(f"Milestone {number} not found")
        next_repo = existing["repo_root"] if repo_root is None else repo_root.strip()
        next_branch = existing["integration_branch"] if integration_branch is None else integration_branch.strip()
        next_mode = existing["worktree_mode"] if worktree_mode is None else worktree_mode.strip().lower()
        if next_mode not in ("off", "per_task"):
            raise ValueError("worktree_mode must be 'off' or 'per_task'.")
        if next_mode == "per_task" and (not next_repo or not next_branch):
            raise ValueError("repo_root and integration_branch are required when worktree_mode is 'per_task'.")
        next_copy = (
            existing["worktree_copy_files"]
            if worktree_copy_files is None
            else ",".join(_parse_tags(worktree_copy_files))
        )
        conn.execute(
            """
            UPDATE milestones
            SET repo_root = ?, integration_branch = ?, worktree_mode = ?, worktree_copy_files = ?
            WHERE id = ?
            """,
            (next_repo, next_branch, next_mode, next_copy, existing["id"]),
        )
        updated = conn.execute("SELECT * FROM milestones WHERE id = ?", (existing["id"],)).fetchone()
        assert updated is not None
        return _hydrate_milestone(_row_to_dict(updated))


def set_task_worktree(
    task_id: int,
    *,
    worktree_path: str | None = None,
    worktree_branch: str | None = None,
    base_commit: str | None = None,
    head_commit: str | None = None,
    worktree_status: str | None = None,
) -> dict[str, Any]:
    now = utc_now()
    with get_conn() as conn:
        existing = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not existing:
            raise LookupError(f"Task {task_id} not found")
        conn.execute(
            """
            UPDATE tasks
            SET worktree_path = ?,
                worktree_branch = ?,
                base_commit = ?,
                head_commit = ?,
                worktree_status = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                existing["worktree_path"] if worktree_path is None else worktree_path,
                existing["worktree_branch"] if worktree_branch is None else worktree_branch,
                existing["base_commit"] if base_commit is None else base_commit,
                existing["head_commit"] if head_commit is None else head_commit,
                existing["worktree_status"] if worktree_status is None else worktree_status,
                now,
                task_id,
            ),
        )
        updated = _task_with_milestone(conn, task_id)
        assert updated is not None
        return updated


def upsert_milestone(number: int, title: str | None = None) -> tuple[dict[str, Any], bool]:
    now = utc_now()
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT * FROM milestones WHERE number = ?", (number,)
        ).fetchone()
        if existing:
            if title and title.strip() and existing["title"] != title.strip():
                conn.execute(
                    "UPDATE milestones SET title = ? WHERE id = ?",
                    (title.strip(), existing["id"]),
                )
                existing = conn.execute(
                    "SELECT * FROM milestones WHERE id = ?", (existing["id"],)
                ).fetchone()
            return _row_to_dict(existing), False

        final_title = title.strip() if title and title.strip() else f"Milestone {number}"
        cur = conn.execute(
            "INSERT INTO milestones (number, title, created_at) VALUES (?, ?, ?)",
            (number, final_title, now),
        )
        row = conn.execute(
            "SELECT * FROM milestones WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        return _row_to_dict(row), True


def create_task(
    *,
    milestone_number: int,
    milestone_title: str | None,
    task_number: str,
    title: str,
    description: str,
    source_agent: str,
    assigned_agent: str | None,
    initial_status: str = "todo",
    capability_tags: str | list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None, bool]:
    if initial_status not in ("backlog", "todo"):
        raise ValueError("initial_status must be 'backlog' or 'todo'.")
    now = utc_now()
    assigned_clean = assigned_agent.strip() if assigned_agent and assigned_agent.strip() else None
    tags_str = _join_tags(capability_tags)

    with get_conn() as conn:
        m_row = conn.execute(
            "SELECT * FROM milestones WHERE number = ?", (milestone_number,)
        ).fetchone()
        created_milestone = False
        if m_row is None:
            m_title = (
                milestone_title.strip()
                if milestone_title and milestone_title.strip()
                else f"Milestone {milestone_number}"
            )
            cur = conn.execute(
                "INSERT INTO milestones (number, title, created_at) VALUES (?, ?, ?)",
                (milestone_number, m_title, now),
            )
            m_row = conn.execute(
                "SELECT * FROM milestones WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            created_milestone = True
        elif milestone_title and milestone_title.strip() and m_row["title"].startswith("Milestone "):
            conn.execute(
                "UPDATE milestones SET title = ? WHERE id = ?",
                (milestone_title.strip(), m_row["id"]),
            )
            m_row = conn.execute(
                "SELECT * FROM milestones WHERE id = ?", (m_row["id"],)
            ).fetchone()

        cur = conn.execute(
            """
            INSERT INTO tasks (
                milestone_id, task_number, title, description,
                source_agent, assigned_agent, status, capability_tags, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                m_row["id"],
                task_number.strip(),
                title.strip(),
                description.strip(),
                source_agent.strip(),
                assigned_clean,
                initial_status,
                tags_str,
                now,
                now,
            ),
        )
        task_id = cur.lastrowid

        msg: dict[str, Any] | None = None
        if initial_status == "todo":
            delegate_body = description.strip() if description.strip() else f"Delegated task: {title.strip()}"
            msg_cur = conn.execute(
                """
                INSERT INTO messages (task_id, from_agent, to_agent, kind, body, created_at)
                VALUES (?, ?, ?, 'delegate', ?, ?)
                """,
                (task_id, source_agent.strip(), assigned_clean or "any", delegate_body, now),
            )
            msg = _row_to_dict(
                conn.execute("SELECT * FROM messages WHERE id = ?", (msg_cur.lastrowid,)).fetchone()
            )

        task = _task_with_milestone(conn, task_id)
        milestone = _row_to_dict(m_row)
        assert task is not None
        return milestone, task, msg, created_milestone


def update_task(
    task_id: int,
    *,
    agent: str,
    title: str | None = None,
    description: str | None = None,
    capability_tags: str | list[str] | None = None,
    assigned_agent: str | None = None,
) -> dict[str, Any]:
    """Update a backlog/todo task's details just-in-time before activating or claiming it."""
    now = utc_now()
    agent_clean = agent.strip()
    with get_conn() as conn:
        existing = _task_with_milestone(conn, task_id)
        if not existing:
            raise LookupError(f"Task {task_id} not found")
        if not _is_reviewer(existing, agent_clean):
            raise PermissionError(
                f"Only source agent '{existing['source_agent']}' (or 'human') can update task details."
            )
        if existing["status"] not in ("backlog", "todo"):
            raise ValueError(
                f"Task {task_id} is '{existing['status']}'; only 'backlog' or 'todo' tasks can be edited via update_task."
            )

        new_title = title.strip() if title is not None and title.strip() else existing["title"]
        new_desc = description.strip() if description is not None else existing["description"]
        new_tags = (
            _join_tags(capability_tags)
            if capability_tags is not None
            else ",".join(existing["capability_tags"])
        )
        new_assigned = (
            (assigned_agent.strip() or None)
            if assigned_agent is not None
            else existing["assigned_agent"]
        )
        conn.execute(
            """
            UPDATE tasks
            SET title = ?, description = ?, capability_tags = ?, assigned_agent = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_title, new_desc, new_tags, new_assigned, now, task_id),
        )
        updated = _task_with_milestone(conn, task_id)
        assert updated is not None
        return updated


def activate_task(
    task_id: int,
    *,
    agent: str,
    assigned_agent: str | None = None,
    note: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Promote a backlog task to todo and notify the assigned worker."""
    now = utc_now()
    agent_clean = agent.strip()
    with get_conn() as conn:
        if agent_clean != "human" and _get_bool_setting(conn, "board_paused", False):
            raise BoardPausedError()
        if agent_clean != "human":
            caller_row = conn.execute(
                "SELECT paused FROM agents WHERE name = ?", (agent_clean,)
            ).fetchone()
            if caller_row and caller_row["paused"]:
                raise AgentPausedError(
                    agent_clean,
                    f"Supervisor '{agent_clean}' is paused. Do not activate new tasks until resumed (or another supervisor takes over).",
                )
        existing = _task_with_milestone(conn, task_id)
        if not existing:
            raise LookupError(f"Task {task_id} not found")
        if not _is_reviewer(existing, agent_clean):
            raise PermissionError(
                f"Only source agent '{existing['source_agent']}' (or 'human') can activate a backlog task."
            )
        if existing["status"] != "backlog":
            raise ValueError(
                f"Task {task_id} is '{existing['status']}', not 'backlog'."
            )

        final_assigned = (
            assigned_agent.strip()
            if assigned_agent and assigned_agent.strip()
            else existing["assigned_agent"]
        )
        if agent_clean != "human" and final_assigned:
            target_row = conn.execute(
                "SELECT paused FROM agents WHERE name = ?", (final_assigned,)
            ).fetchone()
            if target_row and target_row["paused"]:
                raise AgentPausedError(
                    final_assigned,
                    f"Worker '{final_assigned}' is paused. Reassign this task to another available worker or wait until it is resumed.",
                )
        conn.execute(
            "UPDATE tasks SET status = 'todo', assigned_agent = ?, updated_at = ? WHERE id = ?",
            (final_assigned, now, task_id),
        )
        body = (
            note.strip()
            if note and note.strip()
            else (existing["description"].strip() or f"Delegated task: {existing['title']}")
        )
        msg_cur = conn.execute(
            """
            INSERT INTO messages (task_id, from_agent, to_agent, kind, body, created_at)
            VALUES (?, ?, ?, 'delegate', ?, ?)
            """,
            (task_id, agent_clean, final_assigned or "any", body, now),
        )
        task = _task_with_milestone(conn, task_id)
        msg = _row_to_dict(
            conn.execute("SELECT * FROM messages WHERE id = ?", (msg_cur.lastrowid,)).fetchone()
        )
        assert task is not None
        return task, msg


def _next_backlog_summary(conn: sqlite3.Connection, milestone_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT t.id, t.task_number, t.title, t.assigned_agent, t.source_agent,
               m.number AS milestone_number, m.title AS milestone_title
        FROM tasks t
        JOIN milestones m ON m.id = t.milestone_id
        WHERE t.status = 'backlog' AND t.milestone_id = ?
        ORDER BY t.task_number ASC, t.id ASC
        LIMIT 1
        """,
        (milestone_id,),
    ).fetchone()
    if row is None:
        row = conn.execute(
            """
            SELECT t.id, t.task_number, t.title, t.assigned_agent, t.source_agent,
                   m.number AS milestone_number, m.title AS milestone_title
            FROM tasks t
            JOIN milestones m ON m.id = t.milestone_id
            WHERE t.status = 'backlog'
            ORDER BY m.number ASC, t.task_number ASC, t.id ASC
            LIMIT 1
            """
        ).fetchone()
    return _row_to_dict(row) if row else None


def list_tasks(
    *,
    status: str | None = None,
    assigned_agent: str | None = None,
    milestone_number: int | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("t.status = ?")
        params.append(status)
    if assigned_agent:
        clauses.append("(t.assigned_agent = ? OR (t.assigned_agent IS NULL AND t.status = 'todo'))")
        params.append(assigned_agent)
    if milestone_number is not None:
        clauses.append("m.number = ?")
        params.append(milestone_number)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"""
        SELECT t.*, m.number AS milestone_number, m.title AS milestone_title,
               (SELECT COUNT(*) FROM messages msg WHERE msg.task_id = t.id) AS message_count
        FROM tasks t
        JOIN milestones m ON m.id = t.milestone_id
        {where}
        ORDER BY m.number ASC, t.task_number ASC, t.id ASC
    """
    with get_conn() as conn:
        limit = _get_max_review_rounds_conn(conn)
        rows = conn.execute(sql, params).fetchall()
        items = []
        for r in rows:
            d = _hydrate_task(_row_to_dict(r))
            used = _count_review_rounds(conn, d["id"])
            d.update(_review_meta(used, limit))
            items.append(d)
        return items


def get_task_detail(task_id: int) -> dict[str, Any] | None:
    with get_conn() as conn:
        task = _task_with_milestone(conn, task_id)
        if not task:
            return None
        msgs = conn.execute(
            "SELECT * FROM messages WHERE task_id = ? ORDER BY id ASC", (task_id,)
        ).fetchall()
        task["messages"] = [_row_to_dict(m) for m in msgs]
        return task


def claim_task(task_id: int, agent: str, note: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    now = utc_now()
    agent_clean = agent.strip()
    with get_conn() as conn:
        if _get_bool_setting(conn, "board_paused", False):
            raise BoardPausedError()
        existing = _task_with_milestone(conn, task_id)
        if not existing:
            raise LookupError(f"Task {task_id} not found")

        # Paused agents may continue fixing their current task (changes_requested),
        # but cannot claim new todo or parked on_hold tasks until resumed.
        if existing["status"] != "changes_requested":
            ag_row = conn.execute(
                "SELECT paused FROM agents WHERE name = ?", (agent_clean,)
            ).fetchone()
            if ag_row and ag_row["paused"]:
                raise AgentPausedError(
                    agent_clean,
                    f"Agent '{agent_clean}' is paused and cannot claim new task {existing['task_number']}. Finish the current task or resume the agent first.",
                )

        cur = conn.execute(
            """
            UPDATE tasks
            SET status = 'in_progress', assigned_agent = ?, updated_at = ?
            WHERE id = ?
              AND status IN ('todo', 'changes_requested', 'on_hold')
              AND (
                    assigned_agent IS NULL
                    OR assigned_agent = ''
                    OR assigned_agent = ?
                    OR (status = 'on_hold' AND ? = source_agent)
              )
            """,
            (agent_clean, now, task_id, agent_clean, agent_clean),
        )
        if cur.rowcount != 1:
            raise ValueError(
                f"Task {task_id} cannot be claimed by '{agent_clean}' "
                f"(status='{existing['status']}', assigned_agent='{existing['assigned_agent']}')"
            )

        if existing["status"] == "changes_requested":
            default_note = f"Picked up review feedback for {existing['task_number']} and moved to in_progress."
        elif existing["status"] == "on_hold" and agent_clean == existing["source_agent"] and existing["assigned_agent"] != agent_clean:
            default_note = f"Supervisor took over on_hold task {existing['task_number']} (locked from {existing['assigned_agent']})."
        elif existing["status"] == "on_hold":
            default_note = f"Resumed task {existing['task_number']} from checkpoint and moved to in_progress."
        else:
            default_note = f"Picked up task {existing['task_number']} and moved to in_progress."
        body = note.strip() if note and note.strip() else default_note
        msg_cur = conn.execute(
            """
            INSERT INTO messages (task_id, from_agent, to_agent, kind, body, created_at)
            VALUES (?, ?, ?, 'status', ?, ?)
            """,
            (task_id, agent_clean, existing["source_agent"], body, now),
        )
        task = _task_with_milestone(conn, task_id)
        msg = _row_to_dict(
            conn.execute("SELECT * FROM messages WHERE id = ?", (msg_cur.lastrowid,)).fetchone()
        )
        assert task is not None
        return task, msg


def submit_for_review(task_id: int, agent: str, summary: str) -> tuple[dict[str, Any], dict[str, Any]]:
    now = utc_now()
    agent_clean = agent.strip()
    with get_conn() as conn:
        existing = _task_with_milestone(conn, task_id)
        if not existing:
            raise LookupError(f"Task {task_id} not found")
        if existing["status"] == "done":
            raise PermissionError(f"Task {task_id} is already approved and done.")

        assigned = existing["assigned_agent"] or agent_clean
        conn.execute(
            "UPDATE tasks SET status = 'in_review', assigned_agent = ?, updated_at = ? WHERE id = ?",
            (assigned, now, task_id),
        )
        msg_cur = conn.execute(
            """
            INSERT INTO messages (task_id, from_agent, to_agent, kind, body, created_at)
            VALUES (?, ?, ?, 'review_request', ?, ?)
            """,
            (task_id, agent_clean, existing["source_agent"], summary.strip(), now),
        )
        task = _task_with_milestone(conn, task_id)
        msg = _row_to_dict(
            conn.execute("SELECT * FROM messages WHERE id = ?", (msg_cur.lastrowid,)).fetchone()
        )
        assert task is not None
        return task, msg


def request_changes(task_id: int, agent: str, feedback: str) -> tuple[dict[str, Any], dict[str, Any]]:
    now = utc_now()
    agent_clean = agent.strip()
    with get_conn() as conn:
        existing = _task_with_milestone(conn, task_id)
        if not existing:
            raise LookupError(f"Task {task_id} not found")
        if not _is_reviewer(existing, agent_clean):
            raise PermissionError(
                f"Only source agent '{existing['source_agent']}' (or 'human') can request changes."
            )
        limit = _get_max_review_rounds_conn(conn)
        used = _count_review_rounds(conn, task_id)
        if agent_clean != "human" and used >= limit:
            raise _escalate_review_limit(conn, existing, used, limit)

        to_agent = existing["assigned_agent"] or "any"
        conn.execute(
            "UPDATE tasks SET status = 'changes_requested', updated_at = ? WHERE id = ?",
            (now, task_id),
        )
        msg_cur = conn.execute(
            """
            INSERT INTO messages (task_id, from_agent, to_agent, kind, body, created_at)
            VALUES (?, ?, ?, 'review_feedback', ?, ?)
            """,
            (task_id, agent_clean, to_agent, feedback.strip(), now),
        )
        task = _task_with_milestone(conn, task_id)
        msg = _row_to_dict(
            conn.execute("SELECT * FROM messages WHERE id = ?", (msg_cur.lastrowid,)).fetchone()
        )
        assert task is not None
        return task, msg


def approve_task(
    task_id: int,
    agent: str,
    summary: str,
    capability_tags: str | list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None, bool]:
    now = utc_now()
    agent_clean = agent.strip()
    with get_conn() as conn:
        existing = _task_with_milestone(conn, task_id)
        if not existing:
            raise LookupError(f"Task {task_id} not found")
        if not _is_reviewer(existing, agent_clean):
            raise PermissionError(
                f"Workers cannot mark tasks done directly. Call submit_for_review so '{existing['source_agent']}' can review and approve."
            )
        merged_tags = _parse_tags(existing.get("capability_tags"))
        for tag in _parse_tags(capability_tags):
            if tag not in merged_tags:
                merged_tags.append(tag)
        tags_str = ",".join(merged_tags)

        to_agent = existing["assigned_agent"] or existing["source_agent"]
        conn.execute(
            "UPDATE tasks SET status = 'done', capability_tags = ?, updated_at = ? WHERE id = ?",
            (tags_str, now, task_id),
        )
        msg_cur = conn.execute(
            """
            INSERT INTO messages (task_id, from_agent, to_agent, kind, body, created_at)
            VALUES (?, ?, ?, 'result', ?, ?)
            """,
            (task_id, agent_clean, to_agent, summary.strip(), now),
        )
        task = _task_with_milestone(conn, task_id)
        msg = _row_to_dict(
            conn.execute("SELECT * FROM messages WHERE id = ?", (msg_cur.lastrowid,)).fetchone()
        )
        next_backlog = _next_backlog_summary(conn, existing["milestone_id"])
        paused = _get_bool_setting(conn, "board_paused", False)
        assert task is not None
        return task, msg, next_backlog, paused


def resume_task(
    task_id: int,
    *,
    agent: str,
    assigned_agent: str | None = None,
    note: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    """Move an on_hold (or paused) task back to todo and notify the target worker (or reassign)."""
    now = utc_now()
    clean_agent = agent.strip()
    with get_conn() as conn:
        existing = _task_with_milestone(conn, task_id)
        if not existing:
            raise LookupError(f"Task {task_id} not found")
        if existing["status"] in ("done", "failed"):
            raise ValueError(f"Task {task_id} is already '{existing['status']}'.")
        target = (
            assigned_agent.strip()
            if assigned_agent and assigned_agent.strip()
            else existing["assigned_agent"]
        )
        reassigned = bool(target and target != existing["assigned_agent"])
        conn.execute(
            "UPDATE tasks SET status = 'todo', assigned_agent = ?, updated_at = ? WHERE id = ?",
            (target, now, task_id),
        )
        updated_agent: dict[str, Any] | None = None
        if target and (clean_agent == "human" or not reassigned):
            a_row = conn.execute("SELECT * FROM agents WHERE name = ?", (target,)).fetchone()
            if a_row and (a_row["quota_status"] == "exhausted" or a_row["unavailable_until"]):
                conn.execute(
                    "UPDATE agents SET quota_status = 'ok', unavailable_until = NULL, quota_note = '' WHERE name = ?",
                    (target,),
                )
                version = _current_rules_version(conn)
                updated_agent = _enrich_agent(
                    conn.execute("SELECT * FROM agents WHERE name = ?", (target,)).fetchone(),
                    version,
                )

        default_msg = (
            f"Reassigned {existing['task_number']} from {existing['assigned_agent']} to {target}. Please resume from saved checkpoint."
            if reassigned
            else f"Resume {existing['task_number']} from saved checkpoint."
        )
        body = note.strip() if note and note.strip() else default_msg
        msg_cur = conn.execute(
            """
            INSERT INTO messages (task_id, from_agent, to_agent, kind, body, created_at)
            VALUES (?, ?, ?, 'delegate', ?, ?)
            """,
            (task_id, clean_agent, target or "any", body, now),
        )
        task = _task_with_milestone(conn, task_id)
        msg = _row_to_dict(
            conn.execute("SELECT * FROM messages WHERE id = ?", (msg_cur.lastrowid,)).fetchone()
        )
        assert task is not None
        return task, msg, updated_agent


def report_quota_exhausted(
    task_id: int,
    *,
    agent: str,
    summary: str,
    reason: str = "quota_exhausted",
    unavailable_until: str | None = None,
    quota_note: str = "",
    files_modified: list[str] | str | None = None,
    diff_stat: str = "",
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any], list[dict[str, Any]]]:
    """Checkpoint task on_hold, mark worker exhausted, and post board -> supervisor alert."""
    now = utc_now()
    clean_agent = agent.strip()
    if isinstance(files_modified, str):
        files_list = [f.strip() for f in files_modified.split(",") if f.strip()]
    elif isinstance(files_modified, list):
        files_list = [str(f).strip() for f in files_modified if str(f).strip()]
    else:
        files_list = []

    checkpoint = {
        "summary": summary.strip(),
        "files_modified": files_list[:100],
        "diff_stat": diff_stat.strip()[:4000],
        "reason": reason.strip(),
        "unavailable_until": unavailable_until,
        "updated_by": clean_agent,
        "updated_at": now,
    }

    with get_conn() as conn:
        existing = _task_with_milestone(conn, task_id)
        if not existing:
            raise LookupError(f"Task {task_id} not found")

        if existing["status"] not in ("done", "failed"):
            conn.execute(
                "UPDATE tasks SET checkpoint_json = ?, status = 'on_hold', updated_at = ? WHERE id = ?",
                (json.dumps(checkpoint), now, task_id),
            )
        else:
            conn.execute(
                "UPDATE tasks SET checkpoint_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(checkpoint), now, task_id),
            )

        existing_agent = conn.execute("SELECT * FROM agents WHERE name = ?", (clean_agent,)).fetchone()
        already_exhausted = bool(existing_agent and existing_agent["quota_status"] == "exhausted")

        conn.execute(
            """
            UPDATE agents
            SET quota_status = 'exhausted',
                unavailable_until = ?,
                quota_note = ?,
                last_seen_at = ?
            WHERE name = ?
            """,
            (unavailable_until, (quota_note or reason).strip()[:600], now, clean_agent),
        )
        version = _current_rules_version(conn)
        agent_row = conn.execute("SELECT * FROM agents WHERE name = ?", (clean_agent,)).fetchone()
        agent_dict = _enrich_agent(agent_row, version) if agent_row else {"name": clean_agent, "quota_status": "exhausted"}
        avail = _available_workers_conn(conn, exclude=clean_agent)

        msg: dict[str, Any] | None = None
        if not already_exhausted:
            avail_txt = (
                ", ".join(f"{w['name']} ({w['tier'] or 'unset'}, {w['quota_status']})" for w in avail)
                if avail
                else "none"
            )
            until_txt = f" Retry/reset at {unavailable_until}." if unavailable_until else ""
            note_txt = f" Detail: {quota_note.strip()[:600]}." if quota_note.strip() else ""
            wt_txt = ""
            if existing.get("worktree_path") or existing.get("worktree_branch"):
                wt_txt = (
                    f" Worktree: {existing.get('worktree_path') or '(none)'} "
                    f"(branch: {existing.get('worktree_branch') or '(none)'})."
                )
            body = (
                f"Worker '{clean_agent}' hit quota exhaustion on {existing['task_number']} (task placed on_hold)."
                f"{until_txt}{note_txt}{wt_txt} Available backup workers: {avail_txt}. "
                f"Reassign if a backup is free, wait for cooldown if short, claim ownership to finish in that worktree if near-complete, or leave parked on_hold."
            )
            msg_cur = conn.execute(
                """
                INSERT INTO messages (task_id, from_agent, to_agent, kind, body, created_at)
                VALUES (?, 'board', ?, 'status', ?, ?)
                """,
                (task_id, existing["source_agent"], body, now),
            )
            msg = _row_to_dict(
                conn.execute("SELECT * FROM messages WHERE id = ?", (msg_cur.lastrowid,)).fetchone()
            )
        task = _task_with_milestone(conn, task_id)
        assert task is not None
        return task, msg, agent_dict, avail


def save_checkpoint(
    task_id: int,
    *,
    agent: str,
    summary: str,
    files_modified: list[str] | str | None = None,
    diff_stat: str = "",
    reason: str = "",
    set_on_hold: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Save a structured resume checkpoint (and optionally place the task on_hold)."""
    now = utc_now()
    clean_agent = agent.strip()
    if isinstance(files_modified, str):
        files_list = [f.strip() for f in files_modified.split(",") if f.strip()]
    elif isinstance(files_modified, list):
        files_list = [str(f).strip() for f in files_modified if str(f).strip()]
    else:
        files_list = []

    checkpoint = {
        "summary": summary.strip(),
        "files_modified": files_list[:100],
        "diff_stat": diff_stat.strip()[:4000],
        "reason": reason.strip(),
        "updated_by": clean_agent,
        "updated_at": now,
    }

    with get_conn() as conn:
        existing = _task_with_milestone(conn, task_id)
        if not existing:
            raise LookupError(f"Task {task_id} not found")

        new_status = existing["status"]
        if set_on_hold and existing["status"] not in ("done", "failed"):
            new_status = "on_hold"

        conn.execute(
            "UPDATE tasks SET checkpoint_json = ?, status = ?, updated_at = ? WHERE id = ?",
            (json.dumps(checkpoint), new_status, now, task_id),
        )

        msg_dict: dict[str, Any] | None = None
        if set_on_hold and existing["status"] not in ("done", "failed"):
            to_agent = existing["source_agent"] if clean_agent != existing["source_agent"] else (existing["assigned_agent"] or "human")
            files_note = (
                f" Modified files ({len(files_list)}): {', '.join(files_list[:8])}{'...' if len(files_list) > 8 else ''}."
                if files_list
                else ""
            )
            reason_note = f" Reason: {reason.strip()}." if reason.strip() else ""
            body = f"Task placed on_hold.{reason_note} {summary.strip()}{files_note}".strip()
            msg_cur = conn.execute(
                """
                INSERT INTO messages (task_id, from_agent, to_agent, kind, body, created_at)
                VALUES (?, ?, ?, 'status', ?, ?)
                """,
                (task_id, clean_agent, to_agent, body, now),
            )
            msg_dict = _row_to_dict(
                conn.execute("SELECT * FROM messages WHERE id = ?", (msg_cur.lastrowid,)).fetchone()
            )

        task = _task_with_milestone(conn, task_id)
        assert task is not None
        return task, msg_dict


def _parse_iso(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def get_metrics() -> dict[str, Any]:
    """Compute per-agent performance metrics directly from SQLite tasks & messages."""
    with get_conn() as conn:
        version = _current_rules_version(conn)
        agents_rows = conn.execute("SELECT * FROM agents ORDER BY name ASC").fetchall()
        agents_map = {
            r["name"]: _hydrate_agent(_row_to_dict(r), version) for r in agents_rows
        }

        tasks_rows = conn.execute("SELECT * FROM tasks ORDER BY id ASC").fetchall()
        msgs_rows = conn.execute("SELECT task_id, from_agent, kind, created_at FROM messages ORDER BY id ASC").fetchall()

        msgs_by_task: dict[int, list[sqlite3.Row]] = {}
        for m in msgs_rows:
            msgs_by_task.setdefault(int(m["task_id"]), []).append(m)

        buckets: dict[str, dict[str, Any]] = {}

        def _ensure_bucket(agent_name: str) -> dict[str, Any]:
            if agent_name not in buckets:
                info = agents_map.get(agent_name, {})
                buckets[agent_name] = {
                    "agent": agent_name,
                    "role": info.get("role", "worker"),
                    "model": info.get("model", ""),
                    "tier": info.get("tier", ""),
                    "capabilities": info.get("capabilities", []),
                    "notes": info.get("notes", ""),
                    "tasks_done": 0,
                    "tasks_failed": 0,
                    "tasks_active": 0,
                    "first_pass_count": 0,
                    "total_review_rounds": 0,
                    "durations_min": [],
                    "capability_breakdown": {},
                    "tag_stats": {},
                    "recent_completed": [],
                }
            return buckets[agent_name]

        for name, info in agents_map.items():
            if info.get("role") == "worker":
                _ensure_bucket(name)

        for t in tasks_rows:
            worker = t["assigned_agent"]
            if not worker:
                continue
            b = _ensure_bucket(worker)
            status = t["status"]
            t_msgs = msgs_by_task.get(int(t["id"]), [])
            rev_rounds = sum(1 for m in t_msgs if m["kind"] == "review_feedback")
            tags = _parse_tags(t["capability_tags"])

            if status == "done":
                b["tasks_done"] += 1
                b["total_review_rounds"] += rev_rounds
                if rev_rounds == 0:
                    b["first_pass_count"] += 1

                # Duration: from worker's first non-delegate action (ignoring supervisor reminders) to final result
                start_ts = next(
                    (
                        m["created_at"]
                        for m in t_msgs
                        if m["kind"] in ("status", "question", "review_request", "error")
                        and m["from_agent"] != t["source_agent"]
                    ),
                    next(
                        (m["created_at"] for m in t_msgs if m["kind"] in ("status", "question", "review_request")),
                        t["created_at"],
                    ),
                )
                end_ts = next(
                    (m["created_at"] for m in reversed(t_msgs) if m["kind"] == "result"),
                    t["updated_at"],
                )
                t0, t1 = _parse_iso(start_ts), _parse_iso(end_ts)
                dur_min = round((t1 - t0) / 60.0, 1) if (t0 is not None and t1 is not None and t1 >= t0) else None
                if dur_min is not None:
                    b["durations_min"].append(dur_min)

                for tag in tags:
                    b["capability_breakdown"][tag] = b["capability_breakdown"].get(tag, 0) + 1
                    ts = b["tag_stats"].setdefault(
                        tag,
                        {"done": 0, "first_pass": 0, "review_rounds": 0, "durations": []},
                    )
                    ts["done"] += 1
                    ts["review_rounds"] += rev_rounds
                    if rev_rounds == 0:
                        ts["first_pass"] += 1
                    if dur_min is not None:
                        ts["durations"].append(dur_min)

                b["recent_completed"].append(
                    {
                        "task_number": t["task_number"],
                        "title": t["title"],
                        "tags": tags,
                        "review_rounds": rev_rounds,
                        "duration_min": dur_min,
                        "completed_at": end_ts,
                    }
                )
            elif status == "failed":
                b["tasks_failed"] += 1
            elif status in ("todo", "in_progress", "needs_info", "on_hold", "in_review", "changes_requested"):
                b["tasks_active"] += 1

        results = []
        for b in buckets.values():
            done = b["tasks_done"]
            durations = b.pop("durations_min")
            first_pass = b.pop("first_pass_count")
            raw_tag_stats = b.pop("tag_stats")
            by_tag: dict[str, dict[str, Any]] = {}
            for tag, ts in sorted(raw_tag_stats.items()):
                tdone = ts["done"]
                by_tag[tag] = {
                    "done": tdone,
                    "first_pass_rate": round((ts["first_pass"] / tdone) * 100.0, 1) if tdone else None,
                    "avg_review_rounds": round(ts["review_rounds"] / tdone, 2) if tdone else 0.0,
                    "avg_duration_min": (
                        round(sum(ts["durations"]) / len(ts["durations"]), 1)
                        if ts["durations"]
                        else None
                    ),
                }
            b["by_tag"] = by_tag
            b["recent_completed"] = sorted(
                b["recent_completed"],
                key=lambda x: x.get("completed_at") or "",
                reverse=True,
            )[:5]
            b["avg_review_rounds"] = round(b["total_review_rounds"] / done, 2) if done else 0.0
            b["first_pass_rate"] = round((first_pass / done) * 100.0, 1) if done else None
            b["avg_duration_min"] = round(sum(durations) / len(durations), 1) if durations else None
            results.append(b)

        results.sort(key=lambda x: (-x["tasks_done"], x["agent"]))
        return {"agents": results}


def update_task_status(
    task_id: int,
    *,
    agent: str,
    status: str,
    summary: str | None = None,
    kind: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if status not in VALID_STATUSES:
        raise ValueError(f"Invalid status: {status}")
    now = utc_now()
    agent_clean = agent.strip()

    with get_conn() as conn:
        existing = _task_with_milestone(conn, task_id)
        if not existing:
            raise LookupError(f"Task {task_id} not found")

        if status == "done" and not _is_reviewer(existing, agent_clean):
            raise PermissionError(
                f"Workers cannot mark tasks done directly. Call submit_for_review so '{existing['source_agent']}' can review and approve."
            )

        assigned = existing["assigned_agent"]
        if not assigned and agent_clean != existing["source_agent"]:
            assigned = agent_clean

        conn.execute(
            "UPDATE tasks SET status = ?, assigned_agent = ?, updated_at = ? WHERE id = ?",
            (status, assigned, now, task_id),
        )

        if kind and kind in VALID_KINDS:
            msg_kind = kind
        elif status == "done":
            msg_kind = "result"
        elif status == "in_review":
            msg_kind = "review_request"
        elif status == "changes_requested":
            msg_kind = "review_feedback"
        elif status == "failed":
            msg_kind = "error"
        else:
            msg_kind = "status"

        if agent_clean == existing["source_agent"] and existing["assigned_agent"]:
            to_agent = existing["assigned_agent"]
        else:
            to_agent = existing["source_agent"]

        body = (
            summary.strip()
            if summary and summary.strip()
            else f"Status changed from {existing['status']} to {status}."
        )
        msg_cur = conn.execute(
            """
            INSERT INTO messages (task_id, from_agent, to_agent, kind, body, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (task_id, agent_clean, to_agent, msg_kind, body, now),
        )
        task = _task_with_milestone(conn, task_id)
        msg = _row_to_dict(
            conn.execute("SELECT * FROM messages WHERE id = ?", (msg_cur.lastrowid,)).fetchone()
        )
        assert task is not None
        return task, msg


def add_message(
    task_id: int,
    *,
    from_agent: str,
    to_agent: str,
    kind: str,
    body: str,
    status_override: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    if kind not in VALID_KINDS:
        raise ValueError(f"Invalid kind: {kind}")
    if status_override and status_override not in VALID_STATUSES:
        raise ValueError(f"Invalid status: {status_override}")

    now = utc_now()
    clean_from = from_agent.strip()
    with get_conn() as conn:
        existing = _task_with_milestone(conn, task_id)
        if not existing:
            raise LookupError(f"Task {task_id} not found")

        if status_override == "done" and not _is_reviewer(existing, clean_from):
            raise PermissionError(
                f"Workers cannot mark tasks done directly. Call submit_for_review so '{existing['source_agent']}' can review and approve."
            )

        if kind == "review_feedback" and clean_from != "human" and existing["status"] != "done":
            limit = _get_max_review_rounds_conn(conn)
            used = _count_review_rounds(conn, task_id)
            if used >= limit:
                raise _escalate_review_limit(conn, existing, used, limit)

        new_status = status_override
        if new_status is None:
            if kind == "question" and existing["status"] in ("in_progress", "changes_requested"):
                new_status = "needs_info"
            elif kind == "answer" and existing["status"] == "needs_info":
                new_status = "in_progress"
            elif kind == "review_request" and existing["status"] != "done":
                new_status = "in_review"
            elif kind == "review_feedback" and existing["status"] != "done":
                new_status = "changes_requested"

        status_changed = False
        if new_status and new_status != existing["status"]:
            conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                (new_status, now, task_id),
            )
            status_changed = True
        else:
            conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (now, task_id))

        msg_cur = conn.execute(
            """
            INSERT INTO messages (task_id, from_agent, to_agent, kind, body, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (task_id, clean_from, to_agent.strip(), kind, body.strip(), now),
        )
        task = _task_with_milestone(conn, task_id)
        msg = _row_to_dict(
            conn.execute("SELECT * FROM messages WHERE id = ?", (msg_cur.lastrowid,)).fetchone()
        )
        assert task is not None
        return task, msg, status_changed


def get_task_messages(task_id: int, since_id: int = 0) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    with get_conn() as conn:
        task = _task_with_milestone(conn, task_id)
        if not task:
            return None, []
        rows = conn.execute(
            "SELECT * FROM messages WHERE task_id = ? AND id > ? ORDER BY id ASC",
            (task_id, since_id),
        ).fetchall()
        return task, [_row_to_dict(r) for r in rows]


def get_inbox(
    agent: str,
    *,
    since_id: int = 0,
    task_id: int | None = None,
) -> tuple[list[dict[str, Any]], int]:
    params: list[Any] = [agent.strip(), since_id]
    task_filter = ""
    if task_id is not None:
        task_filter = "AND msg.task_id = ?"
        params.append(task_id)

    sql = f"""
        SELECT msg.*, t.task_number, t.title AS task_title, t.status AS task_status,
               t.source_agent, t.assigned_agent, m.number AS milestone_number, m.title AS milestone_title
        FROM messages msg
        JOIN tasks t ON t.id = msg.task_id
        JOIN milestones m ON m.id = t.milestone_id
        WHERE (msg.to_agent = ? OR msg.to_agent = 'any')
          AND msg.id > ?
          {task_filter}
        ORDER BY msg.id ASC
    """
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
        items = [_row_to_dict(r) for r in rows]
        last_id = items[-1]["id"] if items else since_id
        return items, last_id


def get_board() -> dict[str, Any]:
    with get_conn() as conn:
        milestones_rows = conn.execute(
            "SELECT * FROM milestones ORDER BY number ASC"
        ).fetchall()
        tasks_rows = conn.execute(
            "SELECT * FROM tasks ORDER BY task_number ASC, id ASC"
        ).fetchall()
        msgs_rows = conn.execute(
            "SELECT * FROM messages ORDER BY id ASC"
        ).fetchall()

        msgs_by_task: dict[int, list[dict[str, Any]]] = {}
        last_message_id = 0
        for m in msgs_rows:
            d = _row_to_dict(m)
            last_message_id = max(last_message_id, d["id"])
            msgs_by_task.setdefault(d["task_id"], []).append(d)

        limit = _get_max_review_rounds_conn(conn)
        review_counts_rows = conn.execute(
            "SELECT task_id, COUNT(*) AS c FROM messages WHERE kind = 'review_feedback' GROUP BY task_id"
        ).fetchall()
        review_counts = {int(r["task_id"]): int(r["c"]) for r in review_counts_rows}

        tasks_by_milestone: dict[int, list[dict[str, Any]]] = {}
        counts = {s: 0 for s in VALID_STATUSES}
        counts["total"] = 0
        for t in tasks_rows:
            d = _hydrate_task(_row_to_dict(t))
            d["messages"] = msgs_by_task.get(d["id"], [])
            d.update(_review_meta(review_counts.get(d["id"], 0), limit))
            tasks_by_milestone.setdefault(d["milestone_id"], []).append(d)
            counts[d["status"]] += 1
            counts["total"] += 1

        milestones = []
        for ms in milestones_rows:
            d = _hydrate_milestone(_row_to_dict(ms))
            ms_tasks = tasks_by_milestone.get(d["id"], [])
            ms_counts = {s: 0 for s in VALID_STATUSES}
            for t in ms_tasks:
                ms_counts[t["status"]] += 1
            ms_counts["total"] = len(ms_tasks)
            d["tasks"] = ms_tasks
            d["counts"] = ms_counts
            milestones.append(d)

        rules = _build_rules_payload(conn)
        agents = [
            _enrich_agent(r, rules["version"])
            for r in conn.execute("SELECT * FROM agents ORDER BY last_seen_at DESC").fetchall()
        ]
        settings = {
            "max_review_rounds": limit,
            "board_paused": _get_bool_setting(conn, "board_paused", False),
        }

        proposals = [
            _hydrate_proposal(_row_to_dict(r))
            for r in conn.execute("SELECT * FROM rule_proposals ORDER BY id DESC").fetchall()
        ]

        return {
            "milestones": milestones,
            "counts": counts,
            "last_message_id": last_message_id,
            "rules": rules,
            "rules_version": rules["version"],
            "rule_proposals": proposals,
            "settings": settings,
            "agents": agents,
        }


def reset_board() -> None:
    """Clear milestones, tasks, and messages while preserving customized protocol rules."""
    with get_conn() as conn:
        conn.executescript(
            """
            DELETE FROM messages;
            DELETE FROM tasks;
            DELETE FROM milestones;
            DELETE FROM sqlite_sequence WHERE name IN ('messages', 'tasks', 'milestones');
            """
        )
