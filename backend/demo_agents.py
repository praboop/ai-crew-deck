"""Simulate a supervisor agent delegating detailed tasks, reviewing work, requesting fixes, and approving.

Usage:
    python backend/demo_agents.py --reset
"""

from __future__ import annotations

import argparse
import asyncio
import os

import httpx

API_BASE = (os.getenv("AICREWDECK_API_URL") or os.getenv("TASKBOARD_API_URL") or "http://127.0.0.1:8000").rstrip("/")


async def wait_for_kind(
    client: httpx.AsyncClient,
    task_id: int,
    since_id: int,
    agent: str,
    wanted_kinds: set[str],
) -> dict:
    cursor = since_id
    while True:
        poll = await client.get(
            f"/api/tasks/{task_id}/messages",
            params={"since_id": cursor, "wait": 20, "agent": agent},
            timeout=30.0,
        )
        data = poll.json()
        cursor = data["last_id"]
        for msg in data["messages"]:
            if msg["kind"] in wanted_kinds:
                return msg


async def worker_alpha(client: httpx.AsyncClient, task_id: int) -> None:
    await asyncio.sleep(0.9)
    await client.post(
        f"/api/tasks/{task_id}/claim",
        json={"agent": "worker-1", "note": "Claimed task and reviewing provided requirements."},
    )
    await asyncio.sleep(1.5)
    await client.post(
        f"/api/tasks/{task_id}/messages",
        json={
            "from_agent": "worker-1",
            "to_agent": "supervisor",
            "kind": "status",
            "body": "Core module drafted; running unit verification checks.",
        },
    )
    await asyncio.sleep(1.4)
    r = await client.post(
        f"/api/tasks/{task_id}/review",
        json={
            "agent": "worker-1",
            "summary": "Ready for review: implemented module with 12 passing verification checks.",
        },
    )
    await wait_for_kind(client, task_id, r.json()["message"]["id"], "worker-1", {"result"})


async def worker_beta(client: httpx.AsyncClient, task_id: int) -> None:
    await asyncio.sleep(1.5)
    await client.post(
        f"/api/tasks/{task_id}/claim",
        json={"agent": "worker-2", "note": "Starting task; checking edge-case requirements."},
    )
    await asyncio.sleep(1.8)
    q_resp = await client.post(
        f"/api/tasks/{task_id}/messages",
        json={
            "from_agent": "worker-2",
            "to_agent": "supervisor",
            "kind": "question",
            "body": "Should empty or malformed inputs return a fallback summary or raise a validation error?",
        },
    )
    await wait_for_kind(client, task_id, q_resp.json()["message"]["id"], "worker-2", {"answer"})

    await asyncio.sleep(1.8)
    r1 = await client.post(
        f"/api/tasks/{task_id}/review",
        json={
            "agent": "worker-2",
            "summary": "Ready for review: validation and summary formatting implemented.",
        },
    )
    outcome = await wait_for_kind(
        client, task_id, r1.json()["message"]["id"], "worker-2", {"review_feedback", "result"}
    )
    if outcome["kind"] == "review_feedback":
        await asyncio.sleep(1.4)
        await client.post(
            f"/api/tasks/{task_id}/claim",
            json={"agent": "worker-2", "note": "Addressing supervisor review feedback."},
        )
        await asyncio.sleep(2.0)
        r2 = await client.post(
            f"/api/tasks/{task_id}/review",
            json={
                "agent": "worker-2",
                "summary": "Fixed: added explicit validation error details and edge-case test suite (all 18 pass).",
            },
        )
        await wait_for_kind(client, task_id, r2.json()["message"]["id"], "worker-2", {"result"})


async def worker_gamma(client: httpx.AsyncClient, task_id: int) -> None:
    await asyncio.sleep(2.2)
    await client.post(
        f"/api/tasks/{task_id}/claim",
        json={"agent": "worker-3", "note": "Picked up metrics summary task."},
    )
    await asyncio.sleep(2.2)
    await client.post(
        f"/api/tasks/{task_id}/messages",
        json={
            "from_agent": "worker-3",
            "to_agent": "supervisor",
            "kind": "status",
            "body": "Aggregated throughput counts and turnaround durations.",
        },
    )
    await asyncio.sleep(2.8)
    r = await client.post(
        f"/api/tasks/{task_id}/review",
        json={
            "agent": "worker-3",
            "summary": "Ready for review: summary report endpoint and integration check complete.",
        },
    )
    await wait_for_kind(client, task_id, r.json()["message"]["id"], "worker-3", {"result"})


