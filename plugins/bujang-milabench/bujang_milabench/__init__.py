"""bujang plugin for milabench: the benchmark node profiles of the clusters, a job template per milabench task
(install, prepare, run, one benchmark, multi-node, batch size sweep, container), and the views of a
milabench run (its ``.data`` files read as events, an Overview of the rates, GPUs and logs).

It goes on top of bujang-mila (same clusters): ``pip install bujang-milabench``, or ``bujang[milabench]``.
"""

from __future__ import annotations

import os

from bujang.plugin import Plugin, plugin_dir

from .processor import MilabenchProcessor

__all__ = ["MilabenchPlugin", "MilabenchProcessor", "plugin"]

CONFIG_DIR = plugin_dir(__file__, "config")
LAYOUT = os.path.join(CONFIG_DIR, "layouts", "milabench.yaml")


def _has_milabench_data(data: dict) -> bool:
    return any(f.get("processor") == MilabenchProcessor.name for f in (data or {}).get("files") or ())


class MilabenchPlugin(Plugin):
    name = "milabench"
    config_dir = CONFIG_DIR

    def data_processors(self):
        return [MilabenchProcessor]

    def overview_layout(self, job, data):
        # any job with milabench run files (the jobs of the templates are matched by name already,
        # layouts/milabench.yaml): the ones submitted from other scripts too
        if not _has_milabench_data(data):
            return None
        from bujang.server.overview import layout_file

        return layout_file(LAYOUT, data)

    def mcp_instructions(self):
        return (
            "milabench jobs: the `milabench_*` templates are one per task (milabench_install, "
            "milabench_prepare, milabench_run, milabench_single, milabench_multinode, milabench_sweep, "
            "milabench_container); MILABENCH_BASE (on the cluster scratch) is shared by the jobs of a "
            "cluster, so run install and prepare once per base before the runs (the "
            "`milabench_pipeline` pipeline chains them). Clusters without internet on the compute "
            "nodes (rorqual, tamia, trillium, lynx) install and prepare on the login / data mover node. "
            "A run's results are in output/runs/<run name>/<bench>.D<n>.data and output/report.txt; "
            "compare runs with their `rate` events (items/s per benchmark)."
        )


def plugin():
    """Entry point of the `bujang.plugins` group"""
    return MilabenchPlugin()
