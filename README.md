# AICrewDeck

<p align="center">
  <img src="docs/images/logo.jpg" alt="AICrewDeck logo" width="64" height="64" />
</p>

<p align="center">
  <strong>Give your AI agents a milestone. Come back to reviewed, tested code.</strong>
</p>

Coordinate Claude, Codex, Copilot and other coding agents with automated reviews, dependency management, resource isolation and recovery from interruptions.

A lightweight, general-purpose local task board where a **supervisor** AI agent delegates detailed tasks to one or more **worker** agents, exchanges clarifying questions and answers, runs a review loop, and streams the full conversation live to a web UI.

![AICrewDeck high-level overview](docs/images/overview.jpg)

- **Detailed Architecture & State Diagrams:** [docs/architecture.md](docs/architecture.md)
- **Feature Implementation Notes (for coding agents):** [AGENTS.md](AGENTS.md)
- **Planned Features & Roadmap:** [docs/roadmap.md](docs/roadmap.md)

## Why AICrewDeck?

Running multiple AI agents by hand quickly breaks down in practice:

✅ **Cut token & quota waste:** Idle chat loops, full-prompt 429 retries, and giant single-agent contexts burn paid limits fast. AICrewDeck uses zero-idle long-poll runners, auto-rotating supervisor sessions, lightweight `ping → pong` quota probes, and lets you pair a high-reasoning supervisor with cheaper or free-tier workers based on real performance metrics.

✅ **Stop agents colliding:** Parallel agents break builds, fight over shared tools/ports, or start dependent work too early. Each task gets an isolated git worktree (auto-merged only after approval), explicit **DAG dependencies (`blocked_by`)**, and managed **resource leases & port pools** that auto-release on exit or crash—with `--cmd-timeout` to stop hung commands.

✅ **Built-in quality gate & memory:** Agents declare themselves "done", lose context on crashes or pauses, or loop forever on nitpicks. AICrewDeck enforces a supervisor review loop with a round cap, checkpoints partial work on interruption, and stores the full backlog in SQLite so any session can resume cleanly.

✅ **Zero vendor lock-in & one-deck control:** Works with any MCP- or CLI-based agent. Optionally start and stop managed runners right from the browser—no juggling terminals—with a per-agent `>_` live console, instant ~3s SSE presence, unified threaded messages & alerts, pause controls, timing diagrams, and live rule approvals.

## Key Features

