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

### 9. Quota-Aware Selection Policy, Pool Accounts & Simple Onboarding Wizard (`Planned` — Design Refined)
- **Status:** Proposed / refining (not yet scheduled).
- **Problem:** Operators with multiple CLI tools and separate billing accounts/API keys want transparent, vendor-agnostic rules that match each task (planning, design, implementation, tests, docs, review) to the right model/agent based on capability, complexity, availability, and **remaining pool quota**—plus a simple one-time onboarding flow instead of hand-writing runner commands.
- **Core Architectural Principles (General-Purpose, Zero Hardcoded Vendor Presets):**
  1. **Keep core execution roles strictly `supervisor` / `worker`:** Do **not** add a permanent third `orchestrator` daemon role. Onboarding is a **one-shot, stateless Setup Assistant** rule/invocation (using any operator-chosen CLI) that runs only when triggered inside the wizard and exits—zero idle processes or extra role complexity.
  2. **Deterministic first, LLM on demand (never polling):**
     - **Hybrid CLI discovery:** Python first scans `PATH` + common install locations against the bundled/user-editable CLI signature catalog (instant, 0 tokens). Optionally inside the wizard, a one-shot prompt asks the Setup Assistant to suggest/refresh the current top 10–20 AI coding CLIs as structured JSON (`name`, `binaries`, `install_hints`, `help_flag`, `models_flag`), merged with the local catalog without overwriting custom entries. Python **verifies every candidate locally** (`which` + common install dirs) so uninstalled or hallucinated CLIs are never marked discovered.
     - **Low-quota fallback detection:** Runs deterministically in backend code (`if pool remaining < threshold → compute best equivalent alternative across pools`). Never require an LLM to stay alive or poll quotas just to trigger a switch warning.
     - **LLM Setup Assistant** is used *only* on demand: (a) refreshing the candidate CLI catalog + parsing discovered CLI `--help` / `models` output into draft configs, and (b) proposing edits to the Selection Policy when the user asks in plain English.
  3. **Env-var-name secret isolation:** Operators install CLIs manually and place API keys in OS environment variables. `runner_configs` stores only optional **env var references / remappings** (e.g., mapping `PROVIDER_API_KEY` → `PROVIDER_API_KEY_ALT`), never raw secret values in SQLite, UI payloads, logs, or LLM prompts.
- **Proposed Data Model & Selection Algorithm (Transparent & Editable):**
  - **Quota Pools (`quota_pools`):** Group agents/models sharing one billing account, subscription, or API key (`name`, `billing_mode`: `subscription | free_window | metered_api`, `quota_status`, `quota_pct`, `window_req_limit`, `window_hours`, `unavailable_until`). If one agent in a pool hits `429`, sibling agents in that pool share cooldown state; independent pools stay green.
  - **Configurable Agent Ceiling:** Board settings `max_workers` and `max_supervisors` (soft/hard guardrails surfaced in onboarding and `Settings → Workflow`) prevent unbounded agent sprawl.
  - **Visible Selection Policy (configurable in `Settings`, editable by user *or* on-demand LLM):**
    - Stored as a versioned structured config in `settings` (alongside existing `protocol_rules` patterns): task-type weights, complexity-to-tier map, `pool_headroom` tie-breaking, `low_quota_warn_pct`, and switch mode (`confirm | auto_low_risk`).
    - **User + LLM editing:** Users can tweak fields directly in `Settings`, *or* give a plain-English instruction (e.g., *"prefer free pools for tests and warn to switch below 20% left"*). A one-shot LLM call returns a **proposed policy diff + rationale** validated against the policy schema and saved only after **human approval** (zero always-on LLM loop).
    - Inputs per task: `task_type` (`plan | design | implement | tests | docs | boilerplate | review`), `complexity` (`low | medium | high`), `capability_tags`, `est_context`.
    - Hard filters: agent `not paused`, pool `quota_status != 'exhausted'`, capabilities/context fit, role matches (`supervisor` for planning/design/review when available; `worker` for execution).
    - Scoring (transparent & tunable): `capability_match` + `tier_fit` + historical **`first_pass_rate`** (from `get_metrics()`) + **`pool_headroom`** (tie-breaker: when two pools score similarly, pick the pool with more quota remaining / lower recent usage).
    - **Explainability:** Surface the chosen agent/model and 1-line score breakdown on the task card (`Selected <agent> · <model> — tests match, 78% pool left, 92% 1st-pass`).
    - **Low-quota switch notice:** When a pool drops below a configurable threshold (e.g. `low_quota_warn_pct`), the backend deterministically identifies the closest cross-pool/cross-vendor alternative and posts a confirmation prompt (`board → human` / `supervisor`) before switching (or auto-switches when opted in by policy).
  - **Tiered Slot Strategy:** Supports both **fixed tier-named agents** sharing a `quota_pool` (works incrementally with existing `agents` / `get_metrics()`) and a future upgrade to **1 runner per pool with a `model_tiers` (`fast|medium|high`) map** (`{model}` template token, metrics grouped by `(agent, model)`).
