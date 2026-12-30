# Agent Implementation Notes (`AICrewDeck`)

> **Maintenance rule for coding agents:** Before changing a feature, read its section below and [docs/architecture.md](docs/architecture.md). Planned (unbuilt) features are tracked in [docs/roadmap.md](docs/roadmap.md). After changing behavior, contracts, endpoints, MCP tools, or state transitions, **update the affected section here** (and diagrams in `docs/architecture.md` if flows change). Keep [README.md](README.md) plain-English and high-level—avoid moving implementation details back into `README.md`.

## Global Constraints
- Keep this repo **general-purpose** (`supervisor` / `worker` roles only). Never hardcode project names or vendor presets (`agy`, `codex`, `copilot`, etc.) into code or `DEFAULT_RULES`.
- `backend/db.py` reads the database path from **`AICREWDECK_DB`** (fallback: `TASKBOARD_DB`; default: `backend/aicrewdeck.db`). Never mutate the live DB in tests—always back up to a temp copy and set `AICREWDECK_DB`.
- FastAPI serves `frontend/dist` automatically when built; run `npm run build --prefix frontend` after UI edits.
- Shell reminders on Windows PowerShell 5.1: avoid `&&`/`||`, and use `@' ... '@ | python -` for inline Python.

---

## Feature Implementation Notes

### 1. Core Board, Persistence & Live Transport
- **Files:** `backend/db.py`, `backend/events.py`, `backend/main.py`
- **Behavior:** SQLite in WAL mode with foreign keys enabled (`_ensure_extra_columns` handles additive migrations; commit before `PRAGMA foreign_keys = OFF; BEGIN;` in table rebuild migrations). Real-time UI updates flow over SSE (`GET /api/events`). Waiting agents use race-free `asyncio.Event` long-polling (`GET /api/inbox`, `GET /api/tasks/{id}/messages`) capturing the waiter **before** querying SQLite.
- **Health & Direct Messages:** `GET /api/health` returns `version` (`"0.4.0"`), `license` (`"MIT"`), and `repo_url`. The `direct_messages` table stores out-of-band `human ↔ agent` notes (`GET/POST /api/messages/direct`, `POST /api/messages/direct/read`), broadcast via `direct_message_created` / `direct_messages_read` SSE events and delivered immediately on `POST /api/agents/register` (when `consume_direct=true`, default for MCP clients) **and** on `GET /api/inbox` (guarded against runner pause-poll sentinels `since_id >= 2_000_000_000`). `agent_runner.py` registers with `consume_direct=false` and injects queued inbox DMs into the next CLI prompt (`## Direct Messages from Human`).
- **Selective Reset:** `POST /api/board/reset` accepts `{tasks, direct_messages, agents, rules, settings}` booleans so operators clear only selected slices without accidentally wiping custom rules or agent profiles.
- **Shutdown:** `hub.begin_shutdown()` + `_wait_with_disconnect` (1s in-memory checks of `hub.shutting_down` and `request.is_disconnected()`) prevent `uvicorn` hanging on open long-polls.
- **Gotchas:** Do not hold open SQLite write transactions while shelling out to `git` (run git worktree ops in `main.py` outside DB locks).

### 2. Task Lifecycle & Enforced Review Loop
- **Files:** `backend/db.py`, `backend/main.py`
- **Behavior:** Valid statuses: `backlog`, `todo`, `in_progress`, `needs_info`, `on_hold`, `in_review`, `changes_requested`, `done`, `failed`. Message kinds: `delegate`, `status`, `question`, `answer`, `review_request`, `review_feedback`, `result`, `error`.
  - Workers cannot mark tasks `done` directly (`403`/`409`). Only `source_agent` (`supervisor`) or `human` can call `approve_task` / `request_changes` / `activate_task`.
  - Auto-transitions on `post_message`: `question` → `needs_info`, `answer` → `in_progress`, `review_request` → `in_review`, `review_feedback` → `changes_requested`.
- **Review cap:** `settings.max_review_rounds` (default `5`, range `1–50`). When automated `review_feedback` reaches the cap, `ReviewLimitReached` escalates the task to `needs_info` targeting `human` and returns `409`.
- **Endpoints:** `POST /api/tasks`, `PATCH /api/tasks/{id}`, `POST /api/tasks/{id}/activate`, `POST /api/tasks/{id}/claim`, `POST /api/tasks/{id}/review`, `POST /api/tasks/{id}/request-changes`, `POST /api/tasks/{id}/approve`, `POST /api/tasks/{id}/complete`, `PATCH /api/tasks/{id}/status`, `POST/GET /api/tasks/{id}/messages`.

