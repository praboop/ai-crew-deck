export async function fetchBoard() {
  const res = await fetch("/api/board");
  if (!res.ok) throw new Error(`Failed to fetch board (${res.status})`);
  return res.json();
}

export async function createTask(payload) {
  const res = await fetch("/api/tasks", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to create task (${res.status})`);
  }
  return res.json();
}

export async function activateTask(taskId, payload) {
  const res = await fetch(`/api/tasks/${taskId}/activate`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to activate task (${res.status})`);
  }
  return res.json();
}

export async function postMessage(taskId, payload) {
  const res = await fetch(`/api/tasks/${taskId}/messages`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to send message (${res.status})`);
  }
  return res.json();
}

export async function fetchActivity(taskId) {
  const res = await fetch(`/api/tasks/${taskId}/activity`);
  if (!res.ok) return { task_id: taskId, lines: [] };
  return res.json();
}

export async function fetchAgentConsole(agentName) {
  const res = await fetch(`/api/agents/${encodeURIComponent(agentName)}/console`);
  if (!res.ok) return { agent: agentName, lines: [] };
  return res.json();
}

export async function fetchMetrics() {
  const res = await fetch("/api/metrics");
  if (!res.ok) throw new Error(`Failed to fetch metrics (${res.status})`);
  return res.json();
}

export async function updateMilestoneWorktree(milestoneNumber, payload) {
  const res = await fetch(`/api/milestones/${milestoneNumber}/worktree`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to update worktree config (${res.status})`);
  }
  return res.json();
}

export async function fetchWorktrees(milestoneNumber) {
  const qs = milestoneNumber ? `?milestone_number=${milestoneNumber}` : "";
  const res = await fetch(`/api/worktrees${qs}`);
  if (!res.ok) throw new Error(`Failed to fetch worktrees (${res.status})`);
  return res.json();
}

export async function registerAgent(payload) {
  const res = await fetch("/api/agents/register", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to register agent (${res.status})`);
  }
  return res.json();
}

export async function saveAgentProfile(agentName, payload) {
  const res = await fetch(`/api/agents/${encodeURIComponent(agentName)}/profile`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to update profile (${res.status})`);
  }
  return res.json();
}

export async function fetchAgentDeleteImpact(agentName) {
  const res = await fetch(`/api/agents/${encodeURIComponent(agentName)}/delete-impact`);
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to inspect agent delete impact (${res.status})`);
  }
  return res.json();
}

export async function deleteAgent(agentName, { force = false, removeRunner = true } = {}) {
  const qs = new URLSearchParams({
    force: force ? "true" : "false",
    remove_runner: removeRunner ? "true" : "false",
  });
  const res = await fetch(`/api/agents/${encodeURIComponent(agentName)}?${qs.toString()}`, {
    method: "DELETE",
  });
  if (!res.ok) {
    const text = await res.text();
    try {
      const parsed = JSON.parse(text);
      const msg = parsed?.detail?.message || parsed?.detail || text;
      throw new Error(msg);
    } catch (e) {
      if (e instanceof SyntaxError) throw new Error(text || `Failed to remove agent (${res.status})`);
      throw e;
    }
  }
  return res.json();
}

export async function updateAgentQuota(agentName, payload) {
  const res = await fetch(`/api/agents/${encodeURIComponent(agentName)}/quota`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to update quota (${res.status})`);
  }
  return res.json();
}

export async function resumeAgent(agentName) {
  const res = await fetch(`/api/agents/${encodeURIComponent(agentName)}/resume`, {
    method: "POST",
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to resume agent (${res.status})`);
  }
  return res.json();
}

export async function setAgentPaused(agentName, paused, note = "") {
  const res = await fetch(`/api/agents/${encodeURIComponent(agentName)}/pause`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ paused, note }),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to ${paused ? "pause" : "resume"} agent (${res.status})`);
  }
  return res.json();
}

export async function resumeTask(taskId, payload) {
  const res = await fetch(`/api/tasks/${taskId}/resume`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to resume task (${res.status})`);
  }
  return res.json();
}

export async function resetBoard(payload = { tasks: true }) {
  const res = await fetch("/api/board/reset", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(`Failed to reset board (${res.status})`);
  return res.json();
}

export async function sendDirectMessage(payload) {
  const res = await fetch("/api/messages/direct", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to send direct message (${res.status})`);
  }
  return res.json();
}

