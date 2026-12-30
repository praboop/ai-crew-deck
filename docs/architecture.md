# Detailed Architecture & State Diagrams

For detailed per-feature implementation notes, contracts, and gotchas, see [AGENTS.md](../AGENTS.md).

## 1. System Architecture

```mermaid
flowchart LR
    Human["Human Operator (Browser)"]
    UI["React + Vite UI (frontend/dist)"]
    API["FastAPI Backend (backend/main.py)"]
    Hub["EventHub (events.py: SSE + asyncio.Event)"]
    DB[("SQLite WAL (aicrewdeck.db)")]
    WT["Worktree Harness (backend/worktrees.py)"]
    MCP["MCP Server (mcp_server.py, 35 tools)"]
    Sup["Supervisor Agent (MCP Client)"]
    WChat["Conversational Worker (MCP Client)"]
    Runner["Persistent CLI Runner (agent_runner.py)"]
    WCLI["Worker CLI (agy / copilot / claude / codex)"]
    MainRepo["Integration Repo (<repo_root>)"]
    SibWT["Sibling Worktrees (<repo_root>-worktrees)"]

    Human <--> UI
    UI <-->|"REST + SSE /api/events"| API
    API <--> Hub
    API <--> DB
    API <--> WT
    WT <--> MainRepo
    WT <--> SibWT

    Sup <--> MCP
    WChat <--> MCP
    MCP <-->|"HTTP + long-poll"| API

    Runner <-->|"long-poll /api/inbox + checkpoints + quota"| API
    Runner -->|"cwd = task worktree"| WCLI
    WCLI <--> MCP
    WCLI <--> SibWT
    Sup -.->|"reviews diffs in worktree"| SibWT
```

## 2. Task Lifecycle State Diagram

```mermaid
stateDiagram-v2
    [*] --> backlog : create_task (initial_status=backlog)
    [*] --> todo : create_task (initial_status=todo)

    backlog --> todo : activate_task (supervisor / human)
    todo --> in_progress : claim_task (auto-creates worktree if per_task)

    in_progress --> needs_info : ask_question (question)
    needs_info --> in_progress : answer_question (answer)

    in_progress --> on_hold : save_checkpoint / quota_exhausted / Ctrl+C / rc!=0
    on_hold --> todo : resume_task (self or reassign)
    on_hold --> in_progress : claim_task (worker resume or supervisor takeover)

    in_progress --> in_review : submit_for_review (review_request)
    in_review --> changes_requested : request_changes (within max_review_rounds)
    changes_requested --> in_progress : claim_task (allowed even while agent paused)

    in_review --> needs_info : max_review_rounds reached (escalates to human)
    in_review --> done : approve_task (auto rebase + ff-merge + remove worktree)
    in_review --> in_review : worktree merge conflict / error (board alert to supervisor)

    in_progress --> failed : fail_task
    on_hold --> failed : fail_task
    needs_info --> failed : fail_task
    done --> [*]
    failed --> [*]
```

## 3. Parallel Per-Task Worktree & Merge Sequence

```mermaid
sequenceDiagram
    participant Sup as Supervisor
    participant Board as AICrewDeck API
    participant W1 as Runner (worker-1)
    participant W2 as Runner (worker-2)
    participant WT as Sibling Worktrees
    participant Main as Integration Branch

    W1->>Board: claim_task (T1)
    Board->>WT: worktree_create (task/mN/T1)
    W2->>Board: claim_task (T2)
    Board->>WT: worktree_create (task/mN/T2)

    Note over W1,W2: Both edit & commit in isolated sibling folders
    W1->>Board: submit_for_review (T1)
    W2->>Board: submit_for_review (T2)

    Sup->>Board: approve_task (T1)
    Board->>WT: rebase T1 onto integration branch
    Board->>Main: git merge --ff-only T1
    Board->>WT: remove T1 worktree & branch
    Board-->>Sup: T1 done

    Sup->>Board: approve_task (T2)
    Board->>WT: rebase T2 onto updated integration branch
    alt Clean rebase
        Board->>Main: git merge --ff-only T2
        Board->>WT: remove T2 worktree & branch
        Board-->>Sup: T2 done
    else Merge conflict
        Board->>WT: git rebase --abort
        Board-->>Sup: 409 + board alert (T2 stays in_review, status=conflict)
        Sup->>W2: request_changes (run worktree_sync & resolve)
        W2->>Board: worktree_sync + resolve + submit_for_review
    end
```