### 3. Backlog Queue, Relevance Checks & Sticky Supervisor Loop
- **Files:** `backend/db.py`, `backend/main.py`, `backend/default_rules/supervisor.md`
- **Behavior:** Supervisors queue upcoming tasks with `initial_status="backlog"` (ignored by workers). `approve_task` returns `next_backlog_task` and `next_step` (suppressed with notice when `board_paused` or `supervisor_paused`). Rules instruct supervisors to run a quick just-in-time relevance check and call `update_task` before `activate_task`.
- **Milestone Closeout (`[docs_synced]`):** `supervisor.md` (`v15`) requires posting one `[docs_synced]` confirmation message after updating project docs when all milestone tasks finish; `GET /api/board` exposes `docs_synced` so the Maintenance modal warns before clearing task history without it.

### 4. Dynamic Protocol Rules & Contract Proposals
- **Files:** `backend/default_rules/{shared,supervisor,worker}.md`, `backend/db.py`, `backend/main.py`, `frontend/src/App.jsx` (`RulesModal`)
- **Behavior:** Default handshake rules live in plain Markdown files under `backend/default_rules/` and are loaded by `_load_default_rules()` into `DEFAULT_RULES` for initial seeding and **Reset Defaults**. SQLite (`protocol_rules`) remains the live source of truth with a shared monotonically increasing `version` (currently **`v16`**, adding `direct_messages` handling on `register_agent` and `wait_for_updates` for both supervisor and worker); `_build_rules_payload` flags `is_overridden` per scope and `has_overrides` overall so the UI shows `✎ customized` badges and enables **Reset Defaults** only when DB rules diverge from the `.md` files. `init_db()` performs guarded incremental rule upgrades only when markers are missing. Editing or approving a rule bumps `version` and calls `hub.notify_all()`; waiting agents wake immediately with `rules_updated: true` and the new rules.
- **Proposals:** `rule_proposals` table supports `propose_rule_update` (`scope`, `category`, `proposed_rule`, `rationale`, `evidence_task_ids`). Proposals with `< 2` evidence tasks are flagged `weak_evidence`. UI shows an amber count badge and **Proposals** tab with editable text, clickable evidence chips (opening `SequenceModal`), **Approve & Push**, and **Reject**.
- **Endpoints:** `GET /api/rules`, `PUT /api/rules/{scope}`, `POST /api/rules/reset`, `GET/POST /api/rules/proposals`, `POST /api/rules/proposals/{id}/approve`, `POST /api/rules/proposals/{id}/reject`.

### 5. Agent Profiles, Live Presence Dots & Performance Metrics
- **Files:** `backend/db.py`, `backend/main.py`, `frontend/src/App.jsx`, `frontend/src/index.css`
- **Behavior:** Agents send optional defaults (`model`, `tier`, `capabilities`, `notes`) on `POST /api/agents/register`. UI overrides set `profile_overridden = 1` so future registrations cannot overwrite operator edits (`Unlock Defaults` resets it). `DELETE /api/agents/{name}` removes stale agents.
- **Live presence (hybrid SSE + heartbeat fallback):** `agent_runner.py` and `mcp_server.py` hold a lightweight background SSE stream (`GET /api/agents/{name}/presence`, refcounted in `EventHub`, zero DB writes/tokens). Connecting (`0 → 1`) marks the agent `online` immediately; disconnecting (`1 → 0`) waits a `3s` reconnect grace (`PRESENCE_GRACE_SECONDS`) before broadcasting `presence_state: "offline"` (so Ctrl+C, crashes, and hard kills turn gray in ~3s while overlapping runner + transient CLI MCP sessions never flicker). Agents that never open a presence stream fall back to `last_seen_at` (`<= 150s` green `online`, `<= 600s` amber `idle`, `> 600s` slate `offline`). UI timer ticks every `1s` when tasks are active, `15s` otherwise.
- **Crisp Agent Strip (`AgentStrip`):** Smart-sorted (`online → paused/exhausted → offline`), rendering up to 5 inline chips (`● name | 💬 | ⏸`) with exception-only flags (`paused`, `low`, `exhausted`, `↻`) and rich tooltips. Beyond 5 agents, a **`+N agents ▾`** vertical popover groups agents (`Online`, `Paused / Exhausted`, `Offline / Idle`) with click-to-edit profile, `💬` direct message shortcut, and `⏸`/`▶` pause controls. `AgentProfileModal` also exposes a `💬 Message` button, and `InboxDrawer` accepts any registered or unregistered recipient name via `<datalist>`.
- **Metrics (`GET /api/metrics`):** Computes `tasks_done`, `tasks_active`, `tasks_failed`, `first_pass_rate`, `avg_review_rounds`, `avg_duration_min`, `by_tag`, and `recent_completed` from SQLite history. Work start uses the first message where `from_agent != source_agent` (ignores supervisor reminders). Rules (`v13+`) prioritize actual performance over declared profile fields and forbid force-assigning complex/high-risk tasks to lower-tier/free-quota workers.