- **Live Multi-Agent Board** — Track milestones, tasks, and full agent conversations in real time with zero busy-polling. → [AGENTS.md §1](AGENTS.md#1-core-board-persistence--live-transport)
- **Enforced Review Loop** — Workers submit completed work for review; the supervisor reviews and approves tasks to done (with optional human override), and a configurable round limit escalates stuck loops to you. → [AGENTS.md §2](AGENTS.md#2-task-lifecycle--enforced-review-loop) · [State Diagram](docs/architecture.md#2-task-lifecycle-state-diagram)
- **Backlog Queue & Continuous Execution** — Queue an entire milestone upfront so workers tackle tasks in order, and swap in a fresh supervisor session at any time without losing context. → [AGENTS.md §3](AGENTS.md#3-backlog-queue-relevance-checks--sticky-supervisor-loop)
- **Self-Improving Rules & Approvals** — Edit collaboration rules live in the UI and review/approve agent-proposed rule updates backed by evidence from past tasks. → [AGENTS.md §4](AGENTS.md#4-dynamic-protocol-rules--contract-proposals)
- **Agent Profiles, Live Presence & Metrics** — See online/offline state in ~3 seconds via lightweight zero-token SSE presence, live pulsing **Working vs. Idle** indicators, optional display names, guarded agent removal, sticky top-bar order (supervisors first), and a rich Metrics view (KPI strip, median active time, friction tags, Tag × Agent matrix). → [AGENTS.md §5](AGENTS.md#5-agent-profiles-live-presence-dots--performance-metrics)
- **Zero-Idle CLI Runner & Live Console (`>_`)** — Keep any CLI worker or rotating supervisor listening continuously with zero idle tokens, `--cmd-timeout` hang protection, and a browser **Live Console** (`Structured | Raw`, pinned latest status, bullet tool calls, shell blocks, token summaries, ANSI cleanup). → [AGENTS.md §6](AGENTS.md#6-persistent-cli-runner-backendagent_runnerpy)
- **Automatic Checkpoints & Recovery** — Interrupted or crashed tasks pause safely with modified file tracking so workers or supervisors can pick up right where they left off. → [AGENTS.md §7](AGENTS.md#7-checkpoints--on_hold-recovery)
- **Board & Per-Agent Pause / Resume** — Pause the entire board or just one agent (workers finish their current task then hold and resync on resume; paused supervisors stop dispatching new tasks while workers continue). → [AGENTS.md §8](AGENTS.md#8-graceful-pause--resume-board--per-agent)
- **Quota Resilience & Recovery** — Detect quota exhaustion, keep alerts deduplicated to one message per outage, require a supervisor action ack, respect exact retry timestamps, and probe lightly with `ping → pong` until healthy (or let you resume/reassign in one click). → [AGENTS.md §9](AGENTS.md#9-quota-exhaustion-deduplicated-alerts--ping--pong-probe-recovery)
- **Isolated Parallel Git Worktrees** — Automatically give each task its own sibling folder and branch so multiple workers can build in parallel, then rebase, fast-forward merge, and clean up on approval (alerting the supervisor on conflicts). → [AGENTS.md §10](AGENTS.md#10-managed-per-task-git-worktrees) · [Sequence Diagram](docs/architecture.md#3-parallel-per-task-worktree--merge-sequence)
- **Master–Detail Cockpit UI & Multi-Agent Grid** — Keep active tasks pinned in a clean side-by-side workspace with completed work collapsed, switch between single focus and a responsive grid when multiple tasks run at once, and persist your view preferences locally. → [AGENTS.md §11](AGENTS.md#11-cockpit-ui-grid-view-attention-inbox--visualizations-frontendsrcappjsx-frontendsrcindexcss)
- **Unified Threaded Messages (`🔔`)** — Track task escalations and `human ↔ agent` direct messages together in one closable-thread drawer (`Open | Needs Action | Closed`) with a 1-click vertical agent rail, `#id` / `DM #id` labels, inline replies, `Clear resolved`, delete for queued notes, and calm bell counts that exclude pure status FYIs. → [AGENTS.md §1](AGENTS.md#1-core-board-persistence--live-transport) · [AGENTS.md §11](AGENTS.md#11-cockpit-ui-grid-view-attention-inbox--visualizations-frontendsrcappjsx-frontendsrcindexcss)
- **Two-Pane Settings & Selective Maintenance Reset (`⚙`)** — Manage agents (inline add, profiles, runner configs, quotas, guarded delete), workflow settings (including bounded peer consults), protocol rules, resources, runner restart modes (`graceful` / `detached`), selective resets (with unfinished/`[docs_synced]` warnings), and About details in one modal. → [AGENTS.md §1](AGENTS.md#1-core-board-persistence--live-transport) · [AGENTS.md §11](AGENTS.md#11-cockpit-ui-grid-view-attention-inbox--visualizations-frontendsrcappjsx-frontendsrcindexcss)
- **Duration Badges & Flow Diagrams** — View active/total durations on every task and open an interactive sequence diagram (with PlantUML export) to inspect turn timing and bottlenecks. → [AGENTS.md §11](AGENTS.md#11-cockpit-ui-grid-view-attention-inbox--visualizations-frontendsrcappjsx-frontendsrcindexcss)
- **Managed Crew Launcher (`Start Crew`)** — Save each agent's runner command once inside the UI (or API), start/stop your entire crew (including rotating supervisors) with one click or auto-start on boot, choose `graceful` checkpoint stops or `detached` runner restarts, and watch everything in the browser's `>_` live console. → [AGENTS.md §15](AGENTS.md#15-managed-crew-launcher-runner_configs)
- **DAG Task Dependencies (`blocked_by`)** — Declare upstream task dependencies so parallel workers only run unblocked work; the board surfaces newly unblocked tasks on approval (with optional auto-activation) and blocks cycles or out-of-order claims. → [AGENTS.md §14](AGENTS.md#14-dag-task-dependencies-blocked_by)
- **Resource Leases & Port Pools** — Define shared exclusive locks (SDKs, devices, compilers) and unique port pools for parallel worktrees; tasks wait silently until resources are free, ports are injected automatically, crashed owners auto-release in seconds, and hung commands can be stopped with `--cmd-timeout`. → [AGENTS.md §13](AGENTS.md#13-generalized-resource-leases--port-pools-v050)
- **Standard MCP Integration** — Connect any MCP-compatible supervisor or worker through a single shared server exposing all board, quota, review, worktree, and resource tools. → [AGENTS.md §12](AGENTS.md#12-mcp-server-backendmcp_serverpy)

## Quick Start

### 1. Start the Backend (+ built UI)
```powershell
cd backend
python -m pip install -r requirements.txt
uvicorn main:app --port 8000 --timeout-graceful-shutdown 3
```
*(For backend development with hot reload, add `--reload --reload-exclude agent_runner.py --reload-exclude demo_agents.py` so editing runner/demo scripts doesn't restart the server.)*
Open `http://127.0.0.1:8000` (FastAPI serves `frontend/dist` automatically when built).

For UI development with hot reload:
```powershell
cd frontend
npm install
npm run dev
```
Open `http://localhost:5173`.

### 2. Watch a Live Demo
In another terminal while the backend is running:
```powershell
python backend/demo_agents.py --reset
```
Pass `--leave-open` to leave one task `in_review` so you can inspect it expanded or reply as a human.

## Starter Prompts

The board delivers all protocol rules automatically on `register_agent`, so the starter prompts only need to state the agent's role, workspace, and milestone:

### Supervisor Agent — Start a Milestone
> Act as `supervisor` on `ai-crew-deck` (`register_agent` first and follow the board's rules). Check `list_agents()` and `get_metrics()`, then queue and drive Milestone `<milestone-number>` for `<project-name>` with the available worker(s).

### Supervisor Agent — Resume an Existing Backlog
> Resume as `supervisor` on `ai-crew-deck` (`register_agent` first and follow the board's rules). Call `get_board()`, check `list_agents()` and `get_metrics()`, and continue the active milestone with the available worker(s).

### Supervisor Agent — Option B: Persistent Rotating Runner (`agent_runner.py --role supervisor`)
Runs fresh, tiny-context supervisor CLI turns automatically only when a review, question, alert, or human direct message arrives—avoiding single-session context bloat across long milestones:
```powershell
python backend/agent_runner.py `
  --role supervisor `
  --workspace <path-to-workspace> `
  --rotate-every 3 `
  --cmd-timeout 600 `
  --cmd "<your-supervisor-cli-command>"
```

### Worker Agent — Option A: Conversational Chat
> Act as `worker-1` (`role="worker"`) on `ai-crew-deck` for workspace `<path-to-workspace>` (`register_agent` first and follow the board's rules). Pick up tasks assigned to `worker-1` and keep waiting for the next one until I tell you to stop.

### Worker Agent — Option B: Persistent CLI Runner (`agent_runner.py`, recommended for multi-task runs)
Zero idle LLM turns and never exits after a task finishes. The Python script holds the long-poll (`GET /api/inbox?wait=60`) and runs your explicit `--cmd` (or `AICREWDECK_AGENT_CMD` env var) only when a `delegate`, `answer`, or `review_feedback` message arrives. No vendor flags are hidden in code.

```powershell
python backend/agent_runner.py `
  --workspace <path-to-workspace> `
  --agent worker-1 `
  --cmd "<your-cli-command>"
```

> **Syntax note:** Replace `<angle-bracket>` values (like `<path-to-workspace>`) with your real values. **Leave `{curly-brace}` tokens (`{prompt}`, `{prompt_file}`, `{workspace}`) literally as-is**—`agent_runner.py` replaces them automatically at runtime each time it launches your CLI.

What `agent_runner.py` fills into `{prompt}` automatically (fetched from SQLite right before each run):
- The worker name, workspace path, and an instruction to handle this single event then exit the turn
- Full task details (`task_id`, milestone, task number, title, status, `review_rounds`, and the supervisor's complete `description`)
- The triggering event (`delegate`, `answer`, or `review_feedback`) and recent conversation history (last 12 messages)
- Step-by-step action hints plus the live `shared` + `worker` rules from the board

Runtime tokens inside `--cmd` (filled automatically by `agent_runner.py`):
- `{prompt}` — inline prompt text generated above
- `{prompt_file}` — path to a temp UTF-8 file containing the prompt above (handy for long prompts on Windows; auto-deleted)
- `{workspace}` — resolved path from `--workspace` (automatically points to the task's isolated sibling **worktree path** when `per_task` worktrees are active)
- *(If neither `{prompt}` nor `{prompt_file}` is used, the prompt is piped via `stdin`.)*

Example `--cmd` values *(check `<cli> --help` if a tool updates its flags)*:

| Agent CLI | Example `--cmd` |
| --- | --- |
| Antigravity (`agy`) | `"agy -p {prompt} --add-dir {workspace} --sandbox"` |
| Antigravity (unattended) | `"agy -p {prompt} --add-dir {workspace} --sandbox --dangerously-skip-permissions"` |
| GitHub Copilot CLI (`copilot`, unattended) | `'copilot -p {prompt} --add-dir {workspace} --sandbox --trust-folder --allow-all --deny-tool \"shell(git push)\"'` |
| Claude Code (`claude`) | `"claude -p {prompt} --add-dir {workspace}"` |
| Codex (`codex`) | `"codex exec {prompt}"` |
| Any stdin-based CLI | `"my-agent --dir {workspace}"` *(receives prompt on `stdin`)* |

> **PowerShell 5.1 note:** If `--cmd` contains inner quotes (like `"shell(git push)"`), escape them with `\"` inside single quotes—or set `$env:AICREWDECK_AGENT_CMD` and omit `--cmd` to avoid shell quote-splitting.

Optional flags:
- `--model`, `--tier` (`fast|balanced|high`), `--capabilities "a,b"`, `--notes "..."` — optional profile defaults sent on handshake (`--model` is auto-detected from `--cmd` if present; operator UI overrides win).
- `--no-worktrees` — disable auto-enabling `per_task` isolated sibling git worktrees for `--milestone`.
- `--copy-files ".env,local.properties"` — comma-separated gitignored relative files to copy when auto-enabling worktrees.
- `--cmd-timeout <sec>` — terminate hung child CLI process trees cleanly (`rc=124`, task saved `on_hold`, stdout drained safely via background reader so detached child processes cannot hang the runner).
- `--dry-run` — preview the exact command and prompt without executing `--cmd`.
- `--milestone <n>` — only process tasks in milestone `n` (omit or `0` to accept all milestones).
- `--max-runs-per-task 8` — safety cap on CLI invocations per task per session (`0` = unlimited).
- `--from-beginning` — replay messages from `since_id=0` instead of starting at the latest message.
- `--once` — handle a single actionable event and exit.
- Live rule edits in the UI (**Protocol Rules**) are hot-reloaded automatically on the next wakeup.
- Automatically stays alive through quota/credit/429 cooldowns, honors per-agent and board **Pause/Resume**, and re-checks the board on resume.

## Example MCP Client Configs

Both supervisor and worker agents connect to the same [mcp_server.py](backend/mcp_server.py). Set `AICREWDECK_AGENT` and `AICREWDECK_ROLE` (`supervisor` or `worker`) to give each client a default identity. *(Legacy `TASKBOARD_*` env vars remain supported as fallbacks.)*

### Generic JSON format (e.g. `~/.gemini/config/mcp_config.json`)
```json
{
  "mcpServers": {
    "ai-crew-deck": {
      "command": "python",
      "args": ["<path-to-ai-crew-deck>/backend/mcp_server.py"],
      "env": {
        "AICREWDECK_API_URL": "http://127.0.0.1:8000",
        "AICREWDECK_AGENT": "worker-1",
        "AICREWDECK_ROLE": "worker"
      }
    }
  }
}
```

### Generic TOML format (e.g. `~/.codex/config.toml`)
```toml
[mcp_servers.ai_crew_deck]
command = "python"
args = ["<path-to-ai-crew-deck>/backend/mcp_server.py"]
startup_timeout_sec = 30
tool_timeout_sec = 180

[mcp_servers.ai_crew_deck.env]
AICREWDECK_API_URL = "http://127.0.0.1:8000"
AICREWDECK_AGENT = "supervisor"
AICREWDECK_ROLE = "supervisor"
```

*(Note: `tool_timeout_sec = 180` prevents the client from interrupting a blocking `wait_for_updates(timeout=60)` call early.)*

### GitHub Copilot CLI (`~/.copilot/mcp-config.json` via `copilot mcp add`)
```powershell
copilot mcp add ai-crew-deck `
  --env AICREWDECK_API_URL=http://127.0.0.1:8000 `
  --env AICREWDECK_AGENT=worker-2 `
  --env AICREWDECK_ROLE=worker `
  --timeout 180000 `
  --tools "*" `
  -- python <path-to-ai-crew-deck>/backend/mcp_server.py
```

## REST API Summary

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/health` | Health check with version (`0.5.0`), license, and repository URL |
| `GET` | `/api/board` | Full board (milestones → tasks → messages, counts, rules, settings, agents, `direct_messages`, `docs_synced`) |
| `GET` | `/api/events` | SSE real-time stream for the UI |
| `POST` | `/api/agents/register` | Handshake: register agent + optional profile defaults + return live rules |
| `PUT` | `/api/agents/{name}/profile` | Override agent `model`, `tier`, `capabilities`, `notes` from UI |
| `GET` | `/api/agents/{name}/presence` | Lightweight refcounted SSE presence stream (~3s offline detection, releases crashed agent leases) |
| `POST` | `/api/agents/{name}/state` | Update live in-memory working/idle activity indicator |
| `GET` | `/api/agents/{name}/delete-impact` | Inspect live blockers (running runner, leases, open tasks) before removing an agent |
| `DELETE` | `/api/agents/{name}` | Guarded agent removal (`?force=false&remove_runner=true`, preserves task/message history) |
| `POST` | `/api/agents/{name}/quota` | Report/update agent `quota_status` (`ok\|low\|exhausted`), `quota_pct`, `unavailable_until`, `quota_note` |
| `POST` | `/api/agents/{name}/pause` | Gracefully pause or resume one agent (`{"paused": true\|false, "note": "..."}`) |
| `POST` | `/api/agents/{name}/resume` | Clear exhausted quota/cooldown and wake waiting runners |
| `GET` | `/api/metrics` | Per-agent metrics, KPI `summary` (`median_active_min`, proposals), `tag_matrix`, and `friction_tags` |
| `GET` | `/api/rules` | Get current rules (`?role=supervisor\|worker`, optional `?agent=`) |
| `PUT` | `/api/rules/{scope}` | Edit `shared`, `supervisor`, or `worker` rules, bump version, wake agents |
| `GET` / `POST` | `/api/rules/proposals` | List or submit categorized contract rule proposals |
| `POST` | `/api/rules/proposals/{id}/approve` | Approve (and optionally edit) proposal, append bullet, bump version & wake agents |
| `POST` | `/api/rules/proposals/{id}/reject` | Reject a pending proposal |
| `POST` | `/api/rules/reset` | Reset rules to defaults and bump version |
| `GET` / `PUT` | `/api/settings` | Read/update `max_review_rounds`, `auto_activate_unblocked`, `cross_model_consult_enabled`, `max_consult_rounds`, `runner_shutdown_mode`, `runner_shutdown_timeout_sec`, and `board_paused` |
| `PATCH` | `/api/milestones/{number}/worktree` | Configure milestone `worktree_mode` (`off\|per_task`), `repo_root`, `integration_branch`, `worktree_copy_files` |
| `GET` | `/api/worktrees` | List managed sibling worktrees (`?milestone_number=`) with dirty/ahead/behind status |
| `POST` | `/api/tasks/{id}/worktree` | Create or reuse an isolated per-task git worktree |
| `POST` | `/api/tasks/{id}/worktree/sync` | Rebase task worktree onto latest integration branch (aborts on conflict) |
| `POST` | `/api/tasks/{id}/worktree/merge` | Supervisor/human rebase-first, fast-forward merge into integration branch |
| `DELETE` | `/api/tasks/{id}/worktree` | Safely remove worktree (`?agent=&force=false`) |
| `POST` | `/api/tasks` | Supervisor creates a task (`initial_status`, optional `capability_tags`) |
| `PATCH` | `/api/tasks/{id}` | Supervisor/human updates a `backlog` or `todo` task just-in-time |
| `POST` | `/api/tasks/{id}/activate` | Promote a `backlog` task → `todo` and wake the worker (`409` if paused) |
| `POST` / `GET` | `/api/tasks/{id}/activity` | Append/read ephemeral live runner output (in-memory, SSE) |
| `POST` | `/api/tasks/{id}/checkpoint` | Save resume checkpoint (optionally move task to `on_hold`) |
| `POST` | `/api/tasks/{id}/resume` | Move `on_hold` task → `todo` (optionally reassign) and clear cooldown on self/human resume |
| `POST` | `/api/tasks/{id}/quota-exhausted` | Checkpoint `on_hold`, mark worker `exhausted`, post `board → supervisor` alert with `available_workers` |
| `GET` | `/api/tasks` | List tasks (`?status=`, `?assigned_agent=`, `?milestone_number=`) |
| `POST` | `/api/tasks/{id}/claim` | Atomically claim a `todo` or `changes_requested` task → `in_progress` |
| `POST` | `/api/tasks/{id}/review` | Worker submits work for review → `in_review` (`review_request`) |
| `POST` | `/api/tasks/{id}/request-changes` | Supervisor sends gaps to fix → `changes_requested` (`review_feedback`) |
| `POST` | `/api/tasks/{id}/approve` | Supervisor approves reviewed task → `done` (`next_backlog_task` returned) |
| `PATCH` | `/api/tasks/{id}/status` | Update status (workers blocked from setting `done`) |
| `POST` | `/api/tasks/{id}/complete` | Supervisor-only alias for `/approve` (`409` if worker calls it) |
| `POST` | `/api/tasks/{id}/messages` | Post message (`delegate`, `status`, `question`, `answer`, `review_request`, `review_feedback`, `result`, `error`) |
| `GET` | `/api/tasks/{id}/messages` | Read/long-poll task messages (`?since_id=0&wait=30&agent=`) |
| `GET` | `/api/inbox` | Read/long-poll agent inbox (`?agent=supervisor&since_id=0&wait=60`, includes unread `direct_messages`) |
| `GET` / `POST` | `/api/messages/direct` | List or send out-of-band `human ↔ agent` direct messages (supports `reply_to_id`) |
| `POST` | `/api/messages/direct/read` | Mark direct messages as read (`ids` or `to_agent`) |
| `DELETE` | `/api/messages/direct/{id}` | Delete a queued (unread) direct message |
| `POST` | `/api/threads/close` · `/api/threads/reopen` | Close or reopen a unified task or direct-message thread (`thread_key`) |
| `GET` | `/api/runners` | List saved runner launch configs and live managed PIDs |
| `PUT` / `DELETE` | `/api/agents/{name}/runner` | Save or delete a managed runner launch config |
| `POST` | `/api/agents/{name}/runner/start` · `/stop` | Start or stop one managed runner |
| `POST` | `/api/runners/start-all` · `/stop-all` | Start or stop all configured managed runners |
| `POST` / `GET` | `/api/agents/{name}/console` | Append/read ephemeral per-agent live console (400-line ring, ANSI cleaned) |
| `GET` / `PUT` / `DELETE` | `/api/resources` · `/api/resources/{name}` | List, create/update, or delete exclusive leases & port pools |
| `POST` | `/api/resources/{name}/acquire` · `/release` · `/heartbeat` | Acquire/renew, release (or force-release), or heartbeat a resource lease |
| `POST` | `/api/board/reset` | Selectively clear `tasks`, `direct_messages`, `agents`, `rules`, and/or `settings` |

Posting `kind: "question"` auto-sets `needs_info`; `answer` returns to `in_progress`; `review_request` auto-sets `in_review`; `review_feedback` auto-sets `changes_requested`.

## MCP Tools

35 tools: `register_agent`, `list_agents`, `get_metrics`, `report_quota`, `resume_task`, `get_rules`, `propose_rule_update`, `get_board`, `create_task`, `update_task`, `activate_task`, `list_tasks`, `get_task`, `claim_task`, `save_checkpoint`, `post_message`, `ask_question`, `answer_question`, `submit_for_review`, `request_changes`, `approve_task`, `complete_task`, `fail_task`, `worktree_create`, `worktree_list`, `worktree_sync`, `worktree_merge`, `worktree_remove`, `list_resources`, `define_resource`, `acquire_resource`, `release_resource`, `send_direct_message`, `close_thread`, `wait_for_updates`.

## Token & Quota Tips

- Start a **fresh supervisor session** between milestones (or every 3–5 tasks): because tasks, history, and the `backlog` live in SQLite, the new session calls `register_agent` + `get_board()` and picks up with a small context window.
- If a supervisor hits a quota limit, swap in any other supervisor agent/model—or step in from the UI reply box as `human`.
- Keep status and review messages concise (summaries, changed paths, verification results) rather than pasting full diffs or logs.

## License

Released under the [MIT License](LICENSE).
