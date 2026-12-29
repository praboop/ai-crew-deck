from __future__ import annotations

import asyncio
import json
from collections import deque
from typing import Any


MAX_ACTIVITY_LINES = 200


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
        self.shutting_down = False

    def begin_shutdown(self) -> None:
        self.shutting_down = True
        self.notify_all()
        for q in list(self._sse_queues):
            try:
                q.put_nowait("")
            except asyncio.QueueFull:
                pass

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

    # ---- SSE (UI) ----

    def subscribe_sse(self) -> asyncio.Queue[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=256)
        self._sse_queues.add(q)
        return q

    def unsubscribe_sse(self, q: asyncio.Queue[str]) -> None:
        self._sse_queues.discard(q)

    def broadcast(self, event_type: str, data: Any) -> None:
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
