"""Observability of the agents driving the slurm integration (see dashboard/mcp_server.py)

The MCP server is a client of the dashboard API like the UI. Its requests carry headers that
identify the agent session; every such request is appended to an activity log, and the jobs
it submits are tagged so the UI can show who submitted them and why.

    X-Agent-Session    id of one MCP server process (one agent conversation)
    X-Agent-Name       name of the agent (claude-code, ...)
    X-Agent-Tool       MCP tool that made the request
    X-Agent-Reason     why, required by the tools that change something (percent-encoded)

Files, next to the job folders (the leading dot keeps them out of the job list):

    .agent/activity.jsonl                one event per line: tool calls and notes
    <job>/meta/agent.json                job submitted by an agent: session, name, reason
    .pipelines/<run id>/agent.json       pipeline run started by an agent
"""

from __future__ import annotations

import json
import os
import threading
import time
from urllib.parse import unquote

from filelock import FileLock
from flask import g, jsonify, request

from .constant import JOBRUNNER_LOCAL_CACHE


AGENT_DIR = os.path.join(JOBRUNNER_LOCAL_CACHE, ".agent")
ACTIVITY_FILE = os.path.join(AGENT_DIR, "activity.jsonl")
PIPELINE_RUNS = os.path.join(JOBRUNNER_LOCAL_CACHE, ".pipelines")

# the script of a submission is kept so one can see what the agent ran, within reason
_MAX_FIELD = 64 * 1024
_MAX_MESSAGE = 2000

# requests not logged: the agent routes log themselves, secrets never reach the log
_UNLOGGED_PREFIXES = ("/api/slurm/agent/", "/api/slurm/secrets/")

_lock = threading.Lock()
_counter = 0


def _header(name):
    value = request.headers.get(name)
    return unquote(value) if value else None


def _event_id():
    global _counter
    with _lock:
        _counter = (_counter + 1) % 1000
        return f"{time.time_ns()}-{os.getpid()}-{_counter}"


def append_event(event: dict) -> dict:
    os.makedirs(AGENT_DIR, exist_ok=True)
    event = {"id": _event_id(), "ts": time.time(), **event}
    line = json.dumps(event, default=str) + "\n"
    # gunicorn can run several workers
    with _lock, FileLock(ACTIVITY_FILE + ".lock", timeout=10):
        with open(ACTIVITY_FILE, "a") as fp:
            fp.write(line)
    return event


def read_events(session=None, since=None, limit=500, kinds=None):
    """Most recent `limit` events (oldest first), optionally after the timestamp `since`"""
    if not os.path.exists(ACTIVITY_FILE):
        return []

    events = []
    with open(ACTIVITY_FILE) as fp:
        for line in fp:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if session and event.get("session") != session:
                continue
            if since is not None and event.get("ts", 0) <= since:
                continue
            if kinds and event.get("kind") not in kinds:
                continue
            events.append(event)
    return events[-limit:] if limit else events


def _truncate(value, size=_MAX_FIELD):
    if isinstance(value, str) and len(value) > size:
        return value[:size] + f"\n... [{len(value) - size} more characters]"
    return value


def _request_summary():
    if request.path.startswith(_UNLOGGED_PREFIXES):
        return None
    body = request.get_json(silent=True) if request.method in ("POST", "PUT") else None
    if isinstance(body, dict):
        body = {k: _truncate(v) for k, v in body.items()}
    return body


def _response_summary(response):
    """The ids, state and error of a response; not the logs nor the listings"""
    if not response.is_json:
        return None
    try:
        data = response.get_json(silent=True)
    except Exception:
        return None

    if isinstance(data, list):
        return {"count": len(data)}
    if not isinstance(data, dict):
        return {"value": _truncate(str(data), _MAX_MESSAGE)}

    keep = ("success", "job_id", "jr_job_id", "run_id", "status", "state", "error", "message", "size", "cluster")
    summary = {k: _truncate(data[k], _MAX_MESSAGE) for k in keep if k in data and not isinstance(data[k], (list, dict))}
    if "data" in data and isinstance(data["data"], str):
        summary["bytes"] = len(data["data"])
    return summary


def is_agent_request():
    return bool(request.headers.get("X-Agent-Session"))


def agent_identity():
    return {
        "session": request.headers.get("X-Agent-Session"),
        "agent": _header("X-Agent-Name") or "agent",
        "tool": _header("X-Agent-Tool"),
        "reason": _header("X-Agent-Reason"),
    }


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fp:
        json.dump(data, fp, indent=2)


def read_tag(job_dir):
    """meta/agent.json of a job folder, None when a person submitted it"""
    try:
        with open(os.path.join(job_dir, "meta", "agent.json")) as fp:
            return json.load(fp)
    except (OSError, json.JSONDecodeError):
        return None


