"""Locations used by the dashboard, and the settings of its bujang instance (Slurm integration).

ROOT is the folder holding the dashboard checkout, next to the milabench checkout, the slurm
scripts and the local job cache:

    <ROOT>/dashboard/                       this repository
    <ROOT>/milabench/config/clusters/       slurm profiles (slurm.yaml)
    <ROOT>/slurm/<cluster>/                 slurm scripts and pipelines
    <ROOT>/data/                            local mirror of the job folders, .secrets / secrets.toml
"""

import os

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
REPOSITORY = os.path.join(ROOT, "milabench")

# Slurm profiles, read on every use and written by /api/slurm/save-profile
SLURM_PROFILES = os.path.join(REPOSITORY, "config", "clusters", "slurm.yaml")
# slurm/<cluster>/: the slurm scripts and pipelines of the dashboard
SLURM_CLUSTER_SCRIPTS = os.path.join(ROOT, "slurm")

# Local mirror of the job folders (rsync target), also holds the secrets files
JOBRUNNER_LOCAL_CACHE = os.path.abspath(os.path.join(ROOT, "data"))
SECRETS_FILE = os.path.join(JOBRUNNER_LOCAL_CACHE, ".secrets")

# Clusters the dashboard submits to (remote_folder of each cluster, nodes/<cluster>.yaml)
CLUSTER_CONFIG = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "cluster.yaml")
DEFAULT_CLUSTER = "mila"

# The dashboard's names of the bujang secrets settings
_SECRET_ENV = {
    "DASHBOARD_SECRET_CMD": "BUJANG_SECRET_CMD",
    "DASHBOARD_BW_COLLECTION": "BUJANG_BW_COLLECTION",
    "DASHBOARD_BW_SESSION": "BUJANG_BW_SESSION",
}


def map_secret_env():
    """Make DASHBOARD_SECRET_CMD / DASHBOARD_BW_* visible to bujang (its own names win)"""
    for ours, theirs in _SECRET_ENV.items():
        if os.environ.get(ours) and not os.environ.get(theirs):
            os.environ[theirs] = os.environ[ours]


def create_secret_store(root=None, env: str = "dev"):
    """Secret store of the dashboard: env vars, Bitwarden, secrets.toml or .secrets, DASHBOARD_SECRET_CMD"""
    from bujang.server.secrets import create_default_store

    map_secret_env()
    return create_default_store(root or JOBRUNNER_LOCAL_CACHE, env=env)


def _plugins_from_env():
    """BUJANG_PLUGINS (comma separated) when set, else None: every installed plugin"""
    raw = os.environ.get("BUJANG_PLUGINS")
    if raw is None:
        return None
    return [p.strip() for p in raw.split(",") if p.strip()]


def bujang_config(**overrides):
    """BujangConfig with the dashboard's locations (same folders as before bujang)"""
    from bujang import BujangConfig
    from bujang.config import default_user_config_dir

    map_secret_env()
    settings = dict(
        local_cache=JOBRUNNER_LOCAL_CACHE,
        cluster_config=CLUSTER_CONFIG,
        slurm_profiles=SLURM_PROFILES,
        cluster_scripts=SLURM_CLUSTER_SCRIPTS,
        default_cluster=DEFAULT_CLUSTER,
        # the installed bujang plugins (bujang[mila]: profiles, scripts, ssh config for the settings
        # page); the dashboard's cluster.yaml wins on a cluster in both. BUJANG_PLUGINS=a,b picks
        # some, empty: none
        plugins=_plugins_from_env(),
        # the clusters added with `bujang cluster add` (~/.config/bujang/*.yaml); cluster.yaml wins
        # on a name in both. BUJANG_USER_CONFIG_DIR moves it, empty: none
        user_config_dir=os.environ.get("BUJANG_USER_CONFIG_DIR", default_user_config_dir()) or None,
        # rsync the results of a running job from its compute node ($BUJANG_TMP_DIR/output)
        early_sync_source="/tmp/{job_id}/output/",
        # the settings page may edit ~/.config/bujang/config.yaml and install/remove SSH keys
        settings_writable=True,
    )
    settings.update(overrides)
    return BujangConfig(**settings)
