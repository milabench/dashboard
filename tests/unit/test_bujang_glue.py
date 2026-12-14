"""The dashboard's wiring of bujang (Slurm integration): locations, secrets, routes, MCP and cleanup.

bujang has its own tests for the job management itself.
"""

import os
import subprocess
import sys
import time

import yaml
from flask import Blueprint, Flask

from bujang import Bujang
from bujang.flask import register_flask
from bujang.server.secrets import CommandSecretProvider

from dashboard.server import paths


def test_locations_are_the_ones_before_bujang(monkeypatch):
    monkeypatch.delenv("BUJANG_USER_CONFIG_DIR", raising=False)
    monkeypatch.delenv("BUJANG_PLUGINS", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", "/xdg")
    config = paths.bujang_config()

    assert config.local_cache_path == os.path.join(paths.ROOT, "data")
    assert config.profiles_path == os.path.join(paths.ROOT, "milabench", "config", "clusters", "slurm.yaml")
    assert config.scripts_path == os.path.join(paths.ROOT, "slurm")
    assert config.secrets_file == os.path.join(paths.ROOT, "data", ".secrets") == paths.SECRETS_FILE
    assert config.default_cluster == "mila"
    # every installed plugin (bujang[mila]), BUJANG_PLUGINS narrows it
    assert config.plugins is None and config.user_config_dir == "/xdg/bujang"
    monkeypatch.setenv("BUJANG_PLUGINS", "")
    assert paths.bujang_config().plugins == []


def test_user_clusters_are_loaded(tmp_path, monkeypatch):
    user = tmp_path / "user"
    user.mkdir()
    (user / "cluster-box.yaml").write_text("clusters:\n  box: {ssh: box, login_host: local}\n")
    monkeypatch.setenv("BUJANG_USER_CONFIG_DIR", str(user))
    bujang = _bujang(tmp_path, user_config_dir=paths.bujang_config().user_config_dir)
    assert "box" in bujang.clusters and "mila" in bujang.clusters
    assert bujang.default_cluster_name == "mila"

    monkeypatch.setenv("BUJANG_USER_CONFIG_DIR", "")
    assert paths.bujang_config().user_config_dir is None


def _bujang(tmp_path, **overrides):
    overrides.setdefault("local_cache", str(tmp_path / "data"))
    # not the ~/.config/bujang of the machine running the tests
    overrides.setdefault("user_config_dir", None)
    overrides.setdefault("slurm_profiles", str(tmp_path / "slurm.yaml"))
    overrides.setdefault("cluster_scripts", str(tmp_path / "slurm"))
    return Bujang(paths.bujang_config(**overrides))


def test_clusters_come_from_cluster_yaml(tmp_path):
    with open(paths.CLUSTER_CONFIG) as fp:
        expected = yaml.safe_load(fp)

    bujang = _bujang(tmp_path)

    assert set(bujang.clusters) == set(expected)
    assert bujang.default_cluster_name == "mila"
    for name, spec in expected.items():
        # existing job folders stay where they are on the clusters
        assert bujang.clusters[name].remote_folder == spec["remote_folder"]
        assert bujang.clusters[name].local_folder == spec.get("local_folder", ".")


def test_routes_on_the_dev_blueprint(tmp_path):
    bujang = _bujang(tmp_path)
    app = Flask(__name__)
    bp = Blueprint("dev", __name__)
    register_flask(bp, bujang)
    app.register_blueprint(bp)

    response = app.test_client().get("/api/slurm/clusters")
    assert response.status_code == 200
    assert "mila" in {c["name"] for c in response.get_json()}


def test_dashboard_secret_env_vars(tmp_path, monkeypatch):
    for name in ("BUJANG_SECRET_CMD", "BUJANG_BW_COLLECTION", "BUJANG_BW_SESSION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DASHBOARD_SECRET_CMD", "echo {key}")
    monkeypatch.setenv("DASHBOARD_BW_COLLECTION", "collection-id")

    store = paths.create_secret_store(tmp_path)

    assert any(isinstance(p, CommandSecretProvider) for p in store.providers)
    assert os.environ["BUJANG_BW_COLLECTION"] == "collection-id"

    bujang = _bujang(tmp_path)
    assert any(isinstance(p, CommandSecretProvider) for p in bujang.secret_store.providers)


def test_mcp_server_defaults():
    env = {k: v for k, v in os.environ.items() if not k.startswith(("BUJANG_", "MILABENCH_"))}
    code = (
        "import dashboard.mcp_server as m, bujang.mcp_server as b;"
        "print(b.MCP_PORT, b.MCP_NAME, b.BASE_URL, b.UI_URL, b.API)"
    )
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    assert out.stdout.split() == ["5001", "milabench", "http://localhost:5000", "http://localhost:5000", "/api/slurm"]

    env["MILABENCH_MCP_PORT"] = "0"
    env["MILABENCH_DASHBOARD_URL"] = "http://example:5000"
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    assert out.stdout.split()[0] == "0" and out.stdout.split()[2] == "http://example:5000"


def _run(data_dir, name, scaling=None, age_days=30):
    folder = data_dir / name
    folder.mkdir(parents=True)
    (folder / "cmd.sh").write_text("echo")
    if scaling is not None:
        (folder / "runs").mkdir()
        (folder / "runs" / "scaling.yaml").write_text(scaling)
    old = time.time() - age_days * 86400
    os.utime(folder / "cmd.sh", (old, old))


def test_jobrunner_cleanup(tmp_path):
    from argparse import Namespace

    from dashboard.cli.jobrunner.cleanup import Cleanup

    _run(tmp_path, "no_runs")
    _run(tmp_path, "stub", scaling="version: 1.0\n")
    _run(tmp_path, "data", scaling="version: 1.0\nbert:\n  model: {}\n")
    _run(tmp_path, "young", age_days=1)

    args = Namespace(data_dir=str(tmp_path), min_age_days=7.0, yes=True, dry_run=False)
    assert Cleanup.execute(args) == 0
    assert sorted(os.listdir(tmp_path)) == ["data", "young"]
