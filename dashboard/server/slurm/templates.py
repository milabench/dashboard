"""Where the slurm scripts and the pipeline definitions are found

Only in the cluster folders of the slurm repo, the first match wins:

    <ROOT>/slurm/<cluster>/*.sh                 one folder per cluster of data/cluster.yaml
    <ROOT>/slurm/<cluster>/pipeline/*.json

milabench/scripts/slurm (tt_* scripts, run from a milabench checkout) is not picked up.

Names are the bare file names (`trillium_run.sh`), so the pipelines keep referring to their scripts
the same way wherever they are. `<cluster>/<name>` picks the script of one cluster folder.
A new script / pipeline saved without a cluster goes to slurm/<DEFAULT_CLUSTER>/.
Other folders of <ROOT>/slurm (glm_window, ...) and its top level scripts are not picked up.
"""

import os

import yaml

from .constant import SLURM_CLUSTER_SCRIPTS


_SCRIPT_EXT = (".sh", ".sbatch", ".bash")

# where a script / pipeline saved without "<cluster>/" goes
DEFAULT_CLUSTER = "mila"

CLUSTER_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data", "cluster.yaml")


def _cluster_names():
    try:
        with open(CLUSTER_FILE) as fp:
            return sorted((yaml.safe_load(fp) or {}).keys())
    except OSError:
        return []


def _cluster_dirs():
    """slurm/<cluster> folders that exist"""
    dirs = []
    for name in _cluster_names():
        path = os.path.join(SLURM_CLUSTER_SCRIPTS, name)
        if os.path.isdir(path):
            dirs.append((name, path))
    return dirs


def _inside(base, name):
    """base/name, None if name escapes base"""
    path = os.path.normpath(os.path.join(base, name))
    if os.path.commonpath([os.path.abspath(base), os.path.abspath(path)]) != os.path.abspath(base):
        return None
    return path


def _split(name):
    """'<cluster>/<file>' -> (cluster, file); '<file>' -> (None, file)"""
    if "/" in name:
        cluster, _, rest = name.partition("/")
        if cluster in _cluster_names() and "/" not in rest:
            return cluster, rest
        raise ValueError(f"Invalid script name: {name}")
    return None, name


#
# Scripts
#
def template_dirs():
    """Folders searched for scripts, in order"""
    return [path for _, path in _cluster_dirs()]


def list_templates():
    """Bare names of every script, the first folder wins on duplicates"""
    names = []
    seen = set()
    for folder in template_dirs():
        try:
            files = sorted(os.listdir(folder))
        except OSError:
            continue
        for f in files:
            if f in seen or f.startswith(".") or not os.path.isfile(os.path.join(folder, f)):
                continue
            # cluster folders also hold notes, pipelines, ...: scripts only, and not the helpers
            # the other scripts source (_common.sh, ...)
            if not f.endswith(_SCRIPT_EXT) or f.startswith("_"):
                continue
            seen.add(f)
            names.append(f)
    return names


def find_template(name):
    """Path of a script, None if not found"""
    cluster, file = _split(name)
    folders = [os.path.join(SLURM_CLUSTER_SCRIPTS, cluster)] if cluster else template_dirs()
    for folder in folders:
        path = _inside(folder, file)
        if path is not None and os.path.isfile(path):
            return path
    return None


def template_save_path(name):
    """Where a saved script goes: over the existing one, else its cluster folder (mila by default)"""
    if (path := find_template(name)) is not None:
        return path
    cluster, file = _split(name)
    folder = os.path.join(SLURM_CLUSTER_SCRIPTS, cluster or DEFAULT_CLUSTER)
    path = _inside(folder, file)
    if path is None:
        raise ValueError(f"Invalid script name: {name}")
    os.makedirs(folder, exist_ok=True)
    return path


def read_template(name):
    path = find_template(name)
    if path is None:
        raise FileNotFoundError(f"Template {name} not found")
    with open(path) as fp:
        return fp.read()


#
# Pipelines
#
def pipeline_dirs():
    return [os.path.join(path, "pipeline") for _, path in _cluster_dirs()]


def list_pipelines():
    names = []
    seen = set()
    for folder in pipeline_dirs():
        try:
            files = sorted(os.listdir(folder))
        except OSError:
            continue
        for f in files:
            if not f.endswith(".json") or f.startswith("."):
                continue
            name = f[:-5]
            if name not in seen:
                seen.add(name)
                names.append(name)
    return names


def find_pipeline(name):
    """Path of <name>.json, None if not found"""
    cluster, file = _split(name)
    folders = [os.path.join(SLURM_CLUSTER_SCRIPTS, cluster, "pipeline")] if cluster else pipeline_dirs()
    for folder in folders:
        path = _inside(folder, file + ".json")
        if path is not None and os.path.isfile(path):
            return path
    return None


def pipeline_save_path(name):
    if (path := find_pipeline(name)) is not None:
        return path
    cluster, file = _split(name)
    folder = os.path.join(SLURM_CLUSTER_SCRIPTS, cluster or DEFAULT_CLUSTER, "pipeline")
    path = _inside(folder, file + ".json")
    if path is None:
        raise ValueError(f"Invalid pipeline name: {name}")
    os.makedirs(folder, exist_ok=True)
    return path