- **Simple Two-Step Onboarding Wizard (UI):**
  - **Step 1 — Choose Setup Assistant:** Pick any installed CLI/agent (optional; wizard also works manually without an LLM) to act as the one-shot onboarding helper.
  - **Step 2 — Discover & Confirm:**
    - Left pane: Curated, operator-extensible catalog of known CLI signatures (capped, e.g. top ~20 generic CLI entries loaded from data/config, **not** hardcoded vendor routing logic) with **locally discovered CLIs promoted to the top in bold**, plus a **"+ Add CLI manually"** input for anything not discovered.
    - Clicking **Analyze with Setup Assistant** sends discovered CLI metadata (`--help`, `models` output, capped instructions) to the Setup Assistant once, returning structured draft configs (`role`, `model`, `tier`, `capabilities`, `quota_pool`, `env` var names, `cmd` template) obeying the configured agent ceiling.
    - Right pane: Per-agent review cards with explicit **Confirm / Edit / Skip** per agent before writing to `agents`, `runner_configs`, and `quota_pools`.
- **Anti-Goals:**
  - Never let an LLM shell-spawn peer worker CLIs directly outside `agent_runner.py`.
  - Never maintain a parallel `agents-registry.json` alongside SQLite.
  - Never store raw API keys in SQLite or pass them to the Setup Assistant.
  - Never put a rate-capped free-window model inside a polling loop or auto-promote unverified models to primary `supervisor`.

### 10. One-Command Packaging & CLI (`pip install ai-crew-deck` → `ai-crew-deck start`) (`Planned`)
- **Status:** Proposed (not yet implemented; no `pyproject.toml` exists yet).
- **Problem:** Current setup requires cloning the repo, installing `backend/requirements.txt`, optionally building `frontend/dist`, and running `uvicorn main:app` manually—high friction for first-time open-source users.
- **Proposed Design:**
  - Add `pyproject.toml` (hatchling/setuptools) packaging `backend/` as the `ai_crew_deck` package, shipping `backend/default_rules/*.md` and prebuilt `frontend/dist/` assets inside the wheel (zero Node.js required for end users).
  - Add console script entry point `ai-crew-deck`:
    - `ai-crew-deck start [--host 127.0.0.1] [--port 8000] [--db <path>] [--no-browser]` — starts FastAPI/uvicorn serving the bundled UI, creates a default per-user data directory (`~/.aicrewdeck/aicrewdeck.db` or platform equivalent unless `AICREWDECK_DB` / `--db` is set), and opens the browser.
    - `ai-crew-deck mcp` — launches the stdio MCP server (`mcp_server.py`) cleanly without needing repo-relative paths in MCP configs!
    - `ai-crew-deck runner ...` — launches `agent_runner.py` directly.
    - `ai-crew-deck version` / `doctor` — prints version and checks optional local prerequisites (`git`, Python, DB path, configured CLIs).
  - GitHub Actions release workflow: build `frontend/dist`, build sdist + wheel, verify smoke start, and publish to PyPI on version tags (`v*`).
  - Update `README.md` Quick Start once published on PyPI (keeping current source-run instructions under "Development").

## Deferred / Parked

### 11. Event-Driven Triage / "Scrum Master" Agent
- **Status:** Deferred (parked for now; classifier subset folded into **#9** as an optional one-shot intake/onboarding step)
- **Rationale:** Routine monitoring (counting completed tasks, rotating supervisor sessions, checking heartbeats/SSE disconnects, expiring leases) belongs in deterministic backend/runner code (#1–#4 above), **not** an always-on LLM loop.
- **Where an LLM triage role *might* help later:** Only as an **exception-triggered** helper (not polling!) for ambiguous escalations—summarizing stalled milestones for the human, suggesting task splits, or flagging scope conflicts in incoming human direct messages.
