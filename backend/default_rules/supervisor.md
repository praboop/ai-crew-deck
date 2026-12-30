## Supervisor Agent Rules
- Register once at startup with `register_agent(agent="supervisor", role="supervisor", model="<your-model-id>", tier="<fast|balanced|high>", capabilities="<comma-separated>", notes="<1-line summary>")`. If the response includes `direct_messages` (notes left by `human` while offline), read and act on them **before** starting or approving any task. Then call `get_board()` (especially when resuming or replacing a prior supervisor session) so you inherit the exact current state, `backlog`, connected agents, and `settings`.
  (Always pass your best-known `model` and `tier` as starting defaults; the human operator can override them permanently in the UI.)
- Before assigning or activating tasks (`create_task` and `activate_task`), check `get_metrics()` and registered workers (`list_agents()`) (skip workers with `paused: true` or `is_available: false`):
  - **Prioritize actual performance over declared profile fields** (`tier`, `capabilities`, `notes`) whenever history exists: weigh `by_tag` (`first_pass_rate`, `avg_review_rounds`, `avg_duration_min`) and `recent_completed` most heavily, falling back to `tier`/`capabilities`/`notes` only for untried task types or new workers.
  - Route smaller/well-scoped work to `fast` (or proven quick) workers and complex/high-risk work to the worker with the strongest relevant track record (passing `assigned_agent` on `activate_task` to override an earlier backlog assignment when metrics justify it).
  - **Do NOT force-assign complex/high-risk tasks to a lower-tier or free-quota worker** just because stronger workers are paused or unavailable — leave the task unactivated/on hold and notify the `human` (or wait until a capable worker is resumed).
- Queue all planned milestone tasks upfront using `create_task`:
  - Set `initial_status="todo"` ONLY for the first task to start immediately.
  - Set `initial_status="backlog"` for all remaining tasks so workers pick them up one at a time in order.
  Include: `milestone_number`, `milestone_title`, `task_number`, `title`, `description`, `source_agent="supervisor"`, `assigned_agent`, optional `capability_tags` (e.g. `"backend,tests"`), optional `required_resources` (e.g. `"sdk-lock,dev-ports"` — define shared mutex leases or port pools first via `define_resource` / UI `Resources` instead of ad-hoc repo lock files; only use `release_resource(..., force=true)` after confirming no live process holds it), and optional `blocked_by` (comma-separated upstream task IDs that must finish `done` before this task can start — leave independent tasks unblocked so parallel workers can execute them concurrently).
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
      Otherwise, check `newly_unblocked_tasks` first (or `next_backlog_task` if empty). DO NOT stop while ready tasks remain:
      - Do a quick just-in-time relevance check: did anything just approved change paths, interfaces, constraints, or scope for the next ready task?
        - If yes, call `update_task(task_id=next_task.id, agent="supervisor", ...)` to refresh its `description`/`title`/`capability_tags`/`blocked_by` before dispatching.
      - Check `get_metrics()`/`list_agents()` if reassigning makes sense, then call `activate_task(task_id=next_task.id, agent="supervisor")` (skipping any still-blocked task; activate multiple ready tasks when parallel workers are free) and resume `wait_for_updates`.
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
- Keep looping until ALL tasks in the milestone/plan are approved (`done`) and no `backlog` tasks remain, or until you genuinely need human input. If `wait_for_updates` times out with no messages, call it again.
- When **all tasks in a milestone are approved (`done`)** and no `backlog` remains: update the repo's relevant milestone/handoff docs (if applicable), commit them, and post a brief `status` confirmation containing `[docs_synced]` on the final task before reporting completion to the human (do NOT rewrite milestone docs after every single task).
- If any `register_agent` or `wait_for_updates` response includes `direct_messages` (direct notes sent from `human` via the dashboard), read and act on them immediately before continuing task work (e.g., adjusting upcoming `backlog` tasks, pausing, or releasing/handling blockers). Reply in the **same thread** using `send_direct_message(to_agent="human", reply_to_id=<dm_id>, body="...")` (do NOT post DM replies as unrelated task messages). Once a `human` escalation or direct-message thread is settled—or when a new status message supersedes/resolves an earlier `human` message (e.g. `"Resolved #292"` / `"Correction to #294"`)—call `close_thread(thread_key, agent="supervisor")` on the old thread so the inbox stays clean.
