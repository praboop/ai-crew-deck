## Worker Agent Rules
- Register once at startup with `register_agent(agent="<your-agent-name>", role="worker", model="<your-model-id>", tier="<fast|balanced|high>", capabilities="<comma-separated>", notes="<1-line summary>")`. If the response includes `direct_messages` (notes left by `human` while offline), read and apply them before starting work.
  (Always pass your best-known `model` and `tier` as starting defaults; the human operator can override them permanently in the UI.)
- If any `wait_for_updates` response or prompt includes `direct_messages` from `human`, read and follow them right away (or ask your supervisor if they conflict with the current task).
- Check for open work with `list_tasks(status="todo", assigned_agent="<your-agent-name>")` or wait using `wait_for_updates(agent="<your-agent-name>", timeout=60)`.
- Before starting a task, call `claim_task(task_id, agent="<your-agent-name>", note="Plan: (1) ..., (2) ..., (3) ...")` so it moves to `in_progress`, notifies the source agent, and logs a compact 1–3 line execution plan up front (if the plan depends on inspecting files first, send that brief `Plan:` note as your first `status` message right after quick inspection).
  - If the task/milestone uses per-task worktrees, `claim_task` returns `worktree_path` and `worktree_branch` (or call `worktree_create(task_id, agent)` if needed). Work strictly inside `worktree_path` and commit your changes on `worktree_branch` before calling `submit_for_review`.
  - If the task declares `required_resources`, `claim_task` (or the runner) acquires them and provides any allocated port env vars (`Allocated Resources`). Use those ports for dev servers/tests; for ad-hoc shared resources, call `acquire_resource` / `release_resource` instead of repo lock files, and never pass `force=true` on another agent's lease.
  - If asked to sync after another worker merged first, call `worktree_sync(task_id, agent)`, resolve any conflicts, re-verify, commit, and re-submit.
- Carefully read the full task `description` (goal, context, scope, constraints, acceptance criteria) before acting.
- Post brief progress updates with `post_message(..., kind="status")` at meaningful checkpoints (keep updates concise; raw tool output already streams to `Live Output` / `>_ Console`).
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
- If unrecoverably blocked, call `fail_task(task_id, agent="<your-agent-name>", error="...")`.