export async function markDirectMessagesRead(payload) {
  const res = await fetch("/api/messages/direct/read", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(`Failed to mark messages read (${res.status})`);
  return res.json();
}

export async function closeThread(threadKey, agent = "human") {
  const res = await fetch("/api/threads/close", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ thread_key: threadKey, agent }),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to close thread (${res.status})`);
  }
  return res.json();
}

export async function reopenThread(threadKey, agent = "human") {
  const res = await fetch("/api/threads/reopen", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ thread_key: threadKey, agent }),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to reopen thread (${res.status})`);
  }
  return res.json();
}

export async function deleteDirectMessage(messageId) {
  const res = await fetch(`/api/messages/direct/${messageId}`, {
    method: "DELETE",
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to delete message (${res.status})`);
  }
  return res.json();
}

export async function saveRule(scope, content) {
  const res = await fetch(`/api/rules/${scope}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ content }),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to save rule (${res.status})`);
  }
  return res.json();
}

export async function resetRules() {
  const res = await fetch("/api/rules/reset", { method: "POST" });
  if (!res.ok) throw new Error(`Failed to reset rules (${res.status})`);
  return res.json();
}

export async function approveRuleProposal(proposalId, payload = {}) {
  const res = await fetch(`/api/rules/proposals/${proposalId}/approve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to approve proposal (${res.status})`);
  }
  return res.json();
}

export async function rejectRuleProposal(proposalId, payload = {}) {
  const res = await fetch(`/api/rules/proposals/${proposalId}/reject`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to reject proposal (${res.status})`);
  }
  return res.json();
}

export async function saveSettings(payload) {
  const res = await fetch("/api/settings", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to save settings (${res.status})`);
  }
  return res.json();
}

export async function fetchResources() {
  const res = await fetch("/api/resources");
  if (!res.ok) throw new Error(`Failed to fetch resources (${res.status})`);
  return res.json();
}

export async function saveResource(name, payload) {
  const res = await fetch(`/api/resources/${encodeURIComponent(name)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to save resource (${res.status})`);
  }
  return res.json();
}

export async function deleteResource(name) {
  const res = await fetch(`/api/resources/${encodeURIComponent(name)}`, {
    method: "DELETE",
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to delete resource (${res.status})`);
  }
  return res.json();
}

export async function releaseResource(name, payload) {
  const res = await fetch(`/api/resources/${encodeURIComponent(name)}/release`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to release resource (${res.status})`);
  }
  return res.json();
}

export async function fetchRunners() {
  const res = await fetch("/api/runners");
  if (!res.ok) throw new Error(`Failed to fetch runners (${res.status})`);
  return res.json();
}

export async function saveRunnerConfig(agentName, payload) {
  const res = await fetch(`/api/agents/${encodeURIComponent(agentName)}/runner`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to save runner config (${res.status})`);
  }
  return res.json();
}

export async function deleteRunnerConfig(agentName) {
  const res = await fetch(`/api/agents/${encodeURIComponent(agentName)}/runner`, {
    method: "DELETE",
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to delete runner config (${res.status})`);
  }
  return res.json();
}

export async function startRunner(agentName) {
  const res = await fetch(`/api/agents/${encodeURIComponent(agentName)}/runner/start`, {
    method: "POST",
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to start runner (${res.status})`);
  }
  return res.json();
}

export async function stopRunner(agentName) {
  const res = await fetch(`/api/agents/${encodeURIComponent(agentName)}/runner/stop`, {
    method: "POST",
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `Failed to stop runner (${res.status})`);
  }
  return res.json();
}

export async function startAllRunners() {
  const res = await fetch("/api/runners/start-all", { method: "POST" });
  if (!res.ok) throw new Error(`Failed to start crew (${res.status})`);
  return res.json();
}

export async function stopAllRunners() {
  const res = await fetch("/api/runners/stop-all", { method: "POST" });
  if (!res.ok) throw new Error(`Failed to stop crew (${res.status})`);
  return res.json();
}

export function subscribeEvents(handlers, onStatusChange) {
  const source = new EventSource("/api/events");

  source.onopen = () => onStatusChange("live");
  source.onerror = () => onStatusChange("reconnecting");

  const eventNames = [
    "connected",
    "milestone_upserted",
    "task_created",
    "task_updated",
    "task_activity",
    "agent_console",
    "message_created",
    "direct_message_created",
    "direct_messages_read",
    "direct_message_deleted",
    "thread_updated",
    "board_reset",
    "rules_updated",
    "proposal_created",
    "proposal_updated",
    "agent_updated",
    "agent_removed",
    "settings_updated",
    "resources_updated",
    "runners_updated",
  ];

  for (const name of eventNames) {
    source.addEventListener(name, (ev) => {
      try {
        const parsed = JSON.parse(ev.data);
        handlers[name]?.(parsed.data);
      } catch {
        // Ignore malformed event payloads.
      }
    });
  }

  return () => source.close();
}
