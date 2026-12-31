from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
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
DEFAULT_RULES_DIR = Path(__file__).resolve().parent / "default_rules"


def _load_default_rules() -> dict[str, str]:
    loaded: dict[str, str] = {}
    for scope in VALID_RULE_SCOPES:
        path = DEFAULT_RULES_DIR / f"{scope}.md"
        loaded[scope] = path.read_text(encoding="utf-8").strip()
    return loaded


DEFAULT_RULES: dict[str, str] = _load_default_rules()

_STATUS_SQL = "('backlog','todo','in_progress','needs_info','on_hold','in_review','changes_requested','done','failed')"
_KIND_SQL = "('delegate','status','question','answer','review_request','review_feedback','result','error')"


class ResourceBusyError(Exception):
    """Raised when a required resource lease or port pool is exhausted."""

    def __init__(self, resource_name: str, holders: list[dict[str, Any]], detail: str) -> None:
        self.resource_name = resource_name
        self.holders = holders
        self.detail = detail
        super().__init__(detail)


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
    if "required_resources" not in task_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN required_resources TEXT NOT NULL DEFAULT '';")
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
    if "display_name" not in agent_cols:
        conn.execute("ALTER TABLE agents ADD COLUMN display_name TEXT NOT NULL DEFAULT '';")

    dm_cols = {r["name"] for r in conn.execute("PRAGMA table_info(direct_messages)").fetchall()}
    if dm_cols and "reply_to_id" not in dm_cols:
        conn.execute("ALTER TABLE direct_messages ADD COLUMN reply_to_id INTEGER REFERENCES direct_messages(id) ON DELETE SET NULL;")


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
                required_resources TEXT NOT NULL DEFAULT '',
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
                display_name TEXT NOT NULL DEFAULT '',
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

            CREATE TABLE IF NOT EXISTS direct_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                from_agent TEXT NOT NULL,
                to_agent TEXT NOT NULL,
                body TEXT NOT NULL,
                reply_to_id INTEGER REFERENCES direct_messages(id) ON DELETE SET NULL,
                created_at TEXT NOT NULL,
                read_at TEXT
            );

            CREATE TABLE IF NOT EXISTS message_threads (
                thread_key TEXT PRIMARY KEY,
                status TEXT NOT NULL CHECK(status IN ('open','closed')) DEFAULT 'open',
                closed_by TEXT,
                closed_at TEXT,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS runner_configs (
                agent_name TEXT PRIMARY KEY,
                role TEXT NOT NULL CHECK(role IN ('supervisor','worker')) DEFAULT 'worker',
                workspace TEXT NOT NULL DEFAULT '',
                cmd TEXT NOT NULL DEFAULT '',
                cmd_timeout INTEGER NOT NULL DEFAULT 600,
                rotate_every INTEGER NOT NULL DEFAULT 3,
                milestone INTEGER NOT NULL DEFAULT 0,
                copy_files TEXT NOT NULL DEFAULT '',
                no_worktrees INTEGER NOT NULL DEFAULT 0,
                auto_start INTEGER NOT NULL DEFAULT 0,
                model TEXT NOT NULL DEFAULT '',
                tier TEXT NOT NULL DEFAULT '',
                capabilities TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS resources (
                name TEXT PRIMARY KEY,
                kind TEXT NOT NULL CHECK(kind IN ('lease','port_pool')) DEFAULT 'lease',
                capacity INTEGER NOT NULL DEFAULT 1,
                ttl_seconds INTEGER NOT NULL DEFAULT 900,
                port_start INTEGER,
                port_end INTEGER,
                ports_per_lease INTEGER NOT NULL DEFAULT 2,
                env_var_names TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS resource_leases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                resource_name TEXT NOT NULL REFERENCES resources(name) ON DELETE CASCADE,
                holder_agent TEXT NOT NULL,
                task_id INTEGER REFERENCES tasks(id) ON DELETE CASCADE,
                ports_json TEXT NOT NULL DEFAULT '[]',
                env_json TEXT NOT NULL DEFAULT '{{}}',
                note TEXT NOT NULL DEFAULT '',
                acquired_at TEXT NOT NULL,
                heartbeat_at TEXT NOT NULL,
                expires_at TEXT
            );

            CREATE TABLE IF NOT EXISTS task_dependencies (
                task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                blocked_by_task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                PRIMARY KEY (task_id, blocked_by_task_id),
                CHECK (task_id != blocked_by_task_id)
            );

            CREATE INDEX IF NOT EXISTS idx_tasks_milestone ON tasks(milestone_id);
            CREATE INDEX IF NOT EXISTS idx_task_deps_blocker ON task_dependencies(blocked_by_task_id);
            CREATE INDEX IF NOT EXISTS idx_messages_task ON messages(task_id, id);
            CREATE INDEX IF NOT EXISTS idx_messages_to_agent ON messages(to_agent, id);
            CREATE INDEX IF NOT EXISTS idx_proposals_status ON rule_proposals(status, id);
            CREATE INDEX IF NOT EXISTS idx_direct_messages_to ON direct_messages(to_agent, read_at, id);
            CREATE INDEX IF NOT EXISTS idx_resource_leases_name ON resource_leases(resource_name, task_id, holder_agent);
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
            if sup_row and "Log a brief plan before slow work" not in sup_row["content"] and "Supervisor handoff / failback" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                conn.execute(
                    "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'supervisor'",
                    (DEFAULT_RULES["supervisor"], next_v, now),
                )
                if worker_row and 'note="Plan:' not in worker_row["content"] and 'model="<your-model-id>"' in worker_row["content"]:
                    conn.execute(
                        "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'worker'",
                        (DEFAULT_RULES["worker"], next_v, now),
                    )
            elif sup_row and "Supervisor handoff / failback" not in sup_row["content"] and "max_consult_rounds" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                conn.execute(
                    "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'supervisor'",
                    (DEFAULT_RULES["supervisor"], next_v, now),
                )
            elif sup_row and "max_consult_rounds" not in sup_row["content"] and "High-model collaboration" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                conn.execute(
                    "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'supervisor'",
                    (DEFAULT_RULES["supervisor"], next_v, now),
                )
            elif sup_row and "High-model collaboration" not in sup_row["content"] and "Solo-fix & context hygiene rule" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                conn.execute(
                    "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'supervisor'",
                    (DEFAULT_RULES["supervisor"], next_v, now),
                )
            elif sup_row and "Solo-fix & context hygiene rule" not in sup_row["content"] and "supersedes/resolves" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                conn.execute(
                    "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'supervisor'",
                    (DEFAULT_RULES["supervisor"], next_v, now),
                )
            elif sup_row and "supersedes/resolves" not in sup_row["content"] and "send_direct_message" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                for scope_key in ("shared", "supervisor"):
                    conn.execute(
                        "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = ?",
                        (DEFAULT_RULES[scope_key], next_v, now, scope_key),
                    )
            elif sup_row and "send_direct_message" not in sup_row["content"] and "blocked_by" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                for scope_key in ("shared", "supervisor"):
                    conn.execute(
                        "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = ?",
                        (DEFAULT_RULES[scope_key], next_v, now, scope_key),
                    )
            elif sup_row and "blocked_by" not in sup_row["content"] and "close_thread" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                conn.execute(
                    "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'supervisor'",
                    (DEFAULT_RULES["supervisor"], next_v, now),
                )
            elif sup_row and "close_thread" not in sup_row["content"] and "required_resources" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                for scope_key in ("shared", "supervisor"):
                    conn.execute(
                        "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = ?",
                        (DEFAULT_RULES[scope_key], next_v, now, scope_key),
                    )
            elif sup_row and "required_resources" not in sup_row["content"] and "register_agent` or `wait_for_updates" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                for scope_key in ("shared", "supervisor", "worker"):
                    conn.execute(
                        "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = ?",
                        (DEFAULT_RULES[scope_key], next_v, now, scope_key),
                    )
            elif sup_row and "register_agent` or `wait_for_updates" not in sup_row["content"] and "[docs_synced]" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                conn.execute(
                    "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'supervisor'",
                    (DEFAULT_RULES["supervisor"], next_v, now),
                )
                if worker_row and "direct_messages" not in worker_row["content"]:
                    conn.execute(
                        "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'worker'",
                        (DEFAULT_RULES["worker"], next_v, now),
                    )
            elif sup_row and "[docs_synced]" not in sup_row["content"] and "status` ack message" in sup_row["content"]:
                next_v = max(r["version"] for r in existing_rules) + 1
                conn.execute(
                    "UPDATE protocol_rules SET content = ?, version = ?, updated_at = ? WHERE scope = 'supervisor'",
                    (DEFAULT_RULES["supervisor"], next_v, now),
                )
            elif sup_row and "status` ack message" not in sup_row["content"] and "Do NOT force-assign" in sup_row["content"]:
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
    d["required_resources"] = _parse_tags(d.get("required_resources"))
    return d


def _hydrate_agent(d: dict[str, Any], current_version: int) -> dict[str, Any]:
    d["display_name"] = (d.get("display_name") or "").strip()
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
    cooldown_elapsed = bool(status == "exhausted" and until_ts is not None and not cooldown_active)
    # Never auto-flip exhausted -> ok merely because unavailable_until elapsed;
    # require explicit verification (PONG probe, clean rc=0 turn, or human Resume).
    d["quota_status"] = status
    d["cooldown_elapsed"] = cooldown_elapsed
    d["paused"] = bool(d.get("paused", 0))
    d["paused_note"] = d.get("paused_note") or ""
    d["is_available"] = status != "exhausted" and not d["paused"]
    return d


def _parse_task_ids(raw: str | list[int | str] | None) -> list[int]:
    if raw is None:
        return []
    items = raw if isinstance(raw, list) else str(raw).split(",")
    out: list[int] = []
    seen: set[int] = set()
    for x in items:
        s = str(x).strip()
        if not s:
            continue
        val = int(s)
        if val <= 0:
            raise ValueError(f"Invalid task ID in blocked_by: {x}")
        if val not in seen:
            seen.add(val)
            out.append(val)
    return out


def _would_create_cycle_conn(conn: sqlite3.Connection, task_id: int, new_blockers: list[int]) -> bool:
    if task_id in new_blockers:
        return True
    stack = list(new_blockers)
    visited: set[int] = set()
    while stack:
        curr = stack.pop()
        if curr == task_id:
            return True
        if curr in visited:
            continue
        visited.add(curr)
        rows = conn.execute(
            "SELECT blocked_by_task_id FROM task_dependencies WHERE task_id = ?",
            (curr,),
        ).fetchall()
        for r in rows:
            stack.append(int(r["blocked_by_task_id"]))
    return False


def _set_task_dependencies_conn(conn: sqlite3.Connection, task_id: int, blocker_ids: list[int]) -> None:
    if blocker_ids:
        placeholders = ",".join("?" for _ in blocker_ids)
        found = {
            int(r["id"])
            for r in conn.execute(
                f"SELECT id FROM tasks WHERE id IN ({placeholders})", tuple(blocker_ids)
            ).fetchall()
        }
        missing = [bid for bid in blocker_ids if bid not in found]
        if missing:
            raise ValueError(f"blocked_by task ID(s) not found: {missing}")
        if _would_create_cycle_conn(conn, task_id, blocker_ids):
            raise ValueError(f"Dependency cycle detected when setting blocked_by={blocker_ids} on task {task_id}.")
    conn.execute("DELETE FROM task_dependencies WHERE task_id = ?", (task_id,))
    for bid in blocker_ids:
        conn.execute(
            "INSERT INTO task_dependencies (task_id, blocked_by_task_id) VALUES (?, ?)",
            (task_id, bid),
        )


def _attach_dependencies_conn(conn: sqlite3.Connection, tasks: list[dict[str, Any]]) -> None:
    if not tasks:
        return
    ids = [int(t["id"]) for t in tasks]
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""
        SELECT d.task_id, d.blocked_by_task_id, b.task_number, b.status
        FROM task_dependencies d
        JOIN tasks b ON b.id = d.blocked_by_task_id
        WHERE d.task_id IN ({placeholders})
        ORDER BY d.blocked_by_task_id ASC
        """,
        tuple(ids),
    ).fetchall()
    by_task: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        by_task.setdefault(int(r["task_id"]), []).append(_row_to_dict(r))

    down_rows = conn.execute(
        f"""
        SELECT d.blocked_by_task_id, d.task_id, t.task_number
        FROM task_dependencies d
        JOIN tasks t ON t.id = d.task_id
        WHERE d.blocked_by_task_id IN ({placeholders})
        ORDER BY d.task_id ASC
        """,
        tuple(ids),
    ).fetchall()
    down_by_task: dict[int, list[dict[str, Any]]] = {}
    for r in down_rows:
        down_by_task.setdefault(int(r["blocked_by_task_id"]), []).append(_row_to_dict(r))

    for t in tasks:
        deps = by_task.get(int(t["id"]), [])
        downs = down_by_task.get(int(t["id"]), [])
        t["blocked_by"] = [int(d["blocked_by_task_id"]) for d in deps]
        t["blocked_by_numbers"] = [d["task_number"] for d in deps]
        t["blocks"] = [int(d["task_id"]) for d in downs]
        t["blocks_numbers"] = [d["task_number"] for d in downs]
        unmet = [
            {"id": int(d["blocked_by_task_id"]), "task_number": d["task_number"], "status": d["status"]}
            for d in deps
            if d["status"] != "done"
        ]
        t["unmet_blockers"] = unmet
        t["is_blocked"] = len(unmet) > 0
        t["is_ready"] = t.get("status") == "backlog" and len(unmet) == 0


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
    _attach_dependencies_conn(conn, [d])
    return d


def _get_runner_shutdown_mode_conn(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "SELECT value FROM settings WHERE key = 'runner_shutdown_mode'"
    ).fetchone()
    val = (row["value"] or "").strip().lower() if row else ""
    return val if val in ("graceful", "detached") else "graceful"


def _get_runner_shutdown_timeout_conn(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT value FROM settings WHERE key = 'runner_shutdown_timeout_sec'"
    ).fetchone()
    if row and row["value"]:
        try:
            n = int(row["value"])
            if 5 <= n <= 300:
                return n
        except ValueError:
            pass
    return 30


def _get_max_consult_rounds_conn(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT value FROM settings WHERE key = 'max_consult_rounds'"
    ).fetchone()
    if row and row["value"]:
        try:
            n = int(row["value"])
            if 1 <= n <= 10:
                return n
        except ValueError:
            pass
    return 3


def get_settings() -> dict[str, Any]:
    with get_conn() as conn:
        return {
            "max_review_rounds": _get_max_review_rounds_conn(conn),
            "board_paused": _get_bool_setting(conn, "board_paused", False),
            "auto_activate_unblocked": _get_bool_setting(conn, "auto_activate_unblocked", False),
            "cross_model_consult_enabled": _get_bool_setting(conn, "cross_model_consult_enabled", True),
            "max_consult_rounds": _get_max_consult_rounds_conn(conn),
            "runner_shutdown_mode": _get_runner_shutdown_mode_conn(conn),
            "runner_shutdown_timeout_sec": _get_runner_shutdown_timeout_conn(conn),
        }


def is_board_paused() -> bool:
    with get_conn() as conn:
        return _get_bool_setting(conn, "board_paused", False)


def update_settings(
    *,
    max_review_rounds: int | None = None,
    board_paused: bool | None = None,
    auto_activate_unblocked: bool | None = None,
    cross_model_consult_enabled: bool | None = None,
    max_consult_rounds: int | None = None,
    runner_shutdown_mode: str | None = None,
    runner_shutdown_timeout_sec: int | None = None,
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
        if auto_activate_unblocked is not None:
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES ('auto_activate_unblocked', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                ("1" if auto_activate_unblocked else "0", now),
            )
        if cross_model_consult_enabled is not None:
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES ('cross_model_consult_enabled', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                ("1" if cross_model_consult_enabled else "0", now),
            )
        if max_consult_rounds is not None:
            if max_consult_rounds < 1 or max_consult_rounds > 10:
                raise ValueError("max_consult_rounds must be between 1 and 10.")
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES ('max_consult_rounds', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (str(int(max_consult_rounds)), now),
            )
        if runner_shutdown_mode is not None:
            mode = runner_shutdown_mode.strip().lower()
            if mode not in ("graceful", "detached"):
                raise ValueError("runner_shutdown_mode must be 'graceful' or 'detached'.")
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES ('runner_shutdown_mode', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (mode, now),
            )
        if runner_shutdown_timeout_sec is not None:
            if runner_shutdown_timeout_sec < 5 or runner_shutdown_timeout_sec > 300:
                raise ValueError("runner_shutdown_timeout_sec must be between 5 and 300.")
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES ('runner_shutdown_timeout_sec', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (str(int(runner_shutdown_timeout_sec)), now),
            )
        return {
            "max_review_rounds": _get_max_review_rounds_conn(conn),
            "board_paused": _get_bool_setting(conn, "board_paused", False),
            "auto_activate_unblocked": _get_bool_setting(conn, "auto_activate_unblocked", False),
            "cross_model_consult_enabled": _get_bool_setting(conn, "cross_model_consult_enabled", True),
            "max_consult_rounds": _get_max_consult_rounds_conn(conn),
            "runner_shutdown_mode": _get_runner_shutdown_mode_conn(conn),
            "runner_shutdown_timeout_sec": _get_runner_shutdown_timeout_conn(conn),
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


def _agent_is_available_conn(conn: sqlite3.Connection, name: str) -> tuple[bool, str]:
    """Return (is_available, role) for an agent name inside an open connection."""
    clean = (name or "").strip()
    if not clean:
        return False, ""
    row = conn.execute(
        "SELECT role, paused, quota_status FROM agents WHERE name = ?",
        (clean,),
    ).fetchone()
    if not row:
        return False, ""
    role = (row["role"] or "").strip().lower()
    paused = bool(row["paused"])
    exhausted = (row["quota_status"] or "ok").strip().lower() == "exhausted"
    return (not paused and not exhausted), role


def _is_reviewer(task: dict[str, Any], agent: str, conn: sqlite3.Connection | None = None) -> bool:
    clean = agent.strip()
    if clean == task["source_agent"] or clean == "human":
        return True
    if conn is not None:
        caller_avail, caller_role = _agent_is_available_conn(conn, clean)
        if caller_avail and caller_role == "supervisor":
            src_avail, _ = _agent_is_available_conn(conn, task.get("source_agent", ""))
            if not src_avail:
                return True
    return False


def _resolve_active_reviewer(conn: sqlite3.Connection, source_agent: str, submitter: str) -> str:
    """Return source_agent if available; else an active supervisor; else 'human'."""
    src_avail, _ = _agent_is_available_conn(conn, source_agent)
    if src_avail:
        return source_agent
    sub_avail, sub_role = _agent_is_available_conn(conn, submitter)
    if sub_avail and sub_role == "supervisor":
        return submitter.strip()
    rows = conn.execute(
        "SELECT name FROM agents WHERE role = 'supervisor' AND paused = 0 AND quota_status != 'exhausted' ORDER BY name ASC"
    ).fetchall()
    if rows:
        return str(rows[0]["name"])
    return "human"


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
        default_text = DEFAULT_RULES.get(d["scope"], "").strip()
        d["is_overridden"] = (d.get("content") or "").strip() != default_text
        scopes[d["scope"]] = d
        if d["version"] >= max_version:
            max_version = d["version"]
            if d["updated_at"] > latest_updated:
                latest_updated = d["updated_at"]

    has_overrides = any(s.get("is_overridden") for s in scopes.values())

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
            "has_overrides": has_overrides,
        }

    return {
        "version": max_version,
        "updated_at": latest_updated,
        "has_overrides": has_overrides,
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
    display_name: str | None = None,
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

        existing_display = existing["display_name"] if "display_name" in existing.keys() else ""
        new_display = display_name.strip()[:60] if display_name is not None else (existing_display or "")
        new_model = model.strip() if model is not None else existing["model"]
        new_tier = clean_tier if clean_tier is not None else existing["tier"]
        new_caps = _join_tags(capabilities) if capabilities is not None else existing["capabilities"]
        new_notes = notes.strip() if notes is not None else existing["notes"]
        override_flag = 0 if reset_override else 1

        conn.execute(
            """
            UPDATE agents
            SET display_name = ?, model = ?, tier = ?, capabilities = ?, notes = ?, profile_overridden = ?
            WHERE name = ?
            """,
            (new_display, new_model, new_tier, new_caps, new_notes, override_flag, clean_name),
        )
        version = _current_rules_version(conn)
        updated = conn.execute("SELECT * FROM agents WHERE name = ?", (clean_name,)).fetchone()
        assert updated is not None
        return _enrich_agent(updated, version)


def get_agent_delete_impact(name: str) -> dict[str, Any]:
    clean_name = name.strip()
    with get_conn() as conn:
        _purge_expired_leases_conn(conn, utc_now())
        assigned_rows = conn.execute(
            """
            SELECT id, task_number, status
            FROM tasks
            WHERE assigned_agent = ? AND status NOT IN ('done', 'failed')
            ORDER BY id ASC
            """,
            (clean_name,),
        ).fetchall()
        source_rows = conn.execute(
            """
            SELECT id, task_number, status
            FROM tasks
            WHERE source_agent = ? AND status NOT IN ('done', 'failed')
            ORDER BY id ASC
            """,
            (clean_name,),
        ).fetchall()
        lease_rows = conn.execute(
            """
            SELECT resource_name, task_id
            FROM resource_leases
            WHERE holder_agent = ?
            ORDER BY id ASC
            """,
            (clean_name,),
        ).fetchall()
        rc_row = conn.execute(
            "SELECT agent_name FROM runner_configs WHERE agent_name = ?",
            (clean_name,),
        ).fetchone()
        assigned_open = [_row_to_dict(r) for r in assigned_rows]
        source_open = [_row_to_dict(r) for r in source_rows]
        active_statuses = {"in_progress", "in_review", "changes_requested", "needs_info", "on_hold"}
        assigned_active = [t for t in assigned_open if t["status"] in active_statuses]
        return {
            "agent": clean_name,
            "assigned_open_tasks": assigned_open,
            "assigned_active_tasks": assigned_active,
            "source_open_tasks": source_open,
            "active_leases": [_row_to_dict(r) for r in lease_rows],
            "has_runner_config": rc_row is not None,
        }


def delete_agent(name: str, *, remove_runner: bool = True) -> bool:
    clean_name = name.strip()
    with get_conn() as conn:
        if remove_runner:
            conn.execute("DELETE FROM runner_configs WHERE agent_name = ?", (clean_name,))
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
    required_resources: str | list[str] | None = None,
    blocked_by: str | list[int | str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None, bool]:
    if initial_status not in ("backlog", "todo"):
        raise ValueError("initial_status must be 'backlog' or 'todo'.")
    now = utc_now()
    assigned_clean = assigned_agent.strip() if assigned_agent and assigned_agent.strip() else None
    tags_str = _join_tags(capability_tags)
    res_str = _join_tags(required_resources)
    blocker_ids = _parse_task_ids(blocked_by)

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
                source_agent, assigned_agent, status, capability_tags, required_resources, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                res_str,
                now,
                now,
            ),
        )
        task_id = cur.lastrowid
        if blocker_ids:
            _set_task_dependencies_conn(conn, int(task_id), blocker_ids)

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
    required_resources: str | list[str] | None = None,
    blocked_by: str | list[int | str] | None = None,
) -> dict[str, Any]:
    """Update a backlog/todo task's details just-in-time before activating or claiming it."""
    now = utc_now()
    agent_clean = agent.strip()
    with get_conn() as conn:
        existing = _task_with_milestone(conn, task_id)
        if not existing:
            raise LookupError(f"Task {task_id} not found")
        if not _is_reviewer(existing, agent_clean, conn):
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
        new_res = (
            _join_tags(required_resources)
            if required_resources is not None
            else ",".join(existing.get("required_resources", []))
        )
        new_assigned = (
            (assigned_agent.strip() or None)
            if assigned_agent is not None
            else existing["assigned_agent"]
        )
        conn.execute(
            """
            UPDATE tasks
            SET title = ?, description = ?, capability_tags = ?, required_resources = ?, assigned_agent = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_title, new_desc, new_tags, new_res, new_assigned, now, task_id),
        )
        if blocked_by is not None:
            _set_task_dependencies_conn(conn, task_id, _parse_task_ids(blocked_by))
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
        if not _is_reviewer(existing, agent_clean, conn):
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
        _attach_dependencies_conn(conn, items)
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

        unmet = existing.get("unmet_blockers") or []
        if unmet:
            blockers_txt = ", ".join(f"{b['task_number']} ({b['status']})" for b in unmet)
            raise ValueError(
                f"Task {existing['task_number']} is blocked by unfinished dependency task(s): {blockers_txt}."
            )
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

        req_resources = _parse_tags(existing.get("required_resources"))
        if req_resources:
            _purge_expired_leases_conn(conn, now)
            for res_name in req_resources:
                _acquire_resource_conn(
                    conn,
                    name=res_name,
                    agent=agent_clean,
                    task_id=task_id,
                    note=f"task {existing['task_number']}",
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
        reviewer_target = _resolve_active_reviewer(conn, existing["source_agent"], agent_clean)
        conn.execute(
            "UPDATE tasks SET status = 'in_review', assigned_agent = ?, updated_at = ? WHERE id = ?",
            (assigned, now, task_id),
        )
        msg_cur = conn.execute(
            """
            INSERT INTO messages (task_id, from_agent, to_agent, kind, body, created_at)
            VALUES (?, ?, ?, 'review_request', ?, ?)
            """,
            (task_id, agent_clean, reviewer_target, summary.strip(), now),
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
        if not _is_reviewer(existing, agent_clean, conn):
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
        if not _is_reviewer(existing, agent_clean, conn):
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
        _release_task_leases_conn(conn, task_id)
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
        new_source = existing["source_agent"]
        if reassigned and target:
            tgt_avail, tgt_role = _agent_is_available_conn(conn, target)
            src_avail, _ = _agent_is_available_conn(conn, existing["source_agent"])
            if tgt_avail and tgt_role == "supervisor" and not src_avail:
                new_source = target
        conn.execute(
            "UPDATE tasks SET status = 'todo', assigned_agent = ?, source_agent = ?, updated_at = ? WHERE id = ?",
            (target, new_source, now, task_id),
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
            _release_task_leases_conn(conn, task_id)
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
        if set_on_hold:
            _release_task_leases_conn(conn, task_id)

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


def _compute_task_active_wait_min(
    t_msgs: list[sqlite3.Row],
    source_agent: str,
    created_at: str,
    updated_at: str,
) -> tuple[float | None, float | None, float | None]:
    """Split a completed task's timeline into (active_min, wait_min, wall_min).

    Counts intervals during active work/review/fixing as active_min, and gaps
    spent queued, awaiting human/supervisor answer, or on_hold as wait_min.
    Caps any single silent interval inside an active state at 60 min (remainder
    counted as wait_min) so overnight sleeps don't distort active averages.
    """
    start_ts = next(
        (
            m["created_at"]
            for m in t_msgs
            if m["kind"] in ("status", "question", "review_request", "error")
            and m["from_agent"] != source_agent
        ),
        next(
            (m["created_at"] for m in t_msgs if m["kind"] in ("status", "question", "review_request")),
            created_at,
        ),
    )
    end_ts = next(
        (m["created_at"] for m in reversed(t_msgs) if m["kind"] == "result"),
        updated_at,
    )
    t0, t1 = _parse_iso(start_ts), _parse_iso(end_ts)
    if t0 is None or t1 is None or t1 < t0:
        return None, None, None
    wall_sec = t1 - t0
    active_sec = 0.0
    wait_sec = 0.0
    cur_state = "active"
    prev_t = t0
    ACTIVE_CAP_SEC = 3600.0
    for m in t_msgs:
        mt = _parse_iso(m["created_at"])
        if mt is None or mt < t0:
            continue
        if mt > t1:
            break
        dt = max(0.0, mt - prev_t)
        if cur_state == "active":
            act_part = min(dt, ACTIVE_CAP_SEC)
            active_sec += act_part
            wait_sec += dt - act_part
        else:
            wait_sec += dt
        prev_t = mt
        kind = m["kind"]
        if kind == "question":
            cur_state = "wait"
        elif kind == "status" and "on_hold" in (m["body"] if "body" in m.keys() else ""):
            cur_state = "wait"
        elif kind in ("answer", "review_request", "review_feedback", "delegate", "status"):
            cur_state = "active"
    tail = max(0.0, t1 - prev_t)
    if cur_state == "active":
        act_part = min(tail, ACTIVE_CAP_SEC)
        active_sec += act_part
        wait_sec += tail - act_part
    else:
        wait_sec += tail
    return round(active_sec / 60.0, 1), round(wait_sec / 60.0, 1), round(wall_sec / 60.0, 1)


def _median(vals: list[float]) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        return round(s[mid], 1)
    return round((s[mid - 1] + s[mid]) / 2.0, 1)


def get_metrics() -> dict[str, Any]:
    """Compute per-agent performance metrics directly from SQLite tasks & messages."""
    with get_conn() as conn:
        version = _current_rules_version(conn)
        agents_rows = conn.execute("SELECT * FROM agents ORDER BY name ASC").fetchall()
        agents_map = {
            r["name"]: _hydrate_agent(_row_to_dict(r), version) for r in agents_rows
        }
        prop_rows = conn.execute("SELECT status FROM rule_proposals").fetchall()
        proposals_summary = {
            "total": len(prop_rows),
            "pending": sum(1 for r in prop_rows if r["status"] == "pending"),
            "approved": sum(1 for r in prop_rows if r["status"] == "approved"),
            "rejected": sum(1 for r in prop_rows if r["status"] == "rejected"),
        }

        tasks_rows = conn.execute("SELECT * FROM tasks ORDER BY id ASC").fetchall()
        msgs_rows = conn.execute("SELECT task_id, from_agent, kind, body, created_at FROM messages ORDER BY id ASC").fetchall()

        msgs_by_task: dict[int, list[sqlite3.Row]] = {}
        for m in msgs_rows:
            msgs_by_task.setdefault(int(m["task_id"]), []).append(m)

        buckets: dict[str, dict[str, Any]] = {}
        all_done = 0
        all_first_pass = 0
        all_rev_rounds = 0
        all_active_mins: list[float] = []
        tag_global: dict[str, dict[str, Any]] = {}

        def _ensure_bucket(agent_name: str) -> dict[str, Any]:
            if agent_name not in buckets:
                info = agents_map.get(agent_name, {})
                buckets[agent_name] = {
                    "agent": agent_name,
                    "display_name": info.get("display_name", ""),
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
                    "active_mins": [],
                    "wait_mins": [],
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
                all_done += 1
                all_rev_rounds += rev_rounds
                if rev_rounds == 0:
                    b["first_pass_count"] += 1
                    all_first_pass += 1

                end_ts = next(
                    (m["created_at"] for m in reversed(t_msgs) if m["kind"] == "result"),
                    t["updated_at"],
                )
                active_min, wait_min, dur_min = _compute_task_active_wait_min(
                    t_msgs, t["source_agent"], t["created_at"], t["updated_at"]
                )
                if dur_min is not None:
                    b["durations_min"].append(dur_min)
                if active_min is not None:
                    b["active_mins"].append(active_min)
                    all_active_mins.append(active_min)
                if wait_min is not None:
                    b["wait_mins"].append(wait_min)

                for tag in tags:
                    b["capability_breakdown"][tag] = b["capability_breakdown"].get(tag, 0) + 1
                    ts = b["tag_stats"].setdefault(
                        tag,
                        {"done": 0, "first_pass": 0, "review_rounds": 0, "durations": [], "active": []},
                    )
                    ts["done"] += 1
                    ts["review_rounds"] += rev_rounds
                    if rev_rounds == 0:
                        ts["first_pass"] += 1
                    if dur_min is not None:
                        ts["durations"].append(dur_min)
                    if active_min is not None:
                        ts["active"].append(active_min)

                    tg = tag_global.setdefault(
                        tag,
                        {"done": 0, "first_pass": 0, "review_rounds": 0, "active": [], "by_agent": {}},
                    )
                    tg["done"] += 1
                    tg["review_rounds"] += rev_rounds
                    if rev_rounds == 0:
                        tg["first_pass"] += 1
                    if active_min is not None:
                        tg["active"].append(active_min)
                    tga = tg["by_agent"].setdefault(
                        worker,
                        {"done": 0, "first_pass": 0, "review_rounds": 0, "active": []},
                    )
                    tga["done"] += 1
                    tga["review_rounds"] += rev_rounds
                    if rev_rounds == 0:
                        tga["first_pass"] += 1
                    if active_min is not None:
                        tga["active"].append(active_min)

                b["recent_completed"].append(
                    {
                        "task_number": t["task_number"],
                        "title": t["title"],
                        "tags": tags,
                        "review_rounds": rev_rounds,
                        "duration_min": dur_min,
                        "active_min": active_min,
                        "wait_min": wait_min,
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
            active_mins = b.pop("active_mins")
            wait_mins = b.pop("wait_mins")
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
                    "median_active_min": _median(ts["active"]),
                }
            b["by_tag"] = by_tag
            b["recent_completed"] = sorted(
                b["recent_completed"],
                key=lambda x: x.get("completed_at") or "",
                reverse=True,
            )[:6]
            b["avg_review_rounds"] = round(b["total_review_rounds"] / done, 2) if done else 0.0
            b["first_pass_rate"] = round((first_pass / done) * 100.0, 1) if done else None
            b["avg_duration_min"] = round(sum(durations) / len(durations), 1) if durations else None
            b["median_active_min"] = _median(active_mins)
            b["avg_wait_min"] = round(sum(wait_mins) / len(wait_mins), 1) if wait_mins else None
            results.append(b)

        results.sort(key=lambda x: (-x["tasks_done"], x["agent"]))

        tag_matrix = []
        for tag, tg in sorted(tag_global.items(), key=lambda kv: (-kv[1]["done"], kv[0])):
            td = tg["done"]
            per_agent = {}
            for ag_name, tga in tg["by_agent"].items():
                ad = tga["done"]
                per_agent[ag_name] = {
                    "done": ad,
                    "first_pass_rate": round((tga["first_pass"] / ad) * 100.0, 1) if ad else None,
                    "avg_review_rounds": round(tga["review_rounds"] / ad, 2) if ad else 0.0,
                    "median_active_min": _median(tga["active"]),
                }
            tag_matrix.append(
                {
                    "tag": tag,
                    "done": td,
                    "first_pass_rate": round((tg["first_pass"] / td) * 100.0, 1) if td else None,
                    "avg_review_rounds": round(tg["review_rounds"] / td, 2) if td else 0.0,
                    "median_active_min": _median(tg["active"]),
                    "by_agent": per_agent,
                }
            )

        friction_tags = sorted(
            [t for t in tag_matrix if t["done"] >= 2],
            key=lambda t: (t["first_pass_rate"] if t["first_pass_rate"] is not None else 100.0, -t["avg_review_rounds"], -t["done"]),
        )[:5]

        return {
            "agents": results,
            "summary": {
                "total_done": all_done,
                "overall_first_pass_rate": round((all_first_pass / all_done) * 100.0, 1) if all_done else None,
                "avg_review_rounds": round(all_rev_rounds / all_done, 2) if all_done else 0.0,
                "median_active_min": _median(all_active_mins),
                "rules_version": version,
                "proposals": proposals_summary,
            },
            "tag_matrix": tag_matrix,
            "friction_tags": friction_tags,
        }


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

        if status == "done" and not _is_reviewer(existing, agent_clean, conn):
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
        if status in ("done", "failed", "on_hold"):
            _release_task_leases_conn(conn, task_id)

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

        if status_override == "done" and not _is_reviewer(existing, clean_from, conn):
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
            "auto_activate_unblocked": _get_bool_setting(conn, "auto_activate_unblocked", False),
            "cross_model_consult_enabled": _get_bool_setting(conn, "cross_model_consult_enabled", True),
            "max_consult_rounds": _get_max_consult_rounds_conn(conn),
            "runner_shutdown_mode": _get_runner_shutdown_mode_conn(conn),
            "runner_shutdown_timeout_sec": _get_runner_shutdown_timeout_conn(conn),
        }

        proposals = [
            _hydrate_proposal(_row_to_dict(r))
            for r in conn.execute("SELECT * FROM rule_proposals ORDER BY id DESC").fetchall()
        ]
        direct_rows = conn.execute(
            "SELECT * FROM direct_messages ORDER BY id DESC LIMIT 100"
        ).fetchall()
        direct_messages = [_row_to_dict(r) for r in reversed(direct_rows)]

        docs_synced = False
        if counts["total"] > 0 and counts["done"] == counts["total"]:
            sync_row = conn.execute(
                """
                SELECT 1 FROM messages
                WHERE lower(body) LIKE '%[docs_synced]%'
                LIMIT 1
                """
            ).fetchone()
            docs_synced = sync_row is not None

        resources = _list_resources_conn(conn)
        leases_by_task: dict[int, list[dict[str, Any]]] = {}
        for res in resources:
            for lease in res["leases"]:
                tid = lease.get("task_id")
                if tid is not None:
                    leases_by_task.setdefault(int(tid), []).append(lease)
        for ms in milestones:
            for t in ms["tasks"]:
                t["leases"] = leases_by_task.get(int(t["id"]), [])
        _attach_dependencies_conn(conn, [t for ms in milestones for t in ms["tasks"]])

        return {
            "milestones": milestones,
            "counts": counts,
            "last_message_id": last_message_id,
            "rules": rules,
            "rules_version": rules["version"],
            "rule_proposals": proposals,
            "direct_messages": direct_messages,
            "thread_states": _list_thread_states_conn(conn),
            "docs_synced": docs_synced,
            "settings": settings,
            "agents": agents,
            "resources": resources,
            "runner_configs": _list_runner_configs_conn(conn),
        }


def add_direct_message(
    from_agent: str,
    to_agent: str,
    body: str,
    reply_to_id: int | None = None,
) -> dict[str, Any]:
    clean_from = from_agent.strip()
    clean_to = to_agent.strip()
    clean_body = body.strip()
    if not clean_from or not clean_to or not clean_body:
        raise ValueError("from_agent, to_agent, and body are required.")
    now = utc_now()
    with get_conn() as conn:
        if reply_to_id is not None:
            parent = conn.execute(
                "SELECT id FROM direct_messages WHERE id = ?", (reply_to_id,)
            ).fetchone()
            if not parent:
                raise LookupError(f"Parent direct message {reply_to_id} not found.")
            root_id = _find_dm_root_conn(conn, reply_to_id)
            conn.execute(
                "UPDATE message_threads SET status = 'open', closed_by = NULL, closed_at = NULL, updated_at = ? WHERE thread_key = ?",
                (now, f"dm:{root_id}"),
            )
        cur = conn.execute(
            """
            INSERT INTO direct_messages (from_agent, to_agent, body, reply_to_id, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (clean_from, clean_to, clean_body, reply_to_id, now),
        )
        row = conn.execute("SELECT * FROM direct_messages WHERE id = ?", (cur.lastrowid,)).fetchone()
        assert row is not None
        return _row_to_dict(row)


def list_direct_messages(
    *,
    to_agent: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    clamped = max(1, min(limit, 500))
    with get_conn() as conn:
        if to_agent and to_agent.strip():
            rows = conn.execute(
                """
                SELECT * FROM direct_messages
                WHERE to_agent = ? OR from_agent = ?
                ORDER BY id DESC LIMIT ?
                """,
                (to_agent.strip(), to_agent.strip(), clamped),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM direct_messages ORDER BY id DESC LIMIT ?",
                (clamped,),
            ).fetchall()
        return [_row_to_dict(r) for r in reversed(rows)]


def pop_unread_direct_messages(agent: str) -> list[dict[str, Any]]:
    """Fetch unread direct messages addressed to `agent` (or 'any') and mark them read."""
    clean = agent.strip()
    if not clean:
        return []
    now = utc_now()
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM direct_messages
            WHERE (to_agent = ? OR to_agent = 'any') AND read_at IS NULL
            ORDER BY id ASC
            """,
            (clean,),
        ).fetchall()
        if not rows:
            return []
        ids = [r["id"] for r in rows]
        placeholders = ",".join("?" for _ in ids)
        conn.execute(
            f"UPDATE direct_messages SET read_at = ? WHERE id IN ({placeholders})",
            [now, *ids],
        )
        return [_row_to_dict(r) | {"read_at": now} for r in rows]


def peek_unread_direct_count(agent: str) -> int:
    clean = agent.strip()
    if not clean:
        return 0
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM direct_messages WHERE (to_agent = ? OR to_agent = 'any') AND read_at IS NULL",
            (clean,),
        ).fetchone()
        return int(row["c"]) if row else 0


def mark_direct_messages_read(ids: list[int] | None = None, to_agent: str | None = None) -> int:
    now = utc_now()
    with get_conn() as conn:
        if ids:
            placeholders = ",".join("?" for _ in ids)
            cur = conn.execute(
                f"UPDATE direct_messages SET read_at = ? WHERE id IN ({placeholders}) AND read_at IS NULL",
                [now, *ids],
            )
            return cur.rowcount
        if to_agent and to_agent.strip():
            cur = conn.execute(
                "UPDATE direct_messages SET read_at = ? WHERE to_agent = ? AND read_at IS NULL",
                (now, to_agent.strip()),
            )
            return cur.rowcount
        return 0


def _list_thread_states_conn(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    rows = conn.execute("SELECT * FROM message_threads").fetchall()
    return {r["thread_key"]: _row_to_dict(r) for r in rows}


def close_task_threads(task_id: int, agent: str = "board") -> list[dict[str, Any]]:
    """Auto-close all open human escalation threads belonging to a completed/failed task."""
    now = utc_now()
    closed: list[dict[str, Any]] = []
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id FROM messages WHERE task_id = ? AND to_agent = 'human' AND from_agent != 'human'",
            (task_id,),
        ).fetchall()
        for r in rows:
            t_key = f"task:{task_id}:{r['id']}"
            existing = conn.execute(
                "SELECT status FROM message_threads WHERE thread_key = ?", (t_key,)
            ).fetchone()
            if existing and existing["status"] == "closed":
                continue
            conn.execute(
                """
                INSERT INTO message_threads (thread_key, status, closed_by, closed_at, updated_at)
                VALUES (?, 'closed', ?, ?, ?)
                ON CONFLICT(thread_key) DO UPDATE SET
                    status = 'closed',
                    closed_by = excluded.closed_by,
                    closed_at = excluded.closed_at,
                    updated_at = excluded.updated_at
                """,
                (t_key, agent, now, now),
            )
            st_row = conn.execute(
                "SELECT * FROM message_threads WHERE thread_key = ?", (t_key,)
            ).fetchone()
            if st_row:
                closed.append(_row_to_dict(st_row))
    return closed


def handle_task_unblocked(
    completed_task_id: int,
    agent: str,
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], dict[str, Any]]]]:
    """Return newly unblocked backlog tasks after completed_task_id hits done.

    When settings.auto_activate_unblocked is true (and board is not paused), also promotes
    them to 'todo' and returns (newly_unblocked_summaries, [(task, delegate_msg), ...]).
    """
    now = utc_now()
    clean_agent = (agent or "").strip() or "supervisor"
    with get_conn() as conn:
        dep_rows = conn.execute(
            """
            SELECT t.id, t.task_number, t.title, t.description, t.assigned_agent, t.source_agent,
                   t.status, m.number AS milestone_number, m.title AS milestone_title
            FROM task_dependencies d
            JOIN tasks t ON t.id = d.task_id
            JOIN milestones m ON m.id = t.milestone_id
            WHERE d.blocked_by_task_id = ? AND t.status = 'backlog'
            ORDER BY m.number ASC, t.task_number ASC, t.id ASC
            """,
            (completed_task_id,),
        ).fetchall()
        newly_unblocked: list[dict[str, Any]] = []
        auto_activated: list[tuple[dict[str, Any], dict[str, Any]]] = []
        if not dep_rows:
            return newly_unblocked, auto_activated

        board_paused = _get_bool_setting(conn, "board_paused", False)
        auto_activate = _get_bool_setting(conn, "auto_activate_unblocked", False)
        sup_paused = False
        ag_row = conn.execute("SELECT paused FROM agents WHERE name = ?", (clean_agent,)).fetchone()
        if ag_row and ag_row["paused"]:
            sup_paused = True

        for row in dep_rows:
            unmet_row = conn.execute(
                """
                SELECT 1
                FROM task_dependencies d2
                JOIN tasks b ON b.id = d2.blocked_by_task_id
                WHERE d2.task_id = ? AND b.status != 'done'
                LIMIT 1
                """,
                (row["id"],),
            ).fetchone()
            if unmet_row is not None:
                continue
            summary = {
                "id": int(row["id"]),
                "task_number": row["task_number"],
                "title": row["title"],
                "assigned_agent": row["assigned_agent"],
                "source_agent": row["source_agent"],
                "milestone_number": row["milestone_number"],
                "milestone_title": row["milestone_title"],
            }
            newly_unblocked.append(summary)

            if auto_activate and not board_paused and not sup_paused:
                target = row["assigned_agent"] or "any"
                conn.execute(
                    "UPDATE tasks SET status = 'todo', updated_at = ? WHERE id = ?",
                    (now, row["id"]),
                )
                body = (row["description"] or "").strip() or f"Auto-activated after dependency {completed_task_id} completed: {row['title']}"
                m_cur = conn.execute(
                    """
                    INSERT INTO messages (task_id, from_agent, to_agent, kind, body, created_at)
                    VALUES (?, ?, ?, 'delegate', ?, ?)
                    """,
                    (row["id"], clean_agent, target, body, now),
                )
                t_full = _task_with_milestone(conn, int(row["id"]))
                m_dict = _row_to_dict(conn.execute("SELECT * FROM messages WHERE id = ?", (m_cur.lastrowid,)).fetchone())
                if t_full:
                    auto_activated.append((t_full, m_dict))
        return newly_unblocked, auto_activated


def set_thread_status(thread_key: str, *, status: str, agent: str) -> dict[str, Any]:
    clean_key = (thread_key or "").strip()
    clean_agent = (agent or "").strip() or "human"
    if not clean_key:
        raise ValueError("thread_key is required.")
    if status not in ("open", "closed"):
        raise ValueError("status must be 'open' or 'closed'.")
    now = utc_now()
    closed_by = clean_agent if status == "closed" else None
    closed_at = now if status == "closed" else None
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO message_threads (thread_key, status, closed_by, closed_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(thread_key) DO UPDATE SET
                status = excluded.status,
                closed_by = excluded.closed_by,
                closed_at = excluded.closed_at,
                updated_at = excluded.updated_at
            """,
            (clean_key, status, closed_by, closed_at, now),
        )
        row = conn.execute("SELECT * FROM message_threads WHERE thread_key = ?", (clean_key,)).fetchone()
        assert row is not None
        return _row_to_dict(row)


def _find_dm_root_conn(conn: sqlite3.Connection, message_id: int) -> int:
    curr = message_id
    seen: set[int] = set()
    while curr not in seen:
        seen.add(curr)
        row = conn.execute("SELECT reply_to_id FROM direct_messages WHERE id = ?", (curr,)).fetchone()
        if not row or not row["reply_to_id"]:
            return curr
        curr = int(row["reply_to_id"])
    return curr


def delete_direct_message(message_id: int) -> bool:
    """Delete an unread (queued) direct message. Fails if already delivered/read."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id, read_at FROM direct_messages WHERE id = ?", (message_id,)
        ).fetchone()
        if not row:
            raise LookupError(f"Direct message {message_id} not found.")
        if row["read_at"] is not None:
            raise ValueError("Cannot delete a direct message that has already been read by the agent.")
        cur = conn.execute("DELETE FROM direct_messages WHERE id = ? AND read_at IS NULL", (message_id,))
        return cur.rowcount > 0


def reset_board(
    *,
    tasks: bool = True,
    agents: bool = False,
    rules: bool = False,
    settings: bool = False,
    direct_messages: bool = False,
) -> dict[str, Any]:
    """Selectively clear board data. Defaults to tasks/milestones/messages only."""
    now = utc_now()
    cleared: list[str] = []
    with get_conn() as conn:
        if tasks:
            conn.executescript(
                """
                DELETE FROM messages;
                DELETE FROM tasks;
                DELETE FROM milestones;
                DELETE FROM sqlite_sequence WHERE name IN ('messages', 'tasks', 'milestones');
                """
            )
            cleared.append("tasks")
        if direct_messages:
            conn.executescript(
                """
                DELETE FROM direct_messages;
                DELETE FROM sqlite_sequence WHERE name = 'direct_messages';
                """
            )
            cleared.append("direct_messages")
        if agents:
            conn.execute("DELETE FROM agents;")
            cleared.append("agents")
        if rules:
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
            conn.executescript(
                """
                DELETE FROM rule_proposals;
                DELETE FROM sqlite_sequence WHERE name = 'rule_proposals';
                """
            )
            cleared.append("rules")
        if settings:
            conn.execute(
                "UPDATE settings SET value = ?, updated_at = ? WHERE key = 'max_review_rounds'",
                (str(DEFAULT_MAX_REVIEW_ROUNDS), now),
            )
            conn.execute(
                "UPDATE settings SET value = '0', updated_at = ? WHERE key = 'board_paused'",
                (now,),
            )
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES ('auto_activate_unblocked', '0', ?)
                ON CONFLICT(key) DO UPDATE SET value = '0', updated_at = excluded.updated_at
                """,
                (now,),
            )
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES ('cross_model_consult_enabled', '1', ?)
                ON CONFLICT(key) DO UPDATE SET value = '1', updated_at = excluded.updated_at
                """,
                (now,),
            )
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES ('max_consult_rounds', '3', ?)
                ON CONFLICT(key) DO UPDATE SET value = '3', updated_at = excluded.updated_at
                """,
                (now,),
            )
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES ('runner_shutdown_mode', 'graceful', ?)
                ON CONFLICT(key) DO UPDATE SET value = 'graceful', updated_at = excluded.updated_at
                """,
                (now,),
            )
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES ('runner_shutdown_timeout_sec', '30', ?)
                ON CONFLICT(key) DO UPDATE SET value = '30', updated_at = excluded.updated_at
                """,
                (now,),
            )
            cleared.append("settings")
        return {"ok": True, "cleared": cleared}


