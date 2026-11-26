"""Activity log and job tags of the agents (MCP server) on the slurm blueprint"""

import json
import os

import pytest
from flask import Blueprint, Flask, jsonify, request

from dashboard.server.slurm import agent


AGENT = {"X-Agent-Session": "s1", "X-Agent-Name": "claude", "X-Agent-Tool": "submit_job"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "AGENT_DIR", str(tmp_path / ".agent"))
    monkeypatch.setattr(agent, "ACTIVITY_FILE", str(tmp_path / ".agent" / "activity.jsonl"))
    monkeypatch.setattr(agent, "PIPELINE_RUNS", str(tmp_path / ".pipelines"))

    app = Flask(__name__)
    bp = Blueprint("dev", __name__)

    @bp.route("/api/slurm/submit", methods=["POST"])
    def submit():
        return jsonify({"success": True, "job_id": "123", "jr_job_id": "job_a", "message": "Submitted batch job 123"})

    @bp.route("/api/slurm/rerun/<jr_job_id>")
    def rerun(jr_job_id):
        return jsonify({"success": True, "job_id": "456", "jr_job_id": "job_b"})

    @bp.route("/api/slurm/jobs/<jr_job_id>/stdout/<int:start>/<int:end>")
    def stdout(jr_job_id, start, end):
        return jsonify({"data": "x" * 50, "size": 50, "status": "rsynced"})

    @bp.route("/api/slurm/fail", methods=["POST"])
    def fail():
        return jsonify({"error": "nope"}), 500

    agent.agent_routes(app, bp, lambda jr: str(tmp_path / jr), lambda jr: None)
    app.register_blueprint(bp)
    return app.test_client()


def test_person_requests_are_not_logged(client, tmp_path):
    client.post("/api/slurm/submit", json={"script": "echo"})
    assert agent.read_events() == []
    assert not (tmp_path / "job_a" / "meta" / "agent.json").exists()


def test_submit_is_logged_and_tagged(client, tmp_path):
    headers = {**AGENT, "X-Agent-Reason": "baseline%20run%20on%20h100"}
    r = client.post("/api/slurm/submit", json={"cluster": "mila", "script": "echo hi"}, headers=headers)
    assert r.status_code == 200

    [event] = agent.read_events()
    assert event["kind"] == "call" and event["write"] and event["ok"]
    assert event["reason"] == "baseline run on h100"
    assert event["request"]["script"] == "echo hi"
    assert event["result"]["jr_job_id"] == "job_a"

    tag = json.loads((tmp_path / "job_a" / "meta" / "agent.json").read_text())
    assert tag["session"] == "s1" and tag["job_id"] == "123" and tag["reason"] == "baseline run on h100"
    assert agent.read_tag(str(tmp_path / "job_a"))["agent"] == "claude"


def test_logs_are_summarized_not_stored(client):
    client.get("/api/slurm/jobs/job_a/stdout/0/50", headers={**AGENT, "X-Agent-Tool": "job_logs"})
    [event] = agent.read_events()
    assert not event["write"]
    assert event["result"] == {"size": 50, "status": "rsynced", "bytes": 50}


def test_rerun_with_reason_is_a_write(client, tmp_path):
    client.get("/api/slurm/rerun/job_a", headers={**AGENT, "X-Agent-Reason": "flaky"})
    [event] = agent.read_events()
    assert event["write"]
    assert (tmp_path / "job_b" / "meta" / "agent.json").exists()


def test_notes_sessions_and_jobs(client):
    client.post("/api/slurm/agent/note", json={"message": "plan: sweep bs", "level": "plan"}, headers=AGENT)
    client.post("/api/slurm/submit", json={}, headers={**AGENT, "X-Agent-Reason": "sweep"})
    client.post("/api/slurm/fail", json={}, headers={**AGENT, "X-Agent-Reason": "sweep"})
    client.get("/api/slurm/jobs/job_a/stdout/0/50", headers=AGENT)

    writes = client.get("/api/slurm/agent/activity?writes=1").get_json()
    assert [e["kind"] for e in writes] == ["note", "call", "call"]

    [session] = client.get("/api/slurm/agent/sessions").get_json()
    assert session["calls"] == 3 and session["writes"] == 2 and session["errors"] == 1 and session["notes"] == 1
    assert session["jobs"] == [{"jr_job_id": "job_a", "job_id": "123"}]
    assert session["last_note"] == "plan: sweep bs"

    jobs = client.get("/api/slurm/agent/jobs").get_json()
    assert [(j["jr_job_id"], j["job_id"]) for j in jobs] == [("job_a", "123")]

    # the agent routes do not log themselves as calls
    assert all(e["kind"] == "note" or "/agent/" not in e["path"] for e in agent.read_events())


def test_note_requires_message(client):
    assert client.post("/api/slurm/agent/note", json={}, headers=AGENT).status_code == 400


def test_activity_since(client):
    client.post("/api/slurm/agent/note", json={"message": "one"}, headers=AGENT)
    [first] = agent.read_events()
    client.post("/api/slurm/agent/note", json={"message": "two"}, headers=AGENT)
    after = client.get(f"/api/slurm/agent/activity?since={first['ts']}").get_json()
    assert [e["message"] for e in after] == ["two"]
