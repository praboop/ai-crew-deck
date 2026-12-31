# AICrewDeck Roadmap & Planned Features

Tracked enhancements for future releases. Completed features are documented in [AGENTS.md](../AGENTS.md) and [docs/architecture.md](architecture.md).

> **Design constraints:** Keep every feature general-purpose (`supervisor` / `worker` roles only, zero hardcoded project names, tool names, or vendor presets) and optimize for zero idle LLM token usage.

## Planned (Prioritized)

### 1. Generalized Resource Leases & Port Pools (`v0.5.0` — Shipped)
- **Status:** Completed — see [AGENTS.md §13](../AGENTS.md#13-generalized-resource-leases--port-pools-v050).
- **Problem:** Shared non-cloneable tools (SDKs, compilers, emulators, physical devices, GPUs) and local server ports (`localhost:8000`, `5173`) collide when parallel workers run inside isolated worktrees. Today workers rely on ad-hoc repo lock files that stall indefinitely when a command hangs or a runner crashes, wasting worker and supervisor turns.
- **Proposed Design:**
  - Milestone- or board-level resource configuration (alongside **⎇ Worktrees**):
    - **Exclusive / counted leases** (`kind: "lease"`, `capacity: 1..N`, configurable TTL) — e.g., SDK lock, device lock, build toolchain slot.
    - **Port pools** (`kind: "port_pool"`, range + ports per worktree) — allocates unique ports per active worktree and injects them as environment variables into `agent_runner.py`, reclaiming them on `approve_task` / `worktree_remove`.
  - Task field `requires: [resource_name, ...]`: the runner/board checks lease availability **before** launching a worker CLI so blocked tasks wait silently at zero token cost and wake immediately on release.
  - Ties into live SSE presence + TTL so dead/crashed owners auto-release stale leases cleanly (with optional supervisor notice).
  - Optional per-command timeout in `agent_runner.py` / resource settings to stop hung child commands deterministically.
  - UI pill showing active holders + 1-click **Force Release** for the human operator.

### 2. DAG Task Dependencies (`blocked_by`) (`v0.5.x` — Shipped)
- **Status:** Completed — see [AGENTS.md §14](../AGENTS.md#14-dag-task-dependencies-blocked_by).
- **Problem:** Sequential `backlog` activation forces the supervisor to manually track which tasks depend on which and prevents parallel workers from automatically picking up independent unblocked tasks.
- **Proposed Design:**
  - `task_dependencies(task_id, blocked_by_task_id)` table with cycle detection on `create_task` / `update_task`.
  - On `approve_task`, the board computes every downstream `backlog` task whose dependencies are all `done` and returns `newly_unblocked_tasks`.
  - Default mode keeps newly unblocked tasks flagged **Ready** (so the supervisor performs a quick just-in-time relevance check before activation), with an optional `auto_activate` toggle for well-specified graphs.
  - Pairs directly with `per_task` worktrees and Resource Leases: a task runs when all `blocked_by` tasks are `done` **and** all `requires` resources are free.
  - Left-rail UI shows compact `blocked by` / `Ready` badges.

### 3. Supervisor Session Runner & Auto-Rotation (`--rotate-every N`) (`v0.6.x` — Shipped)
- **Status:** Completed — see [AGENTS.md §6](../AGENTS.md#6-persistent-cli-runner-backendagent_runnerpy).
- **Problem:** Keeping a single supervisor chat session alive for an entire milestone inflates context across every review, test run, and wakeup, rapidly burning high-tier token quotas.
- **Proposed Design:**
  - Extend `agent_runner.py` with `--role supervisor` and `--rotate-every N` (zero extra LLM agent needed):
    - Reuses existing long-poll inbox (`GET /api/inbox?wait=60`), single-instance lock, live SSE presence stream, quota probe, live output streaming, and `direct_messages` delivery.
    - Spawns a **fresh, tiny-context supervisor CLI invocation** when actionable supervisor events arrive (`review_request`, `question`, `on_hold`, `board` alerts, unread `direct_messages`, or newly unblocked tasks) — or rotates the persistent session every `N` approved tasks.
    - Because all state, backlog, diffs, and history live in SQLite and git, every rotated session picks up cleanly via `register_agent` + `get_board()`.
  - Deterministic Python handles watching, counting `N`, cooldowns, and restarts with **zero idle tokens**.

### 4. Per-Agent Live Console (`>_`) (`v0.6.x` — Shipped)
- **Status:** Completed — see [AGENTS.md §6](../AGENTS.md#6-persistent-cli-runner-backendagent_runnerpy).
- **Problem:** Existing `Live Output` (`POST /api/tasks/{id}/activity`, 200-line ring buffer) only captures output tied to a single task. Background runner events (startup, reconnects, quota `ping → pong` probes, pause/resume) and future headless `--role supervisor` sessions have no console view in the browser deck.
- **Proposed Design:**
  - Add `POST/GET /api/agents/{name}/console` backed by an in-memory ring buffer in `EventHub` (zero DB bloat, SSE live updates).
  - UI `>_` button on the Agent Strip / `AgentProfileModal` opening a read-only **Live Console** drawer with a `Follow tail` toggle (not a full interactive PTY/xterm).
  - Safeguards for long/noisy output: ring buffer cap (`300–500` lines, optional rotated temp file download), per-line truncation (`~2,000` chars with `… [truncated]`), ANSI escape / `\r` progress-bar cleanup, and batched SSE flushes (`~300–500ms`).
  - Pairs naturally with #3 (`--role supervisor`): works automatically for any agent launched through `agent_runner.py`.

### 5. Managed Crew Launcher (`runner_configs`) (`v0.5.0` — Shipped)
- **Status:** Completed — see [AGENTS.md §15](../AGENTS.md#15-managed-crew-launcher-runner_configs).
- Saved per-agent runner launch configs with 1-click `Start Crew` / `Stop Crew`, per-agent `▶` / `■` controls, optional `auto_start`, and integrated `>_` live console capture.

### 6. Token & Cost Telemetry per Task (`Planned` — For Discussion)
- **Status:** Proposed (not yet scheduled).
- **Problem:** `get_metrics()` tracks `tasks_done`, `first_pass_rate`, `avg_review_rounds`, and `avg_duration_min`, but lacks token, credit, or estimated cost telemetry—making it hard to measure true ROI across `fast` vs `high` worker tiers or see hidden supervisor review overhead.
- **Proposed Design (vendor-agnostic):**
  - Append-only `task_usage_runs` table (`task_id` nullable for board-level supervisor turns, `agent_name`, `role`, `model`, `trigger`, `input_tokens`, `cached_tokens`, `output_tokens`, `reasoning_tokens`, `credits`, `cost_usd`, `source`, `duration_sec`, `created_at`).
  - Zero-token collection via optional generic runner stdout extraction (plus optional per-runner regex in `runner_configs`), `POST /api/tasks/{id}/usage` / optional `report_usage` MCP tool, and optional operator-configured per-agent rates (`$/1M in`, `$/1M out`, `$/1M cached`; no hardcoded vendor pricing tables).
  - Attribute **both** worker execution and supervisor review turns to each task so total ROI reflects review-loop overhead.
  - Extend `get_metrics()` and the Metrics modal with `avg_tokens_per_task`, `avg_credits_per_task`, `avg_cost_usd`, and explicit **`usage_coverage`** (`n/total` tasks reported) so partial data never misleads routing decisions. Keep `first_pass_rate` as the primary quality gate.
  - Future evaluation additions: **task complexity/difficulty normalization** (so routing compares apples-to-apples across worker tiers) and **longitudinal 1st-pass trend charts across protocol rule versions** to measure whether approved rule updates improve quality over time.

### 7. Multi-Project Support (`Planned` — Design Agreed)
- **Status:** Designed (not yet implemented).
- **Architecture:** **Single AICrewDeck instance** with first-class `projects` (rather than multi-instance) so quotas, live presence, and machine-wide resource/port locks remain shared while milestones, tasks, and worktrees are isolated per project.
- **Scope split:**
  - **Machine-global:** `agents` (identity, profile, quota/429 state, global pause, presence), `resources` & `resource_leases`, CLI command templates, and global base `protocol_rules`.
  - **Project-scoped:** `projects(id, slug, name, repo_root, default_branch, worktree_mode, worktree_copy_files)`, `milestones` (`UNIQUE(project_id, number)`), `tasks` (via `milestone_id`), worktrees, `runner_configs` keyed by `(project_id, agent_name)`, and optional `project_rules` overrides.
- **Parallel projects & visibility:**
  - Switching the top-bar **Project Switcher** is strictly a **view change**—background projects keep running undisturbed.
  - Switcher dropdown shows live status dots per project (running / needs attention / idle) plus a background summary cue (`• N bg`). Global `🔔` Bell tags threads with `[Project]` so background escalations surface immediately.
- **Explicit controls (zero auto-hopping):**
  - Agents **only** claim tasks in the project they are explicitly assigned/started on—idle agents never jump across projects automatically.
  - Top-bar controls apply **only to the active project**: `Pause Project`, `▶ Start Project` / `■ Stop Project`, and the project's `Agent Strip` (per-project `▶/■` and `⏸/▶`). Global **`Pause All Projects`** remains in the `⚙` / switcher menu for maintenance, restarts, or emergency stops across every project.
  - Starting a project skips any agent already running on another project and surfaces a notice; explicit **Reassign** either moves idle agents immediately or **drains gracefully** (finishes the current task, then switches workspace; optional `Checkpoint & switch now` override).
- **Project-specific rules (zero-token repeat startups + human approval):**
  - Two-layer rules: global base rules + optional `project_rules(project_id, scope, agent_name?)` overrides/addenda.
  - `register_agent(project=...)` returns `project_rules_configured: true|false`; supervisors inspect project conventions **only** when `false` (0 extra tokens on subsequent launches) and submit overrides through the existing **Proposals** flow requiring human **Approve & Push** (plus a `No Overrides Needed` action).

### 8. Automatic Supervisor Failover & Failback (`Planned` — Design Agreed)
- **Status:** Designed (not yet implemented).
- **Problem:** When the primary supervisor hits a multi-hour quota exhaustion, swapping to a standby supervisor currently requires manually pausing the old runner, configuring/starting a new one, and handling `task.source_agent` ownership checks.
- **Proposed Design (single active baton + spawned on-demand):**
  - Keep `role="supervisor"` with per-project (or board-level) **`preferred_supervisor`** (exactly 1), ordered **`standby_supervisors`** (0+), and a single **`active_supervisor`** baton.
  - Relax task authorization (`db.py`) to allow `active_supervisor`, `task.source_agent`, or `human` so promoted standbys immediately review, activate, and approve open tasks without manual reassignment.
  - **Spawn on-demand (not always alive):** zero idle processes, zero accidental double-wakeups; reuses `_ManagedRunnerManager.start(...)` (~1–2s spawn) and graceful `CTRL_BREAK_EVENT` / `SIGTERM` stop.
  - **Failover trigger:** When `preferred_supervisor` hits `quota_exhausted` with cooldown **`> 10 min`** (or unknown after failed probes), wait ~10s for in-flight checkpoints, transfer baton to the first healthy standby, post 1 compact `board → standby` handoff summary (open tasks, checkpoints, pending reviews, open human questions), and spawn standby. Short rate limits (`≤ 10 min`) simply wait on primary.
  - **Graceful failback & anti-flapping:** When primary recovers (`PONG` probe passes, cooldown expires, or human clicks **Resume**), set `failback_pending = true` so standby finishes its current turn, posts a 3–5 line handoff note, and exits cleanly before returning the baton to `preferred` (minimum dwell time of `10 min` or current task completion to prevent flapping). While board state transfers directly via SQLite, the incoming supervisor may also ask the outgoing peer clarifying questions about in-flight nuances up to `settings.max_consult_rounds` (same bounded consult flow).
  - Pairs naturally with **#7 Multi-Project Support** (each project defines its own `preferred_supervisor` and standby list) and an opt-in toggle in `Settings → Workflow`.

## Deferred / Parked

### 9. Event-Driven Triage / "Scrum Master" Agent
- **Status:** Deferred (parked for now)
- **Rationale:** Routine monitoring (counting completed tasks, rotating supervisor sessions, checking heartbeats/SSE disconnects, expiring leases) belongs in deterministic backend/runner code (#1–#4 above), **not** an always-on LLM loop.
- **Where an LLM triage role *might* help later:** Only as an **exception-triggered** helper (not polling!) for ambiguous escalations—summarizing stalled milestones for the human, suggesting task splits, or flagging scope conflicts in incoming human direct messages.