# ---------- Generalized Resource Leases & Port Pools ----------

VALID_RESOURCE_KINDS = ("lease", "port_pool")


def _normalize_resource_name(raw: str) -> str:
    clean = (raw or "").strip().lower().replace(" ", "-")
    if not clean:
        raise ValueError("Resource name is required.")
    return clean


def _expires_at_iso(now_iso: str, ttl_seconds: int) -> str | None:
    if ttl_seconds <= 0:
        return None
    base = datetime.fromisoformat(now_iso)
    return (base + timedelta(seconds=ttl_seconds)).isoformat(timespec="milliseconds")


def _hydrate_lease(row: sqlite3.Row) -> dict[str, Any]:
    d = _row_to_dict(row)
    try:
        d["ports"] = json.loads(d.pop("ports_json", "[]") or "[]")
    except Exception:
        d["ports"] = []
    try:
        d["env"] = json.loads(d.pop("env_json", "{}") or "{}")
    except Exception:
        d["env"] = {}
    return d


def _purge_expired_leases_conn(conn: sqlite3.Connection, now_iso: str) -> int:
    cur = conn.execute(
        "DELETE FROM resource_leases WHERE expires_at IS NOT NULL AND expires_at <= ?",
        (now_iso,),
    )
    return cur.rowcount