async def supervisor_loop(client: httpx.AsyncClient, expected_approvals: int) -> None:
    since_id = 0
    approved = 0
    requested_changes_once: set[int] = set()

    while approved < expected_approvals:
        resp = await client.get(
            "/api/inbox",
            params={"agent": "supervisor", "since_id": since_id, "wait": 20},
            timeout=30.0,
        )
        data = resp.json()
        since_id = data["last_id"]
        for msg in data["messages"]:
            print(f"[supervisor inbox] M{msg['milestone_number']}/{msg['task_number']} {msg['from_agent']} ({msg['kind']}): {msg['body']}")
            if msg["kind"] == "question":
                await asyncio.sleep(2.0)
                await client.post(
                    f"/api/tasks/{msg['task_id']}/messages",
                    json={
                        "from_agent": "supervisor",
                        "to_agent": msg["from_agent"],
                        "kind": "answer",
                        "body": "Raise a structured validation error for malformed inputs, and return an empty summary for valid empty collections.",
                    },
                )
            elif msg["kind"] == "review_request":
                await asyncio.sleep(1.8)
                tid = msg["task_id"]
                if msg["task_number"] == "T1.2" and tid not in requested_changes_once:
                    requested_changes_once.add(tid)
                    await client.post(
                        f"/api/tasks/{tid}/request-changes",
                        json={
                            "agent": "supervisor",
                            "feedback": "Missing: (1) explicit error field for malformed input, (2) integration test covering empty vs malformed cases.",
                        },
                    )
                else:
                    await client.post(
                        f"/api/tasks/{tid}/approve",
                        json={
                            "agent": "supervisor",
                            "summary": f"Approved {msg['task_number']}: acceptance criteria met and checks passed.",
                        },
                    )
                    approved += 1


async def main() -> None:
    parser = argparse.ArgumentParser(description="Run a live supervisor/worker demo with review loop.")
    parser.add_argument("--reset", action="store_true", help="Clear the board before running the demo.")
    parser.add_argument("--leave-open", action="store_true", help="Leave the last task in_review instead of approving it.")
    args = parser.parse_args()

    async with httpx.AsyncClient(base_url=API_BASE, timeout=15.0) as client:
        if args.reset:
            await client.post("/api/board/reset")
            print("Board reset.")

        await client.post("/api/agents/register", json={"name": "supervisor", "role": "supervisor"})
        for w in ("worker-1", "worker-2", "worker-3"):
            await client.post("/api/agents/register", json={"name": w, "role": "worker"})

        t1 = (
            await client.post(
                "/api/tasks",
                json={
                    "milestone_number": 1,
                    "milestone_title": "Core Pipeline",
                    "task_number": "T1.1",
                    "title": "Implement core handler",
                    "description": (
                        "Goal: Add the core request handler for incoming items.\n"
                        "Context & Scope: Implement inside core/handler.py; leave CLI wiring out of scope.\n"
                        "Constraints: Must stay stateless and preserve existing response shape.\n"
                        "Acceptance Criteria: Unit tests pass for valid, missing, and expired inputs."
                    ),
                    "source_agent": "supervisor",
                    "assigned_agent": "worker-1",
                },
            )
        ).json()["task"]

        t2 = (
            await client.post(
                "/api/tasks",
                json={
                    "milestone_number": 1,
                    "milestone_title": "Core Pipeline",
                    "task_number": "T1.2",
                    "title": "Add input validation & summary formatting",
                    "description": (
                        "Goal: Validate incoming payloads and format human-readable summaries.\n"
                        "Context & Scope: Update validators/ and summary formatter.\n"
                        "Constraints: Keep error messages concise and deterministic.\n"
                        "Acceptance Criteria: Edge-case tests cover empty and malformed inputs."
                    ),
                    "source_agent": "supervisor",
                    "assigned_agent": "worker-2",
                },
            )
        ).json()["task"]

        t3 = (
            await client.post(
                "/api/tasks",
                json={
                    "milestone_number": 2,
                    "milestone_title": "Reporting & Metrics",
                    "task_number": "T2.1",
                    "title": "Build throughput summary report",
                    "description": (
                        "Goal: Expose daily task completion counts and turnaround time per agent.\n"
                        "Context & Scope: Add read-only report endpoint + docs.\n"
                        "Constraints: Do not modify existing write endpoints.\n"
                        "Acceptance Criteria: Integration check passes with seeded sample data."
                    ),
                    "source_agent": "supervisor",
                    "assigned_agent": "worker-3",
                },
            )
        ).json()["task"]

        print(f"Delegated tasks: {t1['task_number']}, {t2['task_number']}, {t3['task_number']}")

        tasks = [
            supervisor_loop(client, expected_approvals=2 if args.leave_open else 3),
            worker_alpha(client, t1["id"]),
            worker_beta(client, t2["id"]),
        ]
        if args.leave_open:
            async def leave_in_review() -> None:
                await asyncio.sleep(2.2)
                await client.post(
                    f"/api/tasks/{t3['id']}/claim",
                    json={"agent": "worker-3", "note": "Claimed reporting task."},
                )
                await asyncio.sleep(2.0)
                await client.post(
                    f"/api/tasks/{t3['id']}/review",
                    json={
                        "agent": "worker-3",
                        "summary": "Submitted summary report for review (try sending feedback or approving from the UI!).",
                    },
                )
            tasks.append(leave_in_review())
        else:
            tasks.append(worker_gamma(client, t3["id"]))

        await asyncio.gather(*tasks)
        print("Demo complete.")


if __name__ == "__main__":
    asyncio.run(main())