### 6. Persistent CLI Runner (`backend/agent_runner.py`)
- **Behavior:** Explicit `--cmd` (or `AICREWDECK_AGENT_CMD`, fallback `TASKBOARD_AGENT_CMD`) with zero vendor presets. Supports `{prompt}`, `{prompt_file}` (UTF-8 temp file, auto-deleted), `{workspace}` (resolves to task `worktree_path` when active), or `stdin` fallback.
- **Windows quoting & encoding:** `_substitute_cmd` strips matching outer quotes retained by `shlex.split(..., posix=False)`. In PowerShell 5.1, escape inner quotes inside `--cmd '...'` with `\"` (or use `$env:AICREWDECK_AGENT_CMD`). `_configure_stdio_utf8()` reconfigures `sys.stdout` and `sys.stderr` to `utf-8` (`errors="replace"`) on import so Unicode CLI output (`•`, `—`, `↑`, `↓`, `✓`) never crashes Windows `cp1252` consoles.
- **Live output:** `_ActivityStreamer` batches stdout/stderr lines to `POST /api/tasks/{id}/activity` (200-line in-memory ring buffer in `EventHub`, streamed via SSE `task_activity`, zero DB bloat).
- **Single-instance guard:** `_SingleInstanceLock` takes a non-blocking OS lock (`msvcrt.locking` on Windows, `fcntl.flock` on POSIX) keyed by `(api_base, agent_name)` in the temp directory (auto-released on crash/exit, skipped on `--dry-run`). Duplicate runners exit `1` logging the active holder PID.
- **Ctrl+C & reconnect:** `fetch_inbox_interruptible` runs blocking `httpx` long-poll on a daemon thread while main thread waits in `0.2s` slices (~25ms Ctrl+C exit on Windows). Reconnect loop checks `GET /api/health` every `2s`.
- **Flags:** `--workspace`, `--agent`, `--api`, `--cmd`, `--model`, `--tier`, `--capabilities`, `--notes`, `--milestone` (default `0` = all active tasks), `--wait`, `--max-runs-per-task` (default `8`), `--from-beginning`, `--once`, `--dry-run`, `--no-worktrees`, `--copy-files`.

### 7. Checkpoints & `on_hold` Recovery
- **Files:** `backend/db.py`, `backend/main.py`, `backend/agent_runner.py`
- **Behavior:** `tasks.checkpoint_json` stores `{summary, files_modified, diff_stat, reason, unavailable_until, updated_by, updated_at}`. Runner snapshots `_git_dirty_hashes` (status + SHA-256 content hashes, skipping files `> 5 MB`) before and after CLI exit so `M → M` re-edits are accurately captured. Auto-checkpoints `on_hold` on Ctrl+C, non-zero exit, or exit while still `in_progress` (and without changing status on `needs_info`).
- **Endpoints:** `POST /api/tasks/{id}/checkpoint`, `POST /api/tasks/{id}/resume`.

### 8. Graceful Pause / Resume (Board & Per-Agent)
- **Files:** `backend/db.py`, `backend/main.py`, `backend/agent_runner.py`, `frontend/src/App.jsx`
- **Board pause:** `settings.board_paused` blocks non-human `claim_task` and `activate_task` (`409 BoardPausedError`) and returns `board_paused: true` on `approve_task`.
- **Per-agent pause:** `agents.paused` / `agents.paused_note` via `POST /api/agents/{name}/pause`. `is_available = (quota_status != 'exhausted' and not paused)`, excluding paused workers from backup suggestions.
  - **Worker:** `claim_task` permits `changes_requested` (finishing the current task through review) while blocking new `todo` / `on_hold` claims (`409 AgentPausedError`). Runner tracks `current_task_id`, finishes the active task, ignores new `delegate` turns, sleeps on `_wait_for_pause_wakeup` (server-side long-poll with high sentinel `since_id=2_000_000_000` — 1 request per 60s, instant wakeup on `hub.notify_all()`, keeps presence dot green), and on resume calls `_scan_and_process_queued` to skip completed/reassigned work and pick up relevant queued tasks.
  - **Supervisor:** `activate_task` blocks a paused calling supervisor (`409 AgentPausedError`). `approve_task` still succeeds so the current review can close, returning `supervisor_paused: true`, `agent_paused: true`, and `next_backlog_task: null`. `_attach_rules_status` adds `"agent_paused": true` whenever that agent is paused.