def _list_resources_conn(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    now = utc_now()
    _purge_expired_leases_conn(conn, now)
    res_rows = conn.execute("SELECT * FROM resources ORDER BY name").fetchall()
    lease_rows = conn.execute("SELECT * FROM resource_leases ORDER BY id").fetchall()
    by_name: dict[str, list[dict[str, Any]]] = {}
    for lr in lease_rows:
        ld = _hydrate_lease(lr)
        by_name.setdefault(ld["resource_name"], []).append(ld)

    out: list[dict[str, Any]] = []
    for rr in res_rows:
        rd = _row_to_dict(rr)
        leases = by_name.get(rd["name"], [])
        rd["leases"] = leases
        rd["env_var_names"] = [x.strip() for x in (rd.get("env_var_names") or "").split(",") if x.strip()]
        if rd["kind"] == "port_pool":
            total_ports = max(0, (rd["port_end"] or 0) - (rd["port_start"] or 0) + 1) if rd["port_start"] and rd["port_end"] else 0
            used_ports = sorted({p for l in leases for p in (l.get("ports") or [])})
            per_lease = max(1, int(rd.get("ports_per_lease") or 1))
            rd["used_ports"] = used_ports
            rd["total_slots"] = total_ports // per_lease
            rd["available_count"] = max(0, (total_ports - len(used_ports)) // per_lease)
        else:
            cap = max(1, int(rd.get("capacity") or 1))
            rd["capacity"] = cap
            rd["total_slots"] = cap
            rd["available_count"] = max(0, cap - len(leases))
        out.append(rd)
    return out


def _acquire_resource_conn(
    conn: sqlite3.Connection,
    *,
    name: str,
    agent: str,
    task_id: int | None = None,
    note: str = "",
    ttl_seconds: int | None = None,
) -> dict[str, Any]:
    now = utc_now()
    clean_name = _normalize_resource_name(name)
    clean_agent = agent.strip()
    if not clean_agent:
        raise ValueError("Agent name is required.")
    res_row = conn.execute("SELECT * FROM resources WHERE name = ?", (clean_name,)).fetchone()
    if not res_row:
        raise LookupError(f"Resource '{clean_name}' is not defined. Define it first in Resources UI or PUT /api/resources/{clean_name}.")

    eff_ttl = int(ttl_seconds) if ttl_seconds is not None and ttl_seconds >= 0 else int(res_row["ttl_seconds"] or 0)
    expires_at = _expires_at_iso(now, eff_ttl)

    # Idempotent renew if same (resource_name, holder_agent, task_id) already holds it.
    if task_id is not None:
        existing = conn.execute(
            "SELECT * FROM resource_leases WHERE resource_name = ? AND holder_agent = ? AND task_id = ?",
            (clean_name, clean_agent, task_id),
        ).fetchone()
    else:
        existing = conn.execute(
            "SELECT * FROM resource_leases WHERE resource_name = ? AND holder_agent = ? AND task_id IS NULL",
            (clean_name, clean_agent),
        ).fetchone()
    if existing:
        conn.execute(
            "UPDATE resource_leases SET heartbeat_at = ?, expires_at = ?, note = ? WHERE id = ?",
            (now, expires_at, note.strip() or existing["note"], existing["id"]),
        )
        return _hydrate_lease(
            conn.execute("SELECT * FROM resource_leases WHERE id = ?", (existing["id"],)).fetchone()
        )

    active_rows = conn.execute(
        "SELECT * FROM resource_leases WHERE resource_name = ? ORDER BY id",
        (clean_name,),
    ).fetchall()
    active_leases = [_hydrate_lease(r) for r in active_rows]

    ports: list[int] = []
    env_map: dict[str, str] = {}
    if res_row["kind"] == "port_pool":
        p_start = int(res_row["port_start"] or 0)
        p_end = int(res_row["port_end"] or 0)
        per_lease = max(1, int(res_row["ports_per_lease"] or 1))
        used_ports = {int(p) for l in active_leases for p in (l.get("ports") or [])}
        free_ports = [p for p in range(p_start, p_end + 1) if p not in used_ports]
        if len(free_ports) < per_lease:
            raise ResourceBusyError(
                clean_name,
                active_leases,
                f"Port pool '{clean_name}' has no {per_lease} free port(s) in {p_start}-{p_end}.",
            )
        ports = free_ports[:per_lease]
        var_names = [x.strip() for x in (res_row["env_var_names"] or "").split(",") if x.strip()]
        for idx, port_num in enumerate(ports):
            key = var_names[idx] if idx < len(var_names) else f"AICREWDECK_PORT_{idx + 1}"
            env_map[key] = str(port_num)
    else:
        cap = max(1, int(res_row["capacity"] or 1))
        if len(active_leases) >= cap:
            holders_txt = ", ".join(
                f"{l['holder_agent']}" + (f" (task #{l['task_id']})" if l.get("task_id") else "")
                for l in active_leases
            )
            raise ResourceBusyError(
                clean_name,
                active_leases,
                f"Resource '{clean_name}' is busy ({len(active_leases)}/{cap} held by {holders_txt}).",
            )

    cur = conn.execute(
        """
        INSERT INTO resource_leases (
            resource_name, holder_agent, task_id, ports_json, env_json, note,
            acquired_at, heartbeat_at, expires_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            clean_name,
            clean_agent,
            task_id,
            json.dumps(ports),
            json.dumps(env_map),
            note.strip(),
            now,
            now,
            expires_at,
        ),
    )
    return _hydrate_lease(
        conn.execute("SELECT * FROM resource_leases WHERE id = ?", (cur.lastrowid,)).fetchone()
    )


def _release_task_leases_conn(conn: sqlite3.Connection, task_id: int) -> int:
    cur = conn.execute("DELETE FROM resource_leases WHERE task_id = ?", (task_id,))
    return cur.rowcount


def list_resources() -> list[dict[str, Any]]:
    with get_conn() as conn:
        return _list_resources_conn(conn)


def upsert_resource(
    *,
    name: str,
    kind: str = "lease",
    capacity: int = 1,
    ttl_seconds: int = 900,
    port_start: int | None = None,
    port_end: int | None = None,
    ports_per_lease: int = 2,
    env_var_names: str | list[str] | None = None,
    description: str = "",
) -> dict[str, Any]:
    clean_name = _normalize_resource_name(name)
    clean_kind = (kind or "lease").strip().lower()
    if clean_kind not in VALID_RESOURCE_KINDS:
        raise ValueError(f"kind must be one of {VALID_RESOURCE_KINDS}")
    cap = max(1, int(capacity or 1))
    ttl = int(ttl_seconds or 0)
    if ttl != 0 and (ttl < 30 or ttl > 86400):
        raise ValueError("ttl_seconds must be 0 (no expiry) or between 30 and 86400.")
    per_lease = max(1, int(ports_per_lease or 1))
    p_start = int(port_start) if port_start is not None else None
    p_end = int(port_end) if port_end is not None else None
    if clean_kind == "port_pool":
        if p_start is None or p_end is None or p_start < 1024 or p_end > 65535 or p_end < p_start:
            raise ValueError("port_pool requires valid port_start and port_end (1024-65535, port_end >= port_start).")
        if (p_end - p_start + 1) < per_lease:
            raise ValueError("Port range must be at least ports_per_lease wide.")
    if isinstance(env_var_names, list):
        env_str = ",".join(str(x).strip() for x in env_var_names if str(x).strip())
    else:
        env_str = ",".join(x.strip() for x in (env_var_names or "").split(",") if x.strip())

    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO resources (
                name, kind, capacity, ttl_seconds, port_start, port_end,
                ports_per_lease, env_var_names, description, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                kind = excluded.kind,
                capacity = excluded.capacity,
                ttl_seconds = excluded.ttl_seconds,
                port_start = excluded.port_start,
                port_end = excluded.port_end,
                ports_per_lease = excluded.ports_per_lease,
                env_var_names = excluded.env_var_names,
                description = excluded.description,
                updated_at = excluded.updated_at
            """,
            (clean_name, clean_kind, cap, ttl, p_start, p_end, per_lease, env_str, description.strip(), now, now),
        )
        all_res = _list_resources_conn(conn)
        return [r for r in all_res if r["name"] == clean_name][0]


def delete_resource(name: str) -> bool:
    clean_name = _normalize_resource_name(name)
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM resources WHERE name = ?", (clean_name,))
        return cur.rowcount > 0


def acquire_resource(
    *,
    name: str,
    agent: str,
    task_id: int | None = None,
    note: str = "",
    ttl_seconds: int | None = None,
) -> dict[str, Any]:
    now = utc_now()
    with get_conn() as conn:
        _purge_expired_leases_conn(conn, now)
        return _acquire_resource_conn(
            conn,
            name=name,
            agent=agent,
            task_id=task_id,
            note=note,
            ttl_seconds=ttl_seconds,
        )


def release_resource(
    *,
    name: str,
    agent: str,
    task_id: int | None = None,
    lease_id: int | None = None,
    force: bool = False,
) -> int:
    clean_name = _normalize_resource_name(name)
    clean_agent = agent.strip()
    now = utc_now()
    with get_conn() as conn:
        _purge_expired_leases_conn(conn, now)
        if lease_id is not None:
            row = conn.execute(
                "SELECT * FROM resource_leases WHERE id = ? AND resource_name = ?",
                (lease_id, clean_name),
            ).fetchone()
            if not row:
                return 0
            if not force and clean_agent not in ("human", row["holder_agent"]):
                raise PermissionError(f"Only holder '{row['holder_agent']}' or human (force=true) can release lease #{lease_id}.")
            cur = conn.execute("DELETE FROM resource_leases WHERE id = ?", (lease_id,))
            return cur.rowcount
        if force or clean_agent == "human":
            if task_id is not None:
                cur = conn.execute(
                    "DELETE FROM resource_leases WHERE resource_name = ? AND task_id = ?",
                    (clean_name, task_id),
                )
            else:
                cur = conn.execute("DELETE FROM resource_leases WHERE resource_name = ?", (clean_name,))
            return cur.rowcount
        if task_id is not None:
            cur = conn.execute(
                "DELETE FROM resource_leases WHERE resource_name = ? AND holder_agent = ? AND task_id = ?",
                (clean_name, clean_agent, task_id),
            )
        else:
            cur = conn.execute(
                "DELETE FROM resource_leases WHERE resource_name = ? AND holder_agent = ?",
                (clean_name, clean_agent),
            )
        return cur.rowcount


def heartbeat_resource(
    *,
    name: str,
    agent: str,
    task_id: int | None = None,
    ttl_seconds: int | None = None,
) -> dict[str, Any] | None:
    clean_name = _normalize_resource_name(name)
    clean_agent = agent.strip()
    now = utc_now()
    with get_conn() as conn:
        _purge_expired_leases_conn(conn, now)
        res_row = conn.execute("SELECT ttl_seconds FROM resources WHERE name = ?", (clean_name,)).fetchone()
        if not res_row:
            return None
        eff_ttl = int(ttl_seconds) if ttl_seconds is not None and ttl_seconds >= 0 else int(res_row["ttl_seconds"] or 0)
        expires_at = _expires_at_iso(now, eff_ttl)
        if task_id is not None:
            row = conn.execute(
                "SELECT * FROM resource_leases WHERE resource_name = ? AND holder_agent = ? AND task_id = ?",
                (clean_name, clean_agent, task_id),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM resource_leases WHERE resource_name = ? AND holder_agent = ? AND task_id IS NULL",
                (clean_name, clean_agent),
            ).fetchone()
        if not row:
            return None
        conn.execute(
            "UPDATE resource_leases SET heartbeat_at = ?, expires_at = ? WHERE id = ?",
            (now, expires_at, row["id"]),
        )
        return _hydrate_lease(
            conn.execute("SELECT * FROM resource_leases WHERE id = ?", (row["id"],)).fetchone()
        )


def release_task_leases(task_id: int) -> int:
    with get_conn() as conn:
        return _release_task_leases_conn(conn, task_id)


def release_agent_leases(agent: str) -> int:
    clean_agent = agent.strip()
    if not clean_agent:
        return 0
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM resource_leases WHERE holder_agent = ?", (clean_agent,))
        return cur.rowcount


def get_task_leases(task_id: int) -> list[dict[str, Any]]:
    now = utc_now()
    with get_conn() as conn:
        _purge_expired_leases_conn(conn, now)
        rows = conn.execute(
            "SELECT * FROM resource_leases WHERE task_id = ? ORDER BY id",
            (task_id,),
        ).fetchall()
        return [_hydrate_lease(r) for r in rows]


# ---------- Managed Runner Launch Configs ----------

def _hydrate_runner_config(row: sqlite3.Row) -> dict[str, Any]:
    d = _row_to_dict(row)
    d["no_worktrees"] = bool(d.get("no_worktrees", 0))
    d["auto_start"] = bool(d.get("auto_start", 0))
    return d


def _list_runner_configs_conn(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM runner_configs ORDER BY role ASC, agent_name ASC").fetchall()
    return [_hydrate_runner_config(r) for r in rows]


def list_runner_configs() -> list[dict[str, Any]]:
    with get_conn() as conn:
        return _list_runner_configs_conn(conn)


def get_runner_config(agent_name: str) -> dict[str, Any] | None:
    clean = (agent_name or "").strip()
    if not clean:
        return None
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM runner_configs WHERE agent_name = ?", (clean,)).fetchone()
        return _hydrate_runner_config(row) if row else None


def upsert_runner_config(
    agent_name: str,
    *,
    role: str = "worker",
    workspace: str = "",
    cmd: str = "",
    cmd_timeout: int = 600,
    rotate_every: int = 3,
    milestone: int = 0,
    copy_files: str = "",
    no_worktrees: bool = False,
    auto_start: bool = False,
    model: str = "",
    tier: str = "",
    capabilities: str = "",
    notes: str = "",
) -> dict[str, Any]:
    clean_name = (agent_name or "").strip()
    if not clean_name:
        raise ValueError("agent_name is required.")
    clean_role = (role or "worker").strip().lower()
    if clean_role not in VALID_ROLES:
        raise ValueError("role must be 'supervisor' or 'worker'.")
    now = utc_now()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO runner_configs (
                agent_name, role, workspace, cmd, cmd_timeout, rotate_every,
                milestone, copy_files, no_worktrees, auto_start,
                model, tier, capabilities, notes, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(agent_name) DO UPDATE SET
                role = excluded.role,
                workspace = excluded.workspace,
                cmd = excluded.cmd,
                cmd_timeout = excluded.cmd_timeout,
                rotate_every = excluded.rotate_every,
                milestone = excluded.milestone,
                copy_files = excluded.copy_files,
                no_worktrees = excluded.no_worktrees,
                auto_start = excluded.auto_start,
                model = excluded.model,
                tier = excluded.tier,
                capabilities = excluded.capabilities,
                notes = excluded.notes,
                updated_at = excluded.updated_at
            """,
            (
                clean_name,
                clean_role,
                (workspace or "").strip(),
                (cmd or "").strip(),
                max(0, int(cmd_timeout or 0)),
                max(0, int(rotate_every or 0)),
                max(0, int(milestone or 0)),
                (copy_files or "").strip(),
                1 if no_worktrees else 0,
                1 if auto_start else 0,
                (model or "").strip(),
                (tier or "").strip(),
                (capabilities or "").strip(),
                (notes or "").strip(),
                now,
            ),
        )
        row = conn.execute("SELECT * FROM runner_configs WHERE agent_name = ?", (clean_name,)).fetchone()
        assert row is not None
        return _hydrate_runner_config(row)


def delete_runner_config(agent_name: str) -> bool:
    clean = (agent_name or "").strip()
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM runner_configs WHERE agent_name = ?", (clean,))
        return cur.rowcount > 0