def agent_routes(app, bp, job_dir_of, job_slurm_id_of):
    """Log the agent requests of `bp` and add the activity routes

    job_dir_of(jr_job_id)       local folder of a job
    job_slurm_id_of(jr_job_id)  its slurm job id, None for ssh steps
    """

    @bp.before_request
    def _agent_start():
        if is_agent_request():
            g._agent_started = time.time()

    @bp.after_request
    def _agent_log(response):
        if not is_agent_request() or request.path.startswith(_UNLOGGED_PREFIXES):
            return response

        try:
            who = agent_identity()
            result = _response_summary(response)
            event = append_event({
                **who,
                "kind": "call",
                "method": request.method,
                "path": request.full_path.rstrip("?"),
                "request": _request_summary(),
                # reruns are GET requests: an action is what the agent gave a reason for
                "write": request.method != "GET" or bool(who["reason"]),
                "status": response.status_code,
                "ok": response.status_code < 400,
                "result": result,
                "duration_ms": int((time.time() - g.get("_agent_started", time.time())) * 1000),
            })

            if response.status_code < 400 and isinstance(result, dict):
                tag = {**who, "event": event["id"], "ts": event["ts"]}
                if jr_job_id := result.get("jr_job_id"):
                    tag["job_id"] = result.get("job_id")
                    _write_json(os.path.join(job_dir_of(jr_job_id), "meta", "agent.json"), tag)
                if run_id := result.get("run_id"):
                    _write_json(os.path.join(PIPELINE_RUNS, run_id, "agent.json"), tag)
        except Exception as exc:
            # observability must not break the request
            print(f"[agent] failed to log {request.path}: {exc}")

        return response

    @bp.route("/api/slurm/agent/note", methods=["POST"])
    def api_agent_note():
        """What the agent intends to do, found or wants a person to look at"""
        data = request.get_json(silent=True) or {}
        message = (data.get("message") or "").strip()
        if not message:
            return jsonify({"error": "message is required"}), 400

        who = agent_identity()
        event = append_event({
            **who,
            "session": who["session"] or "anonymous",
            "kind": "note",
            "level": data.get("level", "info"),
            "message": _truncate(message, _MAX_FIELD),
            "jobs": data.get("jobs") or [],
        })
        return jsonify({"success": True, "id": event["id"]})

    @bp.route("/api/slurm/agent/activity")
    def api_agent_activity():
        """?session=&since=<ts>&limit=&writes=1 (only the notes and the requests that changed something)"""
        since = request.args.get("since", type=float)
        limit = request.args.get("limit", default=500, type=int)
        events = read_events(request.args.get("session"), since=since, limit=None)
        if request.args.get("writes"):
            events = [e for e in events if e.get("kind") == "note" or e.get("write")]
        return jsonify(events[-limit:])

    @bp.route("/api/slurm/agent/sessions")
    def api_agent_sessions():
        """One entry per agent session, most recently active first"""
        sessions = {}
        for event in read_events(limit=None):
            sid = event.get("session") or "anonymous"
            s = sessions.setdefault(sid, {
                "session": sid,
                "agent": event.get("agent"),
                "started": event.get("ts"),
                "last": event.get("ts"),
                "calls": 0,
                "writes": 0,
                "errors": 0,
                "notes": 0,
                "jobs": [],
                "pipelines": [],
                "last_note": None,
            })
            s["last"] = event.get("ts")
            if event.get("kind") == "note":
                s["notes"] += 1
                s["last_note"] = event.get("message", "")[:300]
                continue

            s["calls"] += 1
            if event.get("write"):
                s["writes"] += 1
            if not event.get("ok", True):
                s["errors"] += 1
            result = event.get("result") or {}
            if event.get("ok") and result.get("jr_job_id"):
                s["jobs"].append({"jr_job_id": result["jr_job_id"], "job_id": result.get("job_id")})
            if event.get("ok") and result.get("run_id"):
                s["pipelines"].append(result["run_id"])

        return jsonify(sorted(sessions.values(), key=lambda s: s["last"] or 0, reverse=True))

    @bp.route("/api/slurm/agent/jobs")
    def api_agent_jobs():
        """Slurm jobs submitted by an agent (any session): what an agent is allowed to cancel"""
        jobs = []
        for event in read_events(kinds={"call"}, limit=None):
            result = event.get("result") or {}
            if not event.get("ok"):
                continue

            if jr_job_id := result.get("jr_job_id"):
                job_id = result.get("job_id") or job_slurm_id_of(jr_job_id)
                jobs.append({"jr_job_id": jr_job_id, "job_id": job_id, "session": event.get("session")})

            if run_id := result.get("run_id"):
                path = os.path.join(PIPELINE_RUNS, run_id, "pipeline.json")
                try:
                    with open(path) as fp:
                        run = json.load(fp)
                except (OSError, json.JSONDecodeError):
                    continue
                for step in _steps(run.get("definition", {})):
                    jobs.append({
                        "jr_job_id": step.get("job_id"),
                        "job_id": step.get("slurm_jobid"),
                        "session": event.get("session"),
                        "run_id": run_id,
                    })

        for job in jobs:
            if job["job_id"] is not None:
                job["job_id"] = str(job["job_id"])
        return jsonify(jobs)


def _steps(node):
    if node.get("type") == "job":
        return [node]
    return [job for child in node.get("jobs", []) for job in _steps(child)]
