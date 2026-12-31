from __future__ import annotations

import asyncio
import ctypes
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import db
import worktrees
from events import hub

StatusType = Literal[
    "backlog",
    "todo",
    "in_progress",
    "needs_info",
    "on_hold",
    "in_review",
    "changes_requested",
    "done",
    "failed",
]
KindType = Literal[
    "delegate",
    "status",
    "question",
    "answer",
    "review_request",
    "review_feedback",
    "result",
    "error",
]
RoleType = Literal["supervisor", "worker"]
RuleScopeType = Literal["shared", "supervisor", "worker"]


RUNNER_SCRIPT = Path(__file__).resolve().parent / "agent_runner.py"


def _pid_is_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _flush_pending_checkpoints() -> int:
    """Import any fallback checkpoint files written by runners during server teardown."""
    flushed = 0
    for fp in Path(tempfile.gettempdir()).glob("aicrewdeck_pending_checkpoint_*.json"):
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
            task_id = int(data.get("task_id") or 0)
            if task_id > 0:
                db.save_checkpoint(
                    task_id,
                    agent=str(data.get("agent") or "worker"),
                    summary=str(data.get("summary") or "Interrupted during server restart."),
                    files_modified=list(data.get("files_modified") or []),
                    diff_stat=str(data.get("diff_stat") or ""),
                    reason=str(data.get("reason") or "server_shutdown"),
                    set_on_hold=bool(data.get("set_on_hold", True)),
                )
                flushed += 1
            fp.unlink(missing_ok=True)
        except Exception as exc:
            print(f"[board] Could not flush pending checkpoint {fp.name}: {exc}", flush=True)
    return flushed


def _managed_pids_file() -> Path:
    db_key = str(db.get_db_path().resolve())
    digest = hashlib.sha256(db_key.encode("utf-8")).hexdigest()[:12]
    return Path(tempfile.gettempdir()) / f"aicrewdeck_managed_pids_{digest}.json"