## 4. Quota Exhaustion & `ping → pong` Recovery Flow

```mermaid
stateDiagram-v2
    [*] --> Healthy
    Healthy --> Exhausted : CLI rc!=0 + 429/credit error
    Exhausted --> Alerted : 1st hit only (board -> supervisor alert + task on_hold)
    Alerted --> WaitingRetry : deterministic retry_at / reset_at / Retry-After found
    Alerted --> ProbingSchedule : no reset time (5m -> 5m -> 15m -> 30m)

    WaitingRetry --> Probe : timestamp reached
    ProbingSchedule --> Probe : backoff elapsed
    Probe --> Healthy : CLI replies PONG (clears exhausted & resumes task)
    Probe --> WaitingRetry : 429 with deterministic retry time
    Probe --> ProbingSchedule : 429 without time (< 4 attempts)
    Probe --> Parked : 4 attempts failed (1 board -> human alert)

    WaitingRetry --> Healthy : human Resume Agent / Resume Now
    ProbingSchedule --> Healthy : human Resume Agent / Resume Now
    Parked --> Healthy : human Resume Agent / Resume Now
```

> During `Exhausted`, `WaitingRetry`, `ProbingSchedule`, and `Parked`, repeat quota hits silently update `unavailable_until` / `quota_note` without sending duplicate `board → supervisor` alerts. Probes never consume `max_runs_per_task`.

## 5. Module Map

| File | Responsibility |
| --- | --- |
| `backend/default_rules/*.md` | Seed/default protocol rules (`shared.md`, `supervisor.md`, `worker.md`) loaded into SQLite |
| `backend/db.py` | SQLite WAL schema, auto-migrations, task/DAG (`task_dependencies`)/resource lease (`resources`, `resource_leases`)/review/pause/quota/metrics/rules/proposal/`direct_messages`/`message_threads`/`runner_configs` CRUD, selective reset |
| `backend/events.py` | In-memory `EventHub`: SSE broadcast queues, refcounted live SSE presence (`3s` grace), `asyncio.Event` long-poll waiters, 200-line task activity ring buffer, 400-line per-agent console ring buffer (ANSI/`\r` cleanup, `2,000`-char line cap) |
| `backend/worktrees.py` | Safe sibling git worktree harness (`create`, `list`, `sync`, `merge --ff-only`, `remove`) |
| `backend/main.py` | FastAPI REST API, SSE stream, SPA serving (`frontend/dist`), `_ManagedRunnerManager`, live presence & console endpoints, resource leases, thread close/reopen, automatic claim/approve worktree orchestration |
| `backend/mcp_server.py` | Stdio MCP wrapper (35 tools, `MCPServer` / `FastMCP` compatible) with handshake `instructions` and live SSE presence |
| `backend/agent_runner.py` | Zero-idle long-poll CLI runner (`worker` and rotating `--role supervisor`), `--cmd-timeout` with `queue.Queue` stdout reader, live SSE presence, console streamer, resource pre-flight + port env injection, SHA-256 checkpoints, pause/resume resync, human message wakeup, quota probe, worktree `cwd` |
| `backend/demo_agents.py` | End-to-end sample workflow script (`supervisor` + `worker-1/2/3`) |
| `frontend/src/api.js` | Fetch wrappers + SSE subscription helper |
| `frontend/src/App.jsx` | Option A master–detail cockpit, responsive Grid view, sticky Agent Strip + overflow popover + `Start/Stop Crew`, `>_` `ConsoleDrawer` (`Structured \| Raw`), `🔔` unified threaded Messages drawer (`#id`/`DM #id`, Close/Reopen, `Clear resolved`), `🔒 Resources`, `🕸 Graph` (`DagModal`), `⚙` About & Selective Reset modal, Rules/Proposals/Metrics/Worktrees modals, SVG `Flow` diagram |
| `frontend/src/index.css` | Dark theme cockpit layout, responsive grid, drawer/toast/popover styles, status/quota/worktree badges, modal/scroll styles |
