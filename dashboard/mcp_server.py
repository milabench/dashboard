"""MCP server of the dashboard's Slurm integration: ``bujang.mcp_server`` with the dashboard's settings

Started with the dashboard backend (`make back`, dev mode) on http://127.0.0.1:5001/mcp, where it
calls the dashboard in process. Every MCP connection is an agent session; the agent is named by the
X-Agent-Name header, else by the name the client gives (claude-code, ...):

    claude mcp add --transport http milabench http://127.0.0.1:5001/mcp --header "X-Agent-Name: bench-bot"

It also runs on its own, as a client of a dashboard over HTTP:

    milabench-mcp                  # stdio (python -m dashboard.mcp_server)
    milabench-mcp --http           # streamable HTTP on MILABENCH_MCP_HOST:MILABENCH_MCP_PORT

Environment (each one sets the BUJANG_* setting of bujang.mcp_server, unless that one is set)

    MILABENCH_MCP_PORT           port of the HTTP endpoint (5001), 0: not started with the dashboard
    MILABENCH_MCP_HOST           interface it listens on (127.0.0.1): anyone who reaches it can submit jobs
    MILABENCH_DASHBOARD_URL      dashboard to talk to when not in process (http://localhost:5000)
    MILABENCH_DASHBOARD_UI_URL   dashboard UI, for the links given to the agent (MILABENCH_DASHBOARD_URL)
    MILABENCH_AGENT_NAME         name shown in the activity log (agent)
    MILABENCH_MCP_READONLY       1: monitoring only, no submit / cancel / rerun
    MILABENCH_MCP_CLUSTERS       comma separated clusters the agent may submit to (all)
    MILABENCH_MCP_CANCEL_ANY     1: the agent may cancel jobs it did not submit
    MILABENCH_MCP_WAIT_MAX       longest wait_for_job call in seconds (240, under the 300 s client timeout)
"""

import os

# dashboard setting -> (bujang setting, dashboard default)
_SETTINGS = {
    "MILABENCH_DASHBOARD_URL": ("BUJANG_URL", "http://localhost:5000"),
    "MILABENCH_DASHBOARD_UI_URL": ("BUJANG_UI_URL", None),
    "MILABENCH_AGENT_NAME": ("BUJANG_AGENT_NAME", None),
    "MILABENCH_MCP_READONLY": ("BUJANG_MCP_READONLY", None),
    "MILABENCH_MCP_CLUSTERS": ("BUJANG_MCP_CLUSTERS", None),
    "MILABENCH_MCP_CANCEL_ANY": ("BUJANG_MCP_CANCEL_ANY", None),
    "MILABENCH_MCP_WAIT_MAX": ("BUJANG_MCP_WAIT_MAX", None),
    "MILABENCH_MCP_HOST": ("BUJANG_MCP_HOST", None),
    "MILABENCH_MCP_PORT": ("BUJANG_MCP_PORT", "5001"),
}

# bujang.mcp_server reads its settings when imported
for _ours, (_theirs, _default) in _SETTINGS.items():
    _value = os.environ.get(_ours, _default)
    if _value is not None and _theirs not in os.environ:
        os.environ[_theirs] = _value
# name of the MCP server given to the clients
os.environ.setdefault("BUJANG_MCP_NAME", "milabench")

from bujang.mcp_server import configure, main, mcp, serve_in_background  # noqa: E402

__all__ = ["configure", "main", "mcp", "serve_in_background"]


if __name__ == "__main__":
    main()