class _ManagedRunnerManager:
    """Spawns, tracks, and cleanly shuts down local agent_runner.py subprocesses."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: dict[str, subprocess.Popen[str]] = {}
        self._detached_pids: dict[str, int] = {}
        self._last_rc: dict[str, int] = {}

    def _is_alive(self, proc: subprocess.Popen[str] | None) -> bool:
        return proc is not None and proc.poll() is None

    def _save_persisted_pids_unlocked(self) -> None:
        data: dict[str, int] = {}
        for name, pid in list(self._detached_pids.items()):
            if _pid_is_alive(pid):
                data[name] = int(pid)
            else:
                self._detached_pids.pop(name, None)
        for name, proc in self._procs.items():
            if self._is_alive(proc):
                data[name] = int(proc.pid)
        fp = _managed_pids_file()
        try:
            if data:
                tmp = fp.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(data), encoding="utf-8")
                os.replace(tmp, fp)
            else:
                fp.unlink(missing_ok=True)
        except Exception:
            pass

    def load_persisted_pids(self) -> list[str]:
        fp = _managed_pids_file()
        if not fp.exists():
            return []
        restored: list[str] = []
        try:
            raw = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            return []
        with self._lock:
            for name, pid in (raw.items() if isinstance(raw, dict) else []):
                try:
                    pid_int = int(pid)
                except (TypeError, ValueError):
                    continue
                if _pid_is_alive(pid_int) and not self._is_alive(self._procs.get(name)):
                    self._detached_pids[str(name)] = pid_int
                    restored.append(str(name))
            self._save_persisted_pids_unlocked()
        return restored

    def status_for(self, name: str) -> dict[str, Any]:
        with self._lock:
            proc = self._procs.get(name)
            alive = self._is_alive(proc)
            if proc is not None and not alive:
                self._last_rc[name] = proc.returncode if proc.returncode is not None else -1
            if alive and proc is not None:
                return {
                    "running": True,
                    "pid": proc.pid,
                    "managed": True,
                    "detached": False,
                    "returncode": None,
                }
            dpid = self._detached_pids.get(name)
            if dpid and _pid_is_alive(dpid):
                return {
                    "running": True,
                    "pid": dpid,
                    "managed": True,
                    "detached": True,
                    "returncode": None,
                }
            if dpid is not None:
                self._detached_pids.pop(name, None)
                self._save_persisted_pids_unlocked()
            return {
                "running": False,
                "pid": None,
                "managed": proc is not None,
                "detached": False,
                "returncode": self._last_rc.get(name),
            }

    def status_map(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            names = set(self._procs.keys()) | set(self._detached_pids.keys()) | set(self._last_rc.keys())
        return {n: self.status_for(n) for n in names}

    def start(self, config: dict[str, Any], *, api_url: str = "http://127.0.0.1:8000") -> dict[str, Any]:
        name = config["agent_name"]
        workspace = (config.get("workspace") or "").strip()
        cmd_tpl = (config.get("cmd") or "").strip()
        if not workspace or not cmd_tpl:
            raise ValueError(f"Runner '{name}' requires both 'workspace' and 'cmd' to start.")

        settings = db.get_settings()
        detached = settings.get("runner_shutdown_mode") == "detached"

        with self._lock:
            existing = self._procs.get(name)
            if self._is_alive(existing):
                raise RuntimeError(f"Runner '{name}' is already running (pid={existing.pid}).")
            dpid = self._detached_pids.get(name)
            if dpid and _pid_is_alive(dpid):
                raise RuntimeError(f"Runner '{name}' is already running (detached pid={dpid}).")

            cli = [
                sys.executable, "-X", "utf8", "-u", str(RUNNER_SCRIPT),
                "--role", config.get("role", "worker"),
                "--agent", name,
                "--workspace", workspace,
                "--api", api_url.rstrip("/"),
                "--cmd", cmd_tpl,
            ]
            if config.get("cmd_timeout"):
                cli.extend(["--cmd-timeout", str(int(config["cmd_timeout"]))])
            if config.get("role") == "supervisor" and config.get("rotate_every") is not None:
                cli.extend(["--rotate-every", str(int(config["rotate_every"]))])
            if config.get("milestone"):
                cli.extend(["--milestone", str(int(config["milestone"]))])
            if config.get("copy_files"):
                cli.extend(["--copy-files", str(config["copy_files"])])
            if config.get("no_worktrees"):
                cli.append("--no-worktrees")
            if config.get("model"):
                cli.extend(["--model", str(config["model"])])
            if config.get("tier"):
                cli.extend(["--tier", str(config["tier"])])
            if config.get("capabilities"):
                cli.extend(["--capabilities", str(config["capabilities"])])
            if config.get("notes"):
                cli.extend(["--notes", str(config["notes"])])

            popen_kwargs: dict[str, Any] = {
                "cwd": workspace if Path(workspace).exists() else str(Path(__file__).resolve().parent),
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
            }
            if os.name == "nt":
                flags = subprocess.CREATE_NEW_PROCESS_GROUP
                if detached:
                    flags |= getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
                popen_kwargs["creationflags"] = flags
            elif detached:
                popen_kwargs["start_new_session"] = True

            if detached:
                popen_kwargs["stderr"] = subprocess.DEVNULL
            else:
                popen_kwargs["stderr"] = subprocess.PIPE
                popen_kwargs["text"] = True
                popen_kwargs["encoding"] = "utf-8"
                popen_kwargs["errors"] = "replace"

            proc = subprocess.Popen(cli, **popen_kwargs)
            if detached:
                self._detached_pids[name] = proc.pid
                self._procs.pop(name, None)
            else:
                self._procs[name] = proc
                self._detached_pids.pop(name, None)
            self._last_rc.pop(name, None)
            self._save_persisted_pids_unlocked()

        mode_label = "detached" if detached else "managed"
        lines = hub.append_console(
            name,
            [f"[board] Started {mode_label} runner '{name}' (pid={proc.pid}, role={config.get('role', 'worker')})."],
        )
        if lines:
            hub.broadcast("agent_console", {"agent": name, "lines": lines})

        if not detached:
            def _watch(target_name: str, p: subprocess.Popen[str]) -> None:
                if p.stderr is not None:
                    for line in p.stderr:
                        txt = line.rstrip("\r\n")
                        if txt:
                            added = hub.append_console(target_name, [txt])
                            if added:
                                hub.broadcast("agent_console", {"agent": target_name, "lines": added})
                rc = p.wait()
                with self._lock:
                    self._last_rc[target_name] = rc
                    self._save_persisted_pids_unlocked()
                added = hub.append_console(target_name, [f"[board] Managed runner '{target_name}' exited (rc={rc})."])
                if added:
                    hub.broadcast("agent_console", {"agent": target_name, "lines": added})
                hub.broadcast("runners_updated", {"statuses": self.status_map()})

            threading.Thread(target=_watch, args=(name, proc), daemon=True).start()
        return self.status_for(name)

    def _force_kill_pid(self, pid: int) -> None:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
        else:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    def stop(self, name: str, *, timeout_sec: float | None = None) -> dict[str, Any]:
        if timeout_sec is None:
            try:
                timeout_sec = float(db.get_settings().get("runner_shutdown_timeout_sec", 30))
            except Exception:
                timeout_sec = 30.0
        timeout_sec = max(5.0, min(300.0, float(timeout_sec)))

        with self._lock:
            proc = self._procs.get(name)
            dpid = self._detached_pids.get(name)

        if self._is_alive(proc):
            assert proc is not None
            try:
                if os.name == "nt":
                    proc.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    proc.terminate()
                proc.wait(timeout=timeout_sec)
            except subprocess.TimeoutExpired:
                self._force_kill_pid(proc.pid)
            except Exception:
                try:
                    self._force_kill_pid(proc.pid)
                except Exception:
                    pass
            with self._lock:
                self._save_persisted_pids_unlocked()
            return self.status_for(name)

        if dpid and _pid_is_alive(dpid):
            try:
                sig = getattr(signal, "CTRL_BREAK_EVENT", signal.SIGTERM) if os.name == "nt" else signal.SIGTERM
                os.kill(dpid, sig)
            except OSError:
                pass
            deadline = time.monotonic() + timeout_sec
            while time.monotonic() < deadline:
                if not _pid_is_alive(dpid):
                    break
                time.sleep(0.25)
            if _pid_is_alive(dpid):
                self._force_kill_pid(dpid)
            with self._lock:
                self._detached_pids.pop(name, None)
                self._save_persisted_pids_unlocked()
        return self.status_for(name)

    def stop_all(self, *, timeout_sec: float | None = None) -> None:
        with self._lock:
            names = [
                n for n, p in self._procs.items() if self._is_alive(p)
            ] + [
                n for n, pid in self._detached_pids.items() if _pid_is_alive(pid)
            ]
        unique = list(dict.fromkeys(names))
        if not unique:
            return
        threads = [
            threading.Thread(target=self.stop, args=(n,), kwargs={"timeout_sec": timeout_sec}, daemon=True)
            for n in unique
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    def active_count(self) -> int:
        return sum(1 for st in self.status_map().values() if st.get("running"))


runner_manager = _ManagedRunnerManager()


@asynccontextmanager
async def lifespan(_: FastAPI):
    hub.shutting_down = False
    db.init_db()
    flushed_start = _flush_pending_checkpoints()
    if flushed_start:
        print(f"[board] Recovered {flushed_start} pending runner checkpoint(s) on startup.", flush=True)
    restored = runner_manager.load_persisted_pids()
    if restored:
        print(f"[board] Reattached to {len(restored)} detached runner(s): {', '.join(restored)}", flush=True)
    auto_stop = threading.Event()

    def _auto_start_runners() -> None:
        if auto_stop.wait(1.5):
            return
        for cfg in db.list_runner_configs():
            if auto_stop.is_set() or hub.shutting_down:
                break
            if cfg.get("auto_start") and cfg.get("workspace") and cfg.get("cmd"):
                if runner_manager.status_for(cfg["agent_name"]).get("running"):
                    continue
                try:
                    runner_manager.start(cfg)
                except Exception:
                    pass
        hub.broadcast("runners_updated", {"statuses": runner_manager.status_map()})

    threading.Thread(target=_auto_start_runners, daemon=True).start()
    try:
        yield
    finally:
        auto_stop.set()
        try:
            settings = db.get_settings()
        except Exception:
            settings = {}
        mode = settings.get("runner_shutdown_mode", "graceful")
        timeout_sec = float(settings.get("runner_shutdown_timeout_sec", 30))
        if mode == "detached":
            n = runner_manager.active_count()
            if n:
                print(f"[board] Detached restart mode: leaving {n} runner(s) running.", flush=True)
        else:
            runner_manager.stop_all(timeout_sec=timeout_sec)
            flushed_end = _flush_pending_checkpoints()
            if flushed_end:
                print(f"[board] Saved {flushed_end} graceful shutdown checkpoint(s).", flush=True)
        hub.begin_shutdown()


app = FastAPI(
    title="AICrewDeck API",
    version="0.5.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _attach_rules_status(payload: dict[str, Any], agent: str | None) -> dict[str, Any]:
    version, updated_rules, updated_agent = db.check_and_sync_agent_rules(agent)
    payload["rules_version"] = version
    if updated_rules is not None:
        payload["rules_updated"] = True
        payload["rules"] = updated_rules
        if updated_agent is not None:
            hub.broadcast("agent_updated", {"agent": updated_agent})
    if agent and db.is_agent_paused(agent):
        payload["agent_paused"] = True
    return payload


# ---------- Schemas ----------


class MilestoneCreate(BaseModel):
    number: int = Field(..., ge=1)
    title: str = Field(..., min_length=1)


class TaskCreate(BaseModel):
    milestone_number: int = Field(..., ge=1)
    milestone_title: str | None = None
    task_number: str = Field(..., min_length=1)
    title: str = Field(..., min_length=1)
    description: str = ""
    source_agent: str = "supervisor"
    assigned_agent: str | None = None
    initial_status: Literal["backlog", "todo"] = "todo"
    capability_tags: str | list[str] | None = None
    required_resources: str | list[str] | None = None
    blocked_by: str | list[int] | None = None


class ActivityPostRequest(BaseModel):
    lines: list[str] = Field(..., min_length=1)


class AgentStateRequest(BaseModel):
    busy: bool
    task_id: int | None = None
    task_number: str = ""
    trigger: str = ""


class CheckpointRequest(BaseModel):
    agent: str = Field(..., min_length=1)
    summary: str = Field(..., min_length=1)
    files_modified: list[str] | str | None = None
    diff_stat: str = ""
    reason: str = ""
    set_on_hold: bool = False


class TaskUpdateRequest(BaseModel):
    agent: str = Field(..., min_length=1)
    title: str | None = None
    description: str | None = None
    capability_tags: str | list[str] | None = None
    assigned_agent: str | None = None
    required_resources: str | list[str] | None = None
    blocked_by: str | list[int] | None = None


class ResourceUpsertRequest(BaseModel):
    kind: Literal["lease", "port_pool"] = "lease"
    capacity: int = Field(1, ge=1)
    ttl_seconds: int = Field(900, ge=0, le=86400)
    port_start: int | None = Field(None, ge=1024, le=65535)
    port_end: int | None = Field(None, ge=1024, le=65535)
    ports_per_lease: int = Field(2, ge=1, le=20)
    env_var_names: str | list[str] | None = None
    description: str = ""


class ResourceAcquireRequest(BaseModel):
    agent: str = Field(..., min_length=1)
    task_id: int | None = Field(None, ge=1)
    note: str = ""
    ttl_seconds: int | None = Field(None, ge=0, le=86400)


class ResourceReleaseRequest(BaseModel):
    agent: str = Field(..., min_length=1)
    task_id: int | None = Field(None, ge=1)
    lease_id: int | None = Field(None, ge=1)
    force: bool = False


class ResourceHeartbeatRequest(BaseModel):
    agent: str = Field(..., min_length=1)
    task_id: int | None = Field(None, ge=1)
    ttl_seconds: int | None = Field(None, ge=0, le=86400)


class RunnerConfigRequest(BaseModel):
    role: RoleType = "worker"
    workspace: str = ""
    cmd: str = ""
    cmd_timeout: int = Field(600, ge=0, le=86400)
    rotate_every: int = Field(3, ge=0, le=100)
    milestone: int = Field(0, ge=0)
    copy_files: str = ""
    no_worktrees: bool = False
    auto_start: bool = False
    model: str = ""
    tier: str = ""
    capabilities: str = ""
    notes: str = ""


class ActivateTaskRequest(BaseModel):
    agent: str = Field(..., min_length=1)
    assigned_agent: str | None = None
    note: str | None = None


class ClaimRequest(BaseModel):
    agent: str = Field(..., min_length=1)
    note: str | None = None


class StatusUpdateRequest(BaseModel):
    agent: str = Field(..., min_length=1)
    status: StatusType
    summary: str | None = None


class ReviewSubmitRequest(BaseModel):
    agent: str = Field(..., min_length=1)
    summary: str = Field(..., min_length=1)


class RequestChangesRequest(BaseModel):
    agent: str = Field(..., min_length=1)
    feedback: str = Field(..., min_length=1)


class ApproveRequest(BaseModel):
    agent: str = Field(..., min_length=1)
    summary: str = Field(..., min_length=1)
    capability_tags: str | list[str] | None = None


class CompleteRequest(BaseModel):
    agent: str = Field(..., min_length=1)
    summary: str = Field(..., min_length=1)
    capability_tags: str | list[str] | None = None


class MessageCreate(BaseModel):
    from_agent: str = Field(..., min_length=1)
    to_agent: str = Field(..., min_length=1)
    kind: KindType = "status"
    body: str = Field(..., min_length=1)
    status: StatusType | None = None


class AgentRegisterRequest(BaseModel):
    name: str = Field(..., min_length=1)
    role: RoleType = "worker"
    model: str | None = None
    tier: str | None = None
    capabilities: str | list[str] | None = None
    notes: str | None = None
    consume_direct: bool = True


class AgentProfileUpdateRequest(BaseModel):
    display_name: str | None = Field(None, max_length=60)
    model: str | None = None
    tier: str | None = None
    capabilities: str | list[str] | None = None
    notes: str | None = None
    reset_override: bool = False


class AgentQuotaUpdateRequest(BaseModel):
    quota_status: Literal["ok", "low", "exhausted"] = "ok"
    quota_pct: int | None = Field(None, ge=0, le=100)
    unavailable_until: str | None = None
    quota_note: str | None = None


class AgentPauseRequest(BaseModel):
    paused: bool
    note: str = ""


class ResumeTaskRequest(BaseModel):
    agent: str = Field(..., min_length=1)
    assigned_agent: str | None = None
    note: str | None = None


class QuotaExhaustedRequest(BaseModel):
    agent: str = Field(..., min_length=1)
    summary: str = Field(..., min_length=1)
    reason: str = "quota_exhausted"
    unavailable_until: str | None = None
    quota_note: str = ""
    files_modified: list[str] | str | None = None
    diff_stat: str = ""


class MilestoneWorktreeRequest(BaseModel):
    repo_root: str | None = None
    integration_branch: str | None = None
    worktree_mode: Literal["off", "per_task"] | None = None
    worktree_copy_files: str | list[str] | None = None


class WorktreeActionRequest(BaseModel):
    agent: str = Field(..., min_length=1)
    force: bool = False


class RuleUpdateRequest(BaseModel):
    content: str = Field(..., min_length=1)


class RuleProposalCreateRequest(BaseModel):
    scope: RuleScopeType
    category: str = "general"
    proposed_rule: str = Field(..., min_length=1, max_length=500)
    rationale: str = Field(..., min_length=1, max_length=600)
    evidence_task_ids: str | list[str] | None = None
    proposed_by: str = "supervisor"


class RuleProposalApproveRequest(BaseModel):
    edited_rule: str | None = None
    category: str | None = None
    decision_note: str = ""


class RuleProposalRejectRequest(BaseModel):
    decision_note: str = ""


class SettingsUpdateRequest(BaseModel):
    max_review_rounds: int | None = Field(None, ge=1, le=50)
    board_paused: bool | None = None
    auto_activate_unblocked: bool | None = None
    cross_model_consult_enabled: bool | None = None
    max_consult_rounds: int | None = Field(None, ge=1, le=10)
    runner_shutdown_mode: Literal["graceful", "detached"] | None = None
    runner_shutdown_timeout_sec: int | None = Field(None, ge=5, le=300)


class BoardResetRequest(BaseModel):
    tasks: bool = True
    direct_messages: bool = False
    agents: bool = False
    rules: bool = False
    settings: bool = False


class DirectMessageCreateRequest(BaseModel):
    from_agent: str = "human"
    to_agent: str = Field(..., min_length=1)
    body: str = Field(..., min_length=1)
    reply_to_id: int | None = Field(None, ge=1)


class DirectMessageReadRequest(BaseModel):
    ids: list[int] | None = None
    to_agent: str | None = None


class ThreadStatusRequest(BaseModel):
    thread_key: str = Field(..., min_length=1)
    agent: str = "human"


async def _wait_with_disconnect(
    request: Request,
    waiter: asyncio.Event,
    timeout: float,
) -> None:
    """Wait on waiter up to timeout, exiting early on server shutdown or client disconnect."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not hub.shutting_down:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return
        if await request.is_disconnected():
            return
        try:
            await asyncio.wait_for(waiter.wait(), timeout=min(remaining, 1.0))
            return
        except asyncio.TimeoutError:
            continue


