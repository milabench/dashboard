dashboard
=========

|pypi| |py_versions| |codecov| |docs| |tests| |style|

.. |pypi| image:: https://img.shields.io/pypi/v/dashboard.svg
    :target: https://pypi.python.org/pypi/dashboard
    :alt: Current PyPi Version

.. |py_versions| image:: https://img.shields.io/pypi/pyversions/dashboard.svg
    :target: https://pypi.python.org/pypi/dashboard
    :alt: Supported Python Versions

.. |codecov| image:: https://codecov.io/gh/milabench/dashboard/branch/master/graph/badge.svg?token=40Cr8V87HI
   :target: https://codecov.io/gh/milabench/dashboard

.. |docs| image:: https://readthedocs.org/projects/dashboard/badge/?version=latest
   :target:  https://dashboard.readthedocs.io/en/latest/?badge=latest

.. |tests| image:: https://github.com/milabench/dashboard/actions/workflows/test.yml/badge.svg?branch=master
   :target: https://github.com/milabench/dashboard/actions/workflows/test.yml

.. |style| image:: https://github.com/milabench/dashboard/actions/workflows/style.yml/badge.svg?branch=master
   :target: https://github.com/milabench/dashboard/actions/workflows/style.yml


.. code-block:: bash

   git clone https://github.com/milabench/dashboard.git
   
   cd dashboard
   conda create -n py312 PYTHON=3.12
   conda activate py312
   pip instal -e .
   make front
   make back

Slurm integration (bujang)
--------------------------

Job submission and monitoring, pipelines, scheduled jobs, secrets and the agent activity log come
from `bujang <https://github.com/milabench/bujang>`_: the Python package (``bujang[flask,mcp]`` in
``requirements.txt``, mounted on the dev blueprint under ``/api/slurm`` in
``dashboard/server/view.py``) and its React views (``@milabench/bujang`` in ``dashboard/ui/package.json``).

Both follow bujang releases: ``requirements.txt`` installs the Python package from PyPI
(``bujang[flask,mcp]>=0.1.1``), and ``package.json`` installs ``@milabench/bujang`` from the tarball
attached to the `v0.1.1 release <https://github.com/milabench/bujang/releases/tag/v0.1.1>`_.
To upgrade, bump the version in both.

To work on both repositories side by side (``bujang`` checked out next to ``dashboard``):

.. code-block:: bash

   uv pip install -e "../bujang[flask,mcp]"
   grep -v '^bujang' requirements.txt | uv pip install -r -
   cd ../bujang/ui && npm install                        # builds @milabench/bujang's dist/
   cd -; cd dashboard/ui && npm install --no-save ../../../bujang/ui

``npm install --no-save`` links the checkout without touching ``package.json``; a plain
``npm install`` goes back to the release tarball. After a change in ``bujang/ui``, run
``npm run build`` there. ``dashboard/ui/vite.config.ts`` dedupes React and the other peers so
the linked package uses the dashboard's copies.

The dashboard keeps its locations (``dashboard/server/paths.py``): job folders mirrored in
``<ROOT>/data`` (also ``.secrets`` / ``secrets.toml``), profiles in
``<ROOT>/milabench/config/clusters/slurm.yaml``, scripts and pipelines in ``<ROOT>/slurm/<cluster>/``,
clusters and their ``remote_folder`` in ``dashboard/data/cluster.yaml``. Secrets settings:
``DASHBOARD_SECRET_CMD``, ``DASHBOARD_BW_COLLECTION`` and ``DASHBOARD_BW_SESSION`` still work (they set
bujang's ``BUJANG_SECRET_CMD`` / ``BUJANG_BW_*`` unless those are set). ``dashboard jobrunner cleanup``
runs ``bujang cleanup --marker runs/scaling.yaml`` on ``<ROOT>/data``.

Features
--------

* Pivot Table
* Slurm integration
   * Job Tracking
   * Job Submit
* Plot Generation
* 
Agents (MCP server)
-------------------

``dashboard/mcp_server.py`` (``bujang.mcp_server`` with the settings below) exposes the Slurm integration to agents (Claude Code, ...) as an MCP
server: submit jobs (from templates and profiles), run pipelines, rerun / cancel, and monitor
queue, status and logs. It is a client of a running dashboard, so what the agent does goes through
the same code as the UI and shows up in it:

* **Slurm > Agent Activity** (``/agent``): one entry per agent session, with the agent's notes
  (plan, findings, questions), every action with the reason it gave and its result, and the
  monitoring calls on demand.
* Jobs submitted by an agent carry an *agent* badge in the Jobs page, its reason on hover.

Every action needs a ``reason``; an agent can only cancel the jobs agents submitted.

It starts with the dashboard backend in dev mode, on ``http://127.0.0.1:5001/mcp``, and calls the
dashboard in process. Every MCP connection is its own agent session, named by the ``X-Agent-Name``
header (else by the name the client gives):

.. code-block:: bash

   pip install -e ".[mcp]"
   make back                                   # dashboard on :5000, MCP on :5001
   claude mcp add --transport http milabench http://127.0.0.1:5001/mcp --header "X-Agent-Name: claude"

It can also run on its own as a client of a dashboard: ``milabench-mcp`` (or
``python -m dashboard.mcp_server``, stdio) or ``--http``.

Settings (environment of the MCP server; each one sets the matching ``BUJANG_*`` setting of
``bujang.mcp_server`` unless that one is set):

==============================  ==========================================================
``MILABENCH_MCP_PORT``          MCP endpoint port (``5001``), ``0``: not started with the dashboard
``MILABENCH_MCP_HOST``          interface (``127.0.0.1``); whoever reaches it can submit jobs
``MILABENCH_DASHBOARD_URL``     dashboard API when standalone (``http://localhost:5000``)
``MILABENCH_DASHBOARD_UI_URL``  dashboard UI for the links given to the agent (API URL)
``MILABENCH_AGENT_NAME``        agent name when no ``X-Agent-Name`` header is given
``MILABENCH_MCP_READONLY``      ``1``: monitoring only
``MILABENCH_MCP_CLUSTERS``      comma separated clusters the agent may submit to (all)
``MILABENCH_MCP_CANCEL_ANY``    ``1``: may also cancel jobs a person submitted
==============================  ==========================================================

The activity log is ``data/.agent/activity.jsonl``, a submitted job's tag ``<job>/meta/agent.json``.
