import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  activateTask,
  approveRuleProposal,
  createTask,
  deleteAgent,
  fetchActivity,
  fetchBoard,
  fetchMetrics,
  fetchWorktrees,
  postMessage,
  rejectRuleProposal,
  resetBoard,
  resetRules,
  resumeAgent,
  resumeTask,
  saveAgentProfile,
  saveRule,
  saveSettings,
  setAgentPaused,
  subscribeEvents,
  updateAgentQuota,
  updateMilestoneWorktree,
} from "./api.js";

const STATUS_LABEL = {
  backlog: "Backlog",
  todo: "Todo",
  in_progress: "Running",
  needs_info: "Needs Info",
  on_hold: "On Hold",
  in_review: "In Review",
  changes_requested: "Changes Req",
  done: "Done",
  failed: "Failed",
};

const EMPTY_COUNTS = {
  total: 0,
  backlog: 0,
  todo: 0,
  in_progress: 0,
  needs_info: 0,
  on_hold: 0,
  in_review: 0,
  changes_requested: 0,
  done: 0,
  failed: 0,
};

const RULE_TABS = [
  { id: "shared", label: "Shared Rules" },
  { id: "supervisor", label: "Supervisor Rules" },
  { id: "worker", label: "Worker Rules" },
];

function defaultExpandedForStatus(status) {
  return (
    status === "in_progress" ||
    status === "needs_info" ||
    status === "on_hold" ||
    status === "in_review" ||
    status === "changes_requested"
  );
}

const ACTIVE_STATUSES = new Set([
  "in_progress",
  "needs_info",
  "on_hold",
  "in_review",
  "changes_requested",
]);

const KIND_COLOR = {
  delegate: "#60a5fa",
  status: "#38bdf8",
  question: "#fbbf24",
  answer: "#c4b5fd",
  review_request: "#a78bfa",
  review_feedback: "#fb923c",
  result: "#34d399",
  error: "#f87171",
};

function formatTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function formatUntilShort(iso, nowMs) {
  if (!iso) return "";
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms) || ms <= nowMs) return "";
  const d = new Date(ms);
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function getAgentPresence(agent, nowMs) {
  const seenMs = Date.parse(agent?.last_seen_at || "");
  if (!Number.isFinite(seenMs)) {
    return { status: "offline", label: "Offline (never seen)" };
  }
  const ageMs = Math.max(0, nowMs - seenMs);
  if (ageMs <= 150_000) {
    return { status: "online", label: `Online (seen ${formatDuration(ageMs)} ago)` };
  }
  if (ageMs <= 600_000) {
    return { status: "idle", label: `Idle / quiet (seen ${formatDuration(ageMs)} ago)` };
  }
  return { status: "offline", label: `Offline (last seen ${formatDuration(ageMs)} ago)` };
}

function isSupervisorStale(task, agents, nowMs) {
  if (task.status !== "in_review" && task.status !== "needs_info") return false;
  if (!task.source_agent || task.source_agent === "human") return false;
  const sup = (agents || []).find((a) => a.name === task.source_agent);
  if (!sup?.last_seen_at) return false;
  const seenMs = Date.parse(sup.last_seen_at);
  if (!Number.isFinite(seenMs)) return false;
  return nowMs - seenMs > 10 * 60 * 1000;
}

function formatDuration(ms) {
  if (!Number.isFinite(ms) || ms < 0) return "0s";
  const totalSec = Math.floor(ms / 1000);
  if (totalSec < 1) return "<1s";
  if (totalSec < 60) return `${totalSec}s`;
  const h = Math.floor(totalSec / 3600);
  const m = Math.floor((totalSec % 3600) / 60);
  const s = totalSec % 60;
  if (h > 0) return `${h}h ${String(m).padStart(2, "0")}m`;
  return `${m}m ${String(s).padStart(2, "0")}s`;
}

function getTaskDurationInfo(task, nowMs) {
  if (task.status === "backlog" || task.status === "todo") return null;
  const msgs = task.messages || [];
  // Prefer the first message from the worker (ignores supervisor reminder status messages).
  const isWorkStart = (m) =>
    m.kind === "status" ||
    m.kind === "question" ||
    m.kind === "review_request" ||
    m.kind === "error" ||
    m.kind === "result";
  const startMsg =
    msgs.find((m) => isWorkStart(m) && m.from_agent !== task.source_agent) ||
    msgs.find(isWorkStart);
  const startMs = Date.parse(startMsg?.created_at || task.created_at);
  if (!Number.isFinite(startMs)) return null;

  if (task.status === "done" || task.status === "failed") {
    const endMsg = [...msgs]
      .reverse()
      .find((m) => m.kind === "result" || m.kind === "error");
    const endMs = Date.parse(endMsg?.created_at || task.updated_at);
    if (!Number.isFinite(endMs)) return null;
    return { label: formatDuration(endMs - startMs), active: false, ms: Math.max(0, endMs - startMs) };
  }

  return { label: formatDuration(nowMs - startMs), active: true, ms: Math.max(0, nowMs - startMs) };
}

function shortActionLabel(msg) {
  const body = (msg.body || "").toLowerCase();
  switch (msg.kind) {
    case "delegate":
      return "Assign";
    case "question":
      return "Ask";
    case "answer":
      return "Answer";
    case "review_request":
      return "Review";
    case "review_feedback":
      return "Fix Req";
    case "result":
      return "Approve";
    case "error":
      return "Error";
    case "status":
      if (body.includes("on_hold") || body.includes("on hold")) return "On Hold";
      if (body.includes("claim") || body.includes("picked up")) return "Claim";
      if (body.includes("resum")) return "Resume";
      return "Progress";
    default:
      return msg.kind || "Msg";
  }
}

function inferActivity(prevMsg, nextMsg, task, workerHasStarted) {
  const worker = task.assigned_agent || (prevMsg.to_agent !== "any" ? prevMsg.to_agent : prevMsg.from_agent);
  const prevBody = (prevMsg.body || "").toLowerCase();

  if (prevMsg.kind === "status" && (prevBody.includes("on_hold") || prevBody.includes("on hold"))) {
    return { actor: prevMsg.from_agent, label: "On Hold", color: "#f472b6", isWait: true };
  }
  if (!workerHasStarted && (prevMsg.kind === "delegate" || prevMsg.from_agent === task.source_agent)) {
    return { actor: worker, label: "Queued", color: "#64748b", isWait: true };
  }
  if (prevMsg.kind === "review_request") {
    return { actor: prevMsg.to_agent, label: "Reviewing", color: "#a78bfa", isWait: false };
  }
  if (prevMsg.kind === "question") {
    return { actor: prevMsg.to_agent, label: "Answering", color: "#fbbf24", isWait: false };
  }
  if (prevMsg.kind === "review_feedback") {
    return { actor: prevMsg.to_agent, label: "Fixing", color: "#fb923c", isWait: false };
  }
  if (prevMsg.kind === "answer") {
    return { actor: prevMsg.to_agent, label: "Executing", color: "#38bdf8", isWait: false };
  }
  if (nextMsg && nextMsg.from_agent !== task.source_agent) {
    return { actor: nextMsg.from_agent, label: "Executing", color: "#38bdf8", isWait: false };
  }
  return { actor: worker, label: "Executing", color: "#38bdf8", isWait: false };
}

function buildSequenceModel(task, nowMs) {
  const msgs = task.messages || [];
  const participants = [];
  const addP = (name) => {
    if (name && !participants.includes(name)) participants.push(name);
  };
  for (const m of msgs) {
    addP(m.from_agent);
    addP(m.to_agent);
  }
  if (participants.length === 0) {
    addP(task.source_agent || "supervisor");
    addP(task.assigned_agent);
  }

  const steps = [];
  const agentTotals = {};
  let waitMs = 0;
  let workerHasStarted = false;
  const firstMs = msgs.length ? Date.parse(msgs[0].created_at) : NaN;
  let prevMsg = null;
  let prevMs = null;

  for (const m of msgs) {
    const curMs = Date.parse(m.created_at);
    const deltaMs = prevMs !== null && Number.isFinite(curMs) ? Math.max(0, curMs - prevMs) : 0;
    const elapsedMs = Number.isFinite(firstMs) && Number.isFinite(curMs) ? Math.max(0, curMs - firstMs) : 0;

    if (prevMsg && deltaMs >= 2000) {
      const act = inferActivity(prevMsg, m, task, workerHasStarted);
      addP(act.actor);
      steps.push({
        type: "activity",
        key: `act-${prevMsg.id}-${m.id}`,
        actor: act.actor,
        label: act.label,
        color: act.color,
        isWait: act.isWait,
        ms: deltaMs,
        elapsedMs,
        live: false,
      });
      if (act.isWait) {
        waitMs += deltaMs;
      } else {
        agentTotals[act.actor] = (agentTotals[act.actor] || 0) + deltaMs;
      }
    }

    if (m.from_agent !== task.source_agent && m.kind !== "delegate") {
      workerHasStarted = true;
    }

    steps.push({
      type: "message",
      key: `msg-${m.id}`,
      msg: m,
      deltaMs,
      elapsedMs,
    });
    prevMsg = m;
    prevMs = Number.isFinite(curMs) ? curMs : prevMs;
  }

  // Live trailing self-loop while task is still active
  if (prevMsg && prevMs !== null && ACTIVE_STATUSES.has(task.status)) {
    const liveGap = Math.max(0, nowMs - prevMs);
    if (liveGap >= 2000) {
      const act = inferActivity(prevMsg, null, task, workerHasStarted);
      addP(act.actor);
      steps.push({
        type: "activity",
        key: `act-live-${prevMsg.id}`,
        actor: act.actor,
        label: act.label,
        color: act.color,
        isWait: act.isWait,
        ms: liveGap,
        elapsedMs: Number.isFinite(firstMs) ? Math.max(0, nowMs - firstMs) : liveGap,
        live: true,
      });
      if (act.isWait) {
        waitMs += liveGap;
      } else {
        agentTotals[act.actor] = (agentTotals[act.actor] || 0) + liveGap;
      }
    }
  }

  const endMs =
    ACTIVE_STATUSES.has(task.status)
      ? nowMs
      : msgs.length
        ? Date.parse(msgs[msgs.length - 1].created_at)
        : NaN;
  const totalMs =
    Number.isFinite(firstMs) && Number.isFinite(endMs) && endMs >= firstMs
      ? endMs - firstMs
      : null;

  return { participants, steps, agentTotals, waitMs, totalMs };
}

function generatePlantUML(task, nowMs) {
  const { participants, steps } = buildSequenceModel(task, nowMs);
  const lines = [
    "@startuml",
    `title ${task.task_number}: ${task.title}`,
    "autonumber",
  ];
  for (const p of participants) {
    lines.push(`participant "${p}"`);
  }
  for (const step of steps) {
    if (step.type === "activity") {
      lines.push(`note over "${step.actor}": ${step.label} (${formatDuration(step.ms)})`);
    } else {
      const m = step.msg;
      const label = shortActionLabel(m);
      const arrow = m.kind === "answer" || m.kind === "result" ? "-->" : "->";
      lines.push(`"${m.from_agent}" ${arrow} "${m.to_agent}": ${label}`);
    }
  }
  lines.push("@enduml");
  return lines.join("\n");
}