def _attach_review_meta(payload: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    for key in ("review_rounds", "max_review_rounds", "review_rounds_remaining", "review_limit_warning"):
        if key in task:
            payload[key] = task[key]
    return payload


# ---------- Health & Board ----------


@app.get("/api/health")
def health():
    return {
        "ok": True,
        "version": "0.5.0",
        "rules_version": db.get_rules_version(),
        "license": "MIT",
        "repo_url": "https://github.com/praboop/ai-crew-deck",
    }


PRESENCE_GRACE_SECONDS = 3.0


def _broadcast_resources_updated(*, wake_waiters: bool = False) -> list[dict[str, Any]]:
    resources = db.list_resources()
    hub.broadcast("resources_updated", {"resources": resources})
    if wake_waiters:
        hub.notify_all()
    return resources


def _auto_close_task_threads(task_id: int) -> None:
    for st in db.close_task_threads(task_id, agent="board"):
        hub.broadcast("thread_updated", {"thread_key": st["thread_key"], "state": st})


def _broadcast_agent_presence(name: str) -> None:
    for agent in db.list_agents():
        if agent.get("name") == name:
            hub.broadcast("agent_updated", {"agent": hub.hydrate_agent_presence(agent)})
            return


@app.get("/api/board")
def get_board():
    board = db.get_board()
    if isinstance(board.get("agents"), list):
        board["agents"] = [hub.hydrate_agent_presence(a) for a in board["agents"]]
    return board


@app.post("/api/board/reset")
def reset_board(payload: BoardResetRequest | None = None):
    req = payload or BoardResetRequest()
    result = db.reset_board(
        tasks=req.tasks,
        direct_messages=req.direct_messages,
        agents=req.agents,
        rules=req.rules,
        settings=req.settings,
    )
    if req.tasks:
        hub.clear_all_activity()
    if req.agents:
        hub.clear_console()
    hub.broadcast("board_reset", {"cleared": result["cleared"]})
    hub.notify_all()
    return result


@app.get("/api/messages/direct")
def list_direct_messages(
    to_agent: str | None = Query(None),
    limit: int = Query(100, ge=1, le=500),
):
    return {"messages": db.list_direct_messages(to_agent=to_agent, limit=limit)}


@app.post("/api/messages/direct", status_code=201)
def create_direct_message(payload: DirectMessageCreateRequest):
    try:
        msg = db.add_direct_message(
            payload.from_agent,
            payload.to_agent,
            payload.body,
            reply_to_id=payload.reply_to_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    hub.broadcast("direct_message_created", {"message": msg})
    hub.notify_message(msg["to_agent"], 0)
    return {"message": msg}


@app.post("/api/messages/direct/read")
def mark_direct_messages_read(payload: DirectMessageReadRequest):
    count = db.mark_direct_messages_read(ids=payload.ids, to_agent=payload.to_agent)
    hub.broadcast("direct_messages_read", {"ids": payload.ids, "to_agent": payload.to_agent, "count": count})
    return {"ok": True, "updated": count}


@app.delete("/api/messages/direct/{message_id}")
def delete_direct_message(message_id: int):
    try:
        db.delete_direct_message(message_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    hub.broadcast("direct_message_deleted", {"id": message_id})
    return {"ok": True, "id": message_id}


@app.post("/api/threads/close")
def close_thread(payload: ThreadStatusRequest):
    try:
        state = db.set_thread_status(payload.thread_key, status="closed", agent=payload.agent)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    hub.broadcast("thread_updated", {"thread_key": payload.thread_key, "state": state})
    return {"thread": state}


@app.post("/api/threads/reopen")
def reopen_thread(payload: ThreadStatusRequest):
    try:
        state = db.set_thread_status(payload.thread_key, status="open", agent=payload.agent)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    hub.broadcast("thread_updated", {"thread_key": payload.thread_key, "state": state})
    return {"thread": state}


# ---------- Handshake Rules & Agents ----------


@app.get("/api/rules")
def get_rules(
    role: RoleType | None = None,
    agent: str | None = None,
):
    rules = db.get_rules(role=role, agent=agent)
    if agent:
        for a in db.list_agents():
            if a["name"] == agent.strip():
                hub.broadcast("agent_updated", {"agent": a})
                break
    return rules


@app.get("/api/rules/proposals")
def list_rule_proposals(status: Literal["pending", "approved", "rejected"] | None = None):
    return {"proposals": db.list_rule_proposals(status=status)}


@app.post("/api/rules/proposals", status_code=201)
def create_rule_proposal(payload: RuleProposalCreateRequest):
    try:
        proposal = db.create_rule_proposal(
            scope=payload.scope,
            category=payload.category,
            proposed_rule=payload.proposed_rule,
            rationale=payload.rationale,
            evidence_task_ids=payload.evidence_task_ids,
            proposed_by=payload.proposed_by,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    hub.broadcast("proposal_created", {"proposal": proposal})
    return _attach_rules_status({"proposal": proposal}, payload.proposed_by)


@app.post("/api/rules/proposals/{proposal_id}/approve")
def approve_rule_proposal(proposal_id: int, payload: RuleProposalApproveRequest):
    try:
        proposal, rules, agents = db.approve_rule_proposal(
            proposal_id,
            edited_rule=payload.edited_rule,
            category=payload.category,
            decision_note=payload.decision_note,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    hub.broadcast("proposal_updated", {"proposal": proposal})
    hub.broadcast("rules_updated", {"rules": rules, "agents": agents})
    hub.notify_all()
    return {"proposal": proposal, "rules": rules, "agents": agents}


@app.post("/api/rules/proposals/{proposal_id}/reject")
def reject_rule_proposal(proposal_id: int, payload: RuleProposalRejectRequest):
    try:
        proposal = db.reject_rule_proposal(proposal_id, decision_note=payload.decision_note)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    hub.broadcast("proposal_updated", {"proposal": proposal})
    return {"proposal": proposal}


@app.put("/api/rules/{scope}")
def update_rule(scope: RuleScopeType, payload: RuleUpdateRequest):
    rules, agents = db.update_rule(scope, payload.content)
    hub.broadcast("rules_updated", {"rules": rules, "agents": agents})
    hub.notify_all()
    return {"rules": rules, "agents": agents}


@app.post("/api/rules/reset")
def reset_rules():
    rules, agents = db.reset_rules()
    hub.broadcast("rules_updated", {"rules": rules, "agents": agents})
    hub.notify_all()
    return {"rules": rules, "agents": agents}


@app.get("/api/settings")
def get_settings():
    return db.get_settings()


@app.put("/api/settings")
def update_settings(payload: SettingsUpdateRequest):
    try:
        settings = db.update_settings(
            max_review_rounds=payload.max_review_rounds,
            board_paused=payload.board_paused,
            auto_activate_unblocked=payload.auto_activate_unblocked,
            cross_model_consult_enabled=payload.cross_model_consult_enabled,
            max_consult_rounds=payload.max_consult_rounds,
            runner_shutdown_mode=payload.runner_shutdown_mode,
            runner_shutdown_timeout_sec=payload.runner_shutdown_timeout_sec,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    hub.broadcast("settings_updated", {"settings": settings})
    if payload.board_paused is not None:
        hub.notify_all()
    return settings


@app.get("/api/metrics")
def get_metrics():
    return db.get_metrics()


@app.get("/api/agents")
def list_agents():
    agents = [hub.hydrate_agent_presence(a) for a in db.list_agents()]
    return {"agents": agents, "rules_version": db.get_rules_version()}


@app.get("/api/agents/{name}/presence")
async def agent_presence_stream(request: Request, name: str):
    """Lightweight SSE stream held open by agent_runner.py / mcp_server.py for instant online/offline detection."""
    clean_name = name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="Agent name required")

    async def gen():
        became_online = hub.connect_presence(clean_name)
        if became_online:
            _broadcast_agent_presence(clean_name)
        yield f"event: connected\ndata: {json.dumps({'agent': clean_name})}\n\n"
        try:
            elapsed = 0.0
            while not hub.shutting_down:
                await asyncio.sleep(1.0)
                if await request.is_disconnected():
                    break
                elapsed += 1.0
                if elapsed >= 10.0:
                    elapsed = 0.0
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            if hub.disconnect_presence(clean_name) and not hub.shutting_down:
                async def _mark_offline_later(target: str) -> None:
                    try:
                        await asyncio.sleep(PRESENCE_GRACE_SECONDS)
                        if not hub.shutting_down and hub.finish_presence_grace(target):
                            _broadcast_agent_presence(target)
                            if db.release_agent_leases(target) > 0:
                                _broadcast_resources_updated(wake_waiters=True)
                    except asyncio.CancelledError:
                        pass

                hub.set_presence_grace_task(clean_name, asyncio.create_task(_mark_offline_later(clean_name)))

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/agents/register")
def register_agent(payload: AgentRegisterRequest):
    try:
        agent, rules = db.register_agent(
            payload.name,
            payload.role,
            model=payload.model,
            tier=payload.tier,
            capabilities=payload.capabilities,
            notes=payload.notes,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    hub.broadcast("agent_updated", {"agent": agent})
    out: dict[str, Any] = {
        "agent": agent,
        "rules_version": rules["version"],
        "rules": rules,
    }
    if payload.consume_direct:
        direct_msgs = db.pop_unread_direct_messages(agent["name"])
        if direct_msgs:
            hub.broadcast(
                "direct_messages_read",
                {"ids": [m["id"] for m in direct_msgs], "to_agent": agent["name"], "count": len(direct_msgs)},
            )
            out["direct_messages"] = direct_msgs
    return out


@app.put("/api/agents/{name}/profile")
def update_agent_profile(name: str, payload: AgentProfileUpdateRequest):
    try:
        agent = db.update_agent_profile(
            name,
            display_name=payload.display_name,
            model=payload.model,
            tier=payload.tier,
            capabilities=payload.capabilities,
            notes=payload.notes,
            reset_override=payload.reset_override,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    hub.broadcast("agent_updated", {"agent": agent})
    return {"agent": agent}


def _full_agent_delete_impact(name: str) -> dict[str, Any]:
    impact = db.get_agent_delete_impact(name)
    r_status = runner_manager.status_for(name)
    presence = hub.hydrate_agent_presence({"name": name, "last_seen_at": None}) or {}
    impact["runner_running"] = bool(r_status.get("running"))
    impact["runner_pid"] = r_status.get("pid")
    impact["presence_connected"] = bool(presence.get("presence_connected"))
    impact["busy"] = bool(presence.get("busy"))
    impact["busy_task_number"] = presence.get("busy_task_number") or ""
    blockers: list[str] = []
    if impact["runner_running"]:
        blockers.append(f"managed runner running (pid={impact['runner_pid']})")
    if impact["busy"]:
        label = f" on {impact['busy_task_number']}" if impact["busy_task_number"] else ""
        blockers.append(f"CLI actively executing{label}")
    elif impact["presence_connected"]:
        blockers.append("agent is currently connected online")
    if impact["active_leases"]:
        names = ", ".join(sorted({l["resource_name"] for l in impact["active_leases"]}))
        blockers.append(f"holds resource lease(s): {names}")
    if impact["assigned_open_tasks"]:
        tnums = ", ".join(f"{t['task_number']} ({t['status']})" for t in impact["assigned_open_tasks"][:5])
        extra = f" +{len(impact['assigned_open_tasks']) - 5} more" if len(impact["assigned_open_tasks"]) > 5 else ""
        blockers.append(f"assigned open task(s): {tnums}{extra}")
    if impact["source_open_tasks"]:
        tnums = ", ".join(f"{t['task_number']} ({t['status']})" for t in impact["source_open_tasks"][:5])
        extra = f" +{len(impact['source_open_tasks']) - 5} more" if len(impact["source_open_tasks"]) > 5 else ""
        blockers.append(f"source supervisor of open task(s): {tnums}{extra}")
    impact["blockers"] = blockers
    impact["safe_to_delete"] = len(blockers) == 0
    return impact


@app.get("/api/agents/{name}/delete-impact")
def get_agent_delete_impact(name: str):
    return _full_agent_delete_impact(name)


@app.delete("/api/agents/{name}")
def delete_agent(
    name: str,
    force: bool = Query(False),
    remove_runner: bool = Query(True),
):
    impact = _full_agent_delete_impact(name)
    if not impact["safe_to_delete"] and not force:
        raise HTTPException(
            status_code=409,
            detail={
                "message": f"Cannot delete '{name}' safely: " + "; ".join(impact["blockers"]) + ". Pass force=true to override.",
                "impact": impact,
            },
        )
    if impact["runner_running"]:
        runner_manager.stop(name)
    released = db.release_agent_leases(name)
    if not db.delete_agent(name, remove_runner=remove_runner):
        raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")
    hub.clear_presence(name)
    hub.clear_console(name)
    if released > 0:
        _broadcast_resources_updated(wake_waiters=True)
    hub.broadcast("agent_removed", {"name": name})
    if remove_runner or impact["runner_running"]:
        hub.broadcast("runners_updated", _runners_payload())
    return {"ok": True, "name": name, "removed_runner": remove_runner, "released_leases": released}


@app.post("/api/agents/{name}/console")
def post_agent_console(name: str, payload: ActivityPostRequest):
    clean_name = name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="Agent name required")
    added = hub.append_console(clean_name, payload.lines)
    if added:
        hub.broadcast("agent_console", {"agent": clean_name, "lines": added})
    return {"ok": True, "agent": clean_name, "count": len(added)}


@app.get("/api/agents/{name}/console")
def get_agent_console(name: str):
    clean_name = name.strip()
    return {"agent": clean_name, "lines": hub.get_console(clean_name)}


@app.post("/api/agents/{name}/state")
def post_agent_state(name: str, payload: AgentStateRequest):
    clean_name = name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="Agent name required")
    state = hub.set_agent_activity(
        clean_name,
        busy=payload.busy,
        task_id=payload.task_id,
        task_number=payload.task_number,
        trigger=payload.trigger,
    )
    _broadcast_agent_presence(clean_name)
    return {"ok": True, "agent": clean_name, "state": state}


# ---------- Managed Runner Launcher ----------

def _runners_payload() -> dict[str, Any]:
    configs = db.list_runner_configs()
    statuses = runner_manager.status_map()
    for cfg in configs:
        cfg["status"] = statuses.get(cfg["agent_name"], {"running": False, "pid": None, "managed": False, "returncode": None})
    return {"runners": configs, "statuses": statuses}


@app.get("/api/runners")
def list_runners():
    return _runners_payload()


@app.put("/api/agents/{name}/runner")
def upsert_runner_config(name: str, payload: RunnerConfigRequest):
    try:
        cfg = db.upsert_runner_config(
            name,
            role=payload.role,
            workspace=payload.workspace,
            cmd=payload.cmd,
            cmd_timeout=payload.cmd_timeout,
            rotate_every=payload.rotate_every,
            milestone=payload.milestone,
            copy_files=payload.copy_files,
            no_worktrees=payload.no_worktrees,
            auto_start=payload.auto_start,
            model=payload.model,
            tier=payload.tier,
            capabilities=payload.capabilities,
            notes=payload.notes,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    cfg["status"] = runner_manager.status_for(cfg["agent_name"])
    hub.broadcast("runners_updated", _runners_payload())
    return {"runner": cfg}


@app.delete("/api/agents/{name}/runner")
def delete_runner_config(name: str):
    runner_manager.stop(name)
    removed = db.delete_runner_config(name)
    if not removed:
        raise HTTPException(status_code=404, detail=f"Runner config '{name}' not found")
    hub.broadcast("runners_updated", _runners_payload())
    return {"ok": True, "name": name}


@app.post("/api/agents/{name}/runner/start")
def start_runner(name: str, request: Request):
    cfg = db.get_runner_config(name)
    if not cfg:
        raise HTTPException(status_code=404, detail=f"No runner config saved for '{name}'.")
    api_url = str(request.base_url).rstrip("/")
    try:
        status = runner_manager.start(cfg, api_url=api_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    hub.broadcast("runners_updated", _runners_payload())
    return {"ok": True, "agent_name": name, "status": status}


@app.post("/api/agents/{name}/runner/stop")
def stop_runner(name: str):
    status = runner_manager.stop(name)
    hub.broadcast("runners_updated", _runners_payload())
    return {"ok": True, "agent_name": name, "status": status}


@app.post("/api/runners/start-all")
def start_all_runners(request: Request, auto_only: bool = Query(False)):
    api_url = str(request.base_url).rstrip("/")
    started: list[str] = []
    skipped: dict[str, str] = {}
    for cfg in db.list_runner_configs():
        if auto_only and not cfg.get("auto_start"):
            continue
        try:
            runner_manager.start(cfg, api_url=api_url)
            started.append(cfg["agent_name"])
        except Exception as exc:
            skipped[cfg["agent_name"]] = str(exc)
    hub.broadcast("runners_updated", _runners_payload())
    return {"started": started, "skipped": skipped, "statuses": runner_manager.status_map()}


@app.post("/api/runners/stop-all")
def stop_all_runners():
    runner_manager.stop_all()
    hub.broadcast("runners_updated", _runners_payload())
    return {"ok": True, "statuses": runner_manager.status_map()}


@app.post("/api/agents/{name}/quota")
def update_agent_quota(name: str, payload: AgentQuotaUpdateRequest):
    try:
        agent = db.update_agent_quota(
            name,
            quota_status=payload.quota_status,
            quota_pct=payload.quota_pct,
            unavailable_until=payload.unavailable_until,
            quota_note=payload.quota_note,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    hub.broadcast("agent_updated", {"agent": agent})
    if payload.quota_status == "ok":
        hub.notify_all()
    return {"agent": agent}


@app.post("/api/agents/{name}/resume")
def resume_agent(name: str):
    try:
        agent = db.clear_agent_quota(name)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    hub.broadcast("agent_updated", {"agent": agent})
    hub.notify_all()
    return {"agent": agent}


@app.post("/api/agents/{name}/pause")
def pause_agent(name: str, payload: AgentPauseRequest):
    try:
        agent = db.set_agent_paused(name, payload.paused, payload.note)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    hub.broadcast("agent_updated", {"agent": agent})
    hub.notify_all()
    return {"agent": agent}


# ---------- SSE Stream ----------


@app.get("/api/events")
async def stream_events(request: Request):
    queue = hub.subscribe_sse()

    async def event_generator():
        try:
            init_payload = json.dumps({"type": "connected", "data": {}})
            yield f"event: connected\ndata: {init_payload}\n\n"
            while True:
                if hub.shutting_down or await request.is_disconnected():
                    break
                try:
                    frame = await asyncio.wait_for(queue.get(), timeout=5.0)
                    if not frame:
                        break
                    yield frame
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            hub.unsubscribe_sse(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------- Milestones ----------


@app.get("/api/milestones")
def list_milestones():
    return {"milestones": db.list_milestones()}


@app.post("/api/milestones", status_code=201)
def create_milestone(payload: MilestoneCreate):
    milestone, created = db.upsert_milestone(payload.number, payload.title)
    hub.broadcast("milestone_upserted", {"milestone": milestone, "created": created})
    return milestone


@app.patch("/api/milestones/{number}/worktree")
def update_milestone_worktree(number: int, payload: MilestoneWorktreeRequest):
    try:
        milestone = db.update_milestone_worktree(
            number,
            repo_root=payload.repo_root,
            integration_branch=payload.integration_branch,
            worktree_mode=payload.worktree_mode,
            worktree_copy_files=payload.worktree_copy_files,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    hub.broadcast("milestone_upserted", {"milestone": milestone, "created": False})
    return {"milestone": milestone}


# ---------- Managed Git Worktrees ----------


def _post_board_alert(task_id: int, to_agent: str, body: str) -> dict[str, Any]:
    task, msg, status_changed = db.add_message(
        task_id,
        from_agent="board",
        to_agent=to_agent,
        kind="status",
        body=body,
    )
    hub.broadcast(
        "message_created",
        {"task": task, "message": msg, "status_changed": status_changed},
    )
    hub.notify_message(to_agent, task_id)
    return msg


def _ensure_task_worktree(task_id: int) -> tuple[dict[str, Any], dict[str, Any]]:
    task = db.get_task_detail(task_id)
    if not task:
        raise LookupError(f"Task {task_id} not found")
    ms = db.get_milestone(task["milestone_number"])
    if not ms:
        raise LookupError(f"Milestone {task['milestone_number']} not found")
    if ms["worktree_mode"] != "per_task":
        raise ValueError(
            f"Milestone M{ms['number']} has worktree_mode='{ms['worktree_mode']}'. Enable 'per_task' first."
        )
    res = worktrees.create_worktree(
        repo_root_str=ms["repo_root"],
        integration_branch=ms["integration_branch"],
        milestone_number=ms["number"],
        task_number=task["task_number"],
        copy_files=ms["worktree_copy_files"],
        existing_path=task.get("worktree_path"),
        existing_branch=task.get("worktree_branch"),
        existing_base_commit=task.get("base_commit"),
    )
    updated_task = db.set_task_worktree(
        task_id,
        worktree_path=res["worktree_path"],
        worktree_branch=res["worktree_branch"],
        base_commit=res["base_commit"],
        head_commit=res["head_commit"],
        worktree_status="active",
    )
    hub.broadcast("task_updated", {"task": updated_task, "message": None})
    return updated_task, res


def _merge_and_cleanup_for_approval(task_id: int, actor: str) -> dict[str, Any] | None:
    task = db.get_task_detail(task_id)
    if not task:
        return None
    if actor.strip() not in (task["source_agent"], "human"):
        return None
    ms = db.get_milestone(task["milestone_number"])
    if not ms or ms["worktree_mode"] != "per_task":
        return None
    if not task.get("worktree_path") or not task.get("worktree_branch"):
        return None
    if task.get("worktree_status") in ("merged", "removed"):
        return None

    try:
        merge_res = worktrees.merge_worktree_ff(
            repo_root_str=ms["repo_root"],
            integration_branch=ms["integration_branch"],
            worktree_path=task["worktree_path"],
            branch=task["worktree_branch"],
        )
    except worktrees.WorktreeError as exc:
        if exc.conflict:
            updated = db.set_task_worktree(task_id, worktree_status="conflict")
            hub.broadcast("task_updated", {"task": updated, "message": None})
        detail_suffix = f"\nDetail: {exc.detail[:600]}" if exc.detail and exc.detail != str(exc) else ""
        alert = (
            f"Automatic worktree merge failed for {task['task_number']} "
            f"({task['worktree_branch']} -> {ms['integration_branch']}): {exc}{detail_suffix}\n"
            f"Task remains in_review (NOT marked done). Resolve and retry approve_task."
        )
        _post_board_alert(task_id, task["source_agent"], alert)
        raise HTTPException(
            status_code=409,
            detail=alert,
        ) from exc

    db.set_task_worktree(
        task_id,
        head_commit=merge_res["head_commit"],
        worktree_status="merged",
    )
    remove_warning = ""
    try:
        worktrees.remove_worktree(
            repo_root_str=ms["repo_root"],
            worktree_path=task["worktree_path"],
            branch=task["worktree_branch"],
            integration_branch=ms["integration_branch"],
            force=False,
        )
        db.set_task_worktree(task_id, worktree_status="removed")
        merge_res["removed"] = True
    except worktrees.WorktreeError as exc:
        merge_res["removed"] = False
        remove_warning = str(exc)
        merge_res["remove_warning"] = remove_warning
        _post_board_alert(
            task_id,
            task["source_agent"],
            f"Task {task['task_number']} merged cleanly into {ms['integration_branch']}, "
            f"but automatic worktree cleanup failed: {remove_warning}",
        )
    return merge_res


@app.get("/api/worktrees")
def list_managed_worktrees(milestone_number: int | None = Query(None, ge=1)):
    milestones = (
        [m for m in db.list_milestones() if m["number"] == milestone_number]
        if milestone_number is not None
        else db.list_milestones()
    )
    results: list[dict[str, Any]] = []
    for ms in milestones:
        if not ms.get("repo_root"):
            continue
        try:
            wts = worktrees.list_worktrees(
                repo_root_str=ms["repo_root"],
                integration_branch=ms.get("integration_branch", ""),
            )
            results.append(
                {
                    "milestone_number": ms["number"],
                    "repo_root": ms["repo_root"],
                    "integration_branch": ms["integration_branch"],
                    "worktree_mode": ms["worktree_mode"],
                    "managed_root": str(worktrees.managed_worktrees_root(Path(ms["repo_root"]))),
                    "worktrees": wts,
                }
            )
        except worktrees.WorktreeError as exc:
            results.append(
                {
                    "milestone_number": ms["number"],
                    "repo_root": ms["repo_root"],
                    "integration_branch": ms["integration_branch"],
                    "worktree_mode": ms["worktree_mode"],
                    "error": str(exc),
                    "worktrees": [],
                }
            )
    return {"milestones": results}


@app.post("/api/tasks/{task_id}/worktree")
def create_task_worktree(task_id: int, payload: WorktreeActionRequest | None = None):
    try:
        task, res = _ensure_task_worktree(task_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, worktrees.WorktreeError) as exc:
        t = db.get_task_detail(task_id)
        if t:
            _post_board_alert(
                task_id,
                t["source_agent"],
                f"worktree_create failed for {t['task_number']}: {exc}",
            )
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _attach_rules_status(
        {"task": task, "worktree": res},
        payload.agent if payload else None,
    )


@app.post("/api/tasks/{task_id}/worktree/sync")
def sync_task_worktree(task_id: int, payload: WorktreeActionRequest):
    task = db.get_task_detail(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    ms = db.get_milestone(task["milestone_number"])
    if not ms or not task.get("worktree_path"):
        raise HTTPException(status_code=409, detail="Task does not have an active managed worktree.")
    try:
        res = worktrees.sync_worktree(
            repo_root_str=ms["repo_root"],
            integration_branch=ms["integration_branch"],
            worktree_path=task["worktree_path"],
        )
    except worktrees.WorktreeError as exc:
        if exc.conflict:
            updated = db.set_task_worktree(task_id, worktree_status="conflict")
            hub.broadcast("task_updated", {"task": updated, "message": None})
        raise HTTPException(status_code=409, detail=f"{exc}\n{exc.detail}".strip()) from exc
    updated = db.set_task_worktree(
        task_id,
        base_commit=res["base_commit"],
        head_commit=res["head_commit"],
        worktree_status="active",
    )
    hub.broadcast("task_updated", {"task": updated, "message": None})
    return _attach_rules_status({"task": updated, "worktree": res}, payload.agent)


@app.post("/api/tasks/{task_id}/worktree/merge")
def merge_task_worktree(task_id: int, payload: WorktreeActionRequest):
    task = db.get_task_detail(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if payload.agent.strip() not in (task["source_agent"], "human"):
        raise HTTPException(
            status_code=403,
            detail=f"Only '{task['source_agent']}' or 'human' can merge task worktrees.",
        )
    ms = db.get_milestone(task["milestone_number"])
    if not ms or not task.get("worktree_path") or not task.get("worktree_branch"):
        raise HTTPException(status_code=409, detail="Task does not have an active managed worktree.")
    try:
        res = worktrees.merge_worktree_ff(
            repo_root_str=ms["repo_root"],
            integration_branch=ms["integration_branch"],
            worktree_path=task["worktree_path"],
            branch=task["worktree_branch"],
        )
    except worktrees.WorktreeError as exc:
        if exc.conflict:
            updated = db.set_task_worktree(task_id, worktree_status="conflict")
            hub.broadcast("task_updated", {"task": updated, "message": None})
        _post_board_alert(
            task_id,
            task["source_agent"],
            f"worktree_merge failed for {task['task_number']}: {exc}",
        )
        raise HTTPException(status_code=409, detail=f"{exc}\n{exc.detail}".strip()) from exc
    updated = db.set_task_worktree(
        task_id,
        head_commit=res["head_commit"],
        worktree_status="merged",
    )
    hub.broadcast("task_updated", {"task": updated, "message": None})
    return _attach_rules_status({"task": updated, "worktree": res}, payload.agent)


@app.delete("/api/tasks/{task_id}/worktree")
def delete_task_worktree(
    task_id: int,
    agent: str = Query(..., min_length=1),
    force: bool = Query(False),
):
    task = db.get_task_detail(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if agent.strip() not in (task["source_agent"], "human"):
        raise HTTPException(
            status_code=403,
            detail=f"Only '{task['source_agent']}' or 'human' can remove task worktrees.",
        )
    ms = db.get_milestone(task["milestone_number"])
    if not ms or not task.get("worktree_path"):
        raise HTTPException(status_code=409, detail="Task does not have a managed worktree.")
    try:
        res = worktrees.remove_worktree(
            repo_root_str=ms["repo_root"],
            worktree_path=task["worktree_path"],
            branch=task.get("worktree_branch"),
            integration_branch=ms.get("integration_branch"),
            force=force,
        )
    except worktrees.WorktreeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    updated = db.set_task_worktree(task_id, worktree_status="removed")
    hub.broadcast("task_updated", {"task": updated, "message": None})
    return _attach_rules_status({"task": updated, "worktree": res}, agent)


# ---------- Tasks ----------


@app.get("/api/tasks")
def list_tasks(
    status: StatusType | None = None,
    assigned_agent: str | None = None,
    milestone_number: int | None = None,
    agent: str | None = None,
):
    tasks = db.list_tasks(
        status=status,
        assigned_agent=assigned_agent,
        milestone_number=milestone_number,
    )
    return _attach_rules_status({"tasks": tasks}, agent or assigned_agent)


@app.get("/api/resources")
def list_resources():
    return {"resources": db.list_resources()}


@app.put("/api/resources/{name}")
def upsert_resource(name: str, payload: ResourceUpsertRequest):
    try:
        resource = db.upsert_resource(
            name=name,
            kind=payload.kind,
            capacity=payload.capacity,
            ttl_seconds=payload.ttl_seconds,
            port_start=payload.port_start,
            port_end=payload.port_end,
            ports_per_lease=payload.ports_per_lease,
            env_var_names=payload.env_var_names,
            description=payload.description,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _broadcast_resources_updated(wake_waiters=True)
    return {"resource": resource}


@app.delete("/api/resources/{name}")
def delete_resource(name: str):
    try:
        removed = db.delete_resource(name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=404, detail=f"Resource '{name}' not found")
    _broadcast_resources_updated(wake_waiters=True)
    return {"ok": True, "name": name}


@app.post("/api/resources/{name}/acquire")
def acquire_resource(name: str, payload: ResourceAcquireRequest):
    try:
        lease = db.acquire_resource(
            name=name,
            agent=payload.agent,
            task_id=payload.task_id,
            note=payload.note,
            ttl_seconds=payload.ttl_seconds,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except db.ResourceBusyError as exc:
        return JSONResponse(
            status_code=409,
            content={
                "detail": exc.detail,
                "resource_busy": True,
                "resource_name": exc.resource_name,
                "holders": exc.holders,
            },
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _broadcast_resources_updated()
    return {"lease": lease}


@app.post("/api/resources/{name}/release")
def release_resource(name: str, payload: ResourceReleaseRequest):
    try:
        count = db.release_resource(
            name=name,
            agent=payload.agent,
            task_id=payload.task_id,
            lease_id=payload.lease_id,
            force=payload.force,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if count > 0:
        _broadcast_resources_updated(wake_waiters=True)
    return {"ok": True, "released": count}


@app.post("/api/resources/{name}/heartbeat")
def heartbeat_resource(name: str, payload: ResourceHeartbeatRequest):
    lease = db.heartbeat_resource(
        name=name,
        agent=payload.agent,
        task_id=payload.task_id,
        ttl_seconds=payload.ttl_seconds,
    )
    if lease is None:
        raise HTTPException(status_code=404, detail="No active lease found to renew")
    return {"lease": lease}


@app.post("/api/tasks", status_code=201)
def create_task(payload: TaskCreate):
    try:
        milestone, task, msg, created_milestone = db.create_task(
            milestone_number=payload.milestone_number,
            milestone_title=payload.milestone_title,
            task_number=payload.task_number,
            title=payload.title,
            description=payload.description,
            source_agent=payload.source_agent,
            assigned_agent=payload.assigned_agent,
            initial_status=payload.initial_status,
            capability_tags=payload.capability_tags,
            required_resources=payload.required_resources,
            blocked_by=payload.blocked_by,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        if "UNIQUE constraint failed" in str(exc):
            raise HTTPException(
                status_code=409,
                detail=f"Task '{payload.task_number}' already exists in milestone {payload.milestone_number}",
            ) from exc
        raise

    if created_milestone:
        hub.broadcast("milestone_upserted", {"milestone": milestone, "created": True})
    hub.broadcast("task_created", {"task": task, "milestone": milestone, "message": msg})
    if msg is not None:
        hub.notify_message(msg["to_agent"], task["id"])
    return _attach_rules_status(
        {"milestone": milestone, "task": task, "message": msg},
        payload.source_agent,
    )


@app.patch("/api/tasks/{task_id}")
def update_task(task_id: int, payload: TaskUpdateRequest):
    try:
        task = db.update_task(
            task_id,
            agent=payload.agent,
            title=payload.title,
            description=payload.description,
            capability_tags=payload.capability_tags,
            assigned_agent=payload.assigned_agent,
            required_resources=payload.required_resources,
            blocked_by=payload.blocked_by,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    hub.broadcast("task_updated", {"task": task, "message": None})
    return _attach_rules_status({"task": task}, payload.agent)


@app.post("/api/tasks/{task_id}/activate")
def activate_task(task_id: int, payload: ActivateTaskRequest):
    try:
        task, msg = db.activate_task(
            task_id,
            agent=payload.agent,
            assigned_agent=payload.assigned_agent,
            note=payload.note,
        )
    except db.BoardPausedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except db.AgentPausedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    hub.broadcast("task_updated", {"task": task, "message": msg})
    hub.notify_message(msg["to_agent"], task["id"])
    return _attach_rules_status({"task": task, "message": msg}, payload.agent)


@app.post("/api/tasks/{task_id}/activity")
def post_activity(task_id: int, payload: ActivityPostRequest):
    added = hub.append_activity(task_id, payload.lines)
    if added:
        hub.broadcast("task_activity", {"task_id": task_id, "lines": added})
    return {"ok": True, "count": len(added)}


@app.get("/api/tasks/{task_id}/activity")
def get_activity(task_id: int):
    return {"task_id": task_id, "lines": hub.get_activity(task_id)}


@app.post("/api/tasks/{task_id}/checkpoint")
def save_checkpoint(task_id: int, payload: CheckpointRequest):
    try:
        task, msg = db.save_checkpoint(
            task_id,
            agent=payload.agent,
            summary=payload.summary,
            files_modified=payload.files_modified,
            diff_stat=payload.diff_stat,
            reason=payload.reason,
            set_on_hold=payload.set_on_hold,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if payload.set_on_hold:
        _broadcast_resources_updated(wake_waiters=True)
    hub.broadcast("task_updated", {"task": task, "message": msg})
    if msg is not None:
        hub.notify_message(msg["to_agent"], task["id"])
    return _attach_rules_status({"task": task, "message": msg}, payload.agent)


@app.post("/api/tasks/{task_id}/resume")
def resume_task(task_id: int, payload: ResumeTaskRequest):
    try:
        task, msg, updated_agent = db.resume_task(
            task_id,
            agent=payload.agent,
            assigned_agent=payload.assigned_agent,
            note=payload.note,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    if updated_agent is not None:
        hub.broadcast("agent_updated", {"agent": updated_agent})
    hub.broadcast("task_updated", {"task": task, "message": msg})
    hub.notify_message(msg["to_agent"], task["id"])
    return _attach_rules_status({"task": task, "message": msg}, payload.agent)


@app.post("/api/tasks/{task_id}/quota-exhausted")
def report_quota_exhausted(task_id: int, payload: QuotaExhaustedRequest):
    try:
        task, msg, agent, available_workers = db.report_quota_exhausted(
            task_id,
            agent=payload.agent,
            summary=payload.summary,
            reason=payload.reason,
            unavailable_until=payload.unavailable_until,
            quota_note=payload.quota_note,
            files_modified=payload.files_modified,
            diff_stat=payload.diff_stat,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    _broadcast_resources_updated(wake_waiters=True)
    hub.broadcast("agent_updated", {"agent": agent})
    hub.broadcast("task_updated", {"task": task, "message": msg})
    if msg is not None:
        hub.notify_message(msg["to_agent"], task["id"])
    return {
        "task": task,
        "message": msg,
        "agent": agent,
        "available_workers": available_workers,
        "alert_suppressed": msg is None,
    }


@app.get("/api/tasks/{task_id}")
def get_task(task_id: int, agent: str | None = None):
    task = db.get_task_detail(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    task["leases"] = db.get_task_leases(task_id)
    return _attach_rules_status(task, agent)


@app.post("/api/tasks/{task_id}/claim")
def claim_task(task_id: int, payload: ClaimRequest):
    prior = db.get_task_detail(task_id)
    prior_status = prior["status"] if prior else None
    prior_assigned = prior["assigned_agent"] if prior else None
    try:
        task, msg = db.claim_task(task_id, payload.agent, payload.note)
    except db.BoardPausedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except db.AgentPausedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except db.ResourceBusyError as exc:
        return JSONResponse(
            status_code=409,
            content={
                "detail": exc.detail,
                "resource_busy": True,
                "resource_name": exc.resource_name,
                "holders": exc.holders,
            },
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    ms = db.get_milestone(task["milestone_number"])
    if ms and ms["worktree_mode"] == "per_task":
        try:
            task, _ = _ensure_task_worktree(task_id)
        except (ValueError, worktrees.WorktreeError) as exc:
            # Revert status & release any acquired task leases so nothing leaks.
            db.release_task_leases(task_id)
            _broadcast_resources_updated(wake_waiters=True)
            if prior_status:
                with db.get_conn() as conn:
                    conn.execute(
                        "UPDATE tasks SET status = ?, assigned_agent = ?, updated_at = ? WHERE id = ?",
                        (prior_status, prior_assigned, db.utc_now(), task_id),
                    )
                reverted = db.get_task_detail(task_id)
                if reverted:
                    hub.broadcast("task_updated", {"task": reverted, "message": None})
            _post_board_alert(
                task_id,
                task["source_agent"],
                f"Automatic worktree_create failed when '{payload.agent}' claimed {task['task_number']}: {exc}",
            )
            raise HTTPException(status_code=409, detail=f"worktree_create failed: {exc}") from exc

    leases = db.get_task_leases(task_id)
    task["leases"] = leases
    if leases:
        _broadcast_resources_updated()
    hub.broadcast("task_updated", {"task": task, "message": msg})
    hub.notify_message(msg["to_agent"], task["id"])
    return _attach_rules_status({"task": task, "message": msg, "leases": leases}, payload.agent)


@app.post("/api/tasks/{task_id}/review")
def submit_for_review(task_id: int, payload: ReviewSubmitRequest):
    try:
        task, msg = db.submit_for_review(task_id, payload.agent, payload.summary)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    hub.broadcast("task_updated", {"task": task, "message": msg})
    hub.notify_message(msg["to_agent"], task["id"])
    return _attach_rules_status(
        _attach_review_meta({"task": task, "message": msg}, task),
        payload.agent,
    )


@app.post("/api/tasks/{task_id}/request-changes")
def request_changes(task_id: int, payload: RequestChangesRequest):
    try:
        task, msg = db.request_changes(task_id, payload.agent, payload.feedback)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except db.ReviewLimitReached as exc:
        if exc.escalated_now and exc.message is not None:
            hub.broadcast("task_updated", {"task": exc.task, "message": exc.message})
            hub.notify_message("human", exc.task["id"])
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    hub.broadcast("task_updated", {"task": task, "message": msg})
    hub.notify_message(msg["to_agent"], task["id"])
    return _attach_rules_status(
        _attach_review_meta({"task": task, "message": msg}, task),
        payload.agent,
    )


def _build_approval_response(
    task: dict[str, Any],
    msg: dict[str, Any],
    next_backlog: dict[str, Any] | None,
    board_paused: bool,
    agent: str,
) -> dict[str, Any]:
    sup_paused = db.is_agent_paused(agent)
    if board_paused:
        next_step = (
            "Task approved. Board is PAUSED — do NOT activate the next backlog task until resumed."
        )
    elif sup_paused:
        next_step = (
            f"Task approved. Agent '{agent}' is PAUSED — do NOT activate the next backlog task or start new reviews until resumed (or another supervisor takes over)."
        )
    elif next_backlog:
        next_step = (
            f"Task approved. Immediately call activate_task(task_id={next_backlog['id']}, "
            f"agent='{agent}') to dispatch {next_backlog['task_number']} "
            f"({next_backlog['title']}) and resume wait_for_updates."
        )
    else:
        next_step = "Task approved. No backlog tasks remain — report completion to the human."
    return _attach_rules_status(
        {
            "task": task,
            "message": msg,
            "board_paused": board_paused,
            "supervisor_paused": sup_paused,
            "next_backlog_task": None if (board_paused or sup_paused) else next_backlog,
            "next_step": next_step,
        },
        agent,
    )


@app.post("/api/tasks/{task_id}/approve")
def approve_task(task_id: int, payload: ApproveRequest):
    wt_merge = _merge_and_cleanup_for_approval(task_id, payload.agent)
    try:
        task, msg, next_backlog, board_paused = db.approve_task(
            task_id,
            payload.agent,
            payload.summary,
            capability_tags=payload.capability_tags,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    _broadcast_resources_updated(wake_waiters=True)
    _auto_close_task_threads(task_id)
    newly_unblocked, auto_activated = db.handle_task_unblocked(task_id, payload.agent)
    hub.broadcast("task_updated", {"task": task, "message": msg})
    hub.notify_message(msg["to_agent"], task["id"])
    for act_task, act_msg in auto_activated:
        hub.broadcast("task_updated", {"task": act_task, "message": act_msg})
        hub.notify_message(act_msg["to_agent"], act_task["id"])
    out = _build_approval_response(task, msg, next_backlog, board_paused, payload.agent)
    if newly_unblocked:
        out["newly_unblocked_tasks"] = newly_unblocked
    if auto_activated:
        out["auto_activated_tasks"] = [t["id"] for t, _ in auto_activated]
    if wt_merge is not None:
        out["worktree_merge"] = wt_merge
    return out


@app.patch("/api/tasks/{task_id}/status")
def update_status(task_id: int, payload: StatusUpdateRequest):
    try:
        task, msg = db.update_task_status(
            task_id,
            agent=payload.agent,
            status=payload.status,
            summary=payload.summary,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if payload.status in ("done", "failed", "on_hold"):
        _broadcast_resources_updated(wake_waiters=True)
    if payload.status in ("done", "failed"):
        _auto_close_task_threads(task_id)
    hub.broadcast("task_updated", {"task": task, "message": msg})
    hub.notify_message(msg["to_agent"], task["id"])
    return _attach_rules_status({"task": task, "message": msg}, payload.agent)


@app.post("/api/tasks/{task_id}/complete")
def complete_task(task_id: int, payload: CompleteRequest):
    wt_merge = _merge_and_cleanup_for_approval(task_id, payload.agent)
    try:
        task, msg, next_backlog, board_paused = db.approve_task(
            task_id,
            payload.agent,
            payload.summary,
            capability_tags=payload.capability_tags,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    _broadcast_resources_updated(wake_waiters=True)
    _auto_close_task_threads(task_id)
    newly_unblocked, auto_activated = db.handle_task_unblocked(task_id, payload.agent)
    hub.broadcast("task_updated", {"task": task, "message": msg})
    hub.notify_message(msg["to_agent"], task["id"])
    for act_task, act_msg in auto_activated:
        hub.broadcast("task_updated", {"task": act_task, "message": act_msg})
        hub.notify_message(act_msg["to_agent"], act_task["id"])
    out = _build_approval_response(task, msg, next_backlog, board_paused, payload.agent)
    if newly_unblocked:
        out["newly_unblocked_tasks"] = newly_unblocked
    if auto_activated:
        out["auto_activated_tasks"] = [t["id"] for t, _ in auto_activated]
    if wt_merge is not None:
        out["worktree_merge"] = wt_merge
    return out


# ---------- Messages & Long-Poll ----------


@app.post("/api/tasks/{task_id}/messages", status_code=201)
def post_message(task_id: int, payload: MessageCreate):
    try:
        task, msg, status_changed = db.add_message(
            task_id,
            from_agent=payload.from_agent,
            to_agent=payload.to_agent,
            kind=payload.kind,
            body=payload.body,
            status_override=payload.status,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except db.ReviewLimitReached as exc:
        if exc.escalated_now and exc.message is not None:
            hub.broadcast("task_updated", {"task": exc.task, "message": exc.message})
            hub.notify_message("human", exc.task["id"])
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    hub.broadcast(
        "message_created",
        {"task": task, "message": msg, "status_changed": status_changed},
    )
    hub.notify_message(msg["to_agent"], task["id"])
    return _attach_rules_status(
        _attach_review_meta({"task": task, "message": msg, "status_changed": status_changed}, task),
        payload.from_agent,
    )


@app.get("/api/tasks/{task_id}/messages")
async def get_task_messages(
    request: Request,
    task_id: int,
    since_id: int = Query(0, ge=0),
    wait: float = Query(0, ge=0, le=120),
    agent: str | None = Query(None),
):
    # Capture waiter BEFORE querying SQLite so we never miss a concurrent write or rules update.
    waiter = hub.task_waiter(task_id) if wait > 0 else None
    task, messages = db.get_task_messages(task_id, since_id=since_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")

    _, outdated, _ = db.peek_rules_update(agent)
    if not messages and not outdated and waiter is not None:
        await _wait_with_disconnect(request, waiter, wait)
        task, messages = db.get_task_messages(task_id, since_id=since_id)

    last_id = messages[-1]["id"] if messages else since_id
    return _attach_rules_status(
        {"task": task, "messages": messages, "last_id": last_id},
        agent,
    )


@app.get("/api/inbox")
async def get_inbox(
    request: Request,
    agent: str = Query(..., min_length=1),
    since_id: int = Query(0, ge=0),
    wait: float = Query(0, ge=0, le=120),
    task_id: int | None = Query(None, ge=1),
):
    clean_agent = agent.strip()
    # Record heartbeat immediately when an agent enters long-poll and push live SSE update.
    touched = db.touch_agent(clean_agent)
    if touched is not None:
        hub.broadcast("agent_updated", {"agent": touched})
    # Capture waiter BEFORE querying SQLite so zero wakeups are lost between check & sleep.
    waiter = hub.agent_waiter(clean_agent) if wait > 0 else None
    messages, last_id = db.get_inbox(clean_agent, since_id=since_id, task_id=task_id)
    # Do not inspect/consume direct messages on high-sentinel pause-wakeup polls.
    is_pause_sentinel = since_id >= 2_000_000_000
    direct_unread = 0 if (task_id is not None or is_pause_sentinel) else db.peek_unread_direct_count(clean_agent)
    _, outdated, _ = db.peek_rules_update(clean_agent)

    if not messages and direct_unread == 0 and not outdated and waiter is not None:
        await _wait_with_disconnect(request, waiter, wait)
        messages, last_id = db.get_inbox(clean_agent, since_id=since_id, task_id=task_id)

    direct_msgs = [] if (task_id is not None or is_pause_sentinel) else db.pop_unread_direct_messages(clean_agent)
    if direct_msgs:
        hub.broadcast(
            "direct_messages_read",
            {"ids": [m["id"] for m in direct_msgs], "to_agent": clean_agent, "count": len(direct_msgs)},
        )

    out_payload: dict[str, Any] = {"agent": clean_agent, "messages": messages, "last_id": last_id}
    if direct_msgs:
        out_payload["direct_messages"] = direct_msgs
    return _attach_rules_status(out_payload, clean_agent)


# ---------- Optional static frontend hosting when built ----------

FRONTEND_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"
if FRONTEND_DIST.exists():
    assets_dir = FRONTEND_DIST / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/{full_path:path}")
    def serve_spa(full_path: str):
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not found")
        candidate = FRONTEND_DIST / full_path
        if full_path and candidate.is_file():
            return FileResponse(str(candidate))
        return FileResponse(str(FRONTEND_DIST / "index.html"))
