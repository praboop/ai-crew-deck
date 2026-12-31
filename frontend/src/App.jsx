import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  activateTask,
  approveRuleProposal,
  closeThread,
  createTask,
  deleteAgent,
  deleteDirectMessage,
  deleteResource,
  fetchActivity,
  fetchAgentConsole,
  fetchAgentDeleteImpact,
  fetchBoard,
  fetchMetrics,
  fetchResources,
  fetchRunners,
  fetchWorktrees,
  markDirectMessagesRead,
  postMessage,
  registerAgent,
  rejectRuleProposal,
  releaseResource,
  reopenThread,
  resetBoard,
  resetRules,
  resumeAgent,
  resumeTask,
  saveAgentProfile,
  saveResource,
  saveRule,
  saveRunnerConfig,
  saveSettings,
  sendDirectMessage,
  setAgentPaused,
  startAllRunners,
  startRunner,
  stopAllRunners,
  stopRunner,
  subscribeEvents,
  updateAgentQuota,
  updateMilestoneWorktree,
} from "./api.js";

const APP_VERSION = "0.5.0";
const REPO_URL = "https://github.com/praboop/ai-crew-deck";
const STORAGE_KEY = "aicrewdeck_ui_prefs_v1";
const MAX_INLINE_AGENTS = 5;

function loadUiPrefs() {
  try {
    return JSON.parse(localStorage.getItem(STORAGE_KEY) || "{}") || {};
  } catch {
    return {};
  }
}

function saveUiPrefs(next) {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
  } catch {
    // Ignore storage quota errors.
  }
}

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

