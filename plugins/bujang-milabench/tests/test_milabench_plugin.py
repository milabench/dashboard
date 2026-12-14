"""The bujang-milabench plugin (plugins/bujang-milabench of the dashboard repository): its data processor, its
Overview layout, its profiles and templates on top of bujang-mila, its pipelines."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bujang import Bujang, BujangConfig
from bujang.server import overview
from bujang.server.pipeline import JobNode
from bujang.server.service import JSONFile, _JobRunnerScheduler

bujang_milabench = pytest.importorskip("bujang_milabench")
pytest.importorskip("bujang_mila")

from bujang_milabench.processor import MilabenchProcessor, bench_and_device  # noqa: E402

CONFIG = Path(bujang_milabench.CONFIG_DIR)
PIPELINES = sorted(p.stem for p in (CONFIG / "scripts").rglob("pipeline/*.json"))
TEMPLATES = ["milabench_container.sh", "milabench_prepare.sh", "milabench_run.sh", "milabench_sweep.sh"]
# the clusters whose compute nodes have no internet: the prepare step on the data mover, the run offline
OFFLINE = {"lynx", "trillium-gpu", "tamia", "rorqual"}


def _bujang(tmp_path) -> Bujang:
    return Bujang(
        BujangConfig(
            local_cache=str(tmp_path / "cache"), user_config_dir=None, book_keeping_interval=0,
            plugins=["mila", "milabench"],
        )
    )  # fmt: skip


class FakeScheduler(_JobRunnerScheduler):
    """Resolves profiles and scripts for real, records the submissions instead of running them"""

    def __init__(self, bujang):
        super().__init__(bujang)
        self.slurm, self.ssh = [], []

    def submit_slurm(self, data):
        self.slurm.append(data)
        return {"success": True, "job_id": str(1000 + len(self.slurm)), "jr_job_id": f"job_{len(self.slurm)}"}

    def submit_ssh(self, data):
        self.ssh.append(data)
        return {"success": True}

    def on_submitted(self, pipeline):
        pass


def _schedule(bujang, name):
    response = bujang.pipeline_load(name)
    assert isinstance(response, JSONFile), response
    with open(response.path) as fp:
        pipeline = JobNode.from_json(json.load(fp))
    pipeline.job_id = "run_1"
    scheduler = FakeScheduler(bujang)
    pipeline.schedule(scheduler)
    return pipeline, scheduler


def _asks_gpu(sbatch_args) -> bool:
    return any(("--gpus" in a or "--gres" in a) and a != "--gres=none" for a in sbatch_args)


# lines of a real <bench>.D<n>.data file (voir events)
RECORDS = [
    {"event": "config", "data": {"run_name": "lynx-main.2642", "name": "dinov2-giant-single"}},
    {"event": "meta", "data": {"cpu": {"count": 112}}},
    {"event": "start", "data": {"command": ["voir"], "time": 1.0}},
    {"event": "phase", "data": {"name": "init"}, "pipe": "data"},
    {"event": "line", "data": "NCCL version 2.30.7+cuda13.3\n", "pipe": "stdout"},
    {"event": "line", "data": "UserWarning: xFormers is available\n", "pipe": "stderr"},
    {
        "event": "data",
        "data": {
            "task": "main",
            "time": 2.0,
            "gpudata": {"0": {"memory": [1360.375, 183359.0], "load": 0.5, "temperature": 24.0, "power": 244.3}},
        },
        "pipe": "data",
    },
    {"event": "data", "data": {"progress": [3, 75], "task": "early_stop"}, "pipe": "data"},
    {"event": "data", "data": {"loss": 15.47, "task": "train", "time": 3.0}, "pipe": "data"},
    {"event": "data", "data": {"rate": 4.01, "units": "items/s", "task": "train", "time": 3.1}, "pipe": "data"},
    {"event": "data", "data": {"task": "main", "time": 3.2, "process": {"pid": 1, "load": 0.0, "memory": [7, 9]}}},
    {"event": "data", "data": {"task": "train", "units": "s", "time": 3.3}, "pipe": "data"},
    {"event": "stop", "data": None, "pipe": "data"},
    {"event": "end", "data": {"command": ["voir"], "return_code": 0, "time": 4.0}},
]


def _data_file(folder: Path, name="dinov2-giant-single.D3.data") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    # a half-written last line, as in a running benchmark
    path.write_text("".join(json.dumps(r) + "\n" for r in RECORDS) + '{"event": "da')
    return path


def test_bench_and_device():
    assert bench_and_device("dinov2-giant-single.D3") == ("dinov2-giant-single", 3)
    assert bench_and_device("llm-full-mp-nodes.cn-d003") == ("llm-full-mp-nodes", "cn-d003")
    assert bench_and_device("report") == ("report", None)


def test_processor_reads_voir_events(tmp_path):
    path = _data_file(tmp_path)
    processor = MilabenchProcessor()
    assert processor.match(str(path))
    other = tmp_path / "x.data"
    other.write_text("1 2 3\n")
    assert not processor.match(str(other))

    rows = list(processor.read(str(path)))
    events = [e for e, _ in rows]
    assert events == [
        "config", "meta", "start", "phase", "log", "log", "gpu", "progress", "loss", "rate", "process", "data",
        "stop", "end",
    ]  # fmt: skip
    by = dict(rows)
    assert all(row["bench"] == "dinov2-giant-single" and row["device"] == 3 for _, row in rows)
    assert by["rate"] == {"bench": "dinov2-giant-single", "device": 3, "task": "train", "time": 3.1,
                          "rate": 4.01, "units": "items/s"}  # fmt: skip
    assert by["gpu"]["memory_used"] == 1360.375 and by["gpu"]["gpu"] == "0" and by["gpu"]["power"] == 244.3
    # the fields of the built-in progress bar
    assert by["progress"]["global_current_step"] == 3 and by["progress"]["global_total_step"] == 75
    logs = [row for e, row in rows if e == "log"]
    assert [(r["level"], r["message"]) for r in logs] == [
        ("info", "NCCL version 2.30.7+cuda13.3"),
        ("warning", "UserWarning: xFormers is available"),
    ]
    assert processor.role("rate", {}) == "metric" and processor.role("log", {}) == "log"
    assert processor.role("config", {}) == "other" and processor.role("phase", {}) == "other"


def _job(bujang, jr, template=None):
    job = Path(bujang.jobs_folder) / jr
    (job / "meta").mkdir(parents=True)
    if template:
        (job / "meta" / "template.txt").write_text(template)
    _data_file(job / "output" / "runs" / "milabench.123")
    return job


def test_overview_of_a_milabench_job(tmp_path):
    bujang = _bujang(tmp_path)
    # submitted from a template, or from any other script: the plugin finds the .data files
    _job(bujang, "milabench_run_0123abcd", "milabench_run.sh")
    _job(bujang, "LynxMain.lynx_run_0123abcd", "lynx_run.sh")

    for jr in ("milabench_run_0123abcd", "LynxMain.lynx_run_0123abcd"):
        found = bujang.overview_layout(jr)
        assert found["source"] == {"kind": "plugin", "name": "milabench"}, jr
        titles = [p.get("title") or [c[0].get("title") for c in p["columns"]] for p in found["layout"]["panels"]]
        assert "Rate per benchmark (items/s)" in titles and "Rate" in titles
        assert ["GPU load", "GPU memory used (MiB)"] in titles

    data = bujang._data_schema("LynxMain.lynx_run_0123abcd")
    (entry,) = data["files"]
    assert entry["processor"] == "milabench"
    assert {e["event"]: e["role"] for e in entry["events"]}["rate"] == "metric"


def test_layout_file_is_valid():
    data = {"files": []}
    assert overview.layout_file(str(CONFIG / "layouts" / "milabench.yaml"), data)["panels"]


def test_profiles_and_templates_add_to_mila(tmp_path):
    bujang = _bujang(tmp_path)
    profiles = {(p["cluster"], p.get("node"), p["name"]) for p in bujang.profiles()}
    # bujang-mila's are still there, milabench's are added
    assert ("mila", "partitions", "long-cpu") in profiles
    assert ("mila", "milabench", "1x8xA100l") in profiles
    assert ("mila", "staff-idt", "1x8xH100") in profiles
    # the early sync from the compute node
    assert bujang.clusters["mila"].early_sync_host == "{batch_host}.server.mila.quebec"


@pytest.mark.parametrize("name", PIPELINES)
def test_milabench_pipeline_graph(tmp_path, name):
    """prepare (data mover or CPU job), then the run on the GPUs, with every profile and script found"""
    bujang = _bujang(tmp_path)
    pipeline, scheduler = _schedule(bujang, name)
    cluster = name.removesuffix("_milabench")

    steps = [job for _, job in pipeline.step_links()]
    assert [job.script for job in steps] == ["milabench_prepare.sh", "milabench_run.sh"]
    assert {job.cluster for job in steps} == {cluster}
    assert steps[1].after == [steps[0].step]
    assert steps[0].env["MILABENCH_DIR"] == steps[1].env["MILABENCH_DIR"]
    assert (steps[1].env.get("OFFLINE") == "1") == (cluster in OFFLINE)

    run = scheduler.slurm[-1]
    assert _asks_gpu(run["sbatch_args"])
    if cluster in OFFLINE:
        # prepare over ssh on the data mover, the run held until it succeeds
        assert len(scheduler.ssh) == 1 and scheduler.slurm == [run]
    else:
        assert scheduler.ssh == [] and len(scheduler.slurm) == 2
        assert not _asks_gpu(scheduler.slurm[0]["sbatch_args"])


def test_templates_are_listed_for_every_cluster(tmp_path):
    bujang = _bujang(tmp_path)
    for cluster in ("mila", "rorqual", "lynx"):
        with bujang.use_cluster(bujang.clusters[cluster]):
            names = set(bujang.templates_list())
        assert set(TEMPLATES) <= names, cluster


def test_entry_point():
    from bujang.server.sources import discover_plugins

    (plugin,) = discover_plugins(["milabench"])
    assert plugin.name == "milabench"
    assert plugin.config_dir == bujang_milabench.CONFIG_DIR
    assert "milabench_prepare" in plugin.mcp_instructions()


def test_runs_of_the_older_scripts_are_read(tmp_path):
    """runs/ at the root of the job folder (the scripts before the templates) is an artifact folder too"""
    bujang = _bujang(tmp_path)
    assert bujang.config.artifact_dirs == ["output", "runs"]
    job = Path(bujang.jobs_folder) / "LynxMain.lynx_run_89abcdef"
    (job / "meta").mkdir(parents=True)
    _data_file(job / "runs" / "lynx-main.2642")
    (entry,) = bujang._data_schema("LynxMain.lynx_run_89abcdef")["files"]
    assert entry["processor"] == "milabench" and entry["path"].startswith("runs/")