function SequenceModal({ task, nowMs, onClose }) {
  const [selectedId, setSelectedId] = useState(null);
  const [copied, setCopied] = useState(false);

  const msgs = task.messages || [];
  const { participants, steps, agentTotals, waitMs, totalMs } = useMemo(
    () => buildSequenceModel(task, nowMs),
    [task, nowMs]
  );

  const durationInfo = getTaskDurationInfo(task, nowMs);
  const selectedMsg = msgs.find((m) => m.id === selectedId) || msgs[msgs.length - 1] || null;

  const colGap = 185;
  const gutterW = 86;
  const rightPad = 140;
  const headerH = 44;
  const msgRowH = 50;
  const actRowH = 38;
  const bottomPad = 24;

  let cursorY = headerH + 10;
  const positioned = steps.map((step) => {
    const h = step.type === "activity" ? actRowH : msgRowH;
    const y = cursorY + h / 2;
    cursorY += h;
    return { ...step, y, h };
  });

  const width = Math.max(580, gutterW + Math.max(participants.length - 1, 1) * colGap + rightPad + 80);
  const height = Math.max(120, cursorY + bottomPad);

  const xFor = (name) => {
    const idx = participants.indexOf(name);
    if (participants.length <= 1) return gutterW + 120;
    return gutterW + 45 + idx * colGap;
  };

  async function handleCopyPlantUML() {
    try {
      await navigator.clipboard.writeText(generatePlantUML(task, nowMs));
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch {
      // Fallback ignored if clipboard blocked.
    }
  }

  const totalSpanLabel = totalMs !== null ? formatDuration(totalMs) : null;
  const waitLabel = waitMs >= 1000 ? formatDuration(waitMs) : null;
  const agentTotalEntries = Object.entries(agentTotals).sort((a, b) => b[1] - a[1]);

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal modal-wide seq-modal" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <h2>
            <span className="task-num" style={{ marginRight: 8 }}>{task.task_number}</span>
            {task.title}
          </h2>
          <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap", justifyContent: "flex-end" }}>
            {durationInfo && (
              <span
                className={`duration-pill ${durationInfo.active ? "active" : ""}`}
                title="Active work time (from worker's first action to completion)"
              >
                {durationInfo.active ? "⏱ Work: " : "Work: "}{durationInfo.label}
              </span>
            )}
            {waitLabel && (
              <span
                className="duration-pill"
                title="Pickup wait time before worker's first action (excludes backlog time)"
              >
                Wait: {waitLabel}
              </span>
            )}
            {totalSpanLabel && (
              <span
                className="duration-pill"
                title="Total span from initial Assign message to latest state"
              >
                Total: {totalSpanLabel}
              </span>
            )}
            <button type="button" className="btn" onClick={handleCopyPlantUML}>
              {copied ? "Copied!" : "Copy PlantUML"}
            </button>
          </div>
        </div>

        {agentTotalEntries.length > 0 && (
          <div className="seq-agent-totals">
            <span className="agents-strip-label">Time by agent</span>
            {agentTotalEntries.map(([name, ms]) => (
              <span key={name} className="seq-agent-pill">
                <span>{name}:</span>
                <strong>{formatDuration(ms)}</strong>
              </span>
            ))}
          </div>
        )}

        <div className="seq-scroll">
          {msgs.length === 0 ? (
            <p className="rules-subtitle" style={{ margin: 8 }}>No messages yet.</p>
          ) : (
            <svg
              className="seq-svg"
              width={width}
              height={height}
              viewBox={`0 0 ${width} ${height}`}
            >
              <defs>
                {Object.entries(KIND_COLOR).map(([kind, color]) => (
                  <marker
                    key={kind}
                    id={`arrow-${kind}`}
                    viewBox="0 0 10 10"
                    refX="9"
                    refY="5"
                    markerWidth="6.5"
                    markerHeight="6.5"
                    orient="auto-start-reverse"
                  >
                    <path d="M 0 1 L 10 5 L 0 9 z" fill={color} />
                  </marker>
                ))}
                <marker
                  id="arrow-act-loop"
                  viewBox="0 0 10 10"
                  refX="9"
                  refY="5"
                  markerWidth="5.5"
                  markerHeight="5.5"
                  orient="auto-start-reverse"
                >
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="#64748b" />
                </marker>
              </defs>

              {/* Participant headers & lifelines */}
              {participants.map((p) => {
                const px = xFor(p);
                return (
                  <g key={p}>
                    <line
                      x1={px}
                      y1={headerH}
                      x2={px}
                      y2={height - 10}
                      stroke="#252e42"
                      strokeWidth="1.5"
                      strokeDasharray="4 4"
                    />
                    <rect
                      x={px - 68}
                      y={6}
                      width="136"
                      height="30"
                      rx="7"
                      fill="#151b28"
                      stroke="#34405a"
                    />
                    <text
                      x={px}
                      y={25}
                      textAnchor="middle"
                      fill="#e6ecf7"
                      fontSize="11.5"
                      fontFamily="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
                      fontWeight="600"
                    >
                      {p.length > 18 ? `${p.slice(0, 17)}…` : p}
                    </text>
                  </g>
                );
              })}

              {/* Self-loop activity blocks & message arrows */}
              {positioned.map((step) => {
                if (step.type === "activity") {
                  const ax = xFor(step.actor);
                  const textLabel = `${step.live ? "⏱ " : ""}${step.label} · ${formatDuration(step.ms)}`;
                  const pillW = Math.max(96, textLabel.length * 6.4 + 16);
                  const loopX = ax + 24;
                  return (
                    <g key={step.key}>
                      <text
                        x={gutterW - 14}
                        y={step.y + 4}
                        textAnchor="end"
                        fill={step.color}
                        fontSize="10"
                        fontFamily="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
                        opacity="0.9"
                      >
                        {formatDuration(step.ms)}
                      </text>
                      <path
                        d={`M ${ax} ${step.y - 9} H ${loopX} V ${step.y + 9} H ${ax + 4}`}
                        fill="none"
                        stroke={step.color}
                        strokeWidth="1.5"
                        strokeDasharray={step.isWait ? "3 2" : undefined}
                        opacity="0.75"
                        markerEnd="url(#arrow-act-loop)"
                      />
                      <rect
                        x={loopX + 6}
                        y={step.y - 10}
                        width={pillW}
                        height="20"
                        rx="10"
                        fill="#0f141e"
                        stroke={step.color}
                        strokeOpacity="0.55"
                      />
                      <text
                        x={loopX + 6 + pillW / 2}
                        y={step.y + 3.5}
                        textAnchor="middle"
                        fill={step.color}
                        fontSize="10.2"
                        fontFamily="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
                        fontWeight="600"
                      >
                        {textLabel}
                      </text>
                    </g>
                  );
                }

                const m = step.msg;
                const y = step.y;
                const x1 = xFor(m.from_agent);
                const x2 = xFor(m.to_agent);
                const color = KIND_COLOR[m.kind] || "#94a3b8";
                const label = shortActionLabel(m);
                const isSelf = x1 === x2;
                const midX = isSelf ? x1 + 44 : (x1 + x2) / 2;
                const isSelected = selectedMsg && selectedMsg.id === m.id;

                return (
                  <g
                    key={step.key}
                    className={`seq-row-hit ${isSelected ? "selected" : ""}`}
                    onClick={() => setSelectedId(m.id)}
                  >
                    <rect
                      className="seq-row-bg"
                      x={0}
                      y={y - 22}
                      width={width}
                      height={step.h - 4}
                      rx="6"
                      fill="transparent"
                    />
                    <text
                      x={gutterW - 14}
                      y={y + 4}
                      textAnchor="end"
                      fill="#66758f"
                      fontSize="9.5"
                      fontFamily="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
                    >
                      {formatDuration(step.elapsedMs)}
                    </text>

                    {isSelf ? (
                      <path
                        d={`M ${x1} ${y - 6} H ${x1 + 42} V ${y + 10} H ${x1 + 4}`}
                        fill="none"
                        stroke={color}
                        strokeWidth="2"
                        markerEnd={`url(#arrow-${m.kind})`}
                      />
                    ) : (
                      <line
                        x1={x1}
                        y1={y + 2}
                        x2={x2 > x1 ? x2 - 4 : x2 + 4}
                        y2={y + 2}
                        stroke={color}
                        strokeWidth="2"
                        strokeDasharray={m.kind === "answer" || m.kind === "result" ? "5 3" : undefined}
                        markerEnd={`url(#arrow-${m.kind})`}
                      />
                    )}

                    <rect
                      x={midX - 42}
                      y={y - 19}
                      width="84"
                      height="17"
                      rx="4"
                      fill="#0b0e14"
                      stroke={color}
                      strokeOpacity="0.45"
                    />
                    <text
                      x={midX}
                      y={y - 7}
                      textAnchor="middle"
                      fill={color}
                      fontSize="10.5"
                      fontFamily="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
                      fontWeight="700"
                    >
                      {label}
                    </text>
                  </g>
                );
              })}
            </svg>
          )}
        </div>

        {selectedMsg && (
          <div className="seq-preview">
            <div className="seq-preview-meta">
              <span className="msg-route">
                <span className={`kind-badge ${selectedMsg.kind}`}>{shortActionLabel(selectedMsg)}</span>
                <span>{selectedMsg.from_agent}</span>
                <span className="msg-arrow">→</span>
                <span>{selectedMsg.to_agent}</span>
              </span>
              <span className="msg-time">{formatTime(selectedMsg.created_at)}</span>
            </div>
            <p className="seq-preview-body">{selectedMsg.body}</p>
          </div>
        )}

        <div className="seq-legend">
          <span>Self-loops show inferred activity &amp; duration · Click any arrow to inspect message details</span>
          <button type="button" className="btn btn-primary" onClick={onClose}>
            Close
          </button>
        </div>
      </div>
    </div>
  );
}

function computeCounts(milestones) {
  const counts = { ...EMPTY_COUNTS };
  const nextMilestones = milestones.map((ms) => {
    const mc = { ...EMPTY_COUNTS };
    for (const t of ms.tasks) {
      mc[t.status] = (mc[t.status] || 0) + 1;
      mc.total += 1;
      counts[t.status] = (counts[t.status] || 0) + 1;
      counts.total += 1;
    }
    return { ...ms, counts: mc };
  });
  return { milestones: nextMilestones, counts };
}