function getAgentPresence(agent, nowMs, runnerInfo = null) {
  const seenMs = Date.parse(agent?.last_seen_at || "");
  const seenSuffix = Number.isFinite(seenMs) ? ` · seen ${formatDuration(Math.max(0, nowMs - seenMs))} ago` : "";
  if (agent?.busy) {
    const startMs = Date.parse(agent.busy_started_at || "");
    const elapsed = Number.isFinite(startMs) ? ` · ${formatDuration(Math.max(0, nowMs - startMs))}` : "";
    const target = agent.busy_task_number || (agent.busy_task_id ? `#${agent.busy_task_id}` : "turn");
    return {
      status: "working",
      label: `Working on ${target}${elapsed}${agent.busy_trigger ? ` (${agent.busy_trigger})` : ""}`,
      elapsed,
      target,
    };
  }
  if (agent?.presence_connected === true) {
    return { status: "online", label: `Idle / waiting (live SSE${seenSuffix})` };
  }
  if (agent?.presence_state === "offline") {
    return { status: "offline", label: `Offline (disconnected${seenSuffix})` };
  }
  if (runnerInfo?.configured && !runnerInfo.running) {
    return { status: "offline", label: `Offline (stopped${seenSuffix})` };
  }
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

function ReplyBar({ task, onSend, inputRef, kindOverride }) {
  const getDefaultKind = (status) => {
    if (status === "needs_info") return "answer";
    if (status === "in_review") return "review_feedback";
    return "status";
  };
  const defaultTo = task.assigned_agent || task.source_agent || "supervisor";
  const [kind, setKind] = useState(() => kindOverride?.kind || getDefaultKind(task.status));
  const [body, setBody] = useState("");
  const [sending, setSending] = useState(false);

  useEffect(() => {
    setKind(getDefaultKind(task.status));
  }, [task.id, task.status]);

  useEffect(() => {
    if (kindOverride?.kind) {
      setKind(kindOverride.kind);
    }
  }, [kindOverride?.token]);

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
        ref={inputRef}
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

          {task.status === "backlog" && (task.unmet_blockers || []).some((u) => u.status === "failed" || u.status === "on_hold") && (
          <div className="reset-warn" style={{ marginBottom: 0 }}>
            ⚠ Upstream blocker stalled:{" "}
            {(task.unmet_blockers || [])
              .filter((u) => u.status === "failed" || u.status === "on_hold")
              .map((u) => `${u.task_number} (${u.status})`)
              .join(", ")}
            . Keep in backlog until resolved.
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

function agentLabel(a) {
  const dn = (a?.display_name || "").trim();
  return dn || a?.name || "";
}

function AgentProfileModal({
  agent,
  runnerConfig,
  runnerStatus,
  autoExpandRunner = false,
  embedded = false,
  onClose,
  onSaved,
  onRemoved,
  onMessage,
  onOpenConsole,
  onRunnersChanged,
}) {
  const [displayName, setDisplayName] = useState(agent.display_name || "");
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
  const [deleteImpact, setDeleteImpact] = useState(null);
  const [loadingImpact, setLoadingImpact] = useState(false);
  const [forceRemove, setForceRemove] = useState(false);
  const [removeRunnerCfg, setRemoveRunnerCfg] = useState(true);
  const [runnerOpen, setRunnerOpen] = useState(() => autoExpandRunner || !!(runnerConfig?.cmd || runnerConfig?.workspace));
  const [rcForm, setRcForm] = useState(() => ({
    workspace: runnerConfig?.workspace || "",
    cmd: runnerConfig?.cmd || "",
    cmd_timeout: runnerConfig?.cmd_timeout ?? 600,
    rotate_every: runnerConfig?.rotate_every ?? 3,
    milestone: runnerConfig?.milestone ?? 0,
    copy_files: runnerConfig?.copy_files || "",
    no_worktrees: !!runnerConfig?.no_worktrees,
    auto_start: !!runnerConfig?.auto_start,
  }));
  const [rcNotice, setRcNotice] = useState(() =>
    autoExpandRunner && !(runnerConfig?.cmd && runnerConfig?.workspace)
      ? "Create a runner launch config (workspace & CLI command) before starting."
      : ""
  );
  const [rcBusy, setRcBusy] = useState(false);

  async function handleSaveRunner() {
    setRcBusy(true);
    setError("");
    setRcNotice("");
    try {
      await saveRunnerConfig(agent.name, {
        role: agent.role,
        workspace: rcForm.workspace.trim(),
        cmd: rcForm.cmd.trim(),
        cmd_timeout: Number(rcForm.cmd_timeout) || 0,
        rotate_every: Number(rcForm.rotate_every) || 0,
        milestone: Number(rcForm.milestone) || 0,
        copy_files: rcForm.copy_files.trim(),
        no_worktrees: !!rcForm.no_worktrees,
        auto_start: !!rcForm.auto_start,
        model,
        tier,
        capabilities,
        notes,
      });
      if (onRunnersChanged) await onRunnersChanged();
      setRcNotice("Runner config saved.");
    } catch (err) {
      setError(err.message);
    } finally {
      setRcBusy(false);
    }
  }

  async function handleStartStopRunner() {
    setRcBusy(true);
    setError("");
    setRcNotice("");
    try {
      if (runnerStatus?.running) {
        await stopRunner(agent.name);
        setRcNotice("Stop signal sent.");
      } else {
        const res = await startRunner(agent.name);
        setRcNotice(`Started (pid=${res.status?.pid || "?"}).`);
      }
      if (onRunnersChanged) await onRunnersChanged();
    } catch (err) {
      setError(err.message);
    } finally {
      setRcBusy(false);
    }
  }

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

  async function openRemoveConfirm() {
    setConfirmRemove(true);
    setForceRemove(false);
    setRemoveRunnerCfg(true);
    setLoadingImpact(true);
    setError("");
    try {
      const impact = await fetchAgentDeleteImpact(agent.name);
      setDeleteImpact(impact);
    } catch (err) {
      // Fallback for older running backend without /delete-impact
      setDeleteImpact({
        safe_to_delete: true,
        blockers: [],
        has_runner_config: !!(runnerConfig?.cmd || runnerConfig?.workspace),
      });
      setError(`Could not run full safety check (${err.message}).`);
    } finally {
      setLoadingImpact(false);
    }
  }

  async function handleConfirmRemove() {
    const needsForce = deleteImpact && !deleteImpact.safe_to_delete;
    if (needsForce && !forceRemove) return;
    setSaving(true);
    setError("");
    try {
      await deleteAgent(agent.name, { force: !!needsForce, removeRunner: removeRunnerCfg });
      await onRunnersChanged?.();
      onRemoved(agent.name);
      if (!embedded) onClose();
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  }

  async function handleSave(resetOverride = false) {
    setSaving(true);
    setError("");
    setQuotaNotice("");
    try {
      const res = await saveAgentProfile(agent.name, {
        display_name: displayName,
        model,
        tier,
        capabilities,
        notes,
        reset_override: resetOverride,
      });
      onSaved(res.agent);
      if (embedded) {
        setQuotaNotice(resetOverride ? "Defaults unlocked." : "Profile saved.");
      } else {
        onClose();
      }
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  }

  const content = (
    <>
        <div className="modal-header">
          <h2>
            {embedded ? agentLabel(agent) : `Agent Profile: ${agentLabel(agent)}`}
            {agent.display_name && agent.display_name !== agent.name && (
              <span className="msg-time" style={{ marginLeft: 8, fontWeight: 500, fontFamily: "var(--mono)" }}>
                ({agent.name})
              </span>
            )}
          </h2>
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            {onOpenConsole && (
              <button
                type="button"
                className="btn"
                style={{ padding: "3px 9px", fontSize: 11.5, fontFamily: "var(--mono)" }}
                onClick={() => {
                  onClose();
                  onOpenConsole(agent.name);
                }}
                title={`Open live console for ${agent.name}`}
              >
                &gt;_ Console
              </button>
            )}
            {onMessage && (
              <button
                type="button"
                className="btn"
                style={{ padding: "3px 9px", fontSize: 11.5 }}
                onClick={() => {
                  onClose();
                  onMessage(agent.name);
                }}
              >
                💬 Message
              </button>
            )}
            <span className={`agent-role ${agent.role}`}>{agent.role}</span>
          </div>
        </div>
        <p className="rules-subtitle">
          Prepopulated from agent handshake defaults. Saving here marks this profile as operator-overridden so re-registering won't overwrite your changes.
        </p>
        {error && <div className="error-banner">{error}</div>}
        <div className="form-grid">
          <div className="form-field" style={{ gridColumn: "1 / -1" }}>
            <label>Display Name <span className="msg-time" style={{ fontWeight: 400 }}>(UI label only — internal ID stays <code>{agent.name}</code>)</span></label>
            <input
              type="text"
              maxLength={60}
              value={displayName}
              onChange={(e) => setDisplayName(e.target.value)}
              placeholder={agent.name}
            />
          </div>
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

        <div className="quota-section" style={{ marginTop: 10 }}>
          <button
            type="button"
            className="detail-collapsible-btn"
            style={{ width: "100%", marginBottom: runnerOpen ? 8 : 0 }}
            onClick={() => setRunnerOpen((v) => !v)}
          >
            <span>{runnerOpen ? "▾" : "▸"} Runner Launch Config (Managed by Board)</span>
            <span className="msg-time">
              {runnerStatus?.running ? `running · pid ${runnerStatus.pid}` : runnerConfig?.cmd ? "stopped" : "not set"}
            </span>
          </button>
          {runnerOpen && (
            <>
              <div className="form-field">
                <label>Workspace Path</label>
                <input
                  type="text"
                  value={rcForm.workspace}
                  onChange={(e) => setRcForm({ ...rcForm, workspace: e.target.value })}
                  placeholder="c:\path\to\project"
                />
              </div>
              <div className="form-field">
                <label>CLI Command Template</label>
                <input
                  type="text"
                  value={rcForm.cmd}
                  onChange={(e) => setRcForm({ ...rcForm, cmd: e.target.value })}
                  placeholder='my-cli -p {prompt} --dir {workspace}'
                  style={{ fontFamily: "var(--mono)", fontSize: 11.5 }}
                />
              </div>
              <div className="form-grid">
                <div className="form-field">
                  <label>Cmd Timeout (sec, 0=none)</label>
                  <input
                    type="number"
                    min={0}
                    value={rcForm.cmd_timeout}
                    onChange={(e) => setRcForm({ ...rcForm, cmd_timeout: e.target.value })}
                  />
                </div>
                {agent.role === "supervisor" ? (
                  <div className="form-field">
                    <label>Rotate Every (approvals)</label>
                    <input
                      type="number"
                      min={0}
                      value={rcForm.rotate_every}
                      onChange={(e) => setRcForm({ ...rcForm, rotate_every: e.target.value })}
                    />
                  </div>
                ) : (
                  <div className="form-field">
                    <label>Copy Ignored Files</label>
                    <input
                      type="text"
                      value={rcForm.copy_files}
                      onChange={(e) => setRcForm({ ...rcForm, copy_files: e.target.value })}
                      placeholder=".env,local.properties"
                    />
                  </div>
                )}
              </div>
              <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 12, margin: "4px 0 8px", cursor: "pointer" }}>
                <input
                  type="checkbox"
                  checked={rcForm.auto_start}
                  onChange={(e) => setRcForm({ ...rcForm, auto_start: e.target.checked })}
                />
                <span>Auto-start when AICrewDeck backend boots</span>
              </label>
              <div className="quota-actions">
                {rcNotice && <span className="rules-status" style={{ marginRight: "auto" }}>{rcNotice}</span>}
                {(runnerConfig?.cmd || runnerStatus?.running) && (
                  <button type="button" className="btn" onClick={handleStartStopRunner} disabled={rcBusy}>
                    {runnerStatus?.running ? "■ Stop" : "▶ Start"}
                  </button>
                )}
                <button type="button" className="btn" onClick={handleSaveRunner} disabled={rcBusy}>
                  Save Launch Config
                </button>
              </div>
            </>
          )}
        </div>

        {confirmRemove && (
          <div className="reset-warn" style={{ marginTop: 12, marginBottom: 4, display: "flex", flexDirection: "column", gap: 8 }}>
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
              <strong>Remove agent <code>{agent.name}</code>?</strong>
              <button
                type="button"
                className="btn-link"
                onClick={() => setConfirmRemove(false)}
                disabled={saving}
              >
                Cancel
              </button>
            </div>
            {loadingImpact ? (
              <span style={{ fontSize: 12 }}>Checking active tasks, runner state, and leases...</span>
            ) : (
              <>
                {deleteImpact?.blockers?.length > 0 ? (
                  <ul style={{ margin: 0, paddingLeft: 18, fontSize: 12 }}>
                    {deleteImpact.blockers.map((b) => (
                      <li key={b}>{b}</li>
                    ))}
                  </ul>
                ) : (
                  <span style={{ fontSize: 12 }}>
                    Safe to remove: no running runner, active leases, or open tasks.
                  </span>
                )}
                <span style={{ fontSize: 11.5, color: "var(--text-dim)" }}>
                  Completed task history and messages are always preserved.
                </span>
                {deleteImpact?.has_runner_config && (
                  <label className="reset-check" style={{ fontSize: 12 }}>
                    <input
                      type="checkbox"
                      checked={removeRunnerCfg}
                      onChange={(e) => setRemoveRunnerCfg(e.target.checked)}
                    />
                    <span>Also delete saved runner launch config</span>
                  </label>
                )}
                {deleteImpact && !deleteImpact.safe_to_delete && (
                  <label className="reset-ack" style={{ margin: 0, fontSize: 12 }}>
                    <input
                      type="checkbox"
                      checked={forceRemove}
                      onChange={(e) => setForceRemove(e.target.checked)}
                    />
                    <span>Force remove (stops runner if running, releases leases, leaves open task history intact)</span>
                  </label>
                )}
                <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
                  <button type="button" className="btn" onClick={() => setConfirmRemove(false)} disabled={saving}>
                    Cancel
                  </button>
                  <button
                    type="button"
                    className="btn btn-danger"
                    onClick={handleConfirmRemove}
                    disabled={saving || (deleteImpact && !deleteImpact.safe_to_delete && !forceRemove)}
                  >
                    {saving ? "Removing..." : "Delete Agent"}
                  </button>
                </div>
              </>
            )}
          </div>
        )}

        <div className="modal-actions">
          <button
            type="button"
            className={`btn ${confirmRemove ? "btn-danger" : ""}`}
            onClick={openRemoveConfirm}
            disabled={saving || confirmRemove}
            style={{ marginRight: "auto" }}
          >
            Remove Agent
          </button>
          {agent.profile_overridden && (
            <button type="button" className="btn" onClick={() => handleSave(true)} disabled={saving}>
              Unlock Defaults
            </button>
          )}
          {!embedded && (
            <button type="button" className="btn" onClick={onClose}>
              Cancel
            </button>
          )}
          <button
            type="button"
            className="btn btn-primary"
            onClick={() => handleSave(false)}
            disabled={saving}
          >
            {saving ? "Saving..." : "Save Override"}
          </button>
        </div>
    </>
  );

  if (embedded) {
    return <div className="settings-embedded">{content}</div>;
  }

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        {content}
      </div>
    </div>
  );
}

function MetricsModal({ onClose }) {
  const [data, setData] = useState(null);
  const [tab, setTab] = useState("agents"); // "agents" | "tags" | "recent"
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  useEffect(() => {
    fetchMetrics()
      .then((d) => setData(d))
      .catch((err) => setError(err.message))
      .finally(() => setLoading(false));
  }, []);

  const rows = data?.agents || [];
  const summary = data?.summary || null;
  const frictionTags = data?.friction_tags || [];
  const tagMatrix = data?.tag_matrix || [];

  const rateCls = (v) =>
    v === null || v === undefined ? "" : v >= 65 ? "metrics-cell-good" : v >= 35 ? "metrics-cell-warn" : "metrics-cell-bad";

  const recentAll = useMemo(() => {
    const out = [];
    for (const r of rows) {
      for (const t of r.recent_completed || []) {
        out.push({ ...t, agent: r.display_name || r.agent, agent_id: r.agent });
      }
    }
    return out.sort((a, b) => (b.completed_at || "").localeCompare(a.completed_at || "")).slice(0, 15);
  }, [rows]);

  const activeAgents = useMemo(() => rows.filter((r) => r.tasks_done > 0 || r.tasks_active > 0), [rows]);

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal modal-wide" style={{ maxWidth: 900, width: "min(900px, 95vw)" }} onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <h2>Performance &amp; Self-Improvement Metrics</h2>
          <button type="button" className="icon-btn" onClick={onClose} aria-label="Close metrics">✕</button>
        </div>
        <p className="rules-subtitle">
          Computed live from SQLite history. Supervisors read these via <code>get_metrics()</code> to route work and spot recurring friction.
        </p>
        {error && <div className="error-banner">{error}</div>}
        {loading ? (
          <p className="rules-subtitle">Loading metrics...</p>
        ) : rows.length === 0 ? (
          <p className="rules-subtitle">No worker metrics recorded yet.</p>
        ) : (
          <>
            {summary && (
              <div className="metrics-kpis">
                <div className="metrics-kpi">
                  <span className="metrics-kpi-label">Tasks Done</span>
                  <span className="metrics-kpi-val">{summary.total_done}</span>
                </div>
                <div className="metrics-kpi">
                  <span className="metrics-kpi-label">1st-Pass Rate</span>
                  <span className={`metrics-kpi-val ${rateCls(summary.overall_first_pass_rate)}`}>
                    {summary.overall_first_pass_rate === null ? "—" : `${summary.overall_first_pass_rate}%`}
                  </span>
                </div>
                <div className="metrics-kpi">
                  <span className="metrics-kpi-label">Avg Reviews</span>
                  <span className="metrics-kpi-val">{summary.avg_review_rounds}</span>
                </div>
                <div className="metrics-kpi">
                  <span className="metrics-kpi-label">Median Active</span>
                  <span className="metrics-kpi-val">
                    {summary.median_active_min === null ? "—" : `${summary.median_active_min}m`}
                  </span>
                </div>
                <div className="metrics-kpi">
                  <span className="metrics-kpi-label">Rules &amp; Proposals</span>
                  <span className="metrics-kpi-val" style={{ fontSize: 15 }}>
                    v{summary.rules_version}
                    <span className="msg-time" style={{ display: "block", fontWeight: 500 }}>
                      {summary.proposals?.approved || 0} appr · {summary.proposals?.pending || 0} pend
                    </span>
                  </span>
                </div>
              </div>
            )}

            {frictionTags.length > 0 && (
              <div className="metrics-friction-row">
                <span className="settings-hint" style={{ fontWeight: 700, marginRight: 2 }}>Top friction tags:</span>
                {frictionTags.map((ft) => (
                  <span
                    key={ft.tag}
                    className={`metrics-friction-pill ${(ft.first_pass_rate ?? 100) < 25 ? "bad" : ""}`}
                    title={`${ft.done} tasks · ${ft.avg_review_rounds} avg review rounds · median active ${ft.median_active_min ?? "—"}m`}
                  >
                    {ft.tag}: {ft.first_pass_rate ?? "—"}% 1st ({ft.avg_review_rounds} rev · {ft.done}x)
                  </span>
                ))}
              </div>
            )}

            <div className="seg-toggle" style={{ marginBottom: 10, alignSelf: "flex-start" }}>
              <button type="button" className={tab === "agents" ? "active" : ""} onClick={() => setTab("agents")}>
                Agents ({rows.length})
              </button>
              <button type="button" className={tab === "tags" ? "active" : ""} onClick={() => setTab("tags")}>
                Tag × Agent ({tagMatrix.length})
              </button>
              <button type="button" className={tab === "recent" ? "active" : ""} onClick={() => setTab("recent")}>
                Recent ({recentAll.length})
              </button>
            </div>

            {tab === "agents" && (
              <div className="metrics-table-wrap">
                <table className="metrics-table">
                  <thead>
                    <tr>
                      <th>Agent</th>
                      <th>Model / Tier</th>
                      <th>Done</th>
                      <th>Active</th>
                      <th>1st-Pass</th>
                      <th>Avg Rev</th>
                      <th title="Median active execution time (excludes long idle/question/hold waits)">Med Active</th>
                      <th title="Average total wall clock including waits/overnight pauses">Avg Wall</th>
                    </tr>
                  </thead>
                  <tbody>
                    {rows.map((r) => (
                      <tr key={r.agent}>
                        <td>
                          <strong>{r.display_name || r.agent}</strong>
                          {r.display_name && r.display_name !== r.agent && (
                            <span className="msg-time" style={{ marginLeft: 5, fontFamily: "var(--mono)" }}>({r.agent})</span>
                          )}
                          {r.notes && <div className="settings-hint">{r.notes}</div>}
                        </td>
                        <td>
                          <div>{r.model || "default"}</div>
                          {r.tier && <span className={`agent-tier ${r.tier}`}>{r.tier}</span>}
                        </td>
                        <td className="metrics-num">{r.tasks_done}</td>
                        <td className="metrics-num">{r.tasks_active}</td>
                        <td className={`metrics-num ${rateCls(r.first_pass_rate)}`}>
                          {r.first_pass_rate === null ? "—" : `${r.first_pass_rate}%`}
                        </td>
                        <td className="metrics-num">{r.avg_review_rounds}</td>
                        <td className="metrics-num">
                          {r.median_active_min === undefined ? "—" : r.median_active_min === null ? "—" : `${r.median_active_min}m`}
                        </td>
                        <td className="metrics-num" style={{ color: "var(--text-dim)" }}>
                          {r.avg_duration_min === null ? "—" : `${r.avg_duration_min}m`}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}

            {tab === "tags" && (
              <div className="metrics-table-wrap">
                {tagMatrix.length === 0 ? (
                  <p className="rules-subtitle" style={{ margin: 8 }}>No tagged completed tasks yet.</p>
                ) : (
                  <table className="metrics-table">
                    <thead>
                      <tr>
                        <th>Tag</th>
                        <th>Done</th>
                        <th>1st-Pass</th>
                        <th>Avg Rev</th>
                        <th>Med Active</th>
                        {activeAgents.map((a) => (
                          <th key={a.agent}>{a.display_name || a.agent}</th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {tagMatrix.map((tm) => (
                        <tr key={tm.tag}>
                          <td><span className="cap-chip">{tm.tag}</span></td>
                          <td className="metrics-num">{tm.done}</td>
                          <td className={`metrics-num ${rateCls(tm.first_pass_rate)}`}>
                            {tm.first_pass_rate === null ? "—" : `${tm.first_pass_rate}%`}
                          </td>
                          <td className="metrics-num">{tm.avg_review_rounds}</td>
                          <td className="metrics-num">{tm.median_active_min === null ? "—" : `${tm.median_active_min}m`}</td>
                          {activeAgents.map((a) => {
                            const cell = tm.by_agent?.[a.agent];
                            if (!cell) return <td key={a.agent} className="metrics-num" style={{ color: "var(--text-dim)" }}>—</td>;
                            return (
                              <td key={a.agent} className="metrics-num" style={{ fontSize: 11.5 }}>
                                <span className={rateCls(cell.first_pass_rate)}>
                                  {cell.first_pass_rate ?? "—"}%
                                </span>
                                <span className="msg-time" style={{ display: "block" }}>
                                  {cell.done}x · {cell.avg_review_rounds}r{cell.median_active_min !== null ? ` · ${cell.median_active_min}m` : ""}
                                </span>
                              </td>
                            );
                          })}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
              </div>
            )}

            {tab === "recent" && (
              <div className="metrics-table-wrap">
                <table className="metrics-table">
                  <thead>
                    <tr>
                      <th>Task</th>
                      <th>Agent</th>
                      <th>Tags</th>
                      <th>Rev</th>
                      <th>Active</th>
                      <th>Wall</th>
                    </tr>
                  </thead>
                  <tbody>
                    {recentAll.map((t) => (
                      <tr key={`${t.task_number}-${t.completed_at}`}>
                        <td>
                          <strong style={{ fontFamily: "var(--mono)" }}>{t.task_number}</strong>
                          <div className="settings-hint">{t.title}</div>
                        </td>
                        <td style={{ fontFamily: "var(--mono)", fontSize: 11.5 }}>{t.agent}</td>
                        <td>
                          <div style={{ display: "flex", flexWrap: "wrap", gap: 4 }}>
                            {(t.tags || []).map((tag) => (
                              <span key={tag} className="cap-chip">{tag}</span>
                            ))}
                          </div>
                        </td>
                        <td className="metrics-num">{t.review_rounds}</td>
                        <td className="metrics-num">
                          {t.active_min === undefined || t.active_min === null ? "—" : `${t.active_min}m`}
                        </td>
                        <td className="metrics-num" style={{ color: "var(--text-dim)" }}>
                          {t.duration_min === null ? "—" : `${t.duration_min}m`}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </>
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
  agents,
  embedded = false,
  onClose,
  onSaved,
  onProposalUpdated,
  onOpenEvidence,
  onOpenSettings,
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
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [confirmReset, setConfirmReset] = useState(false);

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

  const rulesBody = (
    <>
        <div className="modal-header">
          <h2>Handshake Protocol Rules</h2>
          <span className="milestone-badge">v{rules?.version || 1}</span>
        </div>
        <p className="rules-subtitle" style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 10, flexWrap: "wrap" }}>
          <span>
            Delivered automatically to supervisor and worker agents on handshake (<code>register_agent</code>). Saving bumps the version and wakes waiting agents to reload immediately.
          </span>
          {onOpenSettings && (
            <button
              type="button"
              className="btn-link"
              onClick={() => {
                onClose();
                onOpenSettings("workflow");
              }}
              style={{ fontSize: 11.5, whiteSpace: "nowrap" }}
            >
              ⚙ Workflow settings →
            </button>
          )}
        </p>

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
            {!embedded && (
              <button type="button" className="btn" onClick={onClose}>
                Close
              </button>
            )}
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
    </>
  );

  if (embedded) {
    return <div className="settings-embedded">{rulesBody}</div>;
  }

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal modal-wide" onClick={(e) => e.stopPropagation()}>
        {rulesBody}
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
    required_resources: "",
    blocked_by: "",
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
        required_resources: form.required_resources.trim() || null,
        blocked_by: form.blocked_by.trim() || null,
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

          <div className="form-grid">
            <div className="form-field">
              <label>Capability Tags (comma-separated)</label>
              <input
                type="text"
                value={form.capability_tags}
                onChange={(e) => setForm({ ...form, capability_tags: e.target.value })}
                placeholder="backend, tests, docs"
              />
            </div>
            <div className="form-field">
              <label>Required Resources (comma-separated)</label>
              <input
                type="text"
                value={form.required_resources}
                onChange={(e) => setForm({ ...form, required_resources: e.target.value })}
                placeholder="sdk-lock, dev-ports"
              />
            </div>
          </div>

          <div className="form-field">
            <label>Blocked By (optional task IDs, comma-separated)</label>
            <input
              type="text"
              value={form.blocked_by}
              onChange={(e) => setForm({ ...form, blocked_by: e.target.value })}
              placeholder="e.g. 12, 14"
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

function sortAgentsByStatus(agents) {
  const roleRank = (a) => (a.role === "supervisor" ? 0 : 1);
  return [...agents].sort(
    (a, b) => roleRank(a) - roleRank(b) || a.name.localeCompare(b.name)
  );
}

function AgentStrip({
  agents,
  runnerConfigs,
  runnerStatuses,
  nowMs,
  togglingAgentPause,
  onEditAgent,
  onTogglePause,
  onStartRunner,
  onMessageAgent,
  onOpenConsole,
}) {
  const [open, setOpen] = useState(false);
  const wrapRef = useRef(null);

  const runnerInfoFor = (name) => ({
    configured: (runnerConfigs || []).some((rc) => rc.agent_name === name),
    running: !!runnerStatuses?.[name]?.running,
  });

  useEffect(() => {
    if (!open) return;
    const onDocClick = (e) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target)) {
        setOpen(false);
      }
    };
    document.addEventListener("mousedown", onDocClick);
    return () => document.removeEventListener("mousedown", onDocClick);
  }, [open]);

  if (!agents.length) return null;
  const sorted = sortAgentsByStatus(agents, nowMs);
  const visible = sorted.slice(0, MAX_INLINE_AGENTS);
  const overflowCount = Math.max(0, sorted.length - MAX_INLINE_AGENTS);

  const grouped = {
    online: sorted.filter((a) => {
      const st = getAgentPresence(a, nowMs, runnerInfoFor(a.name)).status;
      return (st === "online" || st === "working") && !a.paused && a.quota_status !== "exhausted";
    }),
    attention: sorted.filter((a) => a.paused || a.quota_status === "exhausted"),
    offline: sorted.filter((a) => {
      const st = getAgentPresence(a, nowMs, runnerInfoFor(a.name)).status;
      return st !== "online" && st !== "working" && !a.paused && a.quota_status !== "exhausted";
    }),
  };

  const renderPopoverRow = (a) => {
    const rInfo = runnerInfoFor(a.name);
    const presence = getAgentPresence(a, nowMs, rInfo);
    const canStartHere = !rInfo.running && !a.presence_connected && onStartRunner;
    const qStatus = a.quota_status || "ok";
    return (
      <div key={a.name} className="agent-popover-row">
        <button
          type="button"
          className="agent-popover-main"
          onClick={() => {
            setOpen(false);
            onEditAgent(a);
          }}
        >
          <span className={`agent-presence-dot ${presence.status}`} title={presence.label} />
          <div className="agent-popover-meta">
            <strong>{agentLabel(a)}</strong>
            <span>
              {a.display_name && a.display_name !== a.name ? `${a.name} · ` : ""}
              {a.role}
              {a.model ? ` · ${a.model}` : ""}
              {a.tier ? ` · ${a.tier}` : ""}
              {` · v${a.rules_version_seen}`}
              {qStatus !== "ok" ? ` · ${qStatus}` : ""}
            </span>
          </div>
        </button>
        <div className="agent-popover-actions">
          <button
            type="button"
            className="icon-btn"
            style={{ padding: "3px 6px", fontSize: 11, fontFamily: "var(--mono)" }}
            title={`Open live console for ${a.name}`}
            onClick={() => {
              setOpen(false);
              onOpenConsole(a.name);
            }}
          >
            &gt;_
          </button>
          <button
            type="button"
            className="icon-btn"
            style={{ padding: "3px 6px", fontSize: 11 }}
            title={`Send direct message to ${a.name}`}
            onClick={() => {
              setOpen(false);
              onMessageAgent(a.name);
            }}
          >
            💬
          </button>
          {canStartHere ? (
            <button
              type="button"
              className="icon-btn"
              style={{ padding: "3px 6px", fontSize: 11, color: rInfo.configured ? "var(--done)" : "var(--waiting)" }}
              title={rInfo.configured ? `Start managed runner for ${a.name}` : `Configure runner launch command for ${a.name}`}
              onClick={() => onStartRunner(a.name)}
            >
              ▶
            </button>
          ) : (
            <button
              type="button"
              className={`icon-btn ${a.paused ? "has-alert" : ""}`}
              style={{ padding: "3px 6px", fontSize: 11 }}
              disabled={!!togglingAgentPause[a.name]}
              title={a.paused ? `Resume ${a.name}` : `Pause ${a.name}`}
              onClick={() => onTogglePause(a)}
            >
              {a.paused ? "▶" : "⏸"}
            </button>
          )}
        </div>
      </div>
    );
  };

  return (
    <div className="cockpit-agents-bar">
      <span className="agents-strip-label">Agents</span>
      {visible.map((a) => {
        const rInfo = runnerInfoFor(a.name);
        const presence = getAgentPresence(a, nowMs, rInfo);
        const canStartHere = !rInfo.running && !a.presence_connected && onStartRunner;
        const qStatus = a.quota_status || "ok";
        const untilShort = formatUntilShort(a.unavailable_until, nowMs);
        const label = agentLabel(a);
        const tooltip = `${presence.label}${a.display_name && a.display_name !== a.name ? ` · ID: ${a.name}` : ""} · ${a.role}${a.model ? ` · ${a.model}` : ""}${a.tier ? ` (${a.tier})` : ""} · rules v${a.rules_version_seen}${a.rules_up_to_date ? " ✓" : " (update pending)"} · quota: ${qStatus}${a.quota_pct != null ? ` ${a.quota_pct}%` : ""}${untilShort ? ` until ${untilShort}` : ""}${a.paused ? " · paused" : ""}${a.profile_overridden ? " · custom override" : ""}\nClick to edit profile & quota`;
        return (
          <div key={a.name} className="agent-chip-group">
            <button
              type="button"
              className={`agent-chip agent-chip-btn agent-chip-crisp role-${a.role} ${presence.status === "working" ? "working" : ""} ${a.paused ? "paused" : ""} ${qStatus === "exhausted" ? "exhausted" : qStatus === "low" ? "quota-low" : ""} ${presence.status === "offline" ? "offline" : ""}`}
              title={tooltip}
              onClick={() => onEditAgent(a)}
            >
              <span className={`agent-presence-dot ${presence.status}`} aria-label={presence.label} />
              <span className="agent-name">{label}</span>
              {presence.status === "working" && (
                <span className="agent-chip-flag working">
                  {presence.target}{presence.elapsed}
                </span>
              )}
              {a.paused && <span className="agent-chip-flag paused">paused</span>}
              {qStatus !== "ok" && (
                <span className={`agent-chip-flag ${qStatus}`} title={a.cooldown_elapsed ? "Cooldown elapsed — awaiting verified probe or manual Resume" : ""}>
                  {a.cooldown_elapsed ? "unverified" : qStatus}
                </span>
              )}
              {!a.rules_up_to_date && <span className="agent-sync stale" title="Rules update pending">↻</span>}
            </button>
            <button
              type="button"
              className="agent-dm-btn"
              onClick={() => onOpenConsole(a.name)}
              title={`Open live console for ${label}`}
              aria-label={`Console for ${label}`}
              style={{ fontFamily: "var(--mono)", fontSize: 12 }}
            >
              &gt;_
            </button>
            <button
              type="button"
              className="agent-dm-btn"
              onClick={() => onMessageAgent(a.name)}
              title={`Leave a direct message for ${a.name} (delivered on startup or next wakeup)`}
              aria-label={`Message ${a.name}`}
            >
              💬
            </button>
            {canStartHere ? (
              <button
                type="button"
                className="agent-pause-btn"
                style={{ color: rInfo.configured ? "var(--done)" : "var(--waiting)" }}
                onClick={() => onStartRunner(a.name)}
                title={rInfo.configured ? `Start managed runner for ${a.name}` : `Configure runner launch command for ${a.name}`}
                aria-label={rInfo.configured ? `Start ${a.name}` : `Configure ${a.name}`}
              >
                ▶
              </button>
            ) : (
              <button
                type="button"
                className={`agent-pause-btn ${a.paused ? "paused" : ""}`}
                disabled={!!togglingAgentPause[a.name]}
                onClick={() => onTogglePause(a)}
                title={
                  a.paused
                    ? `Resume ${a.name}`
                    : a.role === "supervisor"
                      ? `Pause ${a.name} (stops new activations & takeovers)`
                      : `Pause ${a.name} after current task finishes`
                }
                aria-label={a.paused ? `Resume ${a.name}` : `Pause ${a.name}`}
              >
                {a.paused ? "▶" : "⏸"}
              </button>
            )}
          </div>
        );
      })}

      {overflowCount > 0 && (
        <div className="agent-overflow-wrap" ref={wrapRef}>
          <button type="button" className="btn" style={{ padding: "3px 9px", fontSize: 11.5 }} onClick={() => setOpen((v) => !v)}>
            +{overflowCount} agents ▾
          </button>
          {open && (
            <div className="agent-popover">
              {grouped.online.length > 0 && (
                <>
                  <div className="popover-group-label">Online ({grouped.online.length})</div>
                  {grouped.online.map(renderPopoverRow)}
                </>
              )}
              {grouped.attention.length > 0 && (
                <>
                  <div className="popover-group-label">Paused / Exhausted ({grouped.attention.length})</div>
                  {grouped.attention.map(renderPopoverRow)}
                </>
              )}
              {grouped.offline.length > 0 && (
                <>
                  <div className="popover-group-label">Offline / Idle ({grouped.offline.length})</div>
                  {grouped.offline.map(renderPopoverRow)}
                </>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function TaskDetailPane({
  task,
  agents,
  nowMs,
  activityLines,
  onHydrateActivity,
  onSendMessage,
  onActivate,
  onResumeTask,
  onOpenFlow,
  highlightMsgId,
  focusReplyToken,
  isGrid = false,
  onFocusSingle,
}) {
  const messages = task.messages || [];
  const scrollRef = useRef(null);
  const replyInputRef = useRef(null);
  const msgRefs = useRef({});
  const [descOpen, setDescOpen] = useState(() => task.status === "backlog" || task.status === "todo" || messages.length === 0);
  const [resumeTarget, setResumeTarget] = useState(task.assigned_agent || "");
  const [resuming, setResuming] = useState(false);

  useEffect(() => {
    setDescOpen(task.status === "backlog" || task.status === "todo" || messages.length === 0);
    setResumeTarget(task.assigned_agent || "");
  }, [task.id]);

  useEffect(() => {
    onHydrateActivity(task.id);
  }, [task.id, onHydrateActivity]);

  useEffect(() => {
    if (highlightMsgId && msgRefs.current[highlightMsgId]) {
      msgRefs.current[highlightMsgId].scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }, [highlightMsgId, task.id, messages.length]);

  useEffect(() => {
    if (focusReplyToken && replyInputRef.current) {
      replyInputRef.current.focus();
    }
  }, [focusReplyToken]);

  const durationInfo = getTaskDurationInfo(task, nowMs);
  const supStale = isSupervisorStale(task, agents, nowMs);
  const cp = task.checkpoint;
  const tags = task.capability_tags || [];
  const assigneeOptions = useMemo(() => {
    const names = new Set();
    for (const a of agents || []) if (a.name) names.add(a.name);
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
    <div className={isGrid ? "grid-task-card" : "detail-pane"}>
      <div className="detail-header">
        <div className="detail-title-group">
          <span className="task-num">{task.task_number}</span>
          <h2 className="detail-title" title={task.title}>{task.title}</h2>
        </div>
        <div className="detail-meta-pills">
          {task.worktree_branch && (
            <span
              className={`wt-badge ${task.worktree_status || "active"}`}
              title={`Branch: ${task.worktree_branch}${task.worktree_path ? `\nPath: ${task.worktree_path}` : ""}`}
            >
              ⎇ {task.worktree_branch}
            </span>
          )}
          {supStale && (
            <span className="stale-supervisor-pill" title={`Last heartbeat from ${task.source_agent} > 10m ago`}>
              No sup &gt; 10m
            </span>
          )}
          {(task.review_rounds || 0) > 0 && (
            <span className={`rev-pill ${task.review_rounds_remaining === 0 ? "limit" : task.review_rounds_remaining === 1 ? "warn" : ""}`}>
              rev {task.review_rounds}/{task.max_review_rounds || 5}
            </span>
          )}
          {durationInfo && (
            <span className={`duration-pill ${durationInfo.active ? "active" : ""}`}>
              {durationInfo.active ? "⏱ " : ""}{durationInfo.label}
            </span>
          )}
          <span className={`status-pill ${task.status}`}>
            {ACTIVE_STATUSES.has(task.status) && <span className="dot pulse" />}
            {task.status === "done" && "✓ "}
            {STATUS_LABEL[task.status] || task.status}
          </span>
          {messages.length > 0 && (
            <button type="button" className="flow-btn" style={{ marginRight: 0 }} onClick={() => onOpenFlow(task.id)}>
              Flow
            </button>
          )}
          {isGrid && onFocusSingle && (
            <button type="button" className="icon-btn" style={{ padding: "2px 7px", fontSize: 12 }} title="Focus in single view" onClick={() => onFocusSingle(task.id)}>
              ⤢
            </button>
          )}
        </div>
      </div>

      <div className="detail-scroll" ref={scrollRef}>
        {(tags.length > 0 || (task.required_resources || []).length > 0 || (task.leases || []).length > 0 || (task.blocked_by_numbers || []).length > 0 || (task.blocks_numbers || []).length > 0) && (
          <div className="cap-chips" style={{ marginBottom: 0 }}>
            {tags.map((tag) => (
              <span key={tag} className="cap-chip">{tag}</span>
            ))}
            {(task.blocked_by_numbers || []).map((bNum, idx) => {
              const bid = (task.blocked_by || [])[idx];
              const unmet = (task.unmet_blockers || []).find((u) => u.id === bid);
              const isFailed = unmet?.status === "failed";
              const isHold = unmet?.status === "on_hold";
              const label = !unmet ? `✓ ${bNum}` : isFailed ? `⚠ ${bNum} failed` : isHold ? `⏸ ${bNum} hold` : `⛔ ${bNum}`;
              const color = !unmet ? "var(--done)" : isHold ? "var(--waiting)" : "#f87171";
              return (
                <span
                  key={`dep-${bid || bNum}`}
                  className="cap-chip"
                  style={{
                    borderColor: !unmet ? "rgba(52, 211, 153, 0.45)" : isHold ? "rgba(251, 191, 36, 0.55)" : "rgba(248, 113, 113, 0.55)",
                    color,
                  }}
                  title={unmet ? `Blocked by ${bNum} (${unmet.status})` : `Dependency ${bNum} complete`}
                >
                  {label}
                </span>
              );
            })}
            {(task.blocks_numbers || []).map((dNum, idx) => (
              <span
                key={`blk-${(task.blocks || [])[idx] || dNum}`}
                className="cap-chip"
                style={{ borderColor: "rgba(96, 165, 250, 0.45)", color: "#93c5fd" }}
                title={`Blocks downstream task ${dNum}`}
              >
                blocks → {dNum}
              </span>
            ))}
            {(task.required_resources || []).map((rn) => (
              <span key={`req-${rn}`} className="cap-chip" style={{ borderColor: "rgba(251, 191, 36, 0.45)", color: "var(--waiting)" }} title={`Requires resource '${rn}'`}>
                🔒 {rn}
              </span>
            ))}
            {(task.leases || []).map((lease) => {
              const envPairs = Object.entries(lease.env || {}).map(([k, v]) => `${k}=${v}`).join(", ");
              return (
                <span key={`lease-${lease.id}`} className="cap-chip" style={{ borderColor: "rgba(52, 211, 153, 0.45)", color: "var(--done)" }} title={`Held by ${lease.holder_agent}${lease.expires_at ? ` until ${formatTime(lease.expires_at)}` : ""}`}>
                  ✓ {lease.resource_name}{envPairs ? `: ${envPairs}` : ""}
                </span>
              );
            })}
          </div>
        )}

        {task.status === "backlog" && (task.unmet_blockers || []).some((u) => u.status === "failed" || u.status === "on_hold") && (
          <div className="reset-warn" style={{ marginBottom: 0 }}>
            ⚠ Upstream blocker stalled:{" "}
            {(task.unmet_blockers || [])
              .filter((u) => u.status === "failed" || u.status === "on_hold")
              .map((u) => `${u.task_number} (${u.status})`)
              .join(", ")}
            . Keep in backlog until resolved.
          </div>
        )}

        {task.status === "backlog" && (
          <div className="activate-row" style={{ marginBottom: 0 }}>
            <span>Queued in backlog — workers ignore this until activated.</span>
            <button type="button" className="btn btn-primary" onClick={() => onActivate(task)}>
              Activate → Todo
            </button>
          </div>
        )}

        {task.status === "on_hold" && (
          <div className="resume-row" style={{ marginBottom: 0 }}>
            <span>
              <strong>On hold</strong>
              {cp?.unavailable_until && formatUntilShort(cp.unavailable_until, nowMs)
                ? ` (cooldown until ${formatUntilShort(cp.unavailable_until, nowMs)})`
                : ""}
              {" — "}resume or reassign.
            </span>
            <div className="resume-controls">
              <select value={resumeTarget} onChange={(e) => setResumeTarget(e.target.value)} aria-label="Target agent for resume">
                {assigneeOptions.map((name) => (
                  <option key={name} value={name}>{name}</option>
                ))}
              </select>
              <button type="button" className="btn btn-primary" disabled={resuming} onClick={handleResumeClick}>
                {resuming ? "Resuming..." : "Resume Now"}
              </button>
            </div>
          </div>
        )}

        {cp && (
          <div className="checkpoint-box" style={{ marginBottom: 0 }}>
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

        {(task.description || task.worktree_path) && (
          <div>
            <button type="button" className="detail-collapsible-btn" onClick={() => setDescOpen((v) => !v)}>
              <span>{descOpen ? "▾" : "▸"} Task Description {task.worktree_path ? "& Worktree" : ""}</span>
              <span className="msg-time">{task.source_agent} → {task.assigned_agent || "unassigned"}</span>
            </button>
            {descOpen && (
              <div style={{ marginTop: 6 }}>
                {task.worktree_branch && (
                  <div className="wt-info-box">
                    <span><strong>branch:</strong> {task.worktree_branch}</span>
                    <span><strong>status:</strong> {task.worktree_status || "active"}</span>
                    {task.base_commit && <span><strong>base:</strong> {task.base_commit.slice(0, 7)}</span>}
                    {task.head_commit && <span><strong>head:</strong> {task.head_commit.slice(0, 7)}</span>}
                    {task.worktree_path && <span style={{ width: "100%" }}><strong>path:</strong> {task.worktree_path}</span>}
                  </div>
                )}
                {task.description && <p className="task-desc" style={{ marginBottom: 0 }}>{task.description}</p>}
              </div>
            )}
          </div>
        )}

        <LiveOutputPanel
          taskId={task.id}
          lines={activityLines || []}
          defaultOpen={task.status === "in_progress"}
        />

        <div className="message-list">
          {messages.length === 0 ? (
            <p className="rules-subtitle" style={{ margin: "4px 2px" }}>No messages yet.</p>
          ) : (
            messages.map((m) => (
              <div
                key={m.id}
                ref={(el) => {
                  if (el) msgRefs.current[m.id] = el;
                }}
                className={`msg kind-${m.kind} ${highlightMsgId === m.id ? "msg-highlighted" : ""}`}
              >
                <div className="msg-meta">
                  <span className="msg-route">
                    <span className={`kind-badge ${m.kind}`}>{m.kind}</span>
                    <span>{m.from_agent}</span>
                    <span className="msg-arrow">→</span>
                    <span>{m.to_agent}</span>
                  </span>
                  <span className="msg-time" style={{ fontFamily: "var(--mono)" }}>#{m.id} · {formatTime(m.created_at)}</span>
                </div>
                <p className="msg-text">{m.body}</p>
              </div>
            ))
          )}
        </div>
      </div>

      <div className="detail-reply-dock">
        <ReplyBar
          task={task}
          onSend={onSendMessage}
          inputRef={replyInputRef}
          kindOverride={focusReplyToken ? { kind: "answer", token: focusReplyToken } : null}
        />
      </div>
    </div>
  );
}

function InboxDrawer({
  initialTab,
  initialRecipient,
  attentionItems,
  taskThreads,
  directMessages,
  threadStates,
  agents,
  runnerConfigs = [],
  runnerStatuses = {},
  nowMs = Date.now(),
  onClose,
  onJumpTask,
  onOpenProposals,
  onSendDirect,
  onDeleteDirect,
  onReplyTask,
  onCloseThread,
  onReopenThread,
  onMarkDirectRead,
}) {
  const [filter, setFilter] = useState(
    initialTab === "attention" ? "action" : "open"
  );
  const defaultTo =
    initialRecipient ||
    agents.find((a) => a.role === "supervisor")?.name ||
    agents[0]?.name ||
    "supervisor";
  const [toAgent, setToAgent] = useState(defaultTo);
  const [customToMode, setCustomToMode] = useState(false);
  const [body, setBody] = useState("");
  const [replyTo, setReplyTo] = useState(null);
  const [activeTaskReplyKey, setActiveTaskReplyKey] = useState(null);
  const [taskReplyText, setTaskReplyText] = useState("");
  const [sending, setSending] = useState(false);
  const [sendingTask, setSendingTask] = useState(false);
  const [closedLimit, setClosedLimit] = useState(20);
  const [clearingResolved, setClearingResolved] = useState(false);
  const composeRef = useRef(null);

  useEffect(() => {
    if (initialRecipient) {
      setToAgent(initialRecipient);
      setFilter("open");
      composeRef.current?.focus();
    }
  }, [initialRecipient]);

  // Mark incoming human-addressed direct messages as read when visible in Open.
  useEffect(() => {
    if (filter === "open") {
      const unreadIds = directMessages
        .filter((m) => m.to_agent === "human" && !m.read_at)
        .map((m) => m.id);
      if (unreadIds.length > 0) {
        onMarkDirectRead(unreadIds);
      }
    }
  }, [filter, directMessages, onMarkDirectRead]);

  const dmById = useMemo(() => {
    const map = {};
    for (const m of directMessages) map[m.id] = m;
    return map;
  }, [directMessages]);

  const dmThreads = useMemo(() => {
    const findRootId = (dm) => {
      let cur = dm;
      const seen = new Set();
      while (cur?.reply_to_id && dmById[cur.reply_to_id] && !seen.has(cur.id)) {
        seen.add(cur.id);
        cur = dmById[cur.reply_to_id];
      }
      return cur.id;
    };
    const groups = new Map();
    for (const m of directMessages) {
      const rootId = findRootId(m);
      if (!groups.has(rootId)) groups.set(rootId, []);
      groups.get(rootId).push(m);
    }
    const threads = [];
    for (const [rootId, list] of groups.entries()) {
      list.sort((a, b) => a.id - b.id);
      const root = list[0];
      const replies = list.slice(1);
      const key = `dm:${rootId}`;
      const st = threadStates?.[key];
      const isClosed = st?.status === "closed";
      const last = list[list.length - 1];
      threads.push({
        streamKey: key,
        threadKey: key,
        streamType: "dm_thread",
        root,
        replies,
        isClosed,
        closedBy: st?.closed_by,
        closedAt: st?.closed_at,
        ts: Date.parse(last.created_at || "") || 0,
      });
    }
    return threads;
  }, [directMessages, dmById, threadStates]);

  const recipients = useMemo(() => {
    const names = new Set(["supervisor"]);
    for (const a of agents) names.add(a.name);
    if (toAgent) names.add(toAgent);
    return [...names];
  }, [agents, toAgent]);

  const targetAgentObj = agents.find((a) => a.name === toAgent);
  const nonDirectAttention = useMemo(
    () => attentionItems.filter((item) => item.type !== "direct" && item.type !== "task_msg"),
    [attentionItems]
  );

  const openTaskCount = (taskThreads || []).filter((t) => !t.isClosed).length;
  const openDmCount = dmThreads.filter((t) => !t.isClosed).length;
  const closedCount =
    (taskThreads || []).filter((t) => t.isClosed).length +
    dmThreads.filter((t) => t.isClosed).length;
  const needsActionCount = attentionItems.filter((item) => item.type !== "direct").length;

  const resolvedOpenKeys = useMemo(() => {
    const keys = [];
    for (const t of taskThreads || []) {
      if (!t.isClosed && t.answered) keys.push(t.threadKey);
    }
    for (const dt of dmThreads) {
      if (!dt.isClosed && dt.root.read_at && dt.replies.every((r) => !!r.read_at)) {
        keys.push(dt.threadKey);
      }
    }
    return keys;
  }, [taskThreads, dmThreads]);

  async function handleClearResolved() {
    if (!resolvedOpenKeys.length || clearingResolved) return;
    setClearingResolved(true);
    try {
      await Promise.all(resolvedOpenKeys.map((k) => onCloseThread(k)));
    } finally {
      setClearingResolved(false);
    }
  }

  const allVisibleEntries = useMemo(() => {
    const out = [];
    if (filter === "action") {
      for (const t of taskThreads || []) {
        const isActionKind = t.root?.kind === "question" || t.root?.kind === "error";
        if (isActionKind && !t.isClosed && !t.answered) {
          out.push({ streamKey: t.threadKey, streamType: "task_thread", ts: t.ts, thread: t });
        }
      }
      for (const a of nonDirectAttention) {
        out.push({ streamKey: a.key, streamType: "action", ts: Date.parse(a.createdAt || "") || 0, item: a });
      }
    } else if (filter === "closed") {
      for (const t of taskThreads || []) {
        if (t.isClosed) {
          out.push({ streamKey: t.threadKey, streamType: "task_thread", ts: t.ts, thread: t });
        }
      }
      for (const dt of dmThreads) {
        if (dt.isClosed) out.push(dt);
      }
      return out.sort((a, b) => b.ts - a.ts);
    } else {
      for (const t of taskThreads || []) {
        if (!t.isClosed) {
          out.push({ streamKey: t.threadKey, streamType: "task_thread", ts: t.ts, thread: t });
        }
      }
      for (const dt of dmThreads) {
        if (!dt.isClosed) out.push(dt);
      }
      for (const a of nonDirectAttention) {
        out.push({ streamKey: a.key, streamType: "action", ts: Date.parse(a.createdAt || "") || 0, item: a });
      }
    }
    return out.sort((a, b) => a.ts - b.ts);
  }, [filter, taskThreads, dmThreads, nonDirectAttention]);

  const hiddenClosedCount = filter === "closed" ? Math.max(0, allVisibleEntries.length - closedLimit) : 0;
  const visibleEntries = filter === "closed" ? allVisibleEntries.slice(0, closedLimit) : allVisibleEntries;

  function startReplyDm(dm) {
    setReplyTo(dm);
    const replyTarget = dm.from_agent !== "human" ? dm.from_agent : dm.to_agent;
    if (replyTarget && replyTarget !== "human") {
      setToAgent(replyTarget);
    }
    composeRef.current?.focus();
  }

  async function handleSendDirect(e) {
    e.preventDefault();
    const trimmed = body.trim();
    const recipient = toAgent.trim();
    if (!trimmed || !recipient || sending) return;
    setSending(true);
    try {
      const payload = { from_agent: "human", to_agent: recipient, body: trimmed };
      if (replyTo?.id) payload.reply_to_id = replyTo.id;
      await onSendDirect(payload);
      setBody("");
      setReplyTo(null);
    } finally {
      setSending(false);
    }
  }

  async function handleSendTaskReply(e, thread) {
    e.preventDefault();
    const trimmed = taskReplyText.trim();
    if (!trimmed || sendingTask || !thread.taskId) return;
    setSendingTask(true);
    try {
      await onReplyTask(thread.taskId, {
        from_agent: "human",
        to_agent: thread.root.from_agent || "supervisor",
        kind: "answer",
        body: trimmed,
      });
      setTaskReplyText("");
      setActiveTaskReplyKey(null);
    } finally {
      setSendingTask(false);
    }
  }

  const clip = (text, n = 56) => {
    const s = String(text || "").replace(/\s+/g, " ").trim();
    return s.length > n ? `${s.slice(0, n)}…` : s;
  };

  const sortedRailAgents = useMemo(
    () =>
      [...agents].sort((a, b) => {
        if (a.role !== b.role) return a.role === "supervisor" ? -1 : 1;
        return a.name.localeCompare(b.name);
      }),
    [agents]
  );

  const pendingDmCountByAgent = useMemo(() => {
    const counts = {};
    for (const m of directMessages) {
      if (m.from_agent === "human" && !m.read_at) {
        counts[m.to_agent] = (counts[m.to_agent] || 0) + 1;
      } else if (m.to_agent === "human" && !m.read_at) {
        counts[m.from_agent] = (counts[m.from_agent] || 0) + 1;
      }
    }
    return counts;
  }, [directMessages]);

  return (
    <div className="drawer-backdrop" onClick={onClose}>
      <div className="drawer-panel" onClick={(e) => e.stopPropagation()}>
        <div className="drawer-header">
          <h2>Messages</h2>
          <button type="button" className="btn" onClick={onClose}>Close</button>
        </div>

        <div className="drawer-split">
          <aside className="dm-agent-rail" aria-label="Direct message recipients">
            <div className="dm-agent-rail-head">Send To</div>
            {sortedRailAgents.map((a) => {
              const rCfg = runnerConfigs.find((rc) => rc.agent_name === a.name);
              const rSt = runnerStatuses[a.name];
              const presence = getAgentPresence(a, nowMs, {
                configured: !!(rCfg && rCfg.cmd && rCfg.workspace),
                running: !!rSt?.running,
              });
              const isSelected = !customToMode && toAgent === a.name;
              const qStatus = a.quota_status || "ok";
              const subText =
                presence.status === "working"
                  ? `working${presence.target ? ` · ${presence.target}` : ""}`
                  : a.paused
                  ? "paused"
                  : qStatus === "exhausted"
                  ? a.cooldown_elapsed
                    ? "unverified"
                    : "exhausted"
                  : presence.status === "online"
                  ? "online"
                  : "offline";
              const badge = pendingDmCountByAgent[a.name] || 0;
              return (
                <button
                  key={a.name}
                  type="button"
                  className={`dm-agent-item ${isSelected ? "active" : ""}`}
                  title={`${agentLabel(a)}${a.display_name && a.display_name !== a.name ? ` (${a.name})` : ""} · ${a.role} · ${presence.label}`}
                  onClick={() => {
                    setCustomToMode(false);
                    setToAgent(a.name);
                    setReplyTo(null);
                    composeRef.current?.focus();
                  }}
                >
                  <span className={`dm-agent-icon ${a.role}`}>
                    <span>{a.role === "supervisor" ? "🧭" : "⚡"}</span>
                    <span className={`agent-presence-dot ${presence.status}`} />
                  </span>
                  <span className="dm-agent-meta">
                    <span className="dm-agent-name">{agentLabel(a)}</span>
                    <span className="dm-agent-sub">{subText}</span>
                  </span>
                  {badge > 0 && <span className="proposal-count-badge">{badge}</span>}
                </button>
              );
            })}
            <button
              type="button"
              className={`dm-agent-item ${customToMode ? "active" : ""}`}
              onClick={() => {
                setCustomToMode(true);
                setReplyTo(null);
              }}
              title="Queue a message for an unregistered agent ID"
            >
              <span className="dm-agent-icon">＋</span>
              <span className="dm-agent-meta">
                <span className="dm-agent-name">Custom ID</span>
                <span className="dm-agent-sub">unregistered</span>
              </span>
            </button>
          </aside>

          <div className="dm-main-col">
        <div className="drawer-tabs">
          <button type="button" className={`rules-tab ${filter === "open" ? "active" : ""}`} onClick={() => setFilter("open")}>
            Open {openTaskCount + openDmCount + nonDirectAttention.length > 0 ? `(${openTaskCount + openDmCount + nonDirectAttention.length})` : ""}
          </button>
          <button type="button" className={`rules-tab ${filter === "action" ? "active" : ""}`} onClick={() => setFilter("action")}>
            Needs Action {needsActionCount > 0 ? `(${needsActionCount})` : ""}
          </button>
          <button type="button" className={`rules-tab ${filter === "closed" ? "active" : ""}`} onClick={() => setFilter("closed")}>
            Closed {closedCount > 0 ? `(${closedCount})` : ""}
          </button>
          {filter === "open" && resolvedOpenKeys.length > 0 && (
            <button
              type="button"
              className="tiny-link-btn"
              style={{ marginLeft: "auto", padding: "0 4px" }}
              disabled={clearingResolved}
              onClick={handleClearResolved}
              title="Close all open threads that are already replied to or read"
            >
              {clearingResolved ? "Clearing..." : `Clear resolved (${resolvedOpenKeys.length})`}
            </button>
          )}
        </div>

        <div className="drawer-body">
          {visibleEntries.length === 0 ? (
            <p className="rules-subtitle" style={{ margin: "12px 0" }}>
              {filter === "closed"
                ? "No closed threads yet."
                : "All clear — no open threads here. Send a direct note below to any agent (online or offline)."}
            </p>
          ) : (
            visibleEntries.map((entry) => {
              if (entry.streamType === "dm_thread") {
                const { root, replies, threadKey, isClosed, closedBy } = entry;
                const rootUnread = !root.read_at;
                const rootOut = root.from_agent === "human";
                return (
                  <div
                    key={entry.streamKey}
                    className={`unified-msg thread-card ${rootOut ? "outgoing" : "incoming"} ${rootUnread && !isClosed ? "is-unread" : "is-read"}`}
                  >
                    <div className="msg-meta">
                      <span className="msg-route">
                        <span>{root.from_agent}</span>
                        <span className="msg-arrow">→</span>
                        <span>{root.to_agent}</span>
                      </span>
                      <span className="msg-time" style={{ display: "inline-flex", alignItems: "center", gap: 6, fontFamily: "var(--mono)" }}>
                        <span>DM #{root.id} · {formatTime(root.created_at)}</span>
                        {rootUnread ? (
                          <span className="dm-state-unread">{rootOut ? "⏳ queued" : "●"}</span>
                        ) : (
                          <span className="dm-state-read" title={`Delivered / read at ${formatTime(root.read_at)}`}>✓✓</span>
                        )}
                      </span>
                    </div>
                    <p className={`msg-text ${rootUnread && !isClosed ? "msg-text-unread" : ""}`}>{root.body}</p>
                    <div className="unified-msg-actions">
                      {!isClosed && (
                        <button type="button" className="tiny-link-btn" onClick={() => startReplyDm(root)}>
                          ↩ Reply
                        </button>
                      )}
                      {rootOut && rootUnread && onDeleteDirect && (
                        <button
                          type="button"
                          className="tiny-link-btn tiny-danger-btn"
                          onClick={async () => {
                            await onDeleteDirect(root.id);
                            if (replyTo?.id === root.id) setReplyTo(null);
                          }}
                        >
                          Delete
                        </button>
                      )}
                      <button
                        type="button"
                        className="tiny-link-btn"
                        style={{ marginLeft: "auto" }}
                        onClick={() => (isClosed ? onReopenThread(threadKey) : onCloseThread(threadKey))}
                        title={isClosed ? `Closed by ${closedBy || "human"}` : "Close thread"}
                      >
                        {isClosed ? "Reopen" : "Close ✓"}
                      </button>
                    </div>

                    {replies.length > 0 && (
                      <div className="thread-replies">
                        {replies.map((r) => {
                          const rUnread = !r.read_at;
                          const rOut = r.from_agent === "human";
                          return (
                            <div key={r.id} className="thread-reply-row">
                              <div className="msg-meta">
                                <span className="msg-route">
                                  <span>{r.from_agent}</span>
                                  <span className="msg-arrow">→</span>
                                  <span>{r.to_agent}</span>
                                </span>
                                <span className="msg-time" style={{ display: "inline-flex", alignItems: "center", gap: 6, fontFamily: "var(--mono)" }}>
                                  <span>DM #{r.id} · {formatTime(r.created_at)}</span>
                                  {rUnread ? (
                                    <span className="dm-state-unread">{rOut ? "⏳ queued" : "●"}</span>
                                  ) : (
                                    <span className="dm-state-read" title={`Delivered / read at ${formatTime(r.read_at)}`}>✓✓</span>
                                  )}
                                </span>
                              </div>
                              <p className={`msg-text ${rUnread && !isClosed ? "msg-text-unread" : ""}`}>{r.body}</p>
                              {rOut && rUnread && onDeleteDirect && (
                                <div className="unified-msg-actions">
                                  <button
                                    type="button"
                                    className="tiny-link-btn tiny-danger-btn"
                                    onClick={async () => {
                                      await onDeleteDirect(r.id);
                                      if (replyTo?.id === r.id) setReplyTo(null);
                                    }}
                                  >
                                    Delete
                                  </button>
                                </div>
                              )}
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </div>
                );
              }

              if (entry.streamType === "task_thread") {
                const t = entry.thread;
                const isReplyingHere = activeTaskReplyKey === t.threadKey;
                const isActionKind = t.root?.kind === "question" || t.root?.kind === "error";
                const loud = isActionKind && !t.answered && !t.isClosed;
                return (
                  <div
                    key={entry.streamKey}
                    className={`unified-msg thread-card ${loud ? "escalation is-unread" : "incoming is-read"}`}
                  >
                    <div className="msg-meta">
                      <span className="msg-route">
                        <span className="task-badge-inline">{t.taskNumber}</span>
                        <span>
                          {t.root.from_agent} <span className="msg-arrow">→</span> {t.root.to_agent}
                        </span>
                      </span>
                      <span className="msg-time" style={{ display: "inline-flex", alignItems: "center", gap: 6, fontFamily: "var(--mono)" }}>
                        <span>#{t.root.id} · {formatTime(t.root.created_at)}</span>
                        {t.answered && !t.isClosed && (
                          <span className="dm-state-read" title="Replied on task">✓ replied</span>
                        )}
                      </span>
                    </div>
                    <p className={`msg-text ${loud ? "msg-text-unread" : ""}`}>{t.root.body}</p>

                    {t.replies.length > 0 && (
                      <div className="thread-replies">
                        {t.replies.map((r) => (
                          <div key={r.id} className="thread-reply-row">
                            <div className="msg-meta">
                              <span className="msg-route">
                                <span>{r.from_agent}</span>
                                <span className="msg-arrow">→</span>
                                <span>{r.to_agent}</span>
                              </span>
                              <span className="msg-time" style={{ fontFamily: "var(--mono)" }}>#{r.id} · {formatTime(r.created_at)}</span>
                            </div>
                            <p className="msg-text">{r.body}</p>
                          </div>
                        ))}
                      </div>
                    )}

                    <div className="unified-msg-actions">
                      {!t.isClosed && (
                        <button
                          type="button"
                          className="tiny-link-btn"
                          onClick={() => {
                            setActiveTaskReplyKey(isReplyingHere ? null : t.threadKey);
                            setTaskReplyText("");
                          }}
                        >
                          {isReplyingHere ? "Cancel" : "↩ Reply"}
                        </button>
                      )}
                      <button
                        type="button"
                        className="tiny-link-btn"
                        onClick={() => {
                          onClose();
                          onJumpTask(t.taskId, t.root.id);
                        }}
                      >
                        View task →
                      </button>
                      <button
                        type="button"
                        className="tiny-link-btn"
                        style={{ marginLeft: "auto" }}
                        onClick={() => (t.isClosed ? onReopenThread(t.threadKey) : onCloseThread(t.threadKey))}
                        title={t.isClosed ? `Closed by ${t.closedBy || "human"}` : "Close thread"}
                      >
                        {t.isClosed ? "Reopen" : "Close ✓"}
                      </button>
                    </div>

                    {!t.isClosed && isReplyingHere && (
                      <form className="inline-task-reply" onSubmit={(e) => handleSendTaskReply(e, t)}>
                        <input
                          type="text"
                          autoFocus
                          value={taskReplyText}
                          onChange={(e) => setTaskReplyText(e.target.value)}
                          placeholder={`Reply on ${t.taskNumber} thread...`}
                        />
                        <button type="submit" className="btn btn-primary" style={{ padding: "4px 10px", fontSize: 11.5 }} disabled={sendingTask || !taskReplyText.trim()}>
                          {sendingTask ? "..." : "Send"}
                        </button>
                      </form>
                    )}
                  </div>
                );
              }

              const item = entry.item;
              return (
                <div key={entry.streamKey} className={`unified-msg escalation is-unread ${item.cls || ""}`}>
                  <div className="msg-meta">
                    <span className="msg-route">
                      {item.taskNumber && <span className="task-badge-inline">{item.taskNumber}</span>}
                      <strong>{item.title}</strong>
                    </span>
                    <span className="msg-time">{item.timeLabel}</span>
                  </div>
                  <p className="msg-text msg-text-unread">{item.body}</p>
                  <div className="unified-msg-actions">
                    <button
                      type="button"
                      className="tiny-link-btn"
                      onClick={() => {
                        onClose();
                        if (item.type === "proposal") onOpenProposals();
                        else onJumpTask(item.taskId, item.messageId);
                      }}
                    >
                      {item.type === "proposal" ? "Review rule →" : "View task →"}
                    </button>
                  </div>
                </div>
              );
            })
          )}
          {hiddenClosedCount > 0 && (
            <button
              type="button"
              className="btn"
              style={{ width: "100%", marginTop: 4, fontSize: 12 }}
              onClick={() => setClosedLimit((n) => n + 20)}
            >
              Show more (+{hiddenClosedCount})
            </button>
          )}
        </div>

        <form className="dm-compose" onSubmit={handleSendDirect}>
          {replyTo && (
            <div className="reply-preview-chip">
              <span>
                ↳ Replying in thread to <strong>{replyTo.from_agent}</strong>: {clip(replyTo.body)}
              </span>
              <button type="button" className="tiny-link-btn" onClick={() => setReplyTo(null)} aria-label="Cancel reply">
                ×
              </button>
            </div>
          )}
          <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
            <span style={{ fontSize: 12, color: "var(--text-muted)" }}>To</span>
            {customToMode ? (
              <input
                value={toAgent}
                onChange={(e) => setToAgent(e.target.value)}
                placeholder="agent ID (e.g. worker-3)"
                className="rail-select"
                style={{ flex: 1 }}
              />
            ) : (
              <span className="dm-to-pill">
                <span>{targetAgentObj?.role === "supervisor" ? "🧭" : "⚡"}</span>
                <span>{targetAgentObj ? agentLabel(targetAgentObj) : toAgent || "select agent"}</span>
              </span>
            )}
          </div>
          <span className="settings-hint">
            {targetAgentObj?.role === "worker"
              ? "Queued safely even if offline — conversational MCP agents get it on register/wait; CLI runners include it in their next task prompt."
              : "Queued safely even if offline — delivered once on register_agent or the next wait_for_updates."}
          </span>
          <textarea
            ref={composeRef}
            value={body}
            onChange={(e) => setBody(e.target.value)}
            placeholder={replyTo ? "Write your thread reply..." : `Start a new direct thread with ${targetAgentObj ? agentLabel(targetAgentObj) : toAgent || "agent"}...`}
          />
          <div style={{ display: "flex", justifyContent: "flex-end" }}>
            <button type="submit" className="btn btn-primary" disabled={sending || !body.trim() || !toAgent.trim()}>
              {sending ? "Sending..." : replyTo ? "Reply in Thread" : "Send Direct Message"}
            </button>
          </div>
        </form>
          </div>
        </div>
      </div>
    </div>
  );
}

function MaintenanceModal({
  board,
  agents,
  rules,
  proposals,
  resources,
  runnerConfigs,
  runnerStatuses,
  docsSynced,
  settings,
  initialTab = "workflow",
  initialAgentName = "",
  autoExpandRunner = false,
  onSettingsSaved,
  onRulesSaved,
  onProposalUpdated,
  onOpenEvidence,
  onResourcesUpdated,
  onAgentSaved,
  onAgentRemoved,
  onRunnersChanged,
  onMessageAgent,
  onOpenConsole,
  onClose,
  onResetDone,
}) {
  const [activeTab, setActiveTab] = useState(initialTab || "workflow");
  const [selectedAgentName, setSelectedAgentName] = useState(
    () => initialAgentName || agents[0]?.name || ""
  );
  const [addingAgent, setAddingAgent] = useState(false);
  const [newAgent, setNewAgent] = useState({
    name: "",
    display_name: "",
    role: "worker",
    model: "",
    tier: "",
    capabilities: "",
    notes: "",
  });
  const [creatingAgent, setCreatingAgent] = useState(false);
  const [newAgentError, setNewAgentError] = useState("");
  const [expandRunnerOnce, setExpandRunnerOnce] = useState(!!autoExpandRunner);

  async function handleCreateAgent(e) {
    e.preventDefault();
    const cleanName = newAgent.name.trim().replace(/\s+/g, "-");
    if (!cleanName) {
      setNewAgentError("Agent ID is required.");
      return;
    }
    setCreatingAgent(true);
    setNewAgentError("");
    try {
      const reg = await registerAgent({
        name: cleanName,
        role: newAgent.role,
        model: newAgent.model.trim() || undefined,
        tier: newAgent.tier || undefined,
        capabilities: newAgent.capabilities.trim() || undefined,
        notes: newAgent.notes.trim() || undefined,
        consume_direct: false,
      });
      let created = reg.agent;
      if (newAgent.display_name.trim()) {
        try {
          const prof = await saveAgentProfile(cleanName, {
            display_name: newAgent.display_name.trim(),
          });
          if (prof.agent) created = prof.agent;
        } catch {
          // Older backend without display_name; still register cleanly.
        }
      }
      onAgentSaved?.(created);
      setNewAgent({ name: "", display_name: "", role: "worker", model: "", tier: "", capabilities: "", notes: "" });
      setAddingAgent(false);
      setSelectedAgentName(created.name);
      setExpandRunnerOnce(true);
    } catch (err) {
      setNewAgentError(err.message);
    } finally {
      setCreatingAgent(false);
    }
  }
  const [opts, setOpts] = useState({
    tasks: true,
    direct_messages: false,
    agents: false,
    rules: false,
    settings: false,
  });
  const [maxRounds, setMaxRounds] = useState(String(settings?.max_review_rounds ?? 5));
  const [maxConsultRounds, setMaxConsultRounds] = useState(String(settings?.max_consult_rounds ?? 3));
  const [savingWorkflow, setSavingWorkflow] = useState(false);
  const [workflowNotice, setWorkflowNotice] = useState("");
  const [workflowError, setWorkflowError] = useState("");
  const [restartMode, setRestartMode] = useState(settings?.runner_shutdown_mode || "graceful");
  const [shutdownTimeout, setShutdownTimeout] = useState(String(settings?.runner_shutdown_timeout_sec ?? 30));
  const [savingRestart, setSavingRestart] = useState(false);
  const [restartNotice, setRestartNotice] = useState("");
  const [restartError, setRestartError] = useState("");
  const [ack, setAck] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    setMaxRounds(String(settings?.max_review_rounds ?? 5));
  }, [settings?.max_review_rounds]);

  useEffect(() => {
    setMaxConsultRounds(String(settings?.max_consult_rounds ?? 3));
  }, [settings?.max_consult_rounds]);

  useEffect(() => {
    setRestartMode(settings?.runner_shutdown_mode || "graceful");
    setShutdownTimeout(String(settings?.runner_shutdown_timeout_sec ?? 30));
  }, [settings?.runner_shutdown_mode, settings?.runner_shutdown_timeout_sec]);

  const limitDirty = Number(maxRounds) !== Number(settings?.max_review_rounds ?? 5);
  const consultRoundsDirty = Number(maxConsultRounds) !== Number(settings?.max_consult_rounds ?? 3);

  async function handleSaveConsultRounds() {
    const val = Number(maxConsultRounds);
    if (!Number.isInteger(val) || val < 1 || val > 10) {
      setWorkflowError("Max clarification rounds must be an integer between 1 and 10.");
      return;
    }
    setSavingWorkflow(true);
    setWorkflowError("");
    setWorkflowNotice("");
    try {
      const updated = await saveSettings({ max_consult_rounds: val });
      if (!("max_consult_rounds" in updated)) {
        setWorkflowError("Running backend is outdated — restart uvicorn to save max consult rounds.");
        return;
      }
      onSettingsSaved?.(updated);
      setWorkflowNotice(`Max consult clarification rounds updated to ${updated.max_consult_rounds}.`);
    } catch (err) {
      setWorkflowError(err.message);
    } finally {
      setSavingWorkflow(false);
    }
  }
  const restartDirty =
    restartMode !== (settings?.runner_shutdown_mode || "graceful") ||
    Number(shutdownTimeout) !== Number(settings?.runner_shutdown_timeout_sec ?? 30);

  async function handleSaveLimit() {
    const val = Number(maxRounds);
    if (!Number.isInteger(val) || val < 1 || val > 50) {
      setWorkflowError("Max review rounds must be an integer between 1 and 50.");
      return;
    }
    setSavingWorkflow(true);
    setWorkflowError("");
    setWorkflowNotice("");
    try {
      const updated = await saveSettings({ max_review_rounds: val });
      onSettingsSaved?.(updated);
      setWorkflowNotice(`Max review rounds updated to ${updated.max_review_rounds}.`);
    } catch (err) {
      setWorkflowError(err.message);
    } finally {
      setSavingWorkflow(false);
    }
  }

  async function handleToggleAutoActivate(checked) {
    setWorkflowError("");
    setWorkflowNotice("");
    try {
      const updated = await saveSettings({ auto_activate_unblocked: checked });
      onSettingsSaved?.(updated);
      setWorkflowNotice(`Auto-activate unblocked DAG tasks ${updated.auto_activate_unblocked ? "enabled" : "disabled"}.`);
    } catch (err) {
      setWorkflowError(err.message);
    }
  }

  async function handleToggleConsult(checked) {
    setWorkflowError("");
    setWorkflowNotice("");
    try {
      const updated = await saveSettings({ cross_model_consult_enabled: checked });
      if (!("cross_model_consult_enabled" in updated)) {
        setWorkflowError("Running backend is outdated — restart uvicorn to toggle high-model collaboration.");
        return;
      }
      onSettingsSaved?.(updated);
      setWorkflowNotice(`High-model collaboration ${updated.cross_model_consult_enabled ? "enabled" : "disabled"}.`);
    } catch (err) {
      setWorkflowError(err.message);
    }
  }

  async function handleSaveRestart() {
    const parsedTimeout = Number(shutdownTimeout);
    if (!Number.isInteger(parsedTimeout) || parsedTimeout < 5 || parsedTimeout > 300) {
      setRestartError("Shutdown timeout must be an integer between 5 and 300 seconds.");
      return;
    }
    setSavingRestart(true);
    setRestartError("");
    setRestartNotice("");
    try {
      const updated = await saveSettings({
        runner_shutdown_mode: restartMode,
        runner_shutdown_timeout_sec: parsedTimeout,
      });
      if (!("runner_shutdown_mode" in updated) || !("runner_shutdown_timeout_sec" in updated)) {
        setRestartError("Running backend is outdated — restart uvicorn to enable runner restart settings.");
        return;
      }
      onSettingsSaved?.(updated);
      setRestartNotice(
        updated.runner_shutdown_mode === "detached"
          ? "Saved: Detached mode enabled. Restart already-running runners once so they launch detached."
          : `Saved: Graceful checkpoint & stop (${updated.runner_shutdown_timeout_sec}s timeout).`
      );
    } catch (err) {
      setRestartError(err.message);
    } finally {
      setSavingRestart(false);
    }
  }

  const counts = board.counts || EMPTY_COUNTS;
  const unfinished = counts.total - (counts.done || 0);
  const anySelected = Object.values(opts).some(Boolean);

  async function handleClear() {
    if (!anySelected || !ack || busy) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const res = await resetBoard(opts);
      setAck(false);
      setNotice(`Cleared: ${(res.cleared || []).join(", ")}`);
      onResetDone(res.cleared || []);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  const pendingProposalCount = useMemo(
    () => (proposals || []).filter((p) => p.status === "pending").length,
    [proposals]
  );
  const heldLeaseCount = useMemo(
    () => (resources || []).reduce((sum, r) => sum + (r.leases?.length || 0), 0),
    [resources]
  );
  const sortedAgents = useMemo(
    () =>
      [...(agents || [])].sort((a, b) => {
        if (a.role !== b.role) return a.role === "supervisor" ? -1 : 1;
        return a.name.localeCompare(b.name);
      }),
    [agents]
  );
  const activeAgentObj =
    sortedAgents.find((a) => a.name === selectedAgentName) || sortedAgents[0] || null;

  useEffect(() => {
    if (initialAgentName) {
      setSelectedAgentName(initialAgentName);
    }
  }, [initialAgentName]);

  const navItems = [
    { id: "agents", icon: "🤖", title: "Agents", sub: "Profiles, launchers & quotas", badge: sortedAgents.length || 0 },
    { id: "workflow", icon: "⚙", title: "Workflow", sub: "Review cap & DAG automation" },
    { id: "rules", icon: "📜", title: "Protocol Rules", sub: `Rules v${rules?.version || 1} & proposals`, badge: pendingProposalCount, alert: pendingProposalCount > 0 },
    { id: "resources", icon: "🔒", title: "Resources", sub: "Locks & port pools", badge: heldLeaseCount, alert: heldLeaseCount > 0 },
    { id: "restart", icon: "↻", title: "Restart & Runners", sub: "Stop timeout & detached mode" },
    { id: "reset", icon: "⚠", title: "Data & Reset", sub: "Selective cleanup · irreversible", danger: true },
    { id: "about", icon: "ℹ", title: "About", sub: "Version, license & repository" },
  ];

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal settings-modal" onClick={(e) => e.stopPropagation()}>
        <div className="settings-modal-head">
          <div style={{ display: "inline-flex", alignItems: "center", gap: 10 }}>
            <h2>Settings</h2>
            <span className="milestone-badge">v{APP_VERSION}</span>
          </div>
          <button type="button" className="icon-btn" onClick={onClose} aria-label="Close settings">✕</button>
        </div>

        <div className="settings-split">
          <nav className="settings-nav" aria-label="Settings sections">
            {navItems.map((item) => (
              <button
                key={item.id}
                type="button"
                className={`settings-nav-card ${item.danger ? "danger" : ""} ${activeTab === item.id ? "active" : ""}`}
                onClick={() => setActiveTab(item.id)}
              >
                <span className="settings-nav-title">
                  <span className="settings-nav-title-left">
                    <span>{item.icon}</span>
                    <span>{item.title}</span>
                  </span>
                  {item.badge > 0 && (
                    <span className={item.alert ? "proposal-count-badge" : "msg-time"}>
                      {item.badge}
                    </span>
                  )}
                </span>
                <span className="settings-nav-sub">{item.sub}</span>
              </button>
            ))}
          </nav>

          <div className="settings-detail">
            {activeTab === "agents" && (
              <>
                <div className="settings-detail-head">
                  <h3>Agents</h3>
                  <p>Add new agents or configure display names, profiles, runner launch commands, and quotas.</p>
                </div>
                <div className="settings-agents-split">
                  <div className="settings-agents-list">
                    <button
                      type="button"
                      className={`btn ${addingAgent ? "btn-primary" : ""}`}
                      style={{ width: "100%", justifyContent: "center" }}
                      onClick={() => {
                        setAddingAgent(true);
                        setNewAgentError("");
                      }}
                    >
                      + Add Agent
                    </button>
                    {sortedAgents.length === 0 ? (
                      <p className="rules-subtitle" style={{ margin: "6px 2px", fontSize: 11.5 }}>
                        No agents registered yet.
                      </p>
                    ) : (
                      sortedAgents.map((a) => {
                        const isSelected = !addingAgent && activeAgentObj?.name === a.name;
                        const qStatus = a.quota_status || "ok";
                        return (
                          <button
                            key={a.name}
                            type="button"
                            className={`settings-agent-row ${isSelected ? "active" : ""}`}
                            onClick={() => {
                              setAddingAgent(false);
                              setSelectedAgentName(a.name);
                              setExpandRunnerOnce(false);
                            }}
                          >
                            <span className="settings-agent-row-top">
                              <span className="settings-agent-row-name" title={a.name}>
                                {agentLabel(a)}
                              </span>
                              <span className={`agent-role ${a.role}`}>{a.role === "supervisor" ? "sup" : "wrk"}</span>
                            </span>
                            <span className="settings-agent-row-sub">
                              <span>{a.display_name && a.display_name !== a.name ? a.name : (a.tier || "default")}</span>
                              {a.paused && <span style={{ color: "var(--waiting)" }}>paused</span>}
                              {qStatus !== "ok" && <span style={{ color: qStatus === "exhausted" ? "#f87171" : "var(--waiting)" }}>{qStatus}</span>}
                            </span>
                          </button>
                        );
                      })
                    )}
                  </div>

                  <div>
                    {addingAgent ? (
                      <form onSubmit={handleCreateAgent} className="settings-card">
                        <div className="modal-header" style={{ marginBottom: 4 }}>
                          <h2 style={{ fontSize: 15 }}>Add New Agent</h2>
                        </div>
                        <p className="rules-subtitle" style={{ margin: 0 }}>
                          Registers the agent on the board so you can immediately configure its runner launch command and start it.
                        </p>
                        {newAgentError && <div className="error-banner">{newAgentError}</div>}
                        <div className="form-grid">
                          <div className="form-field">
                            <label>Agent ID (slug)</label>
                            <input
                              type="text"
                              required
                              value={newAgent.name}
                              onChange={(e) => setNewAgent({ ...newAgent, name: e.target.value })}
                              placeholder="e.g. worker-3 or standby-sup"
                            />
                          </div>
                          <div className="form-field">
                            <label>Role</label>
                            <select
                              value={newAgent.role}
                              onChange={(e) => setNewAgent({ ...newAgent, role: e.target.value })}
                              style={{ background: "var(--bg)", border: "1px solid var(--border)", color: "var(--text)", padding: "7px 10px", borderRadius: "6px" }}
                            >
                              <option value="worker">worker</option>
                              <option value="supervisor">supervisor</option>
                            </select>
                          </div>
                        </div>
                        <div className="form-field">
                          <label>Display Name (optional UI label)</label>
                          <input
                            type="text"
                            maxLength={60}
                            value={newAgent.display_name}
                            onChange={(e) => setNewAgent({ ...newAgent, display_name: e.target.value })}
                            placeholder="e.g. Backup Supervisor"
                          />
                        </div>
                        <div className="form-grid">
                          <div className="form-field">
                            <label>Model (optional)</label>
                            <input
                              type="text"
                              value={newAgent.model}
                              onChange={(e) => setNewAgent({ ...newAgent, model: e.target.value })}
                              placeholder="e.g. model-id"
                            />
                          </div>
                          <div className="form-field">
                            <label>Tier (optional)</label>
                            <select
                              value={newAgent.tier}
                              onChange={(e) => setNewAgent({ ...newAgent, tier: e.target.value })}
                              style={{ background: "var(--bg)", border: "1px solid var(--border)", color: "var(--text)", padding: "7px 10px", borderRadius: "6px" }}
                            >
                              <option value="">unset</option>
                              <option value="fast">fast</option>
                              <option value="balanced">balanced</option>
                              <option value="high">high</option>
                            </select>
                          </div>
                        </div>
                        <div className="form-field">
                          <label>Capabilities (comma-separated, optional)</label>
                          <input
                            type="text"
                            value={newAgent.capabilities}
                            onChange={(e) => setNewAgent({ ...newAgent, capabilities: e.target.value })}
                            placeholder="e.g. backend, tests, docs"
                          />
                        </div>
                        <div className="form-field">
                          <label>Notes (optional)</label>
                          <input
                            type="text"
                            value={newAgent.notes}
                            onChange={(e) => setNewAgent({ ...newAgent, notes: e.target.value })}
                            placeholder="e.g. Best for fast, well-scoped tasks"
                          />
                        </div>
                        <div className="modal-actions" style={{ marginTop: 6, paddingTop: 10, borderTop: "1px solid var(--border)" }}>
                          {sortedAgents.length > 0 && (
                            <button type="button" className="btn" onClick={() => setAddingAgent(false)}>
                              Cancel
                            </button>
                          )}
                          <button type="submit" className="btn btn-primary" disabled={creatingAgent || !newAgent.name.trim()}>
                            {creatingAgent ? "Adding..." : "Add Agent"}
                          </button>
                        </div>
                      </form>
                    ) : activeAgentObj ? (
                      <div className="settings-card">
                        <AgentProfileModal
                          key={activeAgentObj.name}
                          agent={activeAgentObj}
                          runnerConfig={runnerConfigs.find((rc) => rc.agent_name === activeAgentObj.name) || null}
                          runnerStatus={runnerStatuses[activeAgentObj.name] || null}
                          autoExpandRunner={expandRunnerOnce && (activeAgentObj.name === initialAgentName || activeAgentObj.name === selectedAgentName)}
                          embedded
                          onClose={onClose}
                          onSaved={onAgentSaved}
                          onRemoved={onAgentRemoved}
                          onRunnersChanged={onRunnersChanged}
                          onMessage={onMessageAgent}
                          onOpenConsole={onOpenConsole}
                        />
                      </div>
                    ) : (
                      <p className="rules-subtitle" style={{ margin: 0 }}>Click <strong>+ Add Agent</strong> to register your first agent.</p>
                    )}
                  </div>
                </div>
              </>
            )}

            {activeTab === "rules" && (
              <div className="settings-card">
                <RulesModal
                  rules={rules}
                  proposals={proposals}
                  agents={agents}
                  embedded
                  onClose={onClose}
                  onSaved={onRulesSaved}
                  onProposalUpdated={onProposalUpdated}
                  onOpenEvidence={onOpenEvidence}
                />
              </div>
            )}

            {activeTab === "resources" && (
              <div className="settings-card">
                <ResourcesModal
                  resources={resources}
                  embedded
                  onClose={onClose}
                  onUpdated={onResourcesUpdated}
                />
              </div>
            )}

            {activeTab === "workflow" && (
              <>
                <div className="settings-detail-head">
                  <h3>Workflow</h3>
                  <p>Controls review loop escalation and DAG task unlocking across the board.</p>
                </div>
                {workflowError && <div className="error-banner">{workflowError}</div>}
                {workflowNotice && <p className="rules-status" style={{ margin: 0 }}>{workflowNotice}</p>}
                <div className="settings-card">
                  <div className="settings-card-row">
                    <div className="settings-label">
                      <span>Max review rounds</span>
                      <span className="settings-hint">
                        Auto-escalates to human (<code>needs_info</code>) after this many <code>request_changes</code> rounds.
                      </span>
                    </div>
                    <div className="settings-controls">
                      <input
                        type="number"
                        className="settings-input"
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
                        disabled={savingWorkflow || !limitDirty}
                      >
                        {savingWorkflow ? "Saving..." : "Save"}
                      </button>
                    </div>
                  </div>
                </div>
                <div className="settings-card">
                  <div className="settings-card-row">
                    <div className="settings-label">
                      <span>Auto-activate unblocked DAG tasks</span>
                      <span className="settings-hint">
                        Off by default so the supervisor checks relevance first; when on, downstream tasks jump to <code>todo</code> once all <code>blocked_by</code> tasks finish.
                      </span>
                    </div>
                    <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 12, cursor: "pointer", paddingTop: 2 }}>
                      <input
                        type="checkbox"
                        checked={!!settings?.auto_activate_unblocked}
                        onChange={(e) => handleToggleAutoActivate(e.target.checked)}
                      />
                      <span>{settings?.auto_activate_unblocked ? "Enabled" : "Manual"}</span>
                    </label>
                  </div>
                </div>
                <div className="settings-card">
                  <div className="settings-card-row">
                    <div className="settings-label">
                      <span>High-model collaboration (consults)</span>
                      <span className="settings-hint">
                        On by default. Encourages supervisors to consult another available <code>high</code>-tier / supervisor model on <strong>milestone story/DAG breakdown</strong> and <strong>complex diagnosis</strong> (read-only advisory). Skips silently when no peer is available.
                      </span>
                    </div>
                    <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 12, cursor: "pointer", paddingTop: 2 }}>
                      <input
                        type="checkbox"
                        checked={settings?.cross_model_consult_enabled !== false}
                        onChange={(e) => handleToggleConsult(e.target.checked)}
                      />
                      <span>{settings?.cross_model_consult_enabled !== false ? "Enabled" : "Off"}</span>
                    </label>
                  </div>
                  <div
                    style={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      gap: 10,
                      marginLeft: 12,
                      paddingTop: 6,
                      borderTop: "1px solid var(--border)",
                      fontSize: 12,
                      color: settings?.cross_model_consult_enabled === false ? "var(--text-dim)" : "var(--text-muted)",
                    }}
                  >
                    <span>Max clarification rounds (1–10):</span>
                    <div className="settings-controls">
                      <input
                        type="number"
                        className="settings-input"
                        min={1}
                        max={10}
                        value={maxConsultRounds}
                        disabled={settings?.cross_model_consult_enabled === false}
                        onChange={(e) => setMaxConsultRounds(e.target.value)}
                        aria-label="Max consult clarification rounds"
                      />
                      <button
                        type="button"
                        className="btn btn-primary"
                        onClick={handleSaveConsultRounds}
                        disabled={savingWorkflow || settings?.cross_model_consult_enabled === false || !consultRoundsDirty}
                      >
                        {savingWorkflow ? "Saving..." : "Save"}
                      </button>
                    </div>
                  </div>
                </div>
              </>
            )}

            {activeTab === "restart" && (
              <>
                <div className="settings-detail-head">
                  <h3>Restart &amp; Runners</h3>
                  <p>Choose how managed runners behave when you stop or restart <code>uvicorn</code>.</p>
                </div>
                {restartError && <div className="error-banner">{restartError}</div>}
                {restartNotice && <p className="rules-status" style={{ margin: 0 }}>{restartNotice}</p>}
                <div className="settings-card">
                  <div className="reset-checks" style={{ margin: 0 }}>
                    <label className="reset-check">
                      <input
                        type="radio"
                        name="runner_shutdown_mode"
                        value="graceful"
                        checked={restartMode === "graceful"}
                        onChange={() => setRestartMode("graceful")}
                      />
                      <span><strong>Graceful checkpoint &amp; stop</strong> — sends stop signal so active runners save an <code>on_hold</code> checkpoint before exiting.</span>
                    </label>
                    <label
                      style={{
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 8,
                        marginLeft: 24,
                        marginBottom: 6,
                        fontSize: 12,
                        color: restartMode === "detached" ? "var(--text-dim)" : "var(--text-muted)",
                      }}
                    >
                      <span>Graceful timeout (sec):</span>
                      <input
                        type="number"
                        className="settings-input"
                        min={5}
                        max={300}
                        value={shutdownTimeout}
                        disabled={restartMode === "detached"}
                        onChange={(e) => setShutdownTimeout(e.target.value)}
                        style={{ width: 72 }}
                        aria-label="Graceful runner shutdown timeout in seconds"
                      />
                    </label>
                    <label className="reset-check">
                      <input
                        type="radio"
                        name="runner_shutdown_mode"
                        value="detached"
                        checked={restartMode === "detached"}
                        onChange={() => setRestartMode("detached")}
                      />
                      <span><strong>Detached (survive restarts)</strong> — keeps runners alive across <code>uvicorn</code> restarts; they reconnect automatically when the server returns.</span>
                    </label>
                  </div>
                  <div style={{ display: "flex", justifyContent: "flex-end", paddingTop: 4 }}>
                    <button
                      type="button"
                      className="btn btn-primary"
                      onClick={handleSaveRestart}
                      disabled={savingRestart || !restartDirty}
                    >
                      {savingRestart ? "Saving..." : "Save Restart Mode"}
                    </button>
                  </div>
                </div>
              </>
            )}

            {activeTab === "reset" && (
              <>
                <div className="settings-detail-head">
                  <h3>Data &amp; Selective Reset</h3>
                  <p>Permanently clear only the data slices you choose. Custom rules and agent profiles stay safe unless checked.</p>
                </div>
                {error && <div className="error-banner">{error}</div>}
                {notice && <p className="rules-status" style={{ margin: 0 }}>{notice}</p>}
                <div className="settings-card">
                  <p className="rules-subtitle" style={{ margin: 0, fontFamily: "var(--mono)", fontSize: 11.5 }}>
                    Current data: {board.milestones.length} milestone(s) · {counts.total} task(s) ({counts.done} done) · {agents.length} agent(s) · rules v{rules?.version || 1} · {proposals.length} proposal(s)
                  </p>
                  <div className="reset-checks" style={{ margin: 0 }}>
                    <label className="reset-check">
                      <input type="checkbox" checked={opts.tasks} onChange={(e) => setOpts({ ...opts, tasks: e.target.checked })} />
                      <span><strong>Milestones, tasks &amp; messages</strong> (clears task history and threads)</span>
                    </label>
                    <label className="reset-check">
                      <input type="checkbox" checked={opts.direct_messages} onChange={(e) => setOpts({ ...opts, direct_messages: e.target.checked })} />
                      <span><strong>Direct messages</strong> (clears human ↔ agent notes)</span>
                    </label>
                    <label className="reset-check">
                      <input type="checkbox" checked={opts.agents} onChange={(e) => setOpts({ ...opts, agents: e.target.checked })} />
                      <span><strong>Agent profiles &amp; registrations</strong> (clears saved model/tier overrides &amp; quota states)</span>
                    </label>
                    <label className="reset-check">
                      <input type="checkbox" checked={opts.rules} onChange={(e) => setOpts({ ...opts, rules: e.target.checked })} />
                      <span><strong>Protocol rules &amp; proposals</strong> (resets DB rules back to <code>backend/default_rules/*.md</code>)</span>
                    </label>
                    <label className="reset-check">
                      <input type="checkbox" checked={opts.settings} onChange={(e) => setOpts({ ...opts, settings: e.target.checked })} />
                      <span><strong>Settings</strong> (resets <code>max_review_rounds</code> to 5, restart mode to graceful/30s, and unpauses board)</span>
                    </label>
                  </div>

                  {opts.tasks && counts.total > 0 && unfinished > 0 && (() => {
                    const parts = [];
                    if (counts.in_progress > 0) parts.push(`${counts.in_progress} running`);
                    if (counts.on_hold > 0) parts.push(`${counts.on_hold} on hold`);
                    if (counts.in_review > 0) parts.push(`${counts.in_review} in review`);
                    if (counts.changes_requested > 0) parts.push(`${counts.changes_requested} fixing`);
                    if (counts.needs_info > 0) parts.push(`${counts.needs_info} needs info`);
                    if (counts.backlog > 0) parts.push(`${counts.backlog} backlog`);
                    if (counts.todo > 0) parts.push(`${counts.todo} todo`);
                    return (
                      <div className="reset-warn">
                        ⚠ <strong>{unfinished} task(s) are not done</strong>
                        {parts.length > 0 ? ` (${parts.join(", ")})` : ""}. Ensure project documents are updated before clearing.
                      </div>
                    );
                  })()}

                  {opts.tasks && counts.total > 0 && unfinished === 0 && !docsSynced && (
                    <div className="reset-warn">
                      ⚠ No supervisor <code>[docs_synced]</code> confirmation was found after milestone completion. Verify project docs/handoffs are updated before clearing.
                    </div>
                  )}

                  <label className="reset-ack">
                    <input type="checkbox" checked={ack} onChange={(e) => setAck(e.target.checked)} />
                    <span>I confirmed project documents are up to date and understand this permanently clears the selected data.</span>
                  </label>

                  <div style={{ display: "flex", justifyContent: "flex-end" }}>
                    <button
                      type="button"
                      className="btn btn-danger"
                      disabled={!anySelected || !ack || busy}
                      onClick={handleClear}
                    >
                      {busy ? "Clearing..." : "Clear Selected Data"}
                    </button>
                  </div>
                </div>
              </>
            )}

            {activeTab === "about" && (
              <>
                <div className="settings-detail-head">
                  <h3>About AICrewDeck</h3>
                  <p>One deck to coordinate a crew of AI agents.</p>
                </div>
                <div className="settings-card">
                  <div className="about-grid" style={{ marginBottom: 0 }}>
                    <span className="about-key">Version</span>
                    <span style={{ fontFamily: "var(--mono)" }}>v{APP_VERSION}</span>
                    <span className="about-key">License</span>
                    <span>MIT License</span>
                    <span className="about-key">Repository</span>
                    <span>
                      <a className="about-link" href={REPO_URL} target="_blank" rel="noreferrer">
                        {REPO_URL}
                      </a>
                    </span>
                  </div>
                </div>
              </>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

function ResourcesModal({ resources, embedded = false, onClose, onUpdated }) {
  const [form, setForm] = useState({
    name: "",
    kind: "lease",
    capacity: 1,
    ttl_seconds: 900,
    port_start: 18100,
    port_end: 18199,
    ports_per_lease: 2,
    env_var_names: "DEV_PORT,API_PORT",
    description: "",
  });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  async function refresh() {
    try {
      const res = await fetchResources();
      onUpdated(res.resources || []);
    } catch {
      // Keep current list on transient error.
    }
  }

  async function handleSave(e) {
    e.preventDefault();
    const clean = form.name.trim().toLowerCase().replace(/\s+/g, "-");
    if (!clean) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const payload = {
        kind: form.kind,
        capacity: Number(form.capacity) || 1,
        ttl_seconds: Number(form.ttl_seconds) || 0,
        ports_per_lease: Number(form.ports_per_lease) || 1,
        env_var_names: form.env_var_names.trim() || null,
        description: form.description.trim(),
      };
      if (form.kind === "port_pool") {
        payload.port_start = Number(form.port_start);
        payload.port_end = Number(form.port_end);
      }
      await saveResource(clean, payload);
      setNotice(`Saved resource '${clean}'.`);
      setForm((f) => ({ ...f, name: "", description: "" }));
      await refresh();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function handleForceRelease(resName, leaseId) {
    setError("");
    try {
      await releaseResource(resName, { agent: "human", lease_id: leaseId, force: true });
      setNotice(`Released lease #${leaseId} on '${resName}'.`);
      await refresh();
    } catch (err) {
      setError(err.message);
    }
  }

  async function handleDelete(resName) {
    setError("");
    try {
      await deleteResource(resName);
      setNotice(`Deleted resource '${resName}'.`);
      await refresh();
    } catch (err) {
      setError(err.message);
    }
  }

  const resBody = (
    <>
        <div className="modal-header">
          <h2>Resources &amp; Port Pools</h2>
          <span className="milestone-badge">{resources.length} configured</span>
        </div>
        <p className="rules-subtitle">
          Board-managed mutex leases (SDKs, devices, compilers) and port pools for parallel worktrees. Dead/disconnected owners auto-release after ~3s or TTL expiry.
        </p>
        {error && <div className="error-banner">{error}</div>}
        {notice && <p className="rules-status" style={{ margin: "0 0 8px" }}>{notice}</p>}

        {resources.length === 0 ? (
          <p className="rules-subtitle" style={{ margin: "8px 0 14px" }}>
            No resources configured yet. Add an exclusive lease (e.g. <code>sdk-lock</code>) or a port pool (e.g. <code>dev-ports</code>) below.
          </p>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: 8, marginBottom: 14, maxHeight: 240, overflowY: "auto" }}>
            {resources.map((r) => (
              <div key={r.name} className="checkpoint-box" style={{ marginBottom: 0 }}>
                <div className="checkpoint-head">
                  <span>
                    <strong>🔒 {r.name}</strong>{" "}
                    <span className="msg-time">
                      ({r.kind === "port_pool" ? `ports ${r.port_start}-${r.port_end}, ${r.ports_per_lease}/lease` : `capacity ${r.capacity}`} · TTL {r.ttl_seconds || "∞"}s)
                    </span>
                  </span>
                  <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                    <span className={`agent-quota ${r.available_count === 0 ? "exhausted" : "ok"}`}>
                      {r.leases.length}/{r.total_slots} held
                    </span>
                    <button type="button" className="btn" style={{ padding: "2px 7px", fontSize: 11 }} onClick={() => handleDelete(r.name)}>
                      Delete
                    </button>
                  </div>
                </div>
                {r.description && <p className="checkpoint-summary" style={{ marginBottom: 4 }}>{r.description}</p>}
                {r.leases.length > 0 ? (
                  <div style={{ display: "flex", flexDirection: "column", gap: 4, marginTop: 4 }}>
                    {r.leases.map((l) => (
                      <div key={l.id} style={{ display: "flex", alignItems: "center", justifyContent: "space-between", fontSize: 11.5, fontFamily: "var(--mono)" }}>
                        <span>
                          {l.holder_agent}
                          {l.task_id ? ` · task #${l.task_id}` : ""}
                          {l.ports?.length ? ` · ports [${l.ports.join(", ")}]` : ""}
                          {l.expires_at ? ` · exp ${formatTime(l.expires_at)}` : ""}
                        </span>
                        <button type="button" className="btn btn-danger" style={{ padding: "1px 7px", fontSize: 10.5 }} onClick={() => handleForceRelease(r.name, l.id)}>
                          Force Release
                        </button>
                      </div>
                    ))}
                  </div>
                ) : (
                  <span className="msg-time">Free — no active holders.</span>
                )}
              </div>
            ))}
          </div>
        )}

        <form onSubmit={handleSave} className="quota-section">
          <div className="quota-section-head">
            <span>Add / Update Resource</span>
          </div>
          <div className="form-grid">
            <div className="form-field">
              <label>Name (slug)</label>
              <input
                type="text"
                required
                value={form.name}
                onChange={(e) => setForm({ ...form, name: e.target.value })}
                placeholder="sdk-lock or dev-ports"
              />
            </div>
            <div className="form-field">
              <label>Kind</label>
              <select
                value={form.kind}
                onChange={(e) => setForm({ ...form, kind: e.target.value })}
                style={{ background: "var(--bg)", border: "1px solid var(--border)", color: "var(--text)", padding: "7px 10px", borderRadius: "6px" }}
              >
                <option value="lease">lease (exclusive / counted mutex)</option>
                <option value="port_pool">port_pool (unique ports per worktree)</option>
              </select>
            </div>
          </div>

          {form.kind === "lease" ? (
            <div className="form-grid">
              <div className="form-field">
                <label>Capacity (concurrent holders)</label>
                <input type="number" min={1} value={form.capacity} onChange={(e) => setForm({ ...form, capacity: e.target.value })} />
              </div>
              <div className="form-field">
                <label>TTL seconds (0 = no expiry)</label>
                <input type="number" min={0} max={86400} value={form.ttl_seconds} onChange={(e) => setForm({ ...form, ttl_seconds: e.target.value })} />
              </div>
            </div>
          ) : (
            <>
              <div className="form-grid">
                <div className="form-field">
                  <label>Port Start</label>
                  <input type="number" min={1024} max={65535} value={form.port_start} onChange={(e) => setForm({ ...form, port_start: e.target.value })} />
                </div>
                <div className="form-field">
                  <label>Port End</label>
                  <input type="number" min={1024} max={65535} value={form.port_end} onChange={(e) => setForm({ ...form, port_end: e.target.value })} />
                </div>
              </div>
              <div className="form-grid">
                <div className="form-field">
                  <label>Ports per Lease</label>
                  <input type="number" min={1} max={20} value={form.ports_per_lease} onChange={(e) => setForm({ ...form, ports_per_lease: e.target.value })} />
                </div>
                <div className="form-field">
                  <label>Env Var Names (comma-separated)</label>
                  <input type="text" value={form.env_var_names} onChange={(e) => setForm({ ...form, env_var_names: e.target.value })} placeholder="DEV_PORT,API_PORT" />
                </div>
              </div>
            </>
          )}

          <div className="form-field">
            <label>Description (optional)</label>
            <input type="text" value={form.description} onChange={(e) => setForm({ ...form, description: e.target.value })} placeholder="Shared build toolchain or local integration server ports" />
          </div>

          <div className="modal-actions">
            {!embedded && <button type="button" className="btn" onClick={onClose}>Close</button>}
            <button type="submit" className="btn btn-primary" disabled={busy || !form.name.trim()}>
              {busy ? "Saving..." : "Save Resource"}
            </button>
          </div>
        </form>
    </>
  );

  if (embedded) {
    return <div className="settings-embedded">{resBody}</div>;
  }

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal modal-wide" onClick={(e) => e.stopPropagation()}>
        {resBody}
      </div>
    </div>
  );
}

function DagModal({ milestone, tasks, onClose, onSelectTask }) {
  const layout = useMemo(() => {
    const byId = new Map(tasks.map((t) => [t.id, t]));
    const depthCache = new Map();
    const visiting = new Set();

    const getDepth = (id) => {
      if (depthCache.has(id)) return depthCache.get(id);
      if (visiting.has(id)) return 0;
      visiting.add(id);
      const t = byId.get(id);
      const ups = (t?.blocked_by || []).filter((bid) => byId.has(bid));
      const d = ups.length ? Math.max(...ups.map((bid) => getDepth(bid) + 1)) : 0;
      visiting.delete(id);
      depthCache.set(id, d);
      return d;
    };

    const cols = new Map();
    for (const t of tasks) {
      const d = getDepth(t.id);
      if (!cols.has(d)) cols.set(d, []);
      cols.get(d).push(t);
    }

    const colKeys = [...cols.keys()].sort((a, b) => a - b);
    const nodeW = 168;
    const nodeH = 54;
    const colGap = 58;
    const rowGap = 20;
    const padX = 28;
    const padY = 26;

    const pos = new Map();
    let maxRows = 1;
    for (const ck of colKeys) {
      const list = cols.get(ck);
      list.sort((a, b) => a.task_number.localeCompare(b.task_number, undefined, { numeric: true }));
      maxRows = Math.max(maxRows, list.length);
      list.forEach((t, rowIdx) => {
        pos.set(t.id, {
          x: padX + ck * (nodeW + colGap),
          y: padY + rowIdx * (nodeH + rowGap),
        });
      });
    }

    const edges = [];
    for (const t of tasks) {
      const dst = pos.get(t.id);
      if (!dst) continue;
      for (const bid of t.blocked_by || []) {
        const src = pos.get(bid);
        const blocker = byId.get(bid);
        if (!src || !blocker) continue;
        edges.push({ key: `${bid}->${t.id}`, src, dst, blockerStatus: blocker.status });
      }
    }

    const width = Math.max(520, padX * 2 + colKeys.length * nodeW + Math.max(0, colKeys.length - 1) * colGap);
    const height = Math.max(200, padY * 2 + maxRows * nodeH + Math.max(0, maxRows - 1) * rowGap);
    return { pos, edges, nodeW, nodeH, width, height };
  }, [tasks]);

  const statusColor = (status, isReady) => {
    if (status === "done") return "#34d399";
    if (status === "failed") return "#f87171";
    if (status === "on_hold" || status === "needs_info") return "#fbbf24";
    if (status === "in_progress" || status === "in_review" || status === "changes_requested") return "#60a5fa";
    if (isReady) return "#34d399";
    return "#475569";
  };

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal seq-modal" onClick={(e) => e.stopPropagation()} style={{ maxWidth: "92vw", width: 960 }}>
        <div className="modal-header">
          <h2>Dependency Graph {milestone ? `· M${milestone.number}: ${milestone.title}` : ""}</h2>
          <span className="milestone-badge">{tasks.length} task(s) · {layout.edges.length} edge(s)</span>
        </div>
        <p className="rules-subtitle">
          Upstream → downstream DAG edges. Click any task node to jump straight to it in the cockpit.
        </p>
        <div className="seq-scroll" style={{ minHeight: 220 }}>
          {tasks.length === 0 ? (
            <p className="rules-subtitle" style={{ padding: 20 }}>No tasks in this view.</p>
          ) : (
            <svg width={layout.width} height={layout.height} style={{ display: "block" }}>
              <defs>
                <marker id="dag-arrow-done" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto">
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="#34d399" />
                </marker>
                <marker id="dag-arrow-wait" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto">
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="#64748b" />
                </marker>
                <marker id="dag-arrow-fail" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto">
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="#f87171" />
                </marker>
                <marker id="dag-arrow-hold" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto">
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="#fbbf24" />
                </marker>
              </defs>

              {layout.edges.map((e) => {
                const x1 = e.src.x + layout.nodeW;
                const y1 = e.src.y + layout.nodeH / 2;
                const x2 = e.dst.x;
                const y2 = e.dst.y + layout.nodeH / 2;
                const midX = (x1 + x2) / 2;
                const stroke =
                  e.blockerStatus === "done" ? "#34d399" :
                  e.blockerStatus === "failed" ? "#f87171" :
                  e.blockerStatus === "on_hold" ? "#fbbf24" : "#64748b";
                const marker =
                  e.blockerStatus === "done" ? "url(#dag-arrow-done)" :
                  e.blockerStatus === "failed" ? "url(#dag-arrow-fail)" :
                  e.blockerStatus === "on_hold" ? "url(#dag-arrow-hold)" : "url(#dag-arrow-wait)";
                return (
                  <path
                    key={e.key}
                    d={`M ${x1} ${y1} C ${midX} ${y1}, ${midX} ${y2}, ${x2 - 2} ${y2}`}
                    fill="none"
                    stroke={stroke}
                    strokeWidth="2"
                    strokeDasharray={e.blockerStatus === "failed" || e.blockerStatus === "on_hold" ? "5 3" : undefined}
                    markerEnd={marker}
                  />
                );
              })}

              {tasks.map((t) => {
                const p = layout.pos.get(t.id);
                if (!p) return null;
                const c = statusColor(t.status, t.is_ready);
                const shortTitle = (t.title || "").length > 22 ? `${t.title.slice(0, 21)}…` : t.title;
                return (
                  <g
                    key={t.id}
                    style={{ cursor: "pointer" }}
                    onClick={() => {
                      onSelectTask(t.id);
                      onClose();
                    }}
                  >
                    <rect
                      x={p.x}
                      y={p.y}
                      width={layout.nodeW}
                      height={layout.nodeH}
                      rx="8"
                      fill="#131926"
                      stroke={c}
                      strokeWidth={t.is_ready || ACTIVE_STATUSES.has(t.status) ? "2" : "1.2"}
                    />
                    <text x={p.x + 10} y={p.y + 19} fill={c} fontSize="11.5" fontWeight="700" fontFamily="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace">
                      {t.task_number}
                      {t.is_ready ? " · READY" : ""}
                    </text>
                    <text x={p.x + layout.nodeW - 10} y={p.y + 19} textAnchor="end" fill="#94a3b8" fontSize="9.5" fontFamily="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace">
                      {t.status}
                    </text>
                    <text x={p.x + 10} y={p.y + 39} fill="#e2e8f0" fontSize="11">
                      {shortTitle}
                    </text>
                  </g>
                );
              })}
            </svg>
          )}
        </div>
        <div className="seq-legend">
          <span>Green = done / ready · Blue = active · Amber dashed = on_hold · Red dashed = failed</span>
          <button type="button" className="btn btn-primary" onClick={onClose}>Close</button>
        </div>
      </div>
    </div>
  );
}

function parseConsoleBlocks(lines) {
  const blocks = [];
  let i = 0;
  let lastThought = "";
  let lastTokens = "";

  const pushRaw = (text) => {
    const prev = blocks[blocks.length - 1];
    if (prev && prev.type === "raw") {
      prev.lines.push(text);
    } else {
      blocks.push({ type: "raw", id: `b-${blocks.length}`, lines: [text] });
    }
  };

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[(INFO|WARN|ERROR)\]/.test(line) || line.startsWith("[board] ")) {
      blocks.push({ type: "runner", id: `b-${blocks.length}`, text: line });
      i += 1;
      continue;
    }

    if (trimmed === "tokens used" && i + 1 < lines.length && /^[\d,]+$/.test(lines[i + 1].trim())) {
      lastTokens = lines[i + 1].trim();
      blocks.push({ type: "tokens", id: `b-${blocks.length}`, value: lastTokens });
      i += 2;
      continue;
    }

    // Copilot CLI token / credit summaries
    const copilotTokens = trimmed.match(/^Tokens\s+(↑.+)$/);
    if (copilotTokens) {
      lastTokens = copilotTokens[1].trim();
      blocks.push({ type: "tokens", id: `b-${blocks.length}`, value: lastTokens });
      i += 1;
      continue;
    }
    const copilotCredits = trimmed.match(/^AI Credits\s+(.+)$/);
    if (copilotCredits) {
      blocks.push({ type: "tokens", id: `b-${blocks.length}`, value: `AI Credits: ${copilotCredits[1].trim()}` });
      i += 1;
      continue;
    }

    // Copilot CLI tool call: "● tool_name (MCP: ...)"
    const bulletTool = trimmed.match(/^●\s+(.+)$/);
    if (bulletTool) {
      const rest = bulletTool[1];
      const nameMatch = rest.match(/^([A-Za-z0-9_.-]+(?:\s*\([^)]*\))?)/);
      const label = nameMatch ? nameMatch[1].trim() : rest.slice(0, 64);
      const isFail = /error|denied|failed/i.test(rest);
      blocks.push({
        type: "mcp",
        id: `b-${blocks.length}`,
        name: label,
        status: isFail ? "error" : "done",
      });
      i += 1;
      continue;
    }

    // Copilot CLI shell block: "$ Shell ..." followed by indented output lines
    if (/^\$\s+/.test(trimmed)) {
      const header = trimmed.slice(2).trim().slice(0, 96);
      const cmdLines = [trimmed.slice(2).trim()];
      i += 1;
      while (
        i < lines.length &&
        (lines[i].trim() === "" || /^ {2,}/.test(lines[i])) &&
        !/^\s*[●$]\s+/.test(lines[i]) &&
        !/^\s*(Tokens|AI Credits|Changes|Resume)\s{2,}/.test(lines[i]) &&
        !/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[/.test(lines[i]) &&
        !lines[i].startsWith("[board] ")
      ) {
        cmdLines.push(lines[i]);
        i += 1;
      }
      const tail = cmdLines.slice(-6).join("\n");
      const failed = /failed with exit code [1-9]|_EXIT=[1-9]|Access is denied|FAILURE:/i.test(cmdLines.join("\n"));
      const exitMatch = tail.match(/(Failed with exit code \d+|Exited with code \d+|EXIT_CODES[^\n]*)/i);
      blocks.push({
        type: "exec",
        id: `b-${blocks.length}`,
        header,
        result: exitMatch ? exitMatch[1].trim() : "",
        failed,
        body: cmdLines.join("\n"),
      });
      continue;
    }

    if (trimmed.startsWith("mcp: ")) {
      const rest = trimmed.slice(5);
      const isStart = rest.endsWith(" started");
      const isDone = rest.endsWith(" (completed)") || rest.endsWith(" completed");
      const isFail = rest.toLowerCase().includes("failed") || rest.toLowerCase().includes("error");
      const name = rest.replace(/ (started|\(completed\)|completed)$/, "");
      const prev = blocks[blocks.length - 1];
      if (isDone && prev && prev.type === "mcp" && prev.name === name && prev.status === "running") {
        prev.status = "done";
      } else {
        blocks.push({
          type: "mcp",
          id: `b-${blocks.length}`,
          name,
          status: isFail ? "error" : isDone ? "done" : isStart ? "running" : "info",
        });
      }
      i += 1;
      continue;
    }

    if (trimmed === "exec") {
      const cmdLines = [];
      i += 1;
      while (
        i < lines.length &&
        lines[i].trim() !== "codex" &&
        !lines[i].trim().startsWith("mcp: ") &&
        lines[i].trim() !== "exec" &&
        lines[i].trim() !== "tokens used" &&
        !/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[/.test(lines[i])
      ) {
        cmdLines.push(lines[i]);
        i += 1;
      }
      const statusIdx = cmdLines.findIndex((l) => /^\s*(succeeded|failed|exited)\b/i.test(l));
      const cmdHeader = cmdLines[0] ? cmdLines[0].slice(0, 96) : "command";
      const resultLine = statusIdx >= 0 ? cmdLines[statusIdx].trim() : "";
      blocks.push({
        type: "exec",
        id: `b-${blocks.length}`,
        header: cmdHeader,
        result: resultLine,
        failed: /failed|error|code [1-9]/i.test(resultLine),
        body: cmdLines.join("\n"),
      });
      continue;
    }

    if (trimmed === "codex") {
      const msgLines = [];
      i += 1;
      while (
        i < lines.length &&
        lines[i].trim() !== "codex" &&
        !lines[i].trim().startsWith("mcp: ") &&
        lines[i].trim() !== "exec" &&
        lines[i].trim() !== "tokens used" &&
        !/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[/.test(lines[i])
      ) {
        msgLines.push(lines[i]);
        i += 1;
      }
      const text = msgLines.join("\n").trim();
      if (text) {
        lastThought = text;
        blocks.push({ type: "thought", id: `b-${blocks.length}`, text });
      }
      continue;
    }

    if (trimmed === "") {
      i += 1;
      continue;
    }
    // Unindented prose lines from Copilot/generic CLIs become thought cards
    // (skip Changes/Resume metadata lines and raw indented stdout).
    if (
      !/^ {2,}/.test(line) &&
      !/^(Changes|Resume)\s{2,}/.test(trimmed) &&
      !/^[│┌┐└┘├┤┬┴┼─]+/.test(trimmed)
    ) {
      const msgLines = [line];
      i += 1;
      while (
        i < lines.length &&
        lines[i].trim() !== "" &&
        !/^ {2,}/.test(lines[i]) &&
        !/^\s*[●$]\s+/.test(lines[i]) &&
        !/^\s*(Tokens|AI Credits|Changes|Resume)\s{2,}/.test(lines[i]) &&
        !/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[/.test(lines[i]) &&
        !lines[i].startsWith("[board] ") &&
        !["codex", "exec", "tokens used"].includes(lines[i].trim()) &&
        !lines[i].trim().startsWith("mcp: ")
      ) {
        msgLines.push(lines[i]);
        i += 1;
      }
      const text = msgLines.join("\n").trim();
      if (text) {
        lastThought = text;
        blocks.push({ type: "thought", id: `b-${blocks.length}`, text });
      }
      continue;
    }
    pushRaw(line);
    i += 1;
  }

  const hasStructured = blocks.some((b) => b.type === "thought" || b.type === "mcp" || b.type === "exec");
  return { blocks, lastThought, lastTokens, hasStructured };
}

function ConsoleBlockItem({ block }) {
  const [open, setOpen] = useState(false);

  if (block.type === "thought") {
    return (
      <div className="console-thought-card">
        <div className="console-thought-head">💭 Agent message</div>
        <div className="console-thought-body">{block.text}</div>
      </div>
    );
  }
  if (block.type === "mcp") {
    return (
      <div className={`console-mcp-pill ${block.status}`}>
        <span>{block.status === "done" ? "✓" : block.status === "error" ? "✗" : "⋯"}</span>
        <span>{block.name}</span>
      </div>
    );
  }
  if (block.type === "exec") {
    return (
      <div className="console-exec-card">
        <button type="button" className="console-exec-head" onClick={() => setOpen((v) => !v)}>
          <span>{open ? "▾" : "▸"} exec · {block.header}</span>
          {block.result && (
            <span className={block.failed ? "console-exec-fail" : "console-exec-ok"}>{block.result}</span>
          )}
        </button>
        {open && <pre className="console-exec-body">{block.body}</pre>}
      </div>
    );
  }
  if (block.type === "tokens") {
    return <div className="console-tokens-pill">Tokens used: <strong>{block.value}</strong></div>;
  }
  if (block.type === "runner") {
    return <div className="console-runner-line">{block.text}</div>;
  }
  return <pre className="console-raw-chunk">{block.lines.join("\n")}</pre>;
}

function ConsoleDrawer({ agentName, agent, runnerInfo, lines, nowMs, onClose, onClearLocal }) {
  const [followTail, setFollowTail] = useState(true);
  const [viewMode, setViewMode] = useState("structured");
  const scrollRef = useRef(null);
  const presence = agent ? getAgentPresence(agent, nowMs, runnerInfo) : { status: "offline", label: "Offline" };

  const parsed = useMemo(() => parseConsoleBlocks(lines), [lines]);
  const showStructured = viewMode === "structured" && parsed.hasStructured;

  useEffect(() => {
    if (followTail && scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [followTail, lines.length, showStructured]);

  return (
    <div className="drawer-backdrop" onClick={onClose}>
      <div className="drawer-panel" style={{ width: "min(780px, 94vw)" }} onClick={(e) => e.stopPropagation()}>
        <div className="drawer-header">
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            <span className={`agent-presence-dot ${presence.status}`} title={presence.label} />
            <h2 style={{ fontFamily: "var(--mono)", fontSize: 14 }}>&gt;_ {agentName}</h2>
            <span className="msg-time">
              {lines.length} line{lines.length === 1 ? "" : "s"}
              {parsed.lastTokens ? ` · ${parsed.lastTokens} tok` : ""}
            </span>
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            <div className="seg-toggle" role="tablist" aria-label="Console view mode">
              <button type="button" className={viewMode === "structured" ? "active" : ""} onClick={() => setViewMode("structured")}>
                Structured
              </button>
              <button type="button" className={viewMode === "raw" ? "active" : ""} onClick={() => setViewMode("raw")}>
                Raw
              </button>
            </div>
            <label style={{ display: "inline-flex", alignItems: "center", gap: 5, fontSize: 11.5, color: "var(--text-muted)", cursor: "pointer" }}>
              <input type="checkbox" checked={followTail} onChange={(e) => setFollowTail(e.target.checked)} />
              <span>Follow tail</span>
            </label>
            <button type="button" className="btn" style={{ padding: "3px 9px", fontSize: 11.5 }} onClick={onClearLocal}>
              Clear
            </button>
            <button type="button" className="btn" style={{ padding: "3px 9px", fontSize: 11.5 }} onClick={onClose}>
              Close
            </button>
          </div>
        </div>

        {showStructured && parsed.lastThought && (
          <div className="console-latest-banner">
            <span className="console-latest-label">Latest</span>
            <span className="console-latest-text">{parsed.lastThought}</span>
          </div>
        )}

        {showStructured ? (
          <div ref={scrollRef} className="drawer-body" style={{ gap: 8 }}>
            {parsed.blocks.map((b) => (
              <ConsoleBlockItem key={b.id} block={b} />
            ))}
          </div>
        ) : (
          <pre
            ref={scrollRef}
            className="live-output-pre"
            style={{
              flex: 1,
              margin: 0,
              maxHeight: "none",
              borderRadius: 0,
              border: "none",
              padding: "12px 14px",
              fontSize: 11.5,
              lineHeight: 1.45,
              whiteSpace: "pre-wrap",
              wordBreak: "break-word",
            }}
          >
            {lines.length
              ? lines.join("\n")
              : `No console output captured for '${agentName}' yet.\nOutput streams automatically when launched via agent_runner.py (ANSI cleaned, lines capped at 2,000 chars, latest 400 lines kept in memory).`}
          </pre>
        )}
      </div>
    </div>
  );
}

export default function App() {
  const initialPrefs = useMemo(() => loadUiPrefs(), []);
  const [board, setBoard] = useState({ milestones: [], counts: { ...EMPTY_COUNTS } });
  const [rules, setRules] = useState({ version: 1, scopes: {} });
  const [proposals, setProposals] = useState([]);
  const [directMessages, setDirectMessages] = useState([]);
  const [threadStates, setThreadStates] = useState({});
  const [docsSynced, setDocsSynced] = useState(false);
  const [settings, setSettings] = useState({ max_review_rounds: 5, board_paused: false });
  const [agents, setAgents] = useState([]);
  const [resources, setResources] = useState([]);
  const [runnerConfigs, setRunnerConfigs] = useState([]);
  const [runnerStatuses, setRunnerStatuses] = useState({});
  const [activityByTask, setActivityByTask] = useState({});
  const [consoleByAgent, setConsoleByAgent] = useState({});
  const [consoleAgent, setConsoleAgent] = useState(null);
  const hydratedActivityRef = useRef(new Set());
  const [conn, setConn] = useState("connecting");

  const [selectedMilestone, setSelectedMilestone] = useState(
    initialPrefs.selectedMilestone && initialPrefs.selectedMilestone !== "all"
      ? String(initialPrefs.selectedMilestone)
      : initialPrefs.selectedMilestoneExplicit
      ? "all"
      : null
  );
  const [selectedMilestoneExplicit, setSelectedMilestoneExplicit] = useState(!!initialPrefs.selectedMilestoneExplicit);
  const [groupMode, setGroupMode] = useState(initialPrefs.groupMode || "status"); // "status" | "milestone"
  const [viewMode, setViewMode] = useState(initialPrefs.viewMode || "single"); // "single" | "grid"
  const [selectedTaskId, setSelectedTaskId] = useState(initialPrefs.selectedTaskId ?? null);
  const [activeOpen, setActiveOpen] = useState(true);
  const [upNextOpen, setUpNextOpen] = useState(true);
  const [completedOpen, setCompletedOpen] = useState(!!initialPrefs.completedOpen);
  const [collapsedMsDone, setCollapsedMsDone] = useState({});

  const [showNewModal, setShowNewModal] = useState(false);
  const [showMetricsModal, setShowMetricsModal] = useState(false);
  const [showDagModal, setShowDagModal] = useState(false);
  const [showMaintModal, setShowMaintModal] = useState(false);
  const [maintInitTab, setMaintInitTab] = useState("workflow");
  const [showInbox, setShowInbox] = useState(false);
  const [inboxInitTab, setInboxInitTab] = useState("attention");
  const [inboxRecipient, setInboxRecipient] = useState("");
  const [editingAgent, setEditingAgent] = useState(null);
  const [editingAutoExpandRunner, setEditingAutoExpandRunner] = useState(false);
  const [worktreeMilestone, setWorktreeMilestone] = useState(null);
  const [flowTaskId, setFlowTaskId] = useState(null);
  const [highlightMsgId, setHighlightMsgId] = useState(null);
  const [focusReplyToken, setFocusReplyToken] = useState(0);
  const [toasts, setToasts] = useState([]);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [error, setError] = useState("");
  const [togglingPause, setTogglingPause] = useState(false);
  const [togglingAgentPause, setTogglingAgentPause] = useState({});

  useEffect(() => {
    saveUiPrefs({ selectedMilestone, selectedMilestoneExplicit, groupMode, viewMode, selectedTaskId, completedOpen });
  }, [selectedMilestone, selectedMilestoneExplicit, groupMode, viewMode, selectedTaskId, completedOpen]);

  const allTasks = useMemo(
    () => board.milestones.flatMap((ms) => ms.tasks),
    [board.milestones]
  );

  const hasActiveTask = useMemo(
    () => allTasks.some((t) => ACTIVE_STATUSES.has(t.status)),
    [allTasks]
  );

  useEffect(() => {
    if (!hasActiveTask && agents.length === 0) return;
    setNowMs(Date.now());
    const intervalMs = hasActiveTask ? 1000 : 15000;
    const id = setInterval(() => setNowMs(Date.now()), intervalMs);
    return () => clearInterval(id);
  }, [hasActiveTask, agents.length]);

  const pushToast = useCallback((toast) => {
    const id = `${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
    setToasts((prev) => [...prev.slice(-2), { ...toast, id }]);
    setTimeout(() => {
      setToasts((prev) => prev.filter((t) => t.id !== id));
    }, 9000);
  }, []);

  const loadBoard = useCallback(async () => {
    try {
      const data = await fetchBoard();
      setBoard({ milestones: data.milestones, counts: data.counts });
      if (data.rules) setRules(data.rules);
      if (data.rule_proposals) setProposals(data.rule_proposals);
      if (data.direct_messages) setDirectMessages(data.direct_messages);
      if (data.thread_states) setThreadStates(data.thread_states);
      setDocsSynced(!!data.docs_synced);
      if (data.settings) setSettings(data.settings);
      if (data.agents) setAgents(data.agents);
      if (data.resources) setResources(data.resources);
      if (data.runner_configs) setRunnerConfigs(data.runner_configs);
      try {
        const rn = await fetchRunners();
        if (rn.runners) setRunnerConfigs(rn.runners);
        if (rn.statuses) setRunnerStatuses(rn.statuses);
      } catch {
        // Ignore if runners endpoint is briefly unavailable.
      }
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

  const openAgentConsole = useCallback(async (agentName) => {
    setConsoleAgent(agentName);
    try {
      const data = await fetchAgentConsole(agentName);
      if (Array.isArray(data.lines)) {
        setConsoleByAgent((prev) => ({ ...prev, [agentName]: data.lines.slice(-400) }));
      }
    } catch {
      // Ignore transient fetch errors; SSE will continue updating.
    }
  }, []);

  useEffect(() => {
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
          setBoard((prev) => upsertTaskInBoard(prev, task, null, message).board);
        },
        task_activity: ({ task_id, lines }) => {
          if (!lines?.length) return;
          setActivityByTask((prev) => {
            const existing = prev[task_id] || [];
            return { ...prev, [task_id]: [...existing, ...lines].slice(-200) };
          });
        },
        agent_console: ({ agent, lines }) => {
          if (!agent || !lines?.length) return;
          setConsoleByAgent((prev) => {
            const existing = prev[agent] || [];
            return { ...prev, [agent]: [...existing, ...lines].slice(-400) };
          });
        },
        message_created: ({ task, message }) => {
          setBoard((prev) => upsertTaskInBoard(prev, task, null, message).board);
          if (message?.to_agent === "human" && message?.from_agent !== "human") {
            pushToast({
              title: `${task.task_number} needs attention`,
              body: message.body.slice(0, 140),
              taskId: task.id,
              messageId: message.id,
            });
          }
        },
        direct_message_created: ({ message }) => {
          if (!message) return;
          setDirectMessages((prev) =>
            prev.some((m) => m.id === message.id) ? prev : [...prev, message]
          );
          if (message.to_agent === "human" && message.from_agent !== "human") {
            pushToast({
              title: `Direct message from ${message.from_agent}`,
              body: message.body.slice(0, 140),
              isDirect: true,
            });
          }
        },
        direct_messages_read: ({ ids, to_agent }) => {
          const nowIso = new Date().toISOString();
          setDirectMessages((prev) =>
            prev.map((m) => {
              if (m.read_at) return m;
              if (ids?.includes(m.id) || (to_agent && m.to_agent === to_agent)) {
                return { ...m, read_at: nowIso };
              }
              return m;
            })
          );
        },
        direct_message_deleted: ({ id }) => {
          if (id === undefined || id === null) return;
          setDirectMessages((prev) => prev.filter((m) => m.id !== id));
        },
        thread_updated: ({ thread_key, state }) => {
          if (!thread_key || !state) return;
          setThreadStates((prev) => ({ ...prev, [thread_key]: state }));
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
        resources_updated: ({ resources: nextResources }) => {
          if (Array.isArray(nextResources)) setResources(nextResources);
        },
        runners_updated: (payload) => {
          if (Array.isArray(payload?.runners)) setRunnerConfigs(payload.runners);
          if (payload?.statuses) setRunnerStatuses(payload.statuses);
        },
        board_reset: () => {
          hydratedActivityRef.current.clear();
          setActivityByTask({});
          loadBoard();
        },
      },
      setConn
    );
    return unsubscribe;
  }, [loadBoard, pushToast]);

  // Default to the active milestone (highest-numbered with unfinished tasks, else latest)
  // unless the operator explicitly selected "all" or an existing milestone.
  useEffect(() => {
    if (board.milestones.length === 0) return;
    if (selectedMilestone === "all" && selectedMilestoneExplicit) return;
    if (
      selectedMilestone &&
      selectedMilestone !== "all" &&
      board.milestones.some((ms) => String(ms.number) === String(selectedMilestone))
    ) {
      return;
    }
    const sorted = [...board.milestones].sort((a, b) => a.number - b.number);
    const activeMs = [...sorted]
      .reverse()
      .find((ms) => ms.tasks.some((t) => t.status !== "done" && t.status !== "failed"));
    const preferred = activeMs || sorted[sorted.length - 1];
    if (preferred) setSelectedMilestone(String(preferred.number));
  }, [board.milestones, selectedMilestone, selectedMilestoneExplicit]);

  // Filter tasks by selected milestone
  const effectiveMilestone = selectedMilestone ?? "all";
  const showGroupToggle = effectiveMilestone === "all" && board.milestones.length > 1;
  const effectiveGroupMode = showGroupToggle ? groupMode : "status";

  const scopedMilestones = useMemo(() => {
    if (effectiveMilestone === "all") return board.milestones;
    return board.milestones.filter((ms) => String(ms.number) === String(effectiveMilestone));
  }, [board.milestones, effectiveMilestone]);

  const scopedTasks = useMemo(
    () => scopedMilestones.flatMap((ms) => ms.tasks),
    [scopedMilestones]
  );

  const activeTasks = useMemo(() => {
    const order = { needs_info: 0, changes_requested: 1, on_hold: 2, in_review: 3, in_progress: 4 };
    return scopedTasks
      .filter((t) => ACTIVE_STATUSES.has(t.status))
      .sort((a, b) => (order[a.status] ?? 9) - (order[b.status] ?? 9) || a.task_number.localeCompare(b.task_number, undefined, { numeric: true }));
  }, [scopedTasks]);

  const upNextTasks = useMemo(
    () => scopedTasks.filter((t) => t.status === "todo" || t.status === "backlog"),
    [scopedTasks]
  );

  const completedTasks = useMemo(
    () => scopedTasks.filter((t) => t.status === "done" || t.status === "failed"),
    [scopedTasks]
  );

  const scopedCounts = useMemo(() => {
    const c = { ...EMPTY_COUNTS };
    for (const t of scopedTasks) {
      c[t.status] = (c[t.status] || 0) + 1;
      c.total += 1;
    }
    return c;
  }, [scopedTasks]);

  const scopedPct = scopedCounts.total > 0 ? Math.round((scopedCounts.done / scopedCounts.total) * 100) : 0;

  // Auto-select a sensible task if current selection is missing
  useEffect(() => {
    if (allTasks.some((t) => t.id === selectedTaskId)) return;
    const fallback = activeTasks[0] || upNextTasks[0] || completedTasks[0] || allTasks[0] || null;
    if (fallback) setSelectedTaskId(fallback.id);
    else setSelectedTaskId(null);
  }, [allTasks, selectedTaskId, activeTasks, upNextTasks, completedTasks]);

  const selectedTask = useMemo(
    () => allTasks.find((t) => t.id === selectedTaskId) || null,
    [allTasks, selectedTaskId]
  );

  const flowTask = useMemo(
    () => (flowTaskId === null ? null : allTasks.find((t) => t.id === flowTaskId) || null),
    [allTasks, flowTaskId]
  );

  const pendingProposalCount = proposals.filter((p) => p.status === "pending").length;
  const hasStaleAgent = agents.some((a) => !a.rules_up_to_date);

  // Build derived Attention Inbox items
  const attentionItems = useMemo(() => {
    const items = [];
    for (const t of allTasks) {
      if (t.status === "done" || t.status === "failed") continue;
      const msgs = t.messages || [];
      const lastHumanIdx = [...msgs].map((m, i) => (m.to_agent === "human" && m.from_agent !== "human" ? i : -1)).filter((i) => i >= 0).pop();
      if (lastHumanIdx !== undefined) {
        const humanMsg = msgs[lastHumanIdx];
        const answeredAfter = msgs.slice(lastHumanIdx + 1).some((m) => m.from_agent === "human");
        const tKey = `task:${t.id}:${humanMsg.id}`;
        const isActionKind = humanMsg.kind === "question" || humanMsg.kind === "error";
        if (isActionKind && !answeredAfter && threadStates?.[tKey]?.status !== "closed") {
          items.push({
            key: `msg-${humanMsg.id}`,
            type: "task_msg",
            taskId: t.id,
            taskNumber: t.task_number,
            fromAgent: humanMsg.from_agent,
            messageId: humanMsg.id,
            title: `from ${humanMsg.from_agent}`,
            body: humanMsg.body,
            createdAt: humanMsg.created_at,
            timeLabel: formatTime(humanMsg.created_at),
          });
        }
      } else if (t.status === "on_hold") {
        const ag = agents.find((a) => a.name === t.assigned_agent);
        if (ag?.quota_status === "exhausted") {
          items.push({
            key: `quota-${t.id}`,
            type: "task_msg",
            cls: "kind-quota",
            taskId: t.id,
            taskNumber: t.task_number,
            fromAgent: ag.name,
            messageId: msgs[msgs.length - 1]?.id || null,
            title: `${ag.name} exhausted`,
            body: t.checkpoint?.summary || "Worker quota exhausted — resume or reassign.",
            createdAt: t.updated_at,
            timeLabel: formatTime(t.updated_at),
          });
        }
      }
    }
    for (const dm of directMessages) {
      if (dm.to_agent === "human" && !dm.read_at) {
        items.push({
          key: `dm-${dm.id}`,
          type: "direct",
          title: `Direct · from ${dm.from_agent}`,
          body: dm.body,
          createdAt: dm.created_at,
          timeLabel: formatTime(dm.created_at),
        });
      }
    }
    for (const p of proposals) {
      if (p.status === "pending") {
        items.push({
          key: `prop-${p.id}`,
          type: "proposal",
          cls: "kind-proposal",
          title: `Rule proposal · ${p.scope} [${p.category}]`,
          body: p.proposed_rule,
          createdAt: p.created_at,
          timeLabel: formatTime(p.created_at),
        });
      }
    }
    return items;
  }, [allTasks, agents, directMessages, proposals, threadStates]);

  // Grouped task escalation threads (root agent->human + subsequent human<->agent replies inside one card).
  const taskThreads = useMemo(() => {
    const out = [];
    for (const t of allTasks) {
      const msgs = t.messages || [];
      for (let i = 0; i < msgs.length; i += 1) {
        const m = msgs[i];
        if (m.to_agent !== "human" || m.from_agent === "human") continue;
        const threadKey = `task:${t.id}:${m.id}`;
        const st = threadStates?.[threadKey];
        const replies = [];
        for (let j = i + 1; j < msgs.length; j += 1) {
          const nxt = msgs[j];
          if (nxt.to_agent === "human" && nxt.from_agent !== "human") break;
          if (nxt.from_agent === "human" || nxt.to_agent === "human") replies.push(nxt);
        }
        const answered = replies.some((r) => r.from_agent === "human");
        const last = replies.length ? replies[replies.length - 1] : m;
        out.push({
          threadKey,
          taskId: t.id,
          taskNumber: t.task_number,
          root: m,
          replies,
          answered,
          isClosed: st?.status === "closed",
          closedBy: st?.closed_by,
          closedAt: st?.closed_at,
          ts: Date.parse(last.created_at || "") || 0,
        });
      }
    }
    return out;
  }, [allTasks, threadStates]);

  // Update browser tab title when attention items need human action
  useEffect(() => {
    document.title = attentionItems.length > 0 ? `(${attentionItems.length}) AICrewDeck` : "AICrewDeck";
  }, [attentionItems.length]);

  const handleJumpTask = useCallback((taskId, messageId = null) => {
    setViewMode("single");
    setSelectedTaskId(taskId);
    if (messageId) {
      setHighlightMsgId(messageId);
      setFocusReplyToken((n) => n + 1);
      setTimeout(() => setHighlightMsgId((cur) => (cur === messageId ? null : cur)), 4000);
    }
  }, []);

  const handleSendMessage = useCallback(async (taskId, payload) => {
    try {
      await postMessage(taskId, payload);
      setError("");
    } catch (err) {
      setError(err.message);
    }
  }, []);

  const handleSendDirect = useCallback(async (payload) => {
    try {
      const res = await sendDirectMessage(payload);
      if (res.message) {
        setDirectMessages((prev) => (prev.some((m) => m.id === res.message.id) ? prev : [...prev, res.message]));
      }
      setError("");
    } catch (err) {
      setError(err.message);
    }
  }, []);

  const handleMarkDirectRead = useCallback(async (ids) => {
    try {
      await markDirectMessagesRead({ ids });
    } catch {
      // Ignore read-receipt failures.
    }
  }, []);

  const handleCloseThread = useCallback(async (threadKey) => {
    try {
      const res = await closeThread(threadKey, "human");
      if (res.thread) setThreadStates((prev) => ({ ...prev, [threadKey]: res.thread }));
      setError("");
    } catch (err) {
      setError(err.message);
    }
  }, []);

  const handleReopenThread = useCallback(async (threadKey) => {
    try {
      const res = await reopenThread(threadKey, "human");
      if (res.thread) setThreadStates((prev) => ({ ...prev, [threadKey]: res.thread }));
      setError("");
    } catch (err) {
      setError(err.message);
    }
  }, []);

  const handleDeleteDirect = useCallback(async (id) => {
    try {
      await deleteDirectMessage(id);
      setDirectMessages((prev) => prev.filter((m) => m.id !== id));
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

  const openEvidenceTask = useCallback(
    (ref) => {
      const target = String(ref).trim().toLowerCase();
      const found = allTasks.find((t) => String(t.id) === target || t.task_number.toLowerCase() === target);
      if (found) {
        setShowMaintModal(false);
        setFlowTaskId(found.id);
      }
    },
    [allTasks]
  );

  const selectedMsObj = useMemo(() => {
    if (effectiveMilestone !== "all") {
      return board.milestones.find((m) => String(m.number) === String(effectiveMilestone)) || null;
    }
    return board.milestones[board.milestones.length - 1] || null;
  }, [board.milestones, effectiveMilestone]);

  const renderRailCard = (t, compact = false) => {
    const isSel = viewMode === "single" && t.id === selectedTaskId;
    const dur = getTaskDurationInfo(t, nowMs);
    if (compact) {
      return (
        <button
          key={t.id}
          type="button"
          className={`rail-card rail-compact-row status-${t.status} ${isSel ? "selected" : ""}`}
          onClick={() => {
            setViewMode("single");
            setSelectedTaskId(t.id);
          }}
        >
          <span className="rail-card-id">
            <span className={`rail-dot ${t.status}`} />
            {t.task_number}
          </span>
          <span className="rail-card-title" title={t.title}>{t.title}</span>
          {t.is_blocked ? (() => {
            const unmet = t.unmet_blockers || [];
            const failB = unmet.find((u) => u.status === "failed");
            const holdB = unmet.find((u) => u.status === "on_hold");
            const top = failB || holdB || unmet[0];
            const label = failB ? `⚠ ${failB.task_number} fail` : holdB ? `⏸ ${holdB.task_number} hold` : `⛔ ${top?.task_number || "blocked"}`;
            const color = holdB && !failB ? "var(--waiting)" : "#f87171";
            const borderColor = holdB && !failB ? "rgba(251,191,36,0.55)" : "rgba(248,113,113,0.45)";
            return (
              <span
                className="status-pill"
                style={{ fontSize: 9.5, padding: "1px 5px", color, borderColor }}
                title={`Blocked by: ${unmet.map((u) => `${u.task_number} (${u.status})`).join(", ")}`}
              >
                {label}
              </span>
            );
          })() : t.status === "backlog" && (t.blocked_by || []).length > 0 ? (
            <span
              className="status-pill done"
              style={{ fontSize: 9.5, padding: "1px 5px" }}
              title="All dependencies completed — ready to activate"
            >
              Ready
            </span>
          ) : (
            <span className={`status-pill ${t.status}`} style={{ fontSize: 10, padding: "1px 6px" }}>
              {STATUS_LABEL[t.status] || t.status}
            </span>
          )}
        </button>
      );
    }
    return (
      <button
        key={t.id}
        type="button"
        className={`rail-card status-${t.status} ${isSel ? "selected" : ""}`}
        onClick={() => {
          setViewMode("single");
          setSelectedTaskId(t.id);
        }}
      >
        <div className="rail-card-top">
          <span className="rail-card-id">
            <span className={`rail-dot ${t.status} ${ACTIVE_STATUSES.has(t.status) ? "pulse" : ""}`} />
            {t.task_number}
          </span>
          {t.worktree_branch && (
            <span className={`wt-badge ${t.worktree_status || "active"}`} style={{ fontSize: 9.5, padding: "1px 5px" }}>
              ⎇ {t.worktree_branch.split("/").pop()}
            </span>
          )}
        </div>
        <span className="rail-card-title" title={t.title}>{t.title}</span>
        <div className="rail-card-sub">
          <span>{t.assigned_agent || "unassigned"}{dur ? ` · ${dur.active ? "⏱ " : ""}${dur.label}` : ""}</span>
          <span>{STATUS_LABEL[t.status] || t.status}</span>
        </div>
      </button>
    );
  };

  return (
    <div className="app app-cockpit">
      <header className="cockpit-topbar">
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
            className={`icon-btn ${attentionItems.length > 0 ? "has-alert" : ""}`}
            onClick={() => {
              setInboxRecipient("");
              setInboxInitTab("open");
              setShowInbox(true);
            }}
            title="Attention alerts & direct messages to agents"
            aria-label="Attention and Direct Messages"
          >
            🔔
            {attentionItems.length > 0 && <span className="bell-count">{attentionItems.length}</span>}
          </button>
          {runnerConfigs.length > 0 && (() => {
            const anyRunning = Object.values(runnerStatuses).some((s) => s?.running);
            return (
              <button
                type="button"
                className="btn"
                onClick={async () => {
                  try {
                    if (anyRunning) await stopAllRunners();
                    else await startAllRunners();
                    const rn = await fetchRunners();
                    if (rn.runners) setRunnerConfigs(rn.runners);
                    if (rn.statuses) setRunnerStatuses(rn.statuses);
                  } catch (err) {
                    setError(err.message);
                  }
                }}
                title={anyRunning ? "Stop all board-managed runners" : "Start all configured runners"}
              >
                {anyRunning ? "■ Stop Crew" : "▶ Start Crew"}
              </button>
            );
          })()}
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
          {(() => {
            const held = resources.reduce((sum, r) => sum + (r.leases?.length || 0), 0);
            if (held === 0) return null;
            return (
              <button
                type="button"
                className="btn btn-rules-stale"
                onClick={() => {
                  setMaintInitTab("resources");
                  setShowMaintModal(true);
                }}
                title="View active resource leases & force release"
              >
                🔒 {held}
              </button>
            );
          })()}
          <button type="button" className="btn btn-primary" onClick={() => setShowNewModal(true)}>
            + New Task
          </button>
          <button
            type="button"
            className={`icon-btn ${hasStaleAgent || pendingProposalCount > 0 ? "has-alert" : ""}`}
            onClick={() => {
              setMaintInitTab(pendingProposalCount > 0 ? "rules" : "agents");
              setEditingAgent(null);
              setEditingAutoExpandRunner(false);
              setShowMaintModal(true);
            }}
            title={`Settings (Agents, Workflow, Rules v${rules?.version || 1}, Resources, Restart, Reset, About)`}
            aria-label="Settings"
          >
            ⚙
            {pendingProposalCount > 0 && <span className="bell-count">{pendingProposalCount}</span>}
          </button>
        </div>
      </header>

      {settings.board_paused && (
        <div className="paused-banner cockpit-paused-bar">
          <span>
            <strong>Board paused:</strong> Active steps finish safely; no new tasks start until resumed.
          </span>
          <button type="button" className="btn btn-primary" style={{ padding: "3px 10px" }} onClick={handleTogglePause}>
            Resume
          </button>
        </div>
      )}

      <AgentStrip
        agents={agents}
        runnerConfigs={runnerConfigs}
        runnerStatuses={runnerStatuses}
        nowMs={nowMs}
        togglingAgentPause={togglingAgentPause}
        onEditAgent={(a) => {
          setEditingAutoExpandRunner(false);
          setEditingAgent(a);
          setMaintInitTab("agents");
          setShowMaintModal(true);
        }}
        onTogglePause={handleToggleAgentPause}
        onStartRunner={async (name) => {
          const hasCfg = runnerConfigs.some((rc) => rc.agent_name === name && rc.workspace && rc.cmd);
          if (!hasCfg) {
            const target = agents.find((a) => a.name === name);
            if (target) {
              setEditingAutoExpandRunner(true);
              setEditingAgent(target);
              setMaintInitTab("agents");
              setShowMaintModal(true);
            }
            return;
          }
          try {
            await startRunner(name);
            const rn = await fetchRunners();
            if (rn.runners) setRunnerConfigs(rn.runners);
            if (rn.statuses) setRunnerStatuses(rn.statuses);
            setError("");
          } catch (err) {
            setError(err.message);
          }
        }}
        onMessageAgent={(name) => {
          setInboxRecipient(name);
          setInboxInitTab("direct");
          setShowInbox(true);
        }}
        onOpenConsole={openAgentConsole}
      />

      {error && <div className="error-banner" style={{ margin: "6px 12px 0", flexShrink: 0 }}>{error}</div>}

      <div className="cockpit-body">
        <aside className="left-rail">
          <div className="rail-controls">
            <div className="rail-row">
              <select
                className="rail-select"
                value={effectiveMilestone}
                onChange={(e) => {
                  const val = e.target.value;
                  setSelectedMilestone(val);
                  setSelectedMilestoneExplicit(val === "all");
                }}
                aria-label="Filter by milestone"
              >
                <option value="all">
                  All Tasks ({board.counts.total} · {board.milestones.length} {board.milestones.length === 1 ? "milestone" : "milestones"})
                </option>
                {board.milestones.map((ms) => {
                  const msDone = ms.tasks.filter((t) => t.status === "done").length;
                  const msTotal = ms.tasks.length;
                  const doneMark = msTotal > 0 && msDone === msTotal ? " ✓" : "";
                  return (
                    <option key={ms.id} value={String(ms.number)}>
                      M{ms.number}: {ms.title} ({msDone}/{msTotal}{doneMark})
                    </option>
                  );
                })}
              </select>
              {scopedTasks.length > 0 && (
                <button
                  type="button"
                  className="wt-btn"
                  onClick={() => setShowDagModal(true)}
                  title="Open milestone DAG dependency graph"
                >
                  🕸 Graph
                </button>
              )}
              {selectedMsObj && (
                <button
                  type="button"
                  className={`wt-btn ${selectedMsObj.worktree_mode === "per_task" ? "enabled" : ""}`}
                  onClick={() => setWorktreeMilestone(selectedMsObj)}
                  title="Configure isolated sibling git worktrees"
                >
                  ⎇ Worktrees
                </button>
              )}
            </div>
            <div className="rail-row">
              <div className="rail-progress">
                <div className="progress-track">
                  <div className="progress-fill" style={{ width: `${scopedPct}%` }} />
                </div>
                <span>{scopedCounts.done}/{scopedCounts.total} tasks</span>
              </div>
              {showGroupToggle && (
                <div className="seg-toggle" role="tablist" aria-label="Grouping mode">
                  <button type="button" className={groupMode === "status" ? "active" : ""} onClick={() => setGroupMode("status")}>
                    Status
                  </button>
                  <button type="button" className={groupMode === "milestone" ? "active" : ""} onClick={() => setGroupMode("milestone")}>
                    Milestone
                  </button>
                </div>
              )}
            </div>
          </div>

          <div className="rail-scroll">
            {scopedTasks.length === 0 ? (
              <p className="rules-subtitle" style={{ margin: "12px 4px" }}>
                No tasks yet. Create one or connect your supervisor agent.
              </p>
            ) : effectiveGroupMode === "status" ? (
              <>
                {activeTasks.length === 0 && upNextTasks.length === 0 && completedTasks.length > 0 && (
                  <div className="rail-complete-banner">
                    <span>✓</span>
                    <span>
                      {scopedCounts.failed > 0
                        ? `All ${scopedCounts.total} tasks closed (${scopedCounts.done} done, ${scopedCounts.failed} failed)`
                        : `All ${scopedCounts.total} board tasks complete`}
                    </span>
                  </div>
                )}

                {activeTasks.length > 0 && (
                  <div>
                    <button
                      type="button"
                      className="rail-group-btn active"
                      onClick={() => setActiveOpen((v) => !v)}
                    >
                      <span className="rail-group-label">
                        <span>{activeOpen ? "▾" : "▸"}</span>
                        <span className="rail-group-dot" />
                        <span>Active Now ({activeTasks.length})</span>
                      </span>
                      <span className="msg-time" style={{ color: "var(--running)" }}>
                        {(() => {
                          const needsInfo = activeTasks.filter((t) => t.status === "needs_info").length;
                          const inReview = activeTasks.filter((t) => t.status === "in_review").length;
                          if (needsInfo > 0) return `${needsInfo} needs info`;
                          if (inReview > 0) return `${inReview} in review`;
                          return "live";
                        })()}
                      </span>
                    </button>
                    {activeOpen && (
                      <div className="rail-list" style={{ marginTop: 6 }}>
                        {activeTasks.map((t) => renderRailCard(t, false))}
                      </div>
                    )}
                  </div>
                )}

                {upNextTasks.length > 0 && (
                  <div>
                    <button
                      type="button"
                      className="rail-group-btn queued"
                      onClick={() => setUpNextOpen((v) => !v)}
                    >
                      <span className="rail-group-label">
                        <span>{upNextOpen ? "▾" : "▸"}</span>
                        <span>Up Next ({upNextTasks.length})</span>
                      </span>
                    </button>
                    {upNextOpen && (
                      <div className="rail-list" style={{ marginTop: 6 }}>
                        {upNextTasks.map((t) => renderRailCard(t, true))}
                      </div>
                    )}
                  </div>
                )}

                {completedTasks.length > 0 && (
                  <div>
                    <button
                      type="button"
                      className="rail-group-btn done"
                      onClick={() => setCompletedOpen((v) => !v)}
                    >
                      <span className="rail-group-label">
                        <span>{completedOpen ? "▾" : "▸"}</span>
                        <span>Completed ({completedTasks.length})</span>
                      </span>
                      <span className="msg-time" style={{ color: "var(--done)" }}>{scopedPct}%</span>
                    </button>
                    {completedOpen && (
                      <div className="rail-list" style={{ marginTop: 6 }}>
                        {completedTasks.map((t) => renderRailCard(t, true))}
                      </div>
                    )}
                  </div>
                )}
              </>
            ) : (
              scopedMilestones.map((ms) => {
                const msOpen = ms.tasks.filter((t) => t.status !== "done" && t.status !== "failed");
                const msDone = ms.tasks.filter((t) => t.status === "done" || t.status === "failed");
                const doneExpanded = !!collapsedMsDone[ms.id];
                return (
                  <div key={ms.id}>
                    <div className="rail-section-head">
                      <span>M{ms.number}: {ms.title}</span>
                      <span>{msDone.length}/{ms.tasks.length}</span>
                    </div>
                    <div className="rail-list">
                      {msOpen.map((t) => renderRailCard(t, !ACTIVE_STATUSES.has(t.status)))}
                      {msDone.length > 0 && (
                        <>
                          <button
                            type="button"
                            className="completed-summary-btn"
                            onClick={() => setCollapsedMsDone((prev) => ({ ...prev, [ms.id]: !prev[ms.id] }))}
                          >
                            <span>{doneExpanded ? "▾" : "▸"} Completed ({msDone.length})</span>
                          </button>
                          {doneExpanded && msDone.map((t) => renderRailCard(t, true))}
                        </>
                      )}
                    </div>
                  </div>
                );
              })
            )}
          </div>
        </aside>

        <main className="right-cockpit">
          {activeTasks.length >= 2 && (
            <div className="active-tabs-bar">
              <div className="active-tabs-list">
                {activeTasks.map((t) => (
                  <button
                    key={t.id}
                    type="button"
                    className={`active-tab ${viewMode === "single" && t.id === selectedTaskId ? "active" : ""}`}
                    onClick={() => {
                      setViewMode("single");
                      setSelectedTaskId(t.id);
                    }}
                  >
                    <span className={`rail-dot ${t.status}`} />
                    <span>{t.task_number}</span>
                    <span className="msg-time">· {t.assigned_agent || "?"}</span>
                  </button>
                ))}
              </div>
              <div className="seg-toggle" role="tablist" aria-label="View layout">
                <button type="button" className={viewMode === "single" ? "active" : ""} onClick={() => setViewMode("single")}>
                  Single
                </button>
                <button type="button" className={viewMode === "grid" ? "active" : ""} onClick={() => setViewMode("grid")}>
                  ⊞ Grid
                </button>
              </div>
            </div>
          )}

          {viewMode === "grid" && activeTasks.length >= 2 ? (
            <div className="active-grid">
              {activeTasks.map((t) => (
                <TaskDetailPane
                  key={t.id}
                  task={t}
                  agents={agents}
                  nowMs={nowMs}
                  activityLines={activityByTask[t.id]}
                  onHydrateActivity={hydrateActivity}
                  onSendMessage={handleSendMessage}
                  onActivate={handleActivateTask}
                  onResumeTask={handleResumeTask}
                  onOpenFlow={setFlowTaskId}
                  isGrid
                  onFocusSingle={(id) => {
                    setViewMode("single");
                    setSelectedTaskId(id);
                  }}
                />
              ))}
            </div>
          ) : selectedTask ? (
            <TaskDetailPane
              task={selectedTask}
              agents={agents}
              nowMs={nowMs}
              activityLines={activityByTask[selectedTask.id]}
              onHydrateActivity={hydrateActivity}
              onSendMessage={handleSendMessage}
              onActivate={handleActivateTask}
              onResumeTask={handleResumeTask}
              onOpenFlow={setFlowTaskId}
              highlightMsgId={highlightMsgId}
              focusReplyToken={focusReplyToken}
            />
          ) : (
            <div className="empty-state" style={{ margin: 28 }}>
              <h2>{board.counts.total === 0 ? "No tasks yet" : "Select a task"}</h2>
              {board.counts.total === 0 ? (
                <>
                  <p>Delegate a task via the API, MCP server, or the demo script to watch agents collaborate live.</p>
                  <code>python backend/demo_agents.py --reset</code>
                </>
              ) : (
                <p>Choose any task from the left rail to inspect its details, live output, and conversation.</p>
              )}
            </div>
          )}
        </main>
      </div>

      {toasts.length > 0 && (
        <div className="toast-container">
          {toasts.map((toast) => (
            <div key={toast.id} className="toast-card">
              <strong>{toast.title}</strong>
              <span style={{ color: "var(--text-muted)" }}>{toast.body}</span>
              <div className="toast-actions">
                <button
                  type="button"
                  className="btn"
                  style={{ padding: "3px 8px" }}
                  onClick={() => setToasts((prev) => prev.filter((x) => x.id !== toast.id))}
                >
                  Dismiss
                </button>
                <button
                  type="button"
                  className="btn btn-primary"
                  style={{ padding: "3px 8px" }}
                  onClick={() => {
                    setToasts((prev) => prev.filter((x) => x.id !== toast.id));
                    if (toast.isDirect) {
                      setInboxInitTab("direct");
                      setShowInbox(true);
                    } else if (toast.taskId) {
                      handleJumpTask(toast.taskId, toast.messageId);
                    }
                  }}
                >
                  View
                </button>
              </div>
            </div>
          ))}
        </div>
      )}

      {consoleAgent && (
        <ConsoleDrawer
          agentName={consoleAgent}
          agent={agents.find((a) => a.name === consoleAgent) || null}
          runnerInfo={{
            configured: runnerConfigs.some((rc) => rc.agent_name === consoleAgent),
            running: !!runnerStatuses[consoleAgent]?.running,
          }}
          lines={consoleByAgent[consoleAgent] || []}
          nowMs={nowMs}
          onClose={() => setConsoleAgent(null)}
          onClearLocal={() => setConsoleByAgent((prev) => ({ ...prev, [consoleAgent]: [] }))}
        />
      )}

      {showInbox && (
        <InboxDrawer
          initialTab={inboxInitTab}
          initialRecipient={inboxRecipient}
          attentionItems={attentionItems}
          taskThreads={taskThreads}
          directMessages={directMessages}
          threadStates={threadStates}
          agents={agents}
          runnerConfigs={runnerConfigs}
          runnerStatuses={runnerStatuses}
          nowMs={nowMs}
          onClose={() => setShowInbox(false)}
          onJumpTask={handleJumpTask}
          onOpenProposals={() => {
            setMaintInitTab("rules");
            setShowMaintModal(true);
          }}
          onSendDirect={handleSendDirect}
          onDeleteDirect={handleDeleteDirect}
          onReplyTask={handleSendMessage}
          onCloseThread={handleCloseThread}
          onReopenThread={handleReopenThread}
          onMarkDirectRead={handleMarkDirectRead}
        />
      )}

      {showMaintModal && (
        <MaintenanceModal
          board={board}
          agents={agents}
          rules={rules}
          proposals={proposals}
          resources={resources}
          runnerConfigs={runnerConfigs}
          runnerStatuses={runnerStatuses}
          docsSynced={docsSynced}
          settings={settings}
          initialTab={maintInitTab}
          initialAgentName={editingAgent?.name || ""}
          autoExpandRunner={editingAutoExpandRunner}
          onSettingsSaved={(updated) => {
            setSettings(updated);
            loadBoard();
          }}
          onRulesSaved={(nextRules, nextAgents) => {
            if (nextRules) setRules(nextRules);
            if (nextAgents) setAgents(nextAgents);
          }}
          onProposalUpdated={(updated) => {
            setProposals((prev) => prev.map((x) => (x.id === updated.id ? updated : x)));
          }}
          onOpenEvidence={openEvidenceTask}
          onResourcesUpdated={setResources}
          onAgentSaved={(updated) => {
            setAgents((prev) => {
              const exists = prev.some((a) => a.name === updated.name);
              return exists ? prev.map((a) => (a.name === updated.name ? updated : a)) : [...prev, updated];
            });
            setEditingAgent((cur) => (cur && cur.name === updated.name ? updated : cur));
          }}
          onAgentRemoved={(removedName) => {
            setAgents((prev) => prev.filter((a) => a.name !== removedName));
            setEditingAgent((cur) => (cur && cur.name === removedName ? null : cur));
          }}
          onRunnersChanged={async () => {
            const rn = await fetchRunners();
            if (rn.runners) setRunnerConfigs(rn.runners);
            if (rn.statuses) setRunnerStatuses(rn.statuses);
          }}
          onMessageAgent={(name) => {
            setInboxRecipient(name);
            setInboxInitTab("direct");
            setShowInbox(true);
          }}
          onOpenConsole={openAgentConsole}
          onClose={() => {
            setShowMaintModal(false);
            setEditingAutoExpandRunner(false);
          }}
          onResetDone={() => {
            hydratedActivityRef.current.clear();
            setActivityByTask({});
            loadBoard();
          }}
        />
      )}

      {showNewModal && <NewTaskModal onClose={() => setShowNewModal(false)} onCreated={() => {}} />}

      {showMetricsModal && <MetricsModal onClose={() => setShowMetricsModal(false)} />}

      {showDagModal && (
        <DagModal
          milestone={effectiveMilestone !== "all" ? selectedMsObj : null}
          tasks={scopedTasks}
          onClose={() => setShowDagModal(false)}
          onSelectTask={(id) => {
            setViewMode("single");
            setSelectedTaskId(id);
          }}
        />
      )}

      {flowTask && (
        <SequenceModal
          task={flowTask}
          nowMs={nowMs}
          onClose={() => setFlowTaskId(null)}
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
