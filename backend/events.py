from __future__ import annotations

import asyncio
import json
import re
from collections import deque
from datetime import datetime, timezone
from typing import Any


MAX_ACTIVITY_LINES = 200
MAX_CONSOLE_LINES = 400
MAX_CONSOLE_LINE_CHARS = 2000

_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")


def _clean_console_line(raw: str) -> str:
    """Strip ANSI escapes, collapse \\r progress updates, and cap line length."""
    text = str(raw).rstrip("\r\n")
    text = _ANSI_RE.sub("", text)
    if "\r" in text:
        parts = [p for p in text.split("\r") if p]
        text = parts[-1] if parts else ""
    if len(text) > MAX_CONSOLE_LINE_CHARS:
        text = text[:MAX_CONSOLE_LINE_CHARS] + " … [truncated]"
    return text


class _Signal:
    """Broadcast wakeup signal using replaceable asyncio.Event (no missed wakeups)."""

    def __init__(self) -> None:
        self._event = asyncio.Event()

    def current(self) -> asyncio.Event:
        return self._event

    def trigger(self) -> None:
        old = self._event
        self._event = asyncio.Event()
        old.set()


class EventHub:
    """Holds SSE subscribers, wakeup signals for long-polling agents, and live activity ring buffers."""

    def __init__(self) -> None:
        self._sse_queues: set[asyncio.Queue[str]] = set()
        self._agent_signals: dict[str, _Signal] = {}
        self._task_signals: dict[int, _Signal] = {}
        self._activity_buffers: dict[int, deque[str]] = {}
        self._console_buffers: dict[str, deque[str]] = {}
        self._presence_counts: dict[str, int] = {}
        self._presence_state: dict[str, str] = {}
        self._presence_grace_tasks: dict[str, asyncio.Task[Any]] = {}
        self._agent_activity: dict[str, dict[str, Any]] = {}
        self.shutting_down = False

    def begin_shutdown(self) -> None:
        self.shutting_down = True
        for task in list(self._presence_grace_tasks.values()):
            task.cancel()
        self._presence_grace_tasks.clear()
        self.notify_all()
        for q in list(self._sse_queues):
            try:
                q.put_nowait("")
            except asyncio.QueueFull:
                pass

    # ---- Live SSE Presence (in-memory refcount per agent, zero DB writes) ----

    def hydrate_agent_presence(self, agent: dict[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(agent, dict):
            return agent
        name = str(agent.get("name") or "").strip()
        if not name:
            return agent
        count = self._presence_counts.get(name, 0)
        out = dict(agent)
        out["presence_connected"] = count > 0
        if count > 0:
            out["presence_state"] = "online"
        elif name in self._presence_state:
            out["presence_state"] = self._presence_state[name]
        else:
            out["presence_state"] = None
        act = self._agent_activity.get(name)
        if act and act.get("busy"):
            out["busy"] = True
            out["busy_task_id"] = act.get("task_id")
            out["busy_task_number"] = act.get("task_number") or ""
            out["busy_trigger"] = act.get("trigger") or ""
            out["busy_started_at"] = act.get("started_at")
        else:
            out["busy"] = False
            out["busy_task_id"] = None
            out["busy_task_number"] = ""
            out["busy_trigger"] = ""
            out["busy_started_at"] = None
        return out

    def set_agent_activity(
        self,
        name: str,
        *,
        busy: bool,
        task_id: int | None = None,
        task_number: str = "",
        trigger: str = "",
    ) -> dict[str, Any]:
        clean = name.strip()
        if not busy:
            self._agent_activity.pop(clean, None)
            return {"busy": False}
        entry = {
            "busy": True,
            "task_id": task_id,
            "task_number": (task_number or "").strip(),
            "trigger": (trigger or "").strip(),
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        self._agent_activity[clean] = entry
        return entry

    def connect_presence(self, name: str) -> bool:
        """Increment live SSE connection count. Returns True on 0 -> 1 or offline -> online."""
        grace = self._presence_grace_tasks.pop(name, None)
        if grace is not None:
            grace.cancel()
        prev_count = self._presence_counts.get(name, 0)
        prev_state = self._presence_state.get(name)
        self._presence_counts[name] = prev_count + 1
        self._presence_state[name] = "online"
        return prev_count == 0 or prev_state != "online"

    def disconnect_presence(self, name: str) -> bool:
        """Decrement live SSE connection count. Returns True when no live streams remain."""
        prev_count = self._presence_counts.get(name, 0)
        next_count = max(0, prev_count - 1)
        if next_count == 0:
            self._presence_counts.pop(name, None)
            return True
        self._presence_counts[name] = next_count
        return False

    def is_presence_connected(self, name: str) -> bool:
        return self._presence_counts.get(name, 0) > 0

    def set_presence_grace_task(self, name: str, task: asyncio.Task[Any]) -> None:
        old = self._presence_grace_tasks.pop(name, None)
        if old is not None:
            old.cancel()
        self._presence_grace_tasks[name] = task

    def finish_presence_grace(self, name: str) -> bool:
        """Mark agent offline after grace period if still disconnected."""
        self._presence_grace_tasks.pop(name, None)
        if self._presence_counts.get(name, 0) > 0:
            return False
        self._presence_state[name] = "offline"
        self._agent_activity.pop(name, None)
        return True

    def clear_presence(self, name: str) -> None:
        grace = self._presence_grace_tasks.pop(name, None)
        if grace is not None:
            grace.cancel()
        self._presence_counts.pop(name, None)
        self._presence_state.pop(name, None)
        self._agent_activity.pop(name, None)

    # ---- Ephemeral Live Activity (in-memory only, zero DB writes) ----

    def append_activity(self, task_id: int, lines: list[str]) -> list[str]:
        cleaned = [line.rstrip("\r\n") for line in lines if line is not None]
        if not cleaned:
            return []
        buf = self._activity_buffers.get(task_id)
        if buf is None:
            buf = deque(maxlen=MAX_ACTIVITY_LINES)
            self._activity_buffers[task_id] = buf
        buf.extend(cleaned)
        return cleaned

    def get_activity(self, task_id: int) -> list[str]:
        buf = self._activity_buffers.get(task_id)
        return list(buf) if buf else []

    def clear_all_activity(self) -> None:
        self._activity_buffers.clear()

    # ---- Ephemeral Per-Agent Console (in-memory only, zero DB writes) ----

    def append_console(self, agent: str, lines: list[str]) -> list[str]:
        clean_agent = (agent or "").strip()
        if not clean_agent:
            return []
        cleaned = [_clean_console_line(line) for line in lines if line is not None]
        if not cleaned:
            return []
        buf = self._console_buffers.get(clean_agent)
        if buf is None:
            buf = deque(maxlen=MAX_CONSOLE_LINES)
            self._console_buffers[clean_agent] = buf
        buf.extend(cleaned)
        return cleaned

    def get_console(self, agent: str) -> list[str]:
        buf = self._console_buffers.get((agent or "").strip())
        return list(buf) if buf else []

    def clear_console(self, agent: str | None = None) -> None:
        if agent is None:
            self._console_buffers.clear()
        else:
            self._console_buffers.pop(agent.strip(), None)

    # ---- SSE (UI) ----

    def subscribe_sse(self) -> asyncio.Queue[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=256)
        self._sse_queues.add(q)
        return q

    def unsubscribe_sse(self, q: asyncio.Queue[str]) -> None:
        self._sse_queues.discard(q)

    def broadcast(self, event_type: str, data: Any) -> None:
        if event_type == "agent_updated" and isinstance(data, dict) and isinstance(data.get("agent"), dict):
            data = {**data, "agent": self.hydrate_agent_presence(data["agent"])}
        payload = json.dumps({"type": event_type, "data": data})
        frame = f"event: {event_type}\ndata: {payload}\n\n"
        dead: list[asyncio.Queue[str]] = []
        for q in self._sse_queues:
            try:
                q.put_nowait(frame)
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            self._sse_queues.discard(q)

    # ---- Long-poll wakeup (Agents) ----

    def agent_waiter(self, agent: str) -> asyncio.Event:
        sig = self._agent_signals.get(agent)
        if sig is None:
            sig = _Signal()
            self._agent_signals[agent] = sig
        return sig.current()

    def task_waiter(self, task_id: int) -> asyncio.Event:
        sig = self._task_signals.get(task_id)
        if sig is None:
            sig = _Signal()
            self._task_signals[task_id] = sig
        return sig.current()

    def notify_message(self, to_agent: str, task_id: int) -> None:
        if to_agent == "any":
            for sig in self._agent_signals.values():
                sig.trigger()
        else:
            sig = self._agent_signals.get(to_agent)
            if sig is not None:
                sig.trigger()

        t_sig = self._task_signals.get(task_id)
        if t_sig is not None:
            t_sig.trigger()

    def notify_all(self) -> None:
        for sig in self._agent_signals.values():
            sig.trigger()
        for sig in self._task_signals.values():
            sig.trigger()


hub = EventHub()