function upsertTaskInBoard(prevBoard, task, milestone, message) {
  const milestones = [...prevBoard.milestones];
  let msIdx = milestones.findIndex((m) => m.id === task.milestone_id);

  if (msIdx === -1) {
    milestones.push({
      id: task.milestone_id,
      number: milestone?.number ?? task.milestone_number,
      title: milestone?.title ?? task.milestone_title ?? `Milestone ${task.milestone_number}`,
      tasks: [],
      counts: { ...EMPTY_COUNTS },
    });
    milestones.sort((a, b) => a.number - b.number);
    msIdx = milestones.findIndex((m) => m.id === task.milestone_id);
  } else if (milestone) {
    milestones[msIdx] = { ...milestones[msIdx], ...milestone };
  }

  const targetMs = { ...milestones[msIdx] };
  const tasks = [...targetMs.tasks];
  const tIdx = tasks.findIndex((t) => t.id === task.id);

  let statusChanged = false;
  if (tIdx === -1) {
    tasks.push({ ...task, messages: message ? [message] : [] });
    tasks.sort(
      (a, b) =>
        a.task_number.localeCompare(b.task_number, undefined, { numeric: true }) || a.id - b.id
    );
  } else {
    const existing = tasks[tIdx];
    statusChanged = existing.status !== task.status;
    let msgs = existing.messages || [];
    if (message && !msgs.some((m) => m.id === message.id)) {
      msgs = [...msgs, message];
    }
    tasks[tIdx] = { ...existing, ...task, messages: msgs };
  }

  targetMs.tasks = tasks;
  milestones[msIdx] = targetMs;

  const computed = computeCounts(milestones);
  return { board: computed, statusChanged };
}

function ReplyBar({ task, onSend }) {
  const getDefaultKind = (status) => {
    if (status === "needs_info") return "answer";
    if (status === "in_review") return "review_feedback";
    return "status";
  };
  const defaultTo = task.assigned_agent || task.source_agent || "supervisor";
  const [kind, setKind] = useState(() => getDefaultKind(task.status));
  const [body, setBody] = useState("");
  const [sending, setSending] = useState(false);

  useEffect(() => {
    setKind(getDefaultKind(task.status));
  }, [task.status]);

  async function handleSubmit(e) {
    e.preventDefault();
    const trimmed = body.trim();
    if (!trimmed || sending) return;
    setSending(true);
    try {
      await onSend(task.id, {
        from_agent: "human",
        to_agent: defaultTo,
        kind,
        body: trimmed,
        ...(kind === "result" ? { status: "done" } : {}),
      });
      setBody("");
    } finally {
      setSending(false);
    }
  }

  return (
    <form className="reply-form" onSubmit={handleSubmit}>
      <select value={kind} onChange={(e) => setKind(e.target.value)} aria-label="Message kind">
        <option value="answer">answer</option>
        <option value="review_feedback">review_feedback</option>
        <option value="review_request">review_request</option>
        <option value="status">status</option>
        <option value="question">question</option>
        <option value="result">approve (done)</option>
      </select>
      <input
        type="text"
        value={body}
        onChange={(e) => setBody(e.target.value)}
        placeholder={
          task.status === "needs_info"
            ? `Reply to ${defaultTo} as human (resumes task)...`
            : task.status === "in_review"
              ? `Send review feedback to ${defaultTo} (or pick approve)...`
              : `Send a message to ${defaultTo} as human...`
        }
      />
      <button className="btn btn-primary" type="submit" disabled={sending || !body.trim()}>
        Send
      </button>
    </form>
  );
}