### 9. Quota Exhaustion, Deduplicated Alerts & `ping → pong` Probe Recovery
- **Files:** `backend/db.py`, `backend/main.py`, `backend/agent_runner.py`, `frontend/src/App.jsx`
- **Agent quota fields:** `quota_status` (`ok | low | exhausted`), `quota_pct`, `unavailable_until`, `quota_note` (up to `600` chars). Expired `unavailable_until` auto-hydrates to `ok` in `_hydrate_agent` (for display/availability).
- **Deterministic retry parsing:** `_parse_retry_until` checks JSON ISO fields (`retry_at`, `reset_at`, `resets_at`, etc.), text ISO timestamps, JSON numeric fields (`retry_after`, `retry_after_seconds`), `Retry-After: <sec>`, and duration hints (`retry in Xm/h/s`). Uses exact time when found.
- **Deduplication & state integrity:** `report_quota_exhausted` suppresses duplicate `board → supervisor` alerts when `agent.quota_status` is already `exhausted` (`alert_suppressed: true`, `message: null`), while still updating `checkpoint`, `unavailable_until`, and `quota_note`. First alert includes `available_workers`, `worktree_path`, and `worktree_branch`. Supervisor rules (`v14`) require an immediate 1-line `status` ack stating the planned action (`wait | reassign | takeover | park on_hold`).
- **Takeover lock:** `claim_task` allows `source_agent` (`supervisor`) to claim an `on_hold` task even if `assigned_agent` is a worker, reassigning ownership and locking out waking workers (`409`).
- **Non-exiting probe loop:** Runner never clears `exhausted` before verifying recovery. On cooldown expiry (when not paused/reassigned/done), `_probe_worker_cli` runs a minimal `"Reply strictly with PONG"` probe (no workspace/MCP calls, does **not** increment `max_runs_per_task`). Without a deterministic reset time, uses `_PROBE_BACKOFF_SEC = (300, 300, 900, 1800)` (`5m → 5m → 15m → 30m`), then parks, posts **1** `board → human` message, and waits for **Resume Agent / Resume Now** in UI.
- **UI:** Quota badges on Agents strip, **Quota & Availability** + **Clear Cooldown** + **Pause/Resume Agent** in `AgentProfileModal`, **Resume Now** + reassign dropdown on `on_hold` cards, and **`No supervisor heartbeat > 10m`** badge on `in_review` / `needs_info` cards.
- **Endpoints:** `POST /api/agents/{name}/quota`, `POST /api/agents/{name}/resume`, `POST /api/tasks/{id}/quota-exhausted`, `POST /api/tasks/{id}/resume`.

### 10. Managed Per-Task Git Worktrees
- **Files:** `backend/worktrees.py`, `backend/db.py`, `backend/main.py`, `backend/agent_runner.py`, `frontend/src/App.jsx` (`WorktreeModal`)
- **Paths & safety:** Strictly confined to sibling root `<repo_root.parent>/<repo_root.name>-worktrees/m<n>-<slug>` on branch `task/m<n>/<slug>`. Traversal outside managed root is rejected.
- **Auto-enable:** `agent_runner.py` auto-enables `per_task` on unconfigured (`repo_root == ''`) git-backed milestones on startup (when `--milestone > 0`) **and** lazily inside `_resolve_task_workspace` when `--milestone` is omitted (`0`). Explicit UI overrides to `off` (with `repo_root` set) and `--no-worktrees` are respected. Detached `HEAD` / non-git folders skip cleanly.
- **Lifecycle:**
  - `claim_task` (and runner `_resolve_task_workspace`) idempotently create/reuse the worktree, copy configured gitignored `worktree_copy_files`, and store `worktree_path`, `worktree_branch`, `base_commit`, `head_commit`, `worktree_status`. On creation failure during `claim_task`, task status is rolled back silently and a `board → supervisor` alert fires (`409`).
  - Runner injects an `Isolated Worktree` block and launches the CLI with `cwd = worktree_path`.
  - `approve_task` / `complete_task` runs `merge_worktree_ff` (requires clean task worktree **and** clean main repo on `integration_branch`; **rebases first, then `git merge --ff-only`**) and auto-removes the worktree + merged branch. On conflict/error, aborts rebase cleanly, marks `worktree_status='conflict'` (if conflict), keeps the task **`in_review`** (NOT `done`), posts a `board → supervisor` alert, and returns `409`.
  - Supervisors keep 1 commit per task during the milestone; optionally squash-merge into `main` at milestone end (never rewrite the milestone branch mid-flight).