function LiveOutputPanel({ taskId, lines, defaultOpen }) {
  const [open, setOpen] = useState(defaultOpen);
  const preRef = useRef(null);

  useEffect(() => {
    if (open && preRef.current) {
      preRef.current.scrollTop = preRef.current.scrollHeight;
    }
  }, [open, lines.length]);

  if (!lines.length && !defaultOpen) return null;

  return (
    <div className="live-output-wrap">
      <button
        type="button"
        className="live-output-toggle"
        onClick={() => setOpen((v) => !v)}
      >
        <span>{open ? "▾" : "▸"} Live Output (task #{taskId})</span>
        <span>{lines.length} line{lines.length === 1 ? "" : "s"}</span>
      </button>
      {open && (
        <pre className="live-output-pre" ref={preRef}>
          {lines.length ? lines.join("\n") : "Waiting for runner output..."}
        </pre>
      )}
    </div>
  );
}

function TaskCard({
  task,
  expanded,
  onToggle,
  onSendMessage,
  onActivate,
  onResumeTask,
  onOpenFlow,
  agents,
  nowMs,
  activityLines,
  onHydrateActivity,
}) {
  const listRef = useRef(null);
  const messages = task.messages || [];
  const [resumeTarget, setResumeTarget] = useState(task.assigned_agent || "");
  const [resuming, setResuming] = useState(false);

  useEffect(() => {
    setResumeTarget(task.assigned_agent || "");
  }, [task.assigned_agent, task.id]);

  useEffect(() => {
    if (expanded) {
      onHydrateActivity(task.id);
    }
  }, [expanded, task.id, onHydrateActivity]);

  useEffect(() => {
    if (expanded && listRef.current) {
      listRef.current.scrollTop = listRef.current.scrollHeight;
    }
  }, [expanded, messages.length]);

  const routeLabel = task.assigned_agent
    ? `${task.source_agent} → ${task.assigned_agent}`
    : `${task.source_agent} → unassigned`;

  const cp = task.checkpoint;
  const tags = task.capability_tags || [];
  const durationInfo = getTaskDurationInfo(task, nowMs);
  const supStale = isSupervisorStale(task, agents, nowMs);

  const assigneeOptions = useMemo(() => {
    const names = new Set();
    for (const a of agents || []) {
      if (a.name) names.add(a.name);
    }
    if (task.assigned_agent) names.add(task.assigned_agent);
    if (task.source_agent) names.add(task.source_agent);
    return [...names];
  }, [agents, task.assigned_agent, task.source_agent]);

  async function handleResumeClick() {
    if (resuming) return;
    setResuming(true);
    try {
      await onResumeTask(task, resumeTarget || undefined);
    } finally {
      setResuming(false);
    }
  }

  return (
    <div className={`task-card status-${task.status}`}>
      <div className="task-header-row">
        <button
          type="button"
          className="task-header"
          onClick={() => onToggle(task.id, !expanded)}
          aria-expanded={expanded}
        >
          <div className="task-left">
            <span className={`chevron ${expanded ? "open" : ""}`}>▸</span>
            <span className="task-num">{task.task_number}</span>
            <span className="task-title" title={task.title}>
              {task.title}
            </span>
          </div>

          <div className="task-right">
            <span className="agents-pill">{routeLabel}</span>
            {task.worktree_branch && (
              <span
                className={`wt-badge ${task.worktree_status || "active"}`}
                title={`Branch: ${task.worktree_branch}${task.worktree_path ? `\nPath: ${task.worktree_path}` : ""}\nStatus: ${task.worktree_status || "active"}`}
              >
                ⎇ {task.worktree_branch}
                {task.worktree_status === "conflict" ? " !" : ""}
              </span>
            )}
            {supStale && (
              <span
                className="stale-supervisor-pill"
                title={`Last heartbeat from ${task.source_agent} was over 10 minutes ago`}
              >
                No supervisor heartbeat &gt; 10m
              </span>
            )}
            {durationInfo && (
              <span
                className={`duration-pill ${durationInfo.active ? "active" : ""}`}
                title={durationInfo.active ? "Elapsed active time" : "Total task duration"}
              >
                {durationInfo.active ? "⏱ " : ""}{durationInfo.label}
              </span>
            )}
            {(task.review_rounds || 0) > 0 && (
              <span
                className={`rev-pill ${
                  task.review_rounds_remaining === 0
                    ? "limit"
                    : task.review_rounds_remaining === 1
                      ? "warn"
                      : ""
                }`}
                title={
                  task.review_rounds_remaining === 0
                    ? "Review round limit reached — escalated to human"
                    : `${task.review_rounds_remaining} review round(s) remaining`
                }
              >
                rev {task.review_rounds}/{task.max_review_rounds || 5}
              </span>
            )}
            <span className={`status-pill ${task.status}`}>
              {(task.status === "in_progress" ||
                task.status === "needs_info" ||
                task.status === "on_hold" ||
                task.status === "in_review" ||
                task.status === "changes_requested") && <span className="dot pulse" />}
              {task.status === "done" && "✓ "}
              {STATUS_LABEL[task.status] || task.status}
            </span>
            <span className="msg-count">
              {messages.length} msg{messages.length === 1 ? "" : "s"}
            </span>
          </div>
        </button>
        {messages.length > 0 && (
          <button
            type="button"
            className="flow-btn"
            onClick={() => onOpenFlow(task.id)}
            title="View sequence diagram and timeline"
          >
            Flow
          </button>
        )}
      </div>

      {expanded && (
        <div className="task-body">
          {tags.length > 0 && (
            <div className="cap-chips">
              {tags.map((tag) => (
                <span key={tag} className="cap-chip">{tag}</span>
              ))}
            </div>
          )}

          {task.status === "backlog" && (
            <div className="activate-row">
              <span>Queued in backlog — workers ignore this until activated.</span>
              <button
                type="button"
                className="btn btn-primary"
                onClick={() => onActivate(task)}
              >
                Activate → Todo
              </button>
            </div>
          )}

          {task.status === "on_hold" && (
            <div className="resume-row">
              <span>
                Task is <strong>on hold</strong>
                {cp?.unavailable_until && formatUntilShort(cp.unavailable_until, nowMs)
                  ? ` (cooldown until ${formatUntilShort(cp.unavailable_until, nowMs)})`
                  : ""}
                . Resume now or reassign to another available agent.
              </span>
              <div className="resume-controls">
                <select
                  value={resumeTarget}
                  onChange={(e) => setResumeTarget(e.target.value)}
                  aria-label="Target agent for resume"
                >
                  {assigneeOptions.map((name) => (
                    <option key={name} value={name}>
                      {name}
                    </option>
                  ))}
                </select>
                <button
                  type="button"
                  className="btn btn-primary"
                  disabled={resuming}
                  onClick={handleResumeClick}
                >
                  {resuming ? "Resuming..." : "Resume Now"}
                </button>
              </div>
            </div>
          )}

          {cp && (
            <div className="checkpoint-box">
              <div className="checkpoint-head">
                <span>Saved Checkpoint</span>
                <span className="checkpoint-reason">
                  {cp.reason || "paused"} · {cp.updated_by} · {formatTime(cp.updated_at)}
                </span>
              </div>
              {cp.summary && <p className="checkpoint-summary">{cp.summary}</p>}
              {cp.files_modified?.length > 0 && (
                <div className="file-chips">
                  {cp.files_modified.map((f) => (
                    <span key={f} className="file-chip">{f}</span>
                  ))}
                </div>
              )}
              {cp.diff_stat && <pre className="diff-stat">{cp.diff_stat}</pre>}
            </div>
          )}

          <LiveOutputPanel
            taskId={task.id}
            lines={activityLines || []}
            defaultOpen={task.status === "in_progress"}
          />

          {task.worktree_branch && (
            <div className="wt-info-box">
              <span><strong>branch:</strong> {task.worktree_branch}</span>
              <span><strong>status:</strong> {task.worktree_status || "active"}</span>
              {task.base_commit && <span><strong>base:</strong> {task.base_commit.slice(0, 7)}</span>}
              {task.head_commit && <span><strong>head:</strong> {task.head_commit.slice(0, 7)}</span>}
              {task.worktree_path && <span style={{ width: "100%" }}><strong>path:</strong> {task.worktree_path}</span>}
            </div>
          )}

          {task.description && <p className="task-desc">{task.description}</p>}

          <div className="message-list" ref={listRef}>
            {messages.length === 0 ? (
              <p className="task-desc">No messages yet.</p>
            ) : (
              messages.map((m) => (
                <div key={m.id} className={`msg kind-${m.kind}`}>
                  <div className="msg-meta">
                    <span className="msg-route">
                      <span className={`kind-badge ${m.kind}`}>{m.kind}</span>
                      <span>{m.from_agent}</span>
                      <span className="msg-arrow">→</span>
                      <span>{m.to_agent}</span>
                    </span>
                    <span className="msg-time">{formatTime(m.created_at)}</span>
                  </div>
                  <p className="msg-text">{m.body}</p>
                </div>
              ))
            )}
          </div>

          <ReplyBar task={task} onSend={onSendMessage} />
        </div>
      )}
    </div>
  );
}

function WorktreeModal({ milestone, onClose, onSaved }) {
  const [mode, setMode] = useState(milestone.worktree_mode || "off");
  const [repoRoot, setRepoRoot] = useState(milestone.repo_root || "");
  const [branch, setBranch] = useState(milestone.integration_branch || "");
  const [copyFiles, setCopyFiles] = useState((milestone.worktree_copy_files || []).join(", "));
  const [liveWts, setLiveWts] = useState([]);
  const [wtError, setWtError] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    if (!milestone.repo_root) return;
    fetchWorktrees(milestone.number)
      .then((d) => {
        const entry = (d.milestones || []).find((m) => m.milestone_number === milestone.number);
        if (entry?.error) setWtError(entry.error);
        setLiveWts(entry?.worktrees || []);
      })
      .catch((err) => setWtError(err.message));
  }, [milestone.number, milestone.repo_root]);

  const siblingPreview = repoRoot.trim()
    ? `${repoRoot.trim().replace(/[\\/]+$/, "")}-worktrees`
    : "<repo_root>-worktrees";

  async function handleSave(e) {
    e.preventDefault();
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const res = await updateMilestoneWorktree(milestone.number, {
        worktree_mode: mode,
        repo_root: repoRoot,
        integration_branch: branch,
        worktree_copy_files: copyFiles,
      });
      onSaved(res.milestone);
      setNotice("Worktree settings saved.");
      if (res.milestone.repo_root) {
        const d = await fetchWorktrees(milestone.number);
        const entry = (d.milestones || []).find((m) => m.milestone_number === milestone.number);
        setWtError(entry?.error || "");
        setLiveWts(entry?.worktrees || []);
      }
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal modal-wide" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <h2>Worktrees — M{milestone.number}: {milestone.title}</h2>
          <span className={`wt-badge ${mode === "per_task" ? "active" : ""}`}>{mode}</span>
        </div>
        <p className="rules-subtitle">
          When set to <code>per_task</code>, each claimed task gets an isolated git worktree under <code>{siblingPreview}</code>. Approving a task automatically rebases, fast-forward merges into the integration branch, and removes the worktree (alerting the supervisor on conflict/error).
        </p>
        {error && <div className="error-banner">{error}</div>}
        <form onSubmit={handleSave}>
          <div className="form-grid">
            <div className="form-field">
              <label>Worktree Mode</label>
              <select
                value={mode}
                onChange={(e) => setMode(e.target.value)}
                style={{
                  background: "var(--bg)",
                  border: "1px solid var(--border)",
                  color: "var(--text)",
                  padding: "7px 10px",
                  borderRadius: "6px",
                }}
              >
                <option value="off">off (shared workspace folder)</option>
                <option value="per_task">per_task (isolated sibling worktrees)</option>
              </select>
            </div>
            <div className="form-field">
              <label>Integration Branch</label>
              <input
                type="text"
                value={branch}
                onChange={(e) => setBranch(e.target.value)}
                placeholder="e.g. milestone-15"
              />
            </div>
          </div>
          <div className="form-field">
            <label>Repository Root Path</label>
            <input
              type="text"
              value={repoRoot}
              onChange={(e) => setRepoRoot(e.target.value)}
              placeholder="e.g. c:\Users\you\git\my-repo"
            />
          </div>
          <div className="form-field">
            <label>Gitignored Files to Copy (optional, comma-separated relative paths)</label>
            <input
              type="text"
              value={copyFiles}
              onChange={(e) => setCopyFiles(e.target.value)}
              placeholder="e.g. .env, local.properties"
            />
          </div>
          <div className="rules-footer" style={{ marginTop: 6 }}>
            <div>{notice && <span className="rules-status">{notice}</span>}</div>
            <div className="modal-actions" style={{ marginTop: 0 }}>
              <button type="button" className="btn" onClick={onClose}>Close</button>
              <button type="submit" className="btn btn-primary" disabled={saving}>
                {saving ? "Saving..." : "Save Worktree Config"}
              </button>
            </div>
          </div>
        </form>

        {(liveWts.length > 0 || wtError) && (
          <div className="quota-section">
            <div className="quota-section-head">
              <span>Active Managed Worktrees</span>
              <span className="msg-time">{liveWts.length} active</span>
            </div>
            {wtError && <div className="error-banner">{wtError}</div>}
            <div className="wt-list">
              {liveWts.map((wt) => (
                <div key={wt.path} className="wt-item">
                  <span>
                    <strong>{wt.branch || "(detached)"}</strong>
                    <span className="msg-time" style={{ marginLeft: 8 }}>{wt.path}</span>
                  </span>
                  <span style={{ display: "inline-flex", gap: 6 }}>
                    {wt.dirty && <span className="agent-quota low">dirty</span>}
                    {wt.ahead > 0 && <span className="wt-badge active">+{wt.ahead}</span>}
                    {wt.behind > 0 && <span className="wt-badge conflict">-{wt.behind}</span>}
                  </span>
                </div>
              ))}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

function AgentProfileModal({ agent, onClose, onSaved, onRemoved }) {
  const [model, setModel] = useState(agent.model || "");
  const [tier, setTier] = useState(agent.tier || "");
  const [capabilities, setCapabilities] = useState((agent.capabilities || []).join(", "));
  const [notes, setNotes] = useState(agent.notes || "");
  const [quotaStatus, setQuotaStatus] = useState(agent.quota_status || "ok");
  const [quotaPct, setQuotaPct] = useState(
    agent.quota_pct === null || agent.quota_pct === undefined ? "" : String(agent.quota_pct)
  );
  const [quotaNote, setQuotaNote] = useState(agent.quota_note || "");
  const [quotaNotice, setQuotaNotice] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [confirmRemove, setConfirmRemove] = useState(false);

  async function handleSaveQuota() {
    setSaving(true);
    setError("");
    setQuotaNotice("");
    try {
      const pctVal = quotaPct.trim() === "" ? null : Number(quotaPct);
      const res = await updateAgentQuota(agent.name, {
        quota_status: quotaStatus,
        quota_pct: pctVal,
        unavailable_until: quotaStatus === "exhausted" ? agent.unavailable_until || null : null,
        quota_note: quotaNote,
      });
      onSaved(res.agent);
      setQuotaNotice(`Quota updated (${res.agent.quota_status}).`);
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  }

  async function handleTogglePauseAgent() {
    setSaving(true);
    setError("");
    setQuotaNotice("");
    try {
      const nextPaused = !agent.paused;
      const res = await setAgentPaused(agent.name, nextPaused);
      onSaved(res.agent);
      setQuotaNotice(
        nextPaused
          ? agent.role === "supervisor"
            ? "Supervisor paused — it won't activate new tasks or take over work while in-flight workers continue."
            : "Agent paused — it will finish its current task and hold until resumed."
          : "Agent resumed — it will re-check board status for relevant tasks."
      );
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  }

  async function handleResumeAgent() {
    setSaving(true);
    setError("");
    setQuotaNotice("");
    try {
      const res = await resumeAgent(agent.name);
      onSaved(res.agent);
      setQuotaStatus("ok");
      setQuotaNote("");
      setQuotaNotice("Agent resumed — cooldown cleared.");
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  }

  async function handleRemove() {
    if (!confirmRemove) {
      setConfirmRemove(true);
      setTimeout(() => setConfirmRemove(false), 3500);
      return;
    }
    setSaving(true);
    setError("");
    try {
      await deleteAgent(agent.name);
      onRemoved(agent.name);
      onClose();
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  }

  async function handleSave(resetOverride = false) {
    setSaving(true);
    setError("");
    try {
      const res = await saveAgentProfile(agent.name, {
        model,
        tier,
        capabilities,
        notes,
        reset_override: resetOverride,
      });
      onSaved(res.agent);
      onClose();
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <h2>Agent Profile: {agent.name}</h2>
          <span className={`agent-role ${agent.role}`}>{agent.role}</span>
        </div>
        <p className="rules-subtitle">
          Prepopulated from agent handshake defaults. Saving here marks this profile as operator-overridden so re-registering won't overwrite your changes.
        </p>
        {error && <div className="error-banner">{error}</div>}
        <div className="form-grid">
          <div className="form-field">
            <label>Model</label>
            <input
              type="text"
              value={model}
              onChange={(e) => setModel(e.target.value)}
              placeholder="e.g. model-id"
            />
          </div>
          <div className="form-field">
            <label>Tier</label>
            <select
              value={tier}
              onChange={(e) => setTier(e.target.value)}
              style={{
                background: "var(--bg)",
                border: "1px solid var(--border)",
                color: "var(--text)",
                padding: "7px 10px",
                borderRadius: "6px",
              }}
            >
              <option value="">unset</option>
              <option value="fast">fast</option>
              <option value="balanced">balanced</option>
              <option value="high">high</option>
            </select>
          </div>
        </div>
        <div className="form-field">
          <label>Capabilities (comma-separated)</label>
          <input
            type="text"
            value={capabilities}
            onChange={(e) => setCapabilities(e.target.value)}
            placeholder="backend, tests, docs, ui"
          />
        </div>
        <div className="form-field">
          <label>Notes / Routing hint</label>
          <textarea
            value={notes}
            onChange={(e) => setNotes(e.target.value)}
            placeholder="Strengths, cost notes, or ideal task types..."
          />
        </div>

        <div className="quota-section">
          <div className="quota-section-head">
            <span>Quota &amp; Availability</span>
            <span className={`agent-quota ${quotaStatus}`}>
              {quotaStatus}
              {quotaPct.trim() !== "" ? ` · ${quotaPct.trim()}%` : ""}
            </span>
          </div>
          <div className="quota-grid">
            <div className="form-field">
              <label>Quota Status</label>
              <select
                value={quotaStatus}
                onChange={(e) => setQuotaStatus(e.target.value)}
                style={{
                  background: "var(--bg)",
                  border: "1px solid var(--border)",
                  color: "var(--text)",
                  padding: "7px 10px",
                  borderRadius: "6px",
                }}
              >
                <option value="ok">ok</option>
                <option value="low">low</option>
                <option value="exhausted">exhausted</option>
              </select>
            </div>
            <div className="form-field">
              <label>Remaining %</label>
              <input
                type="number"
                min={0}
                max={100}
                value={quotaPct}
                onChange={(e) => setQuotaPct(e.target.value)}
                placeholder="optional"
              />
            </div>
          </div>
          <div className="form-field">
            <label>Quota Note</label>
            <input
              type="text"
              value={quotaNote}
              onChange={(e) => setQuotaNote(e.target.value)}
              placeholder="Optional note or reset details"
            />
          </div>
          <div className="quota-actions">
            {quotaNotice && <span className="rules-status" style={{ marginRight: "auto" }}>{quotaNotice}</span>}
            <button
              type="button"
              className={`btn ${agent.paused ? "btn-paused" : ""}`}
              onClick={handleTogglePauseAgent}
              disabled={saving}
              title="Gracefully pause after current task, or resume and re-check board status"
            >
              {agent.paused ? "▶ Resume Agent" : "⏸ Pause Agent"}
            </button>
            {(agent.quota_status === "exhausted" || agent.unavailable_until || quotaStatus === "exhausted") && (
              <button
                type="button"
                className="btn"
                onClick={handleResumeAgent}
                disabled={saving}
              >
                Clear Cooldown
              </button>
            )}
            <button
              type="button"
              className="btn"
              onClick={handleSaveQuota}
              disabled={saving}
            >
              Save Quota
            </button>
          </div>
        </div>

        <div className="modal-actions">
          <button
            type="button"
            className={`btn ${confirmRemove ? "btn-danger" : ""}`}
            onClick={handleRemove}
            disabled={saving}
            style={{ marginRight: "auto" }}
          >
            {confirmRemove ? "Confirm Remove" : "Remove"}
          </button>
          {agent.profile_overridden && (
            <button type="button" className="btn" onClick={() => handleSave(true)} disabled={saving}>
              Unlock Defaults
            </button>
          )}
          <button type="button" className="btn" onClick={onClose}>
            Cancel
          </button>
          <button
            type="button"
            className="btn btn-primary"
            onClick={() => handleSave(false)}
            disabled={saving}
          >
            {saving ? "Saving..." : "Save Override"}
          </button>
        </div>
      </div>
    </div>
  );
}

function MetricsModal({ onClose }) {
  const [rows, setRows] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  useEffect(() => {
    fetchMetrics()
      .then((d) => setRows(d.agents || []))
      .catch((err) => setError(err.message))
      .finally(() => setLoading(false));
  }, []);

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal modal-wide" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <h2>Worker Performance Metrics</h2>
        </div>
        <p className="rules-subtitle">
          Computed live from SQLite history. Supervisors can read these via <code>get_metrics()</code> to route future tasks.
        </p>
        {error && <div className="error-banner">{error}</div>}
        {loading ? (
          <p className="rules-subtitle">Loading metrics...</p>
        ) : rows.length === 0 ? (
          <p className="rules-subtitle">No worker metrics recorded yet.</p>
        ) : (
          <div className="metrics-table-wrap">
            <table className="metrics-table">
              <thead>
                <tr>
                  <th>Agent</th>
                  <th>Model / Tier</th>
                  <th>Done</th>
                  <th>Active</th>
                  <th>Failed</th>
                  <th>1st-Pass</th>
                  <th>Avg Rev</th>
                  <th>Avg Min</th>
                  <th>Tags / Capabilities</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((r) => (
                  <tr key={r.agent}>
                    <td>
                      <strong>{r.agent}</strong>
                      {r.notes && <div className="settings-hint">{r.notes}</div>}
                    </td>
                    <td>
                      <div>{r.model || "default"}</div>
                      {r.tier && <span className={`agent-tier ${r.tier}`}>{r.tier}</span>}
                    </td>
                    <td className="metrics-num">{r.tasks_done}</td>
                    <td className="metrics-num">{r.tasks_active}</td>
                    <td className="metrics-num">{r.tasks_failed}</td>
                    <td className="metrics-num">
                      {r.first_pass_rate === null ? "—" : `${r.first_pass_rate}%`}
                    </td>
                    <td className="metrics-num">{r.avg_review_rounds}</td>
                    <td className="metrics-num">
                      {r.avg_duration_min === null ? "—" : `${r.avg_duration_min}m`}
                    </td>
                    <td>
                      <div className="tag-stat-list">
                        {Object.entries(r.by_tag || {}).map(([tag, st]) => (
                          <div key={tag} className="tag-stat-row">
                            <span className="cap-chip">{tag}</span>
                            <span className="recent-task-meta">
                              {st.done} done
                              {st.first_pass_rate !== null ? ` · ${st.first_pass_rate}% 1st` : ""}
                              {` · ${st.avg_review_rounds} rev`}
                              {st.avg_duration_min !== null ? ` · ${st.avg_duration_min}m` : ""}
                            </span>
                          </div>
                        ))}
                        {Object.keys(r.by_tag || {}).length === 0 && (r.capabilities || []).length > 0 && (
                          <div className="cap-chips" style={{ marginBottom: 0 }}>
                            {r.capabilities.map((tag) => (
                              <span key={tag} className="file-chip">{tag}</span>
                            ))}
                          </div>
                        )}
                      </div>
                      {(r.recent_completed || []).length > 0 && (
                        <div className="recent-tasks">
                          {r.recent_completed.map((t) => (
                            <div key={`${t.task_number}-${t.completed_at}`} className="recent-task-item">
                              <span className="recent-task-meta">{t.task_number}</span>
                              <span>{t.title}</span>
                              <span className="recent-task-meta">
                                ({t.review_rounds} rev{t.duration_min !== null ? `, ${t.duration_min}m` : ""})
                              </span>
                            </div>
                          ))}
                        </div>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        <div className="modal-actions">
          <button type="button" className="btn btn-primary" onClick={onClose}>
            Close
          </button>
        </div>
      </div>
    </div>
  );
}

function RulesModal({
  rules,
  proposals,
  settings,
  agents,
  onClose,
  onSaved,
  onSettingsSaved,
  onProposalUpdated,
  onOpenEvidence,
}) {
  const pendingProposals = useMemo(
    () => (proposals || []).filter((p) => p.status === "pending"),
    [proposals]
  );
  const pastProposals = useMemo(
    () => (proposals || []).filter((p) => p.status !== "pending").slice(0, 6),
    [proposals]
  );

  const [activeScope, setActiveScope] = useState(() =>
    pendingProposals.length > 0 ? "proposals" : "shared"
  );
  const [drafts, setDrafts] = useState(() => ({
    shared: rules?.scopes?.shared?.content || "",
    supervisor: rules?.scopes?.supervisor?.content || "",
    worker: rules?.scopes?.worker?.content || "",
  }));
  const [propDrafts, setPropDrafts] = useState({});
  const [propCats, setPropCats] = useState({});
  const [maxRounds, setMaxRounds] = useState(settings?.max_review_rounds || 5);
  const [savingLimit, setSavingLimit] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [confirmReset, setConfirmReset] = useState(false);

  useEffect(() => {
    setMaxRounds(settings?.max_review_rounds || 5);
  }, [settings?.max_review_rounds]);

  useEffect(() => {
    if (!rules?.scopes) return;
    setDrafts((prev) => ({
      shared: prev.shared === "" ? rules.scopes.shared?.content || "" : prev.shared,
      supervisor: prev.supervisor === "" ? rules.scopes.supervisor?.content || "" : prev.supervisor,
      worker: prev.worker === "" ? rules.scopes.worker?.content || "" : prev.worker,
    }));
  }, [rules]);

  const savedContent = rules?.scopes?.[activeScope]?.content || "";
  const isDirty = activeScope !== "proposals" && drafts[activeScope] !== savedContent;
  const limitDirty = Number(maxRounds) !== Number(settings?.max_review_rounds || 5);

  async function handleApproveProposal(p) {
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const edited = propDrafts[p.id] ?? p.proposed_rule;
      const cat = propCats[p.id] ?? p.category;
      const res = await approveRuleProposal(p.id, { edited_rule: edited, category: cat });
      onProposalUpdated(res.proposal);
      onSaved(res.rules, res.agents);
      setDrafts({
        shared: res.rules.scopes.shared?.content || "",
        supervisor: res.rules.scopes.supervisor?.content || "",
        worker: res.rules.scopes.worker?.content || "",
      });
      setNotice(`Approved proposal #${p.id} — pushed v${res.rules.version} to agents.`);
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  }

  async function handleRejectProposal(p) {
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const res = await rejectRuleProposal(p.id, {});
      onProposalUpdated(res.proposal);
      setNotice(`Rejected proposal #${p.id}.`);
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  }

  async function handleSaveLimit() {
    const val = Number(maxRounds);
    if (!Number.isInteger(val) || val < 1 || val > 50 || savingLimit) return;
    setSavingLimit(true);
    setError("");
    setNotice("");
    try {
      const updated = await saveSettings({ max_review_rounds: val });
      onSettingsSaved(updated);
      setNotice(`Max review rounds updated to ${updated.max_review_rounds}.`);
    } catch (err) {
      setError(err.message);
    } finally {
      setSavingLimit(false);
    }
  }

  async function handleSave() {
    if (saving || !drafts[activeScope].trim()) return;
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const res = await saveRule(activeScope, drafts[activeScope]);
      onSaved(res.rules, res.agents);
      setNotice(`Saved v${res.rules.version} — waiting agents woken to reload.`);
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  }

  async function handleReset() {
    if (!confirmReset) {
      setConfirmReset(true);
      setTimeout(() => setConfirmReset(false), 3500);
      return;
    }
    setConfirmReset(false);
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const res = await resetRules();
      setDrafts({
        shared: res.rules.scopes.shared?.content || "",
        supervisor: res.rules.scopes.supervisor?.content || "",
        worker: res.rules.scopes.worker?.content || "",
      });
      onSaved(res.rules, res.agents);
      setNotice(`Reset to defaults (v${res.rules.version}).`);
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal modal-wide" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <h2>Handshake Protocol Rules</h2>
          <span className="milestone-badge">v{rules?.version || 1}</span>
        </div>
        <p className="rules-subtitle">
          Delivered automatically to supervisor and worker agents on handshake (<code>register_agent</code>). Saving bumps the version and wakes waiting agents to reload immediately.
        </p>

        <div className="settings-bar">
          <div className="settings-label">
            <span>Max review rounds</span>
            <span className="settings-hint">
              Auto-escalates to human (needs_info) after this many <code>request_changes</code> rounds.
            </span>
          </div>
          <div className="settings-controls">
            <input
              type="number"
              min={1}
              max={50}
              value={maxRounds}
              onChange={(e) => setMaxRounds(e.target.value)}
              aria-label="Max review rounds"
            />
            <button
              type="button"
              className="btn btn-primary"
              onClick={handleSaveLimit}
              disabled={savingLimit || !limitDirty}
            >
              {savingLimit ? "Saving..." : "Save"}
            </button>
          </div>
        </div>

        {agents.length > 0 && (
          <div className="rules-agents-row">
            {agents.map((a) => (
              <span key={a.name} className={`agent-chip ${a.rules_up_to_date ? "" : "stale"}`}>
                <span className={`agent-role ${a.role}`}>{a.role}</span>
                <span>{a.name}</span>
                <span className={`agent-sync ${a.rules_up_to_date ? "" : "stale"}`}>
                  v{a.rules_version_seen} {a.rules_up_to_date ? "✓" : "↻ pending"}
                </span>
              </span>
            ))}
          </div>
        )}

        <div className="rules-tabs">
          <button
            type="button"
            className={`rules-tab ${activeScope === "proposals" ? "active" : ""}`}
            onClick={() => {
              setActiveScope("proposals");
              setNotice("");
            }}
          >
            Proposals
            {pendingProposals.length > 0 && (
              <span className="proposal-count-badge">{pendingProposals.length}</span>
            )}
          </button>
          {RULE_TABS.map((tab) => {
            const scopeOverridden = !!rules?.scopes?.[tab.id]?.is_overridden;
            const unsaved = drafts[tab.id] !== (rules?.scopes?.[tab.id]?.content || "");
            return (
              <button
                key={tab.id}
                type="button"
                className={`rules-tab ${activeScope === tab.id ? "active" : ""}`}
                onClick={() => {
                  setActiveScope(tab.id);
                  setNotice("");
                }}
                title={
                  scopeOverridden
                    ? `Customized in DB (differs from backend/default_rules/${tab.id}.md)`
                    : `Matches backend/default_rules/${tab.id}.md`
                }
              >
                {tab.label}
                {scopeOverridden && <span className="rule-custom-pill">✎ customized</span>}
                {unsaved ? " •" : ""}
              </button>
            );
          })}
        </div>

        {error && <div className="error-banner">{error}</div>}

        {activeScope === "proposals" ? (
          <div className="proposal-list">
            {pendingProposals.length === 0 && (
              <p className="rules-subtitle" style={{ margin: "6px 0" }}>
                No pending proposals. Supervisors only propose amendments when a general collaboration pattern recurs across ≥ 2 tasks.
              </p>
            )}
            {pendingProposals.map((p) => (
              <div key={p.id} className="proposal-card">
                <div className="proposal-head">
                  <div className="proposal-badges">
                    <span className="agent-role">{p.scope}</span>
                    <input
                      type="text"
                      value={propCats[p.id] ?? p.category}
                      onChange={(e) => setPropCats((prev) => ({ ...prev, [p.id]: e.target.value }))}
                      aria-label="Category"
                      style={{
                        width: 110,
                        background: "var(--bg)",
                        border: "1px solid var(--border)",
                        color: "var(--accent)",
                        fontFamily: "var(--mono)",
                        fontSize: 11,
                        padding: "2px 6px",
                        borderRadius: 4,
                      }}
                    />
                    <span className="msg-time">by {p.proposed_by}</span>
                  </div>
                  {p.weak_evidence && (
                    <span className="proposal-warn">⚠ fewer than 2 evidence tasks</span>
                  )}
                </div>
                <textarea
                  className="proposal-edit"
                  value={propDrafts[p.id] ?? p.proposed_rule}
                  onChange={(e) => setPropDrafts((prev) => ({ ...prev, [p.id]: e.target.value }))}
                  aria-label="Proposed rule text"
                />
                <p className="proposal-rationale">
                  <strong>Why:</strong> {p.rationale}
                </p>
                <div className="proposal-footer">
                  <div className="file-chips" style={{ marginBottom: 0 }}>
                    {(p.evidence_task_ids || []).map((ev) => (
                      <button
                        key={ev}
                        type="button"
                        className="proposal-ev-btn"
                        onClick={() => onOpenEvidence(ev)}
                        title={`Inspect task ${ev} flow`}
                      >
                        {ev}
                      </button>
                    ))}
                  </div>
                  <div style={{ display: "flex", gap: 6 }}>
                    <button
                      type="button"
                      className="btn btn-danger"
                      disabled={saving}
                      onClick={() => handleRejectProposal(p)}
                    >
                      Reject
                    </button>
                    <button
                      type="button"
                      className="btn btn-primary"
                      disabled={saving || !(propDrafts[p.id] ?? p.proposed_rule).trim()}
                      onClick={() => handleApproveProposal(p)}
                    >
                      Approve &amp; Push
                    </button>
                  </div>
                </div>
              </div>
            ))}

            {pastProposals.length > 0 && (
              <>
                <span className="agents-strip-label" style={{ marginTop: 4 }}>Recent Decisions</span>
                {pastProposals.map((p) => (
                  <div key={p.id} className={`proposal-card status-${p.status}`}>
                    <div className="proposal-head">
                      <div className="proposal-badges">
                        <span className="agent-role">{p.scope}</span>
                        <span className="cap-chip">{p.category}</span>
                        <span className={`status-pill ${p.status === "approved" ? "done" : "failed"}`}>
                          {p.status}
                        </span>
                      </div>
                      <span className="msg-time">{formatTime(p.decided_at)}</span>
                    </div>
                    <p className="proposal-rationale" style={{ color: "var(--text)" }}>
                      {p.proposed_rule}
                    </p>
                  </div>
                ))}
              </>
            )}
          </div>
        ) : (
          <textarea
            className="rules-textarea"
            value={drafts[activeScope]}
            onChange={(e) => setDrafts((prev) => ({ ...prev, [activeScope]: e.target.value }))}
            aria-label={`${activeScope} rules`}
          />
        )}

        <div className="rules-footer">
          <div>
            {notice ? (
              <span className="rules-status">{notice}</span>
            ) : (
              activeScope !== "proposals" &&
              (rules?.scopes?.[activeScope]?.is_overridden ? (
                <span className="rule-custom-note">
                  ✎ Differs from <code>backend/default_rules/{activeScope}.md</code> (stored in DB only)
                </span>
              ) : (
                <span className="rules-subtitle" style={{ margin: 0 }}>
                  Matches <code>backend/default_rules/{activeScope}.md</code>
                </span>
              ))
            )}
          </div>
          <div className="modal-actions" style={{ marginTop: 0 }}>
            {activeScope !== "proposals" && (
              <button
                type="button"
                className={`btn ${confirmReset ? "btn-danger" : ""}`}
                onClick={handleReset}
                disabled={saving || !rules?.has_overrides}
                title={
                  rules?.has_overrides
                    ? "Restore all scopes from backend/default_rules/*.md"
                    : "All scopes already match backend/default_rules/*.md"
                }
              >
                {confirmReset ? "Confirm Reset Defaults" : "Reset Defaults"}
              </button>
            )}
            <button type="button" className="btn" onClick={onClose}>
              Close
            </button>
            {activeScope !== "proposals" && (
              <button
                type="button"
                className="btn btn-primary"
                onClick={handleSave}
                disabled={saving || !isDirty || !drafts[activeScope].trim()}
              >
                {saving ? "Saving..." : "Save & Push to Agents"}
              </button>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

function NewTaskModal({ onClose, onCreated }) {
  const [form, setForm] = useState({
    milestone_number: 1,
    milestone_title: "Core Features",
    task_number: "",
    title: "",
    description: "",
    source_agent: "supervisor",
    assigned_agent: "",
    initial_status: "todo",
    capability_tags: "",
  });
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);

  async function handleSubmit(e) {
    e.preventDefault();
    setError("");
    setSaving(true);
    try {
      await createTask({
        ...form,
        milestone_number: Number(form.milestone_number),
        assigned_agent: form.assigned_agent.trim() || null,
        capability_tags: form.capability_tags.trim() || null,
      });
      onCreated();
      onClose();
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <h2>Delegate New Task</h2>
        {error && <div className="error-banner">{error}</div>}
        <form onSubmit={handleSubmit}>
          <div className="form-grid">
            <div className="form-field">
              <label>Milestone #</label>
              <input
                type="number"
                min={1}
                required
                value={form.milestone_number}
                onChange={(e) => setForm({ ...form, milestone_number: e.target.value })}
              />
            </div>
            <div className="form-field">
              <label>Milestone Title</label>
              <input
                type="text"
                value={form.milestone_title}
                onChange={(e) => setForm({ ...form, milestone_title: e.target.value })}
                placeholder="Core Features"
              />
            </div>
          </div>

          <div className="form-grid">
            <div className="form-field">
              <label>Task #</label>
              <input
                type="text"
                required
                value={form.task_number}
                onChange={(e) => setForm({ ...form, task_number: e.target.value })}
                placeholder="T1.1"
              />
            </div>
            <div className="form-field">
              <label>Assigned Agent (optional)</label>
              <input
                type="text"
                value={form.assigned_agent}
                onChange={(e) => setForm({ ...form, assigned_agent: e.target.value })}
                placeholder="worker-1"
              />
            </div>
          </div>

          <div className="form-field">
            <label>Task Title</label>
            <input
              type="text"
              required
              value={form.title}
              onChange={(e) => setForm({ ...form, title: e.target.value })}
              placeholder="Implement token refresh endpoint"
            />
          </div>

          <div className="form-field">
            <label>Capability Tags (optional, comma-separated)</label>
            <input
              type="text"
              value={form.capability_tags}
              onChange={(e) => setForm({ ...form, capability_tags: e.target.value })}
              placeholder="backend, tests, docs"
            />
          </div>

          <div className="form-field">
            <label>Details / Context</label>
            <textarea
              value={form.description}
              onChange={(e) => setForm({ ...form, description: e.target.value })}
              placeholder={"Goal:\nContext & scope:\nConstraints:\nAcceptance criteria & verification:"}
            />
          </div>

          <div className="form-grid">
            <div className="form-field">
              <label>Source Agent</label>
              <input
                type="text"
                required
                value={form.source_agent}
                onChange={(e) => setForm({ ...form, source_agent: e.target.value })}
              />
            </div>
            <div className="form-field">
              <label>Initial Status</label>
              <select
                value={form.initial_status}
                onChange={(e) => setForm({ ...form, initial_status: e.target.value })}
                style={{
                  background: "var(--bg)",
                  border: "1px solid var(--border)",
                  color: "var(--text)",
                  padding: "7px 10px",
                  borderRadius: "6px",
                }}
              >
                <option value="todo">Todo (dispatch now)</option>
                <option value="backlog">Backlog (queue for later)</option>
              </select>
            </div>
          </div>

          <div className="modal-actions">
            <button type="button" className="btn" onClick={onClose}>
              Cancel
            </button>
            <button type="submit" className="btn btn-primary" disabled={saving}>
              {saving ? "Creating..." : "Create Task"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

export default function App() {
  const [board, setBoard] = useState({ milestones: [], counts: { ...EMPTY_COUNTS } });
  const [rules, setRules] = useState({ version: 1, scopes: {} });
  const [proposals, setProposals] = useState([]);
  const [settings, setSettings] = useState({ max_review_rounds: 5, board_paused: false });
  const [agents, setAgents] = useState([]);
  const [activityByTask, setActivityByTask] = useState({});
  const hydratedActivityRef = useRef(new Set());
  const [conn, setConn] = useState("connecting");
  const [filter, setFilter] = useState("all");
  const [expandedOverrides, setExpandedOverrides] = useState({});
  const [collapsedMilestones, setCollapsedMilestones] = useState({});
  const [showNewModal, setShowNewModal] = useState(false);
  const [showRulesModal, setShowRulesModal] = useState(false);
  const [showMetricsModal, setShowMetricsModal] = useState(false);
  const [editingAgent, setEditingAgent] = useState(null);
  const [worktreeMilestone, setWorktreeMilestone] = useState(null);
  const [flowTaskId, setFlowTaskId] = useState(null);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [error, setError] = useState("");
  const [confirmReset, setConfirmReset] = useState(false);
  const [togglingPause, setTogglingPause] = useState(false);
  const [togglingAgentPause, setTogglingAgentPause] = useState({});

  const hasActiveTask = useMemo(
    () =>
      board.milestones.some((ms) =>
        ms.tasks.some((t) => ACTIVE_STATUSES.has(t.status))
      ),
    [board.milestones]
  );

  useEffect(() => {
    if (!hasActiveTask && agents.length === 0) return;
    setNowMs(Date.now());
    const intervalMs = hasActiveTask ? 1000 : 15000;
    const id = setInterval(() => setNowMs(Date.now()), intervalMs);
    return () => clearInterval(id);
  }, [hasActiveTask, agents.length]);

  const flowTask = useMemo(() => {
    if (flowTaskId === null) return null;
    for (const ms of board.milestones) {
      const found = ms.tasks.find((t) => t.id === flowTaskId);
      if (found) return found;
    }
    return null;
  }, [board.milestones, flowTaskId]);

  const loadBoard = useCallback(async () => {
    try {
      const data = await fetchBoard();
      setBoard({ milestones: data.milestones, counts: data.counts });
      if (data.rules) setRules(data.rules);
      if (data.rule_proposals) setProposals(data.rule_proposals);
      if (data.settings) setSettings(data.settings);
      if (data.agents) setAgents(data.agents);
      setError("");
    } catch (err) {
      setError(err.message);
    }
  }, []);

  useEffect(() => {
    loadBoard();
  }, [loadBoard]);

  const hydrateActivity = useCallback(async (taskId) => {
    if (hydratedActivityRef.current.has(taskId)) return;
    hydratedActivityRef.current.add(taskId);
    const data = await fetchActivity(taskId);
    if (data.lines?.length) {
      setActivityByTask((prev) => ({
        ...prev,
        [taskId]: data.lines.slice(-200),
      }));
    }
  }, []);

  useEffect(() => {
    const clearOverrideIfStatusChanged = (taskId, statusChanged) => {
      if (!statusChanged) return;
      setExpandedOverrides((prev) => {
        if (!(taskId in prev)) return prev;
        const next = { ...prev };
        delete next[taskId];
        return next;
      });
    };

    const unsubscribe = subscribeEvents(
      {
        connected: () => loadBoard(),
        milestone_upserted: ({ milestone }) => {
          setBoard((prev) => {
            const exists = prev.milestones.some((m) => m.id === milestone.id);
            const milestones = exists
              ? prev.milestones.map((m) => (m.id === milestone.id ? { ...m, ...milestone } : m))
              : [...prev.milestones, { ...milestone, tasks: [], counts: { ...EMPTY_COUNTS } }].sort(
                  (a, b) => a.number - b.number
                );
            return computeCounts(milestones);
          });
        },
        task_created: ({ task, milestone, message }) => {
          setBoard((prev) => upsertTaskInBoard(prev, task, milestone, message).board);
        },
        task_updated: ({ task, message }) => {
          setBoard((prev) => {
            const res = upsertTaskInBoard(prev, task, null, message);
            clearOverrideIfStatusChanged(task.id, res.statusChanged);
            return res.board;
          });
        },
        task_activity: ({ task_id, lines }) => {
          if (!lines?.length) return;
          setActivityByTask((prev) => {
            const existing = prev[task_id] || [];
            return { ...prev, [task_id]: [...existing, ...lines].slice(-200) };
          });
        },
        message_created: ({ task, message, status_changed }) => {
          setBoard((prev) => {
            const res = upsertTaskInBoard(prev, task, null, message);
            clearOverrideIfStatusChanged(task.id, status_changed || res.statusChanged);
            return res.board;
          });
        },
        rules_updated: ({ rules: nextRules, agents: nextAgents }) => {
          if (nextRules) setRules(nextRules);
          if (nextAgents) setAgents(nextAgents);
        },
        proposal_created: ({ proposal }) => {
          if (!proposal) return;
          setProposals((prev) => [proposal, ...prev.filter((x) => x.id !== proposal.id)]);
        },
        proposal_updated: ({ proposal }) => {
          if (!proposal) return;
          setProposals((prev) =>
            prev.some((x) => x.id === proposal.id)
              ? prev.map((x) => (x.id === proposal.id ? proposal : x))
              : [proposal, ...prev]
          );
        },
        settings_updated: ({ settings: nextSettings }) => {
          if (!nextSettings) return;
          setSettings(nextSettings);
          const limit = nextSettings.max_review_rounds;
          setBoard((prev) => ({
            ...prev,
            milestones: prev.milestones.map((ms) => ({
              ...ms,
              tasks: ms.tasks.map((t) => {
                const used = t.review_rounds || 0;
                return {
                  ...t,
                  max_review_rounds: limit,
                  review_rounds_remaining: Math.max(0, limit - used),
                };
              }),
            })),
          }));
        },
        agent_updated: ({ agent }) => {
          if (!agent) return;
          setAgents((prev) => {
            const idx = prev.findIndex((a) => a.name === agent.name);
            if (idx === -1) return [agent, ...prev];
            const next = [...prev];
            next[idx] = agent;
            return next;
          });
        },
        agent_removed: ({ name }) => {
          if (!name) return;
          setAgents((prev) => prev.filter((a) => a.name !== name));
        },
        board_reset: () => {
          setBoard({ milestones: [], counts: { ...EMPTY_COUNTS } });
          setActivityByTask({});
          hydratedActivityRef.current.clear();
          setExpandedOverrides({});
          setCollapsedMilestones({});
        },
      },
      setConn
    );
    return unsubscribe;
  }, [loadBoard]);

  const handleToggleTask = useCallback((taskId, nextOpen) => {
    setExpandedOverrides((prev) => ({ ...prev, [taskId]: nextOpen }));
  }, []);

  const handleSendMessage = useCallback(async (taskId, payload) => {
    try {
      await postMessage(taskId, payload);
      setError("");
    } catch (err) {
      setError(err.message);
    }
  }, []);

  const handleActivateTask = useCallback(async (task) => {
    try {
      await activateTask(task.id, { agent: "human" });
      setError("");
    } catch (err) {
      setError(err.message);
    }
  }, []);

  const handleResumeTask = useCallback(async (task, targetAgent) => {
    try {
      await resumeTask(task.id, {
        agent: "human",
        assigned_agent: targetAgent || undefined,
      });
      setError("");
    } catch (err) {
      setError(err.message);
    }
  }, []);

  const handleTogglePause = useCallback(async () => {
    if (togglingPause) return;
    setTogglingPause(true);
    try {
      const updated = await saveSettings({ board_paused: !settings.board_paused });
      setSettings(updated);
      setError("");
    } catch (err) {
      setError(err.message);
    } finally {
      setTogglingPause(false);
    }
  }, [settings.board_paused, togglingPause]);

  const handleToggleAgentPause = useCallback(async (agent) => {
    if (togglingAgentPause[agent.name]) return;
    setTogglingAgentPause((prev) => ({ ...prev, [agent.name]: true }));
    try {
      const res = await setAgentPaused(agent.name, !agent.paused);
      if (res.agent) {
        setAgents((prev) => prev.map((a) => (a.name === res.agent.name ? res.agent : a)));
      }
      setError("");
    } catch (err) {
      setError(err.message);
    } finally {
      setTogglingAgentPause((prev) => ({ ...prev, [agent.name]: false }));
    }
  }, [togglingAgentPause]);

  const handleReset = useCallback(async () => {
    if (!confirmReset) {
      setConfirmReset(true);
      setTimeout(() => setConfirmReset(false), 3500);
      return;
    }
    setConfirmReset(false);
    try {
      await resetBoard();
    } catch (err) {
      setError(err.message);
    }
  }, [confirmReset]);

  const expandAll = () => {
    const next = {};
    for (const ms of board.milestones) {
      for (const t of ms.tasks) next[t.id] = true;
    }
    setExpandedOverrides(next);
  };

  const collapseDone = () => {
    const next = { ...expandedOverrides };
    for (const ms of board.milestones) {
      for (const t of ms.tasks) {
        if (t.status === "done") next[t.id] = false;
      }
    }
    setExpandedOverrides(next);
  };

  const visibleMilestones = useMemo(() => {
    if (filter === "all") return board.milestones;
    return board.milestones
      .map((ms) => ({
        ...ms,
        tasks: ms.tasks.filter((t) => {
          if (filter === "active") return t.status === "in_progress" || t.status === "todo";
          return t.status === filter;
        }),
      }))
      .filter((ms) => ms.tasks.length > 0);
  }, [board.milestones, filter]);

  const { counts } = board;
  const hasStaleAgent = agents.some((a) => !a.rules_up_to_date);
  const pendingProposalCount = proposals.filter((p) => p.status === "pending").length;

  const openEvidenceTask = useCallback(
    (ref) => {
      const target = String(ref).trim().toLowerCase();
      for (const ms of board.milestones) {
        const found = ms.tasks.find(
          (t) => String(t.id) === target || t.task_number.toLowerCase() === target
        );
        if (found) {
          setShowRulesModal(false);
          setFlowTaskId(found.id);
          return;
        }
      }
    },
    [board.milestones]
  );

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <img src="/logo.svg" alt="AICrewDeck" className="brand-logo" />
          <div>
            <h1>AICrewDeck</h1>
            <p className="brand-sub">One deck to coordinate a crew of AI agents</p>
          </div>
        </div>

        <div className="topbar-right">
          <span className={`conn-pill ${conn}`}>
            <span className={`dot ${conn === "live" ? "pulse" : ""}`} />
            {conn === "live" ? "Live SSE" : conn === "reconnecting" ? "Reconnecting..." : "Connecting..."}
          </span>
          <button
            type="button"
            className={`btn ${settings.board_paused ? "btn-paused" : ""}`}
            onClick={handleTogglePause}
            disabled={togglingPause}
            title="Gracefully pause starting new tasks without killing a running step"
          >
            {settings.board_paused ? "▶ Resume Board" : "⏸ Pause Board"}
          </button>
          <button type="button" className="btn" onClick={() => setShowMetricsModal(true)}>
            Metrics
          </button>
          <button
            type="button"
            className={`btn ${hasStaleAgent || pendingProposalCount > 0 ? "btn-rules-stale" : ""}`}
            onClick={() => setShowRulesModal(true)}
            title="View and edit live handshake rules and pending contract proposals"
          >
            Protocol Rules
            <span className="rules-ver">v{rules?.version || 1}</span>
            {rules?.has_overrides && (
              <span title="One or more rule scopes differ from backend/default_rules/*.md"> ✎</span>
            )}
            {pendingProposalCount > 0 && (
              <span className="proposal-count-badge">{pendingProposalCount}</span>
            )}
            {hasStaleAgent ? " ↻" : ""}
          </button>
          <button type="button" className="btn btn-primary" onClick={() => setShowNewModal(true)}>
            + New Task
          </button>
          <button
            type="button"
            className={`btn ${confirmReset ? "btn-danger" : ""}`}
            onClick={handleReset}
          >
            {confirmReset ? "Confirm Reset" : "Reset"}
          </button>
        </div>
      </header>

      {settings.board_paused && (
        <div className="paused-banner">
          <span>
            <strong>Board paused:</strong> Active steps may finish safely, and no new tasks will be claimed or activated until you resume.
          </span>
          <button type="button" className="btn btn-primary" onClick={handleTogglePause}>
            Resume
          </button>
        </div>
      )}

      {agents.length > 0 && (
        <div className="agents-strip">
          <span className="agents-strip-label">Agents</span>
          {agents.map((a) => {
            const qStatus = a.quota_status || "ok";
            const untilShort = formatUntilShort(a.unavailable_until, nowMs);
            const showQuota = qStatus !== "ok" || a.quota_pct !== null && a.quota_pct !== undefined;
            const chipQuotaCls =
              qStatus === "exhausted" ? "exhausted" : qStatus === "low" ? "quota-low" : "";
            const presence = getAgentPresence(a, nowMs);
            return (
              <div key={a.name} className="agent-chip-group">
                <button
                  type="button"
                  className={`agent-chip agent-chip-btn ${a.rules_up_to_date ? "" : "stale"} ${chipQuotaCls} ${a.paused ? "paused" : ""} ${presence.status === "offline" ? "offline" : ""}`}
                  title={`${presence.label} · Click to edit profile & quota · Model: ${a.model || "default"} · Status: ${a.paused ? "paused (finishes current task then holds)" : "active"} · Quota: ${qStatus}${a.quota_note ? ` (${a.quota_note})` : ""} · Capabilities: ${(a.capabilities || []).join(", ") || "none"} · Last seen ${formatTime(a.last_seen_at)}`}
                  onClick={() => setEditingAgent(a)}
                >
                  <span
                    className={`agent-presence-dot ${presence.status}`}
                    title={presence.label}
                    aria-label={presence.label}
                  />
                  <span className={`agent-role ${a.role}`}>{a.role}</span>
                  <span>{a.name}</span>
                  <span className="msg-time" style={{ fontSize: "10.5px" }}>
                    {a.model || "model?"}
                  </span>
                  {a.tier && <span className={`agent-tier ${a.tier}`}>{a.tier}</span>}
                  {a.paused && <span className="agent-paused-pill">paused</span>}
                  {showQuota && (
                    <span className={`agent-quota ${qStatus}`}>
                      {qStatus}
                      {a.quota_pct !== null && a.quota_pct !== undefined ? ` ${a.quota_pct}%` : ""}
                      {untilShort ? ` · until ${untilShort}` : ""}
                    </span>
                  )}
                  <span className={`agent-sync ${a.rules_up_to_date ? "" : "stale"}`}>
                    v{a.rules_version_seen} {a.rules_up_to_date ? "✓" : "↻"}
                  </span>
                  {a.profile_overridden && <span title="Operator override active">✎</span>}
                </button>
                <button
                  type="button"
                  className={`agent-pause-btn ${a.paused ? "paused" : ""}`}
                  disabled={!!togglingAgentPause[a.name]}
                  onClick={() => handleToggleAgentPause(a)}
                  title={
                    a.paused
                      ? `Resume ${a.name} (re-checks board status for relevant tasks)`
                      : a.role === "supervisor"
                        ? `Pause ${a.name} (stops new backlog activations & takeovers while workers continue)`
                        : `Pause ${a.name} after its current task finishes`
                  }
                  aria-label={a.paused ? `Resume ${a.name}` : `Pause ${a.name}`}
                >
                  {a.paused ? "▶" : "⏸"}
                </button>
              </div>
            );
          })}
        </div>
      )}

      <div className="toolbar">
        <div className="filters">
          {[
            { id: "all", label: "All", count: counts.total },
            { id: "in_progress", label: "Running", count: counts.in_progress },
            { id: "needs_info", label: "Needs Info", count: counts.needs_info },
            { id: "on_hold", label: "On Hold", count: counts.on_hold },
            { id: "in_review", label: "In Review", count: counts.in_review },
            { id: "changes_requested", label: "Changes Req", count: counts.changes_requested },
            { id: "todo", label: "Todo", count: counts.todo },
            { id: "backlog", label: "Backlog", count: counts.backlog },
            { id: "done", label: "Done", count: counts.done },
            { id: "failed", label: "Failed", count: counts.failed },
          ].map((item) => (
            <button
              key={item.id}
              type="button"
              className={`filter-chip ${filter === item.id ? "active" : ""}`}
              onClick={() => setFilter(item.id)}
            >
              <span>{item.label}</span>
              <span className="filter-count">{item.count || 0}</span>
            </button>
          ))}
        </div>

        <div className="toolbar-actions">
          <button type="button" className="btn" onClick={expandAll}>
            Expand all
          </button>
          <button type="button" className="btn" onClick={collapseDone}>
            Collapse done
          </button>
        </div>
      </div>

      {error && <div className="error-banner">{error}</div>}

      {visibleMilestones.length === 0 ? (
        <div className="empty-state">
          <h2>{counts.total === 0 ? "No tasks yet" : "No tasks match this filter"}</h2>
          {counts.total === 0 ? (
            <>
              <p>Delegate a task via the API, MCP server, or the demo script to watch agents collaborate live.</p>
              <code>python backend/demo_agents.py --reset</code>
            </>
          ) : (
            <p>Switch back to All to view all milestones and tasks.</p>
          )}
        </div>
      ) : (
        <div className="milestones">
          {visibleMilestones.map((ms) => {
            const mc = ms.counts || EMPTY_COUNTS;
            const pct = mc.total > 0 ? Math.round((mc.done / mc.total) * 100) : 0;
            const isCollapsed = !!collapsedMilestones[ms.id];

            return (
              <section key={ms.id} className="milestone">
                <div
                  className="milestone-header"
                  onClick={() =>
                    setCollapsedMilestones((prev) => ({ ...prev, [ms.id]: !prev[ms.id] }))
                  }
                >
                  <div className="milestone-title-group">
                    <span className={`chevron ${isCollapsed ? "" : "open"}`}>▸</span>
                    <span className="milestone-badge">M{ms.number}</span>
                    <span className="milestone-title">{ms.title}</span>
                  </div>

                  <div className="milestone-meta">
                    <button
                      type="button"
                      className={`wt-btn ${ms.worktree_mode === "per_task" ? "enabled" : ""}`}
                      onClick={(e) => {
                        e.stopPropagation();
                        setWorktreeMilestone(ms);
                      }}
                      title="Configure isolated git worktrees for this milestone"
                    >
                      ⎇ {ms.worktree_mode === "per_task" ? `worktrees: ${ms.integration_branch}` : "Worktrees"}
                    </button>
                    <span>
                      {mc.done}/{mc.total} done
                      {mc.in_progress > 0 ? ` · ${mc.in_progress} running` : ""}
                      {mc.in_review > 0 ? ` · ${mc.in_review} in review` : ""}
                      {mc.changes_requested > 0 ? ` · ${mc.changes_requested} fixes req` : ""}
                      {mc.on_hold > 0 ? ` · ${mc.on_hold} on hold` : ""}
                      {mc.needs_info > 0 ? ` · ${mc.needs_info} waiting` : ""}
                      {mc.backlog > 0 ? ` · ${mc.backlog} backlog` : ""}
                    </span>
                    <div className="progress-track" aria-label={`${pct}% complete`}>
                      <div className="progress-fill" style={{ width: `${pct}%` }} />
                    </div>
                  </div>
                </div>

                {!isCollapsed && (
                  <div className="milestone-tasks">
                    {ms.tasks.map((task) => {
                      const expanded =
                        task.id in expandedOverrides
                          ? expandedOverrides[task.id]
                          : defaultExpandedForStatus(task.status);
                      return (
                        <TaskCard
                          key={task.id}
                          task={task}
                          expanded={expanded}
                          onToggle={handleToggleTask}
                          onSendMessage={handleSendMessage}
                          onActivate={handleActivateTask}
                          onResumeTask={handleResumeTask}
                          onOpenFlow={setFlowTaskId}
                          agents={agents}
                          nowMs={nowMs}
                          activityLines={activityByTask[task.id]}
                          onHydrateActivity={hydrateActivity}
                        />
                      );
                    })}
                  </div>
                )}
              </section>
            );
          })}
        </div>
      )}

      {showNewModal && <NewTaskModal onClose={() => setShowNewModal(false)} onCreated={() => {}} />}

      {showRulesModal && (
        <RulesModal
          rules={rules}
          proposals={proposals}
          settings={settings}
          agents={agents}
          onClose={() => setShowRulesModal(false)}
          onSaved={(nextRules, nextAgents) => {
            if (nextRules) setRules(nextRules);
            if (nextAgents) setAgents(nextAgents);
          }}
          onSettingsSaved={(nextSettings) => {
            setSettings(nextSettings);
            loadBoard();
          }}
          onProposalUpdated={(updated) => {
            setProposals((prev) => prev.map((x) => (x.id === updated.id ? updated : x)));
          }}
          onOpenEvidence={openEvidenceTask}
        />
      )}

      {showMetricsModal && <MetricsModal onClose={() => setShowMetricsModal(false)} />}

      {flowTask && (
        <SequenceModal
          task={flowTask}
          nowMs={nowMs}
          onClose={() => setFlowTaskId(null)}
        />
      )}

      {editingAgent && (
        <AgentProfileModal
          agent={editingAgent}
          onClose={() => setEditingAgent(null)}
          onSaved={(updated) => {
            setAgents((prev) => prev.map((a) => (a.name === updated.name ? updated : a)));
            setEditingAgent((cur) => (cur && cur.name === updated.name ? updated : cur));
          }}
          onRemoved={(removedName) => {
            setAgents((prev) => prev.filter((a) => a.name !== removedName));
          }}
        />
      )}

      {worktreeMilestone && (
        <WorktreeModal
          milestone={worktreeMilestone}
          onClose={() => setWorktreeMilestone(null)}
          onSaved={(updatedMs) => {
            setWorktreeMilestone((cur) => (cur && cur.number === updatedMs.number ? { ...cur, ...updatedMs } : cur));
            setBoard((prev) => ({
              ...prev,
              milestones: prev.milestones.map((m) =>
                m.number === updatedMs.number ? { ...m, ...updatedMs } : m
              ),
            }));
          }}
        />
      )}
    </div>
  );
}