- **Endpoints:** `PATCH /api/milestones/{number}/worktree`, `GET /api/worktrees`, `POST /api/tasks/{id}/worktree`, `POST /api/tasks/{id}/worktree/sync`, `POST /api/tasks/{id}/worktree/merge`, `DELETE /api/tasks/{id}/worktree`.

### 11. Cockpit UI, Grid View, Attention Inbox & Visualizations (`frontend/src/App.jsx`, `frontend/src/index.css`)
- **Option A Master–Detail Cockpit (`100vh` desktop shell, stacks `< 960px`):**
  - **Left Rail (`356px`, independent scroll):** Milestone selector + `⎇ Worktrees` button, progress bar, `Status | Milestone` grouping toggle, **Active Now** pinned at top, **Up Next** compact rows, **Completed** collapsed by default, and `localStorage` view persistence (`aicrewdeck_ui_prefs_v1`).
  - **Right Cockpit (`flex: 1`):** `TaskDetailPane` with pinned header, collapsible description/worktree, collapsible `Live Output`, full-height message stream with jump highlight glow, and pinned `ReplyBar`. With 2+ active tasks, an active tabs bar adds **`Single | ⊞ Grid`** using responsive CSS Grid (`auto-fit, minmax(440px, 1fr)`) with focus (`⤢`) back to single view.
- **Attention & Direct Messages Drawer (`InboxDrawer`, `🔔`):** Combines unanswered `to_agent == "human"` task messages, exhausted `on_hold` tasks, unread `human`-targeted direct notes, and pending rule proposals with 1-click jump/highlight, focused `answer` reply, `document.title = "(N) AICrewDeck"`, live SSE toasts, and a **Direct Messages** tab (`human → any agent`).
- **About & Maintenance Modal (`MaintenanceModal`, `⚙`):** Moved `Reset` out of the top bar. Displays version `0.4.0`, MIT License, GitHub repo URL, live stats, selective reset checkboxes (`tasks`, `direct_messages`, `agents`, `rules`, `settings`), smart warnings for unfinished tasks and missing `[docs_synced]`, and a mandatory acknowledgment checkbox.
- **Duration Badges & Sequence Diagram:** Collapsed/rail cards show elapsed/total **work duration** badges (live ticking while active; prefers first worker message). Clicking **`Flow`** opens `SequenceModal`: offline inline SVG sequence diagram with self-loop activity blocks (`Queued`, `Executing`, `Reviewing`, `Fixing`, `Answering`, `On Hold`), live trailing loop, `Time by agent` bar, `Work` / `Wait` / `Total` pills, message preview on click, and `Copy PlantUML`.
- `.seq-modal` uses `max-height: 90vh` flex column with `.seq-scroll` scrolling both axes so long tasks stay usable.

### 12. MCP Server (`backend/mcp_server.py`)
- Compatible with `mcp` 2.x (`MCPServer`) and 1.x (`FastMCP` fallback). Defaults from `AICREWDECK_API_URL`, `AICREWDECK_AGENT`, `AICREWDECK_ROLE` (with `TASKBOARD_*` fallbacks).
- Exposes **29 tools**: `register_agent`, `list_agents`, `get_metrics`, `report_quota`, `resume_task`, `get_rules`, `propose_rule_update`, `get_board`, `create_task`, `update_task`, `activate_task`, `list_tasks`, `get_task`, `claim_task`, `save_checkpoint`, `post_message`, `ask_question`, `answer_question`, `submit_for_review`, `request_changes`, `approve_task`, `complete_task`, `fail_task`, `worktree_create`, `worktree_list`, `worktree_sync`, `worktree_merge`, `worktree_remove`, `wait_for_updates`.
- Set MCP client `tool_timeout_sec` / `--timeout` ≥ `180s` so long-polls (`wait_for_updates(timeout=60)`) aren't cut short.
