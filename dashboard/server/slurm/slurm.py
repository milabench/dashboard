from __future__ import annotations

from contextlib import contextmanager
import contextvars
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass
import os
import subprocess
import json
import re
import shlex
import tempfile
import os
import yaml
import uuid
from datetime import datetime
from functools import wraps
import traceback
import time
import threading
from filelock import FileLock, Timeout

from cantilever.core.timer import timeit
from flask import request, jsonify, send_file, g

from .constant import *
from .pipeline import Pipeline, JobNode, Sequential, Parallel, Scheduler
from . import templates
from .secrets import create_default_store, resolve_secrets, mask_value
from .agent import agent_routes, read_tag as read_agent_tag


#
#   The integration assume the server can send SSH command to the SLURM cluster
#   The server does not have a direct access to the SLURM cluster
#   The server copies file over to the slurm cluster in a know folder structure
#   known as the JOBRUNNER_WORKDIR, this folder has all the job data that matters
#
#   This folder is periodically sync locally to the server and it is used as cache
#   No database needed, all the information is saved on the filesystem and sync between the cluster and the local machine
#
#   /home/$user/scratch/jobrunner/$internal_job_id/log.stdout
#   /home/$user/scratch/jobrunner/$internal_job_id/log.stderr
#   /home/$user/scratch/jobrunner/$internal_job_id/meta/acc.json    <= cached accounting information
#   /home/$user/scratch/jobrunner/$internal_job_id/meta/info.json   <= cached scontrol | squeue  information
#   /home/$user/scratch/jobrunner/$internal_job_id/script.sbatch
#   /home/$user/scratch/jobrunner/$internal_job_id/cmd.sh
#   /home/$user/scratch/jobrunner/$internal_job_id/output/...
#

@dataclass
class ClusterContext:
    name: str
    ssh: str
    remote_folder: str
    local_folder: str = '.'
    config: dict = None
    # Hostname the compute nodes use to ssh back to the login node (epilogue).
    # Defaults to $SLURM_SUBMIT_HOST, i.e. the node the job was submitted from.
    login_host: str = None
    # Give the compute nodes internet through an ssh SOCKS proxy to the login node
    proxy: bool = False
    # Public hostname of the login node, informational
    login: str = None


# Clusters are defined in data/cluster.yaml, the node types and their
# preconfigured slurm requests (chunks) in data/nodes/<cluster>.yaml
DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data")
CLUSTER_FILE = os.path.join(DATA_DIR, "cluster.yaml")


def load_clusters(path=CLUSTER_FILE) -> dict[str, ClusterContext]:
    """Build the cluster registry from cluster.yaml"""
    with open(path) as fp:
        definitions = yaml.safe_load(fp) or {}

    clusters = {}
    for name, spec in definitions.items():
        spec = dict(spec)

        # Node definitions live in their own file, relative to cluster.yaml
        nodes = {}
        nodes_file = spec.pop("nodes", None)
        if nodes_file:
            with open(os.path.join(os.path.dirname(path), nodes_file)) as fp:
                nodes = yaml.safe_load(fp) or {}

        clusters[name] = ClusterContext(
            name=name,
            ssh=spec.get("ssh", name),
            remote_folder=spec["remote_folder"],
            local_folder=spec.get("local_folder", "."),
            config=nodes,
            login=spec.get("login"),
            login_host=spec.get("login_host"),
            proxy=bool(spec.get("proxy", False)),
        )
    return clusters


_registered_clusters: dict[str, ClusterContext] = load_clusters()
mila = _registered_clusters["mila"]

_cluster: ContextVar[ClusterContext] = ContextVar("cluster", default=mila)


@contextmanager
def use_cluster(cluster: ClusterContext):
    # Set new value keeping a token to restore
    token = _cluster.set(cluster)
    try:
        yield _cluster.get()
    finally:
        _cluster.reset(token)


def _ssh_host():
    return _cluster.get().ssh
 
def _remote_folder():
    return _cluster.get().remote_folder

def _local_folder():
    return os.path.join(JOBRUNNER_LOCAL_CACHE, _cluster.get().local_folder)


def _local_roots():
    return {os.path.join(JOBRUNNER_LOCAL_CACHE, c.local_folder) for c in _registered_clusters.values()}


def _job_cluster(jr_job_id):
    """Cluster a job was submitted to, saved next to its data when it was submitted"""
    for root in _local_roots():
        try:
            path = safe_path(root, jr_job_id, "meta", "cluster.txt")
        except Exception:
            continue

        if os.path.exists(path):
            try:
                with open(path) as fp:
                    return _registered_clusters.get(fp.read().strip())
            except OSError:
                pass
    return None


# final states of the ssh steps (meta/state written by their runner)
_SSH_FINAL_STATES = ("COMPLETED", "FAILED", "DEPENDENCY_FAILED")

# a slurm job folder without job id is a submission in progress, or one that failed
_SUBMISSION_GRACE = 24 * 3600


def _is_job_settled(job_dir, jr_job_id):
    """True when the job is over according to its local copy: nothing left to poll on its cluster"""
    meta = os.path.join(job_dir, "meta")

    # ssh step of a pipeline
    if os.path.exists(os.path.join(meta, "executor.txt")):
        try:
            with open(os.path.join(meta, "state")) as fp:
                return fp.read().strip() in _SSH_FINAL_STATES
        except OSError:
            return False

    try:
        with open(os.path.join(meta, "acc.json")) as fp:
            acc = json.load(fp)
        # accounting of another job (copied by a rerun): it says nothing about this one
        if _belongs_to_job(jr_job_id, acc):
            return is_acc_terminal(acc)
    except (OSError, ValueError):
        pass

    if os.path.exists(os.path.join(meta, "job_id.txt")):
        # submitted, accounting not fetched yet
        return False

    try:
        return time.time() - os.path.getmtime(job_dir) > _SUBMISSION_GRACE
    except OSError:
        return True


def _clusters_in_use(active_only=True):
    """Clusters that have jobs, so we do not ssh into clusters that were never used.

    active_only: only the clusters with a job that is not over. The job folders are kept
    locally forever, without it a cluster used once is polled forever.

    Jobs saved before multi cluster support have no cluster file and belong to mila.
    """
    names = set()

    for root in _local_roots():
        try:
            items = [i for i in os.listdir(root) if i[0] != '.' and os.path.isdir(os.path.join(root, i))]
        except OSError:
            continue

        for item in items:
            job_dir = os.path.join(root, item)
            try:
                with open(os.path.join(job_dir, "meta", "cluster.txt")) as fp:
                    name = fp.read().strip()
            except OSError:
                name = "mila"

            if name in names:
                continue

            if active_only and _is_job_settled(job_dir, item):
                continue

            names.add(name)

    if not names:
        names.add("mila")

    return [_registered_clusters[n] for n in sorted(names) if n in _registered_clusters]


def _find_cluster_of_slurm_job(job_id):
    """Cluster of a slurm job id (the jobs list only gives the slurm id), None if unknown or ambiguous"""
    found = set()
    for root in _local_roots():
        try:
            items = os.listdir(root)
        except OSError:
            continue

        for item in items:
            try:
                with open(os.path.join(root, item, "meta", "job_id.txt")) as fp:
                    if fp.read().strip() != str(job_id):
                        continue
                with open(os.path.join(root, item, "meta", "cluster.txt")) as fp:
                    found.add(fp.read().strip())
            except OSError:
                continue

    return _registered_clusters[found.pop()] if len(found) == 1 and next(iter(found)) in _registered_clusters else None


def is_state_terminal(state):
    return state in ("COMPLETED", "FAILED", "CANCELLED", "TIMEOUT", "NODE_FAIL", "OUT_OF_MEMORY")


def get_acc_state(acc):
    states = acc.get("state", {}).get("current", [])

    if len(states) > 0:
        return states[0]
    return None

def get_info_state(acc):
    states = acc.get("job_state", [])

    if len(states) > 0:
        return states[0]
    return None

def _belongs_to_job(jr_job_id, data):
    """Slurm job ids are only unique per cluster, accounting fetched from the wrong cluster
    is the job of somebody else (or an old job) that happens to have the same id.

    Jobs are submitted with --comment=jr_job_id=..., so the comment tells whose job it is.
    """
    if not isinstance(data, dict):
        return True

    comment = data.get("comment")
    if isinstance(comment, dict):
        comment = comment.get("job")

    if isinstance(comment, str) and "jr_job_id=" in comment:
        return f"jr_job_id={jr_job_id}" in comment

    # No comment: the cluster name is all we have
    cluster = _job_cluster(jr_job_id) or mila
    name = data.get("cluster")
    return not (isinstance(name, str) and name != "" and name != cluster.name)


def _owner_of_meta_file(filename):
    """jr_job_id of a <job>/meta/<file>"""
    return os.path.basename(os.path.dirname(os.path.dirname(filename)))


def is_acc_terminal(acc):
    if type(acc) is list:
        return False
    state = get_acc_state(acc)
    return (state is not None) and is_state_terminal(state)


def job_acc_cache_status(filename: str):
    with open(filename, "r") as fp:
        try:
            job_acc = json.load(fp)

            return is_acc_terminal(job_acc) and _belongs_to_job(_owner_of_meta_file(filename), job_acc)
        except json.decoder.JSONDecodeError:
            return False


def local_cache(cache_key, arg_key="job_id", check_validation=None):
    """Cache a remote result locally"""
    def wrapped(fun):
        @wraps(fun)
        def wrapper(**kwargs):
            job_id = kwargs.get(arg_key)

            cache_dir = safe_job_path(job_id, "meta")
            cache_file = os.path.join(cache_dir, cache_key)

            try:
                if os.path.exists(cache_file):
                    if check_validation is None or check_validation(cache_file):
                        return send_file(cache_file, mimetype="application/json")
            except:
                traceback.print_exc()

            result = fun(**kwargs)

            if type(result) is tuple:
                # request failed, send old data
                if os.path.exists(cache_file):
                    return send_file(cache_file, mimetype="application/json")

                # No cached data
                return result

            try:
                os.makedirs(cache_dir, exist_ok=True)
                with open(cache_file, "w") as fp:
                    fp.write(result.get_data(as_text=True))
            except AttributeError:
                traceback.print_exc()
                return result

            return result
        return wrapper
    return wrapped


def generate_unique_job_name(job_data=None, from_job_id=None):
    """Try to generate a meaningful name from the job configuration"""
    unique_id = str(uuid.uuid4())[:8]

    if from_job_id is not None:
        return f"{from_job_id[:-9]}_{unique_id}"

    if job_data is not None:

        # If a job name is provided, use that and add a unique identifier
        if job_name := job_data.get('job_name', None):
            return f"{job_name}_{unique_id}"

        # Exract script arguments ?

    return unique_id


RSYNC_OK = 0
RSYNC_TIMEOUT = 2
RSYNC_ERROR = 1

def clean_remote():
    """Remove job directories older than 7 days from the remote folder."""
    try:
        folder = _remote_folder()
        cmd = f"'find {folder} -mindepth 1 -maxdepth 1 -type d -mtime +7 -exec rm -rf {{}} +'"
        remote_command(_ssh_host(), cmd, timeout=60)
    except Exception:
        traceback.print_exc()


def remove_job_from_remote(jr_job_id):
    assert jr_job_id != ""

    cmd = f"'rm -rf {_remote_folder()}/{jr_job_id}'"
    remote_command(_ssh_host(), cmd, timeout=30)


def _rsync_job_before_removal(jr_job_id, timeout=300):
    """Copy a finished job's folder one last time; True only if rsync fully succeeded.

    The full rsync of the bookkeeping has a short timeout and ignores rsync errors, and a job can
    finish after it ran: without this the end of the logs is lost when the folder is deleted.
    """
    rsync_cmd = ["rsync", "-az", f"{_ssh_host()}:{_remote_folder()}/{jr_job_id}", f"{_local_folder()}"]
    try:
        result = subprocess.run(rsync_cmd, capture_output=True, text=True, timeout=timeout, shell=False)
    except subprocess.TimeoutExpired:
        print(f"{' '.join(rsync_cmd)} timed out after {timeout} s, keeping the remote folder")
        return False
    if result.returncode != 0:
        print(f"{' '.join(rsync_cmd)} failed ({result.returncode}), keeping the remote folder: {result.stderr.strip()}")
        return False
    return True



@contextmanager
def system_file(jr_job_id, filename, defaults):
    cache_dir = _local_folder()

    if jr_job_id is not None:
        cache_dir = safe_job_path(jr_job_id)

    sys_folder = os.path.join(cache_dir, ".sys")
    cache_file = os.path.join(sys_folder, filename)
    lock_file = cache_file + ".lock"

    os.makedirs(sys_folder, exist_ok=True)
    try:
        with FileLock(lock_file):
            limiter = defaults

            if os.path.exists(cache_file):
                try:
                    with open(cache_file, "r") as fp:
                        limiter = json.load(fp)
                except:
                    pass

            yield limiter

            with open(cache_file, "w") as fp:
                json.dump(limiter, fp)
        
    except Timeout:
        yield False


@contextmanager
def cache_invalidator(jr_job_id, filename, limit=30):
    with system_file(jr_job_id, filename, {"last": 0}) as system:
        now =  time.time()
        last = system.get("last", 0)

        if (now - last) > limit:
            system["last"] = now
            yield True
        else:
            yield False


@contextmanager
def job_rsync_limiter(jr_job_id, limit=30):
    with cache_invalidator(jr_job_id, "limiter.json", limit=30) as r:
        yield r


def rsync_jobrunner_folder(timeout=5, force=False):
    with cache_invalidator(None, f"limiter_{_cluster.get().name}.json", limit=30) as can_run:
        if not can_run and not force:
            print("RSYNC [full] skipped")
            return 0

        rsync_cmd = ["rsync", "-az", f"{_ssh_host()}:{_remote_folder()}/", f"{_local_folder()}"]

        try:
            with timeit("rsync") as chrono:
                # "ssh -T -c aes128-gcm@openssh.com -o Compression=no -x"
                print("RSYNC [full]")
                _ = subprocess.run(
                        rsync_cmd,
                        capture_output=True,
                        text=True,
                        timeout=timeout,
                        shell=False
                    )

            if chrono.timing.value.avg > 2:
                clean_remote()

            print(f"{' '.join(rsync_cmd)} {chrono.timing.value.avg} s")

            return 0
        except subprocess.TimeoutExpired:
            print(f"{' '.join(rsync_cmd)} timed out after {timeout} s")
            return 1
        except Exception:
            import traceback
            traceback.print_exc()
            return 1


def safe_path(base, *frags):
    job_path = os.path.normpath(os.path.join(base, *frags))

    # Ensure resulting path is within JOBRUNNER_LOCAL_CACHE
    if not job_path.startswith(os.path.abspath(base)):
        raise Exception("Invalid fragements")

    return job_path

def safe_job_path(*frags):
    return safe_path(_local_folder(), *frags)


def validate_jr_job_id(jr_job_id):
    if jr_job_id == "":
        return False

    safe_job_path(_local_folder(), jr_job_id)

    return True


def rsync_jobrunner_job(jr_job_id, timeout=5):
    if not validate_jr_job_id(jr_job_id):
        return 1

    # I could check the status to avoid the rsync

    with job_rsync_limiter(jr_job_id) as can_run:
        if not can_run:
            print("RSYNC [partial] skipped")
            return 0

        rsync_cmd = ["rsync", "-az", f"{_ssh_host()}:{_remote_folder()}/{jr_job_id}", f"{_local_folder()}"]

        try:
            with timeit("rsync") as chrono:
                print("RSYNC [partial]")
                _ = subprocess.run(
                        rsync_cmd,
                        capture_output=True,
                        text=True,
                        timeout=timeout,
                        shell=False
                    )

            print(f"{' '.join(rsync_cmd)} {chrono.timing.value.avg} s")

            return 0
        except subprocess.TimeoutExpired:
            print(f"{' '.join(rsync_cmd)} timed out after {timeout} s")
            return 1
        except Exception:
            import traceback
            traceback.print_exc()
            return 1



def get_active_jobs():
    result = remote_command(_ssh_host(), "'squeue --json -u $USER'")

    if not result['success']:
        return {'error': f'Failed to get jobs: {result["stderr"]}'}

    return json.loads(result['stdout'])["jobs"]


def make_comment(dictionary):
    frags = []
    for k, v in dictionary.items():
        frags.append(f"{k}={v}")
    return ";".join(frags)


def parse_comment(comment, results=None):
    if results is None:
        results = {}

    kv_dict = comment.split(';')

    for kv in kv_dict:
        try:
            k, v = kv.split("=")
            results[k] = v
        except ValueError:
            pass
    return results


def book_keeping():
    """Run the bookkeeping of every cluster that has jobs.

    A cluster whose jobs are all over is visited until its remote folder is cleaned up
    (last rsync of the finished jobs, then removal), then left alone until it has a new job.
    """
    active = {c.name for c in _clusters_in_use()}

    for cluster in _clusters_in_use(active_only=False):
        with use_cluster(cluster):
            with system_file(None, f"bookkeeping_{cluster.name}.json", {"remaining": None}) as state:
                if state is False:
                    continue

                if cluster.name not in active and state.get("remaining") == 0:
                    print(f"BOOK KEEPING {cluster.name}: nothing left, skipped")
                    continue

                state["remaining"] = _book_keeping()


def _book_keeping():
    """This function runs to ensure the remote has a little jobs as possible

    - Do a full rsync
    - List all the jobs present on remove
    - Fetch sacct data for the finished jobs, save that data locally
    - Delete finished jobs on remote

    Returns the number of job folders of this cluster left on the remote, None if unknown
    """
    print(f"BOOK KEEPING {_cluster.get().name}")
    try:
        if rsync_jobrunner_folder(force=True) == 0:
            #
            # "<folder> <state of the ssh step>": the ssh steps of a pipeline (data mover) are not
            # slurm jobs, squeue does not know them; they are active until their state is final
            listing = (
                f"cd {_remote_folder()} && for d in *; do [ -e \"$d\" ] || continue; "
                "s=-; [ -e \"$d/runner.sh\" ] && s=$(cat \"$d/meta/state\" 2>/dev/null || echo STARTING); "
                "echo \"$d $s\"; done"
            )
            results = remote_command(_ssh_host(), shlex.quote(listing), timeout=30)
            if not results['success']:
                return None

            active_jobs = get_active_jobs()
            if "error" in active_jobs:
                return None

            remaining = 0

            active_jr_job_id = [
                parse_comment(job["comment"]).get("jr_job_id", None) for job in active_jobs
            ]

            for line in results["stdout"].split('\n'):
                if line.strip() == "":
                    continue
                job, _, ssh_state = line.rpartition(" ")

                if job in active_jr_job_id:
                    remaining += 1
                    continue

                # Clusters can share a remote folder (trillium / trillium-gpu: same scratch, two
                # slurm): a job of the other cluster is not in our squeue, never delete it.
                # Legacy jobs have no cluster file and belong to mila.
                owner = _job_cluster(job)
                owner_name = owner.name if owner is not None else "mila"
                if owner_name != _cluster.get().name:
                    continue

                # ssh step still waiting or running (or just submitted)
                if ssh_state not in ("-", "COMPLETED", "FAILED", "DEPENDENCY_FAILED"):
                    remaining += 1
                    continue

                # never delete what we do not have a complete local copy of
                if not _rsync_job_before_removal(job):
                    remaining += 1
                    continue

                remove_job_from_remote(job)
            return remaining
    except Exception:
        traceback.print_exc()
        clean_remote()
    return None



def job_rsync_load(cache_key, arg_key="jr_job_id"):
    """Rsync jobrunner data folder and load the file.

    This is used to big-ish file, instead of getting them from the compute cluster directly
    we rsync the jobrunner folder to only get the missing data and then send the local data over.
    """
    def wrapped(fun):
        @wraps(fun)
        def wrapper(**kwargs):
            # Cols = 80
            # Rows = 80
            # Size TO Fetch: (Cols * Rows * 8)

            job_id = kwargs.get(arg_key)
            start = kwargs.get("start")
            end = kwargs.get("end")

            cache_dir = safe_job_path(job_id)
            cache_file = os.path.join(cache_dir, cache_key)

            status = "rsynced"
            if rsync_jobrunner_job(jr_job_id=job_id) != 0:
                status = "stale"

            if os.path.exists(cache_file):
                with open(cache_file, "r") as fp:
                    if start is not None and end is not None:
                        fp.seek(start, os.SEEK_SET)
                        return {
                            "data": fp.read(end - start),
                            "size": os.path.getsize(cache_file),
                            "status": status
                        }

                    return {
                        "data": fp.read(),
                        "size": os.path.getsize(cache_file),
                        "status": status
                    }
            return {
                "data": "",
                "size": 0,
                "status": "N/A"
            }
            #return fun(**kwargs)
        return wrapper
    return wrapped

def validate_slurm_job_id(s_job_id):
    return int(s_job_id)

def full_rsync_load(cache_key, arg_key="job_id"):
    """Rsync jobrunner data folder and load the file.

    This is used to big-ish file, instead of getting them from the compute cluster directly
    we rsync the jobrunner folder to only get the missing data and then send the local data over.
    """
    def wrapped(fun):
        @wraps(fun)
        def wrapper(**kwargs):
            # Cols = 80
            # Rows = 80
            # Size TO Fetch: (Cols * Rows * 8)

            job_id = kwargs.get(arg_key)
            start = kwargs.get("start")
            end = kwargs.get("end")

            cache_dir = safe_job_path(job_id)
            cache_file = os.path.join(cache_dir, cache_key)

            status = "rsynced"
            if rsync_jobrunner_folder() != 0:
                status = "stale"

            if os.path.exists(cache_file):
                with open(cache_file, "r") as fp:
                    if start is not None and end is not None:
                        fp.seek(start, os.SEEK_SET)
                        return {
                            "data": fp.read(end - start),
                            "size": os.path.getsize(cache_file),
                            "status": status
                        }

                    return {
                        "data": fp.read(),
                        "size": os.path.getsize(cache_file),
                        "status": status
                    }
            return {
                "data": "",
                "size": 0,
                "status": "N/A"
            }
            #return fun(**kwargs)
        return wrapper
    return wrapped


def _parse_sbatch_args(sbatch_args):
    """Parse sbatch arguments into a structured format"""
    parsed = {}

    for arg in sbatch_args:
        if arg.startswith('--'):
            # Handle --key=value or --key value
            if '=' in arg:
                key, value = arg.split('=', 1)
                key = key[2:]  # Remove --
            else:
                key = arg[2:]  # Remove --
                value = None

            # Map to form-friendly names
            if key == 'job-name':
                parsed['job_name'] = value
            elif key == 'partition':
                parsed['partition'] = value
            elif key == 'nodes':
                parsed['nodes'] = int(value) if value else 1
            elif key == 'ntasks':
                parsed['ntasks'] = int(value) if value else 1
            elif key == 'cpus-per-task':
                parsed['cpus_per_task'] = int(value) if value else 1
            elif key == 'mem':
                parsed['mem'] = value if value else '8G'
            elif key == 'time':
                parsed['time_limit'] = value if value else '02:00:00'
            elif key == 'gpus-per-task':
                parsed['gpus_per_task'] = value if value else '1'
            elif key == 'ntasks-per-node':
                parsed['ntasks_per_node'] = int(value) if value else 1
            elif key == 'exclusive':
                parsed['exclusive'] = True
            elif key == 'export':
                parsed['export'] = value if value else 'ALL'
            else:
                # Not a form field (--gpus, --gpus-per-node, --tmp, ...), carried as is
                parsed.setdefault('extra', []).append(arg)
        elif arg.startswith('-w'):
            # Handle nodelist (-w option)
            parsed['nodelist'] = arg[3:] if len(arg) > 3 else ''

    return parsed


def _cluster_chunk_profiles():
    """Profiles built from the node types of the clusters (data/nodes/<cluster>.yaml).

    Each chunk is a preconfigured slurm request for one node type of a cluster.
    """
    profiles = []
    for cluster_name, ctx in _registered_clusters.items():
        for node in (ctx.config or {}).get('nodes', []):
            gpus = ", ".join(
                f"{g.get('count', 1)}x {g['name']} {g['ram']}GB" if 'ram' in g else f"{g.get('count', 1)}x {g['name']}"
                for g in node.get('gpu', [])
            )
            description = " - ".join(x for x in (node['name'], gpus, node.get('notes')) if x)

            for chunk in node.get('chunks', []):
                # "--key value" -> "--key=value" so the arguments parse like the others
                args = [
                    "=".join(a.split(None, 1)) if a.startswith('--') and ' ' in a else a
                    for a in chunk.get('slurm', [])
                ]
                profiles.append({
                    'name': chunk['name'],
                    'cluster': cluster_name,
                    'node': node['name'],
                    'description': description,
                    'sbatch_args': args,
                    'parsed_args': _parse_sbatch_args(args),
                    # "slurm" (sbatch) or "ssh" (run over ssh on one of `hosts`, outside of slurm)
                    'executor': chunk.get('executor', 'slurm'),
                    'hosts': chunk.get('hosts', []),
                })
    return profiles


def _all_profiles():
    """Profiles of the cluster node definitions followed by the ones of slurm.yaml"""
    profiles = _cluster_chunk_profiles()
    chunk_names = {p['name'] for p in profiles}

    try:
        with open(SLURM_PROFILES, 'r') as f:
            configs = yaml.safe_load(f) or {}
    except FileNotFoundError:
        configs = {}

    for profile_name, profile_data in configs.items():
        # Already ported to the node definitions of a cluster
        if profile_name in chunk_names:
            continue

        # Support both formats:
        #   old: profile_name: [args...]
        #   new: profile_name: { cluster: "name", args: [args...] }
        if isinstance(profile_data, dict):
            sbatch_args = profile_data.get('args', [])
            cluster = profile_data.get('cluster', 'mila')
        else:
            sbatch_args = profile_data
            cluster = 'mila'

        profiles.append({
            'name': profile_name,
            'cluster': cluster,
            'sbatch_args': sbatch_args,
            'parsed_args': _parse_sbatch_args(sbatch_args),
            'executor': 'slurm',
            'hosts': [],
        })
    return profiles


# ssh steps of a pipeline (data mover, not slurm jobs): their runner state as a slurm state,
# so the job views can show them like the other jobs
_SSH_STATE_AS_SLURM = {
    "PENDING": "PENDING",
    "STARTING": "PENDING",
    "RUNNING": "RUNNING",
    "COMPLETED": "COMPLETED",
    "FAILED": "FAILED",
    # a step it waited on failed: it never ran
    "DEPENDENCY_FAILED": "CANCELLED",
}


def _ssh_state_as_slurm(state):
    return _SSH_STATE_AS_SLURM.get((state or "").strip(), "PENDING")


def _ssh_step_info(dir_path):
    """Job info of an ssh step from its (synced) job folder, None for slurm jobs"""
    meta = os.path.join(dir_path, "meta")
    try:
        with open(os.path.join(meta, "executor.txt")) as fp:
            executor = fp.read().strip()
    except OSError:
        return None

    state = None
    try:
        with open(os.path.join(meta, "state")) as fp:
            state = fp.read().strip()
    except OSError:
        pass

    return {
        "name": os.path.basename(dir_path),
        "job_state": [_ssh_state_as_slurm(state)],
        "ssh_state": state or "STARTING",
        "partition": executor,          # "ssh <host>"
        "executor": "ssh",
    }


def remote_command(host, command, timeout=5):
    """Execute a Slurm command via SSH"""
    try:
        # Remote execution via SSH
        # ssh_cmd = ['ssh', _ssh_host(), command]
        ssh_cmd = f'ssh {host} {command}'

        result = subprocess.run(
            ssh_cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=True
        )

        return {
            'success': result.returncode == 0,
            'stdout': result.stdout,
            'stderr': result.stderr,
            'returncode': result.returncode
        }
    except subprocess.TimeoutExpired:
        return {
            'success': False,
            'stdout': '',
            'stderr': 'Command timed out',
            'returncode': -1
        }
    except Exception as e:
        import traceback
        traceback.print_exc()
        return {
            'success': False,
            'stdout': '',
            'stderr': str(e),
            'returncode': -1
        }


def local_command(*args, timeout=10):
    try:
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            # shell=True
        )
        return {
            'success': result.returncode == 0,
            'stdout': result.stdout,
            'stderr': result.stderr,
            'returncode': result.returncode
        }
    except Exception as e:
        import traceback
        traceback.print_exc()
        return {
            'success': False,
            'stdout': '',
            'stderr': str(e),
            'returncode': -1
        }


SCRIPTS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "scripts")


def _default_script(name):
    """Read a script shipped in dashboard/scripts, empty if missing"""
    try:
        with open(os.path.join(SCRIPTS_DIR, name)) as fp:
            return fp.read()
    except OSError:
        return ""


def _render_script(name, **values):
    """Fill the @KEY@ placeholders of a script template from dashboard/scripts"""
    text = _default_script(name)
    for key, value in values.items():
        text = text.replace(f"@{key}@", value)
    return text


def _inject_epilogue_hook(script, remote_dir, login_host=None, proxy=False):
    """Make the compute node ssh back to the login node to run epilogue.sh on exit.

    The hooks (hook_proxy.sh, hook_epilogue.sh) are inserted after the leading
    shebang/#SBATCH header so sbatch directives are still honored. The epilogue
    is best effort: it never changes the job exit code.
    """
    values = dict(
        LOGIN_HOST=login_host or "${SLURM_SUBMIT_HOST}",
        JOB_DIR=remote_dir,
    )
    hook = ""
    if proxy:
        hook += _render_script("hook_proxy.sh", **values)
    hook += _render_script("hook_epilogue.sh", **values)

    lines = script.splitlines(keepends=True)
    idx = 0
    for i, line in enumerate(lines):
        if line.strip() == "" or line.startswith("#"):
            idx = i + 1
        else:
            break
    return "".join(lines[:idx]) + hook + "".join(lines[idx:])


def _make_prologue(jr_job_id, remote_dir, user_prologue=""):
    """Script run on the login node (through ssh) that does setup then submits the job."""
    return _render_script(
        "submit_prologue.sh", JOB_ID=jr_job_id, JOB_DIR=remote_dir, USER_SCRIPT=user_prologue or ""
    )


def _pipeline_epilogue(step, log):
    """Appended to the epilogue of the slurm steps of a pipeline: log the end of the job in the
    pipeline log, with the end of stderr when it failed. Runs on the login node, in the job folder."""
    return f"""
# --- jobrunner pipeline log ---
__jr_log="$(eval echo {log})"
mkdir -p "$(dirname "$__jr_log")"
echo "$(date -Is) [{step}] slurm $JR_SLURM_JOB_ID ended with exit code $JR_EXIT_CODE" >> "$__jr_log"
if [ "$JR_EXIT_CODE" != "0" ]; then
    tail -n 20 log.stderr 2>/dev/null | sed 's/^/    | /' >> "$__jr_log"
fi
"""


def _make_epilogue(jr_job_id, remote_dir, user_epilogue=""):
    """Script run on the login node, triggered from the compute node when the job ends."""
    return _render_script(
        "submit_epilogue.sh", JOB_ID=jr_job_id, JOB_DIR=remote_dir, USER_SCRIPT=user_epilogue or ""
    )


def _upload_text(host, text, remote_path):
    with tempfile.NamedTemporaryFile(mode='w', suffix='.sh', delete=False) as f:
        f.write(text)
        f.flush()
        local_path = f.name
    try:
        return local_command("scp", local_path, f"{host}:{remote_path}", timeout=60)
    finally:
        os.unlink(local_path)


def slurm_integration(app, bp, cache, database):
    """Add Slurm integration routes to the Flask app"""

    from pathlib import Path
    app.secret_store = create_default_store(Path(JOBRUNNER_LOCAL_CACHE))

    # Define _do_slurm_submit early so the scheduler can use it immediately
    def _do_slurm_submit(data: dict) -> dict:
        """Submit a Slurm job from a data dict. Returns a result dict.

        On success: {"success": True, "job_id": ..., "jr_job_id": ..., "message": ...}
        On failure: {"error": ...}
        """
        cluster_name = data.get('cluster', 'mila')
        cluster_ctx = _registered_clusters.get(cluster_name)
        if not cluster_ctx:
            return {'error': f'Unknown cluster: {cluster_name}'}

        token = _cluster.set(cluster_ctx)
        try:
            jr_job_id = generate_unique_job_name(data)
            job_name = data.get('job_name', jr_job_id)
            script_content = data.get('script', '')
            remote_dir = f"{_remote_folder()}/{jr_job_id}"
            remote_script = f"{remote_dir}/script.sbatch"

            sbatch_args = []
            if 'sbatch_args' in data and data['sbatch_args']:
                sbatch_args = data['sbatch_args']
            else:
                if (partition := data.get('partition')) is not None:
                    sbatch_args.append(f"--partition={partition}")
                if (nodes := data.get('nodes')) is not None:
                    sbatch_args.append(f"--nodes={nodes}")
                if (ntasks := data.get('ntasks')) is not None:
                    sbatch_args.append(f"--ntasks={ntasks}")
                if (cpus_per_task := data.get('cpus_per_task')) is not None:
                    sbatch_args.append(f"--cpus-per-task={cpus_per_task}")
                if (mem := data.get('mem')) is not None:
                    sbatch_args.append(f"--mem={mem}")
                if (time_limit := data.get('time_limit')) is not None:
                    sbatch_args.append(f"--time={time_limit}")
                if (gpus_per_task := data.get('gpus_per_task')) is not None:
                    sbatch_args.append(f"--gpus-per-task={gpus_per_task}")
                if (ntasks_per_node := data.get('ntasks_per_node')) is not None:
                    sbatch_args.append(f"--ntasks-per-node={ntasks_per_node}")
                if data.get('exclusive'):
                    sbatch_args.append('--exclusive')
                if (export_val := data.get('export')) is not None:
                    sbatch_args.append(f"--export={export_val}")
                if (nodelist := data.get('nodelist')) is not None:
                    sbatch_args.append(f"-w {nodelist}")

            # Dependencies apply to profile arguments as well (pipelines)
            if dependencies := data.get('dependency'):
                dep = [f"{event}:{job_id}" for event, job_id in dependencies]
                sbatch_args = [a for a in sbatch_args if not a.startswith('--dependency')]
                sbatch_args.append(f"--dependency={','.join(dep)}")
            # Held until released by the step it waits on (ssh step of a pipeline)
            if data.get('hold'):
                sbatch_args.append('--hold')

            sbatch_args.extend([
                f"--job-name={job_name}",
                f'--comment="jr_job_id={jr_job_id}"',
                # the submit prologue cd's into the job folder, so these are relative to it
                "--output=log.stdout",
                "--error=log.stderr",
            ])

            try:
                resolved_script = resolve_secrets(script_content, app.secret_store)
                prologue = resolve_secrets(data.get('prologue') or _default_script('prologue.sh'), app.secret_store)
                epilogue = resolve_secrets(data.get('epilogue') or _default_script('epilogue.sh'), app.secret_store)
            except ValueError as e:
                return {'error': str(e)}

            if data.get('pipeline_log'):
                epilogue += _pipeline_epilogue(data.get('pipeline_step', ''), data['pipeline_log'])

            resolved_script = _inject_epilogue_hook(
                resolved_script, remote_dir, cluster_ctx.login_host,
                proxy=bool(data.get('proxy', cluster_ctx.proxy)),
            )

            result = remote_command(_ssh_host(), f"'mkdir -p {remote_dir}'")
            if not result['success']:
                return {'error': f'Failed to create remote dir: {result["stderr"]}'}

            sbatch_cmd = f"sbatch {' '.join(sbatch_args)} -- {remote_script}"

            uploads = [
                ("script.sbatch", resolved_script),
                ("cmd.sh", sbatch_cmd),
                ("prologue.sh", _make_prologue(jr_job_id, remote_dir, prologue)),
                ("epilogue.sh", _make_epilogue(jr_job_id, remote_dir, epilogue)),
            ]
            for name, text in uploads:
                result = _upload_text(_ssh_host(), text, f"{remote_dir}/{name}")
                if not result['success']:
                    return {'error': f'Failed to upload {name}: {result["stderr"]}'}

            # The prologue runs on the login node, then submits the job
            print(sbatch_cmd)
            result = remote_command(_ssh_host(), f"'bash {remote_dir}/prologue.sh'", timeout=300)

            if result['success']:
                job_id_match = re.search(r'Submitted batch job (\d+)', result['stdout'])
                job_id = job_id_match.group(1) if job_id_match else None

                meta_dir = safe_job_path(jr_job_id, "meta")
                os.makedirs(meta_dir, exist_ok=True)
                if job_id:
                    with open(os.path.join(meta_dir, "job_id.txt"), "w") as mf:
                        mf.write(job_id)
                with open(os.path.join(meta_dir, "cluster.txt"), "w") as mf:
                    mf.write(cluster_name)

                return {
                    'success': True,
                    'job_id': job_id,
                    'jr_job_id': jr_job_id,
                    'message': result['stdout'],
                }
            else:
                return {'error': result['stderr']}
        finally:
            _cluster.reset(token)

    app._do_slurm_submit = _do_slurm_submit

    def _do_ssh_submit(data: dict) -> dict:
        """Run a script on a node outside of Slurm (data mover with internet access).

        Two halves, started detached, that talk through files of the job folder (shared filesystem):
          - dm_runner.sh on `host` (an ssh alias of the dashboard machine), started first:
            runs the script once told to (go in meta/control), writes its exit code (meta/dm.status)
          - runner.sh on the login node: waits for `slurm_deps` (slurm job ids) and `ssh_deps`
            (job folders of other ssh steps), tells the data mover to go, then releases the held
            slurm jobs listed in `release` on success or cancels them on failure.
        The data mover cannot reach the GPU cluster's Slurm and the login node cannot ssh to it
        (MFA), so the dashboard starts both and is not needed afterwards.

        `jr_job_id` can be reserved beforehand so other steps can refer to the job folder.
        """
        cluster_name = data.get('cluster', 'mila')
        cluster_ctx = _registered_clusters.get(cluster_name)
        if not cluster_ctx:
            return {'error': f'Unknown cluster: {cluster_name}'}

        host = data.get('host')
        if not host:
            return {'error': 'An ssh job needs a host'}

        token = _cluster.set(cluster_ctx)
        try:
            jr_job_id = data.get('jr_job_id') or generate_unique_job_name(data)
            remote_dir = f"{_remote_folder()}/{jr_job_id}"

            try:
                resolved_script = resolve_secrets(data.get('script', ''), app.secret_store)
                prologue = resolve_secrets(data.get('prologue') or _default_script('prologue.sh'), app.secret_store)
                epilogue = resolve_secrets(data.get('epilogue') or _default_script('epilogue.sh'), app.secret_store)
            except ValueError as e:
                return {'error': str(e)}

            runner = _render_script(
                "ssh_runner.sh",
                JOB_ID=jr_job_id,
                JOB_DIR=remote_dir,
                HOST=host,
                SLURM_DEPS=" ".join(str(d) for d in data.get('slurm_deps', [])),
                SSH_DEPS=" ".join(data.get('ssh_deps', [])),
                RELEASE=" ".join(str(d) for d in data.get('release', [])),
                STEP=data.get('pipeline_step', '') or jr_job_id,
                LOG=data.get('pipeline_log', '') or "meta/pipeline.log",
            )

            result = remote_command(_ssh_host(), f"'mkdir -p {remote_dir}/meta'")
            if not result['success']:
                return {'error': f'Failed to create remote dir: {result["stderr"]}'}

            # The prologue runs cmd.sh, which here starts the runner in the background
            cmd = "setsid nohup bash ./runner.sh > meta/runner.log 2>&1 < /dev/null &\n"
            dm_runner = _render_script("dm_runner.sh", JOB_ID=jr_job_id, JOB_DIR=remote_dir)
            uploads = [
                ("script.sbatch", resolved_script),
                ("runner.sh", runner),
                ("dm_runner.sh", dm_runner),
                # created before either half starts, they only change content afterwards:
                # NFS caches "does not exist", a file created later can stay invisible on the other node
                ("meta/control", "wait\n"),
                ("meta/dm.status", "starting\n"),
                ("cmd.sh", cmd),
                ("prologue.sh", _make_prologue(jr_job_id, remote_dir, prologue)),
                ("epilogue.sh", _make_epilogue(jr_job_id, remote_dir, epilogue)),
            ]
            for name, text in uploads:
                result = _upload_text(_ssh_host(), text, f"{remote_dir}/{name}")
                if not result['success']:
                    return {'error': f'Failed to upload {name}: {result["stderr"]}'}

            # 1. the data mover half, it waits for go in meta/control
            # `cd || exit; cmd &` and not `cd && cmd &`: the latter backgrounds a subshell that keeps
            # the ssh session open (ssh would wait for the whole step)
            start_dm = f"cd {remote_dir} || exit 1; setsid nohup bash ./dm_runner.sh > meta/dm_runner.log 2>&1 < /dev/null &"
            result = remote_command(host, shlex.quote(start_dm), timeout=60)
            if not result['success']:
                return {'error': f'Failed to start the step on {host}: {result["stderr"]}'}

            # 2. the login node half, through the prologue
            result = remote_command(_ssh_host(), f"'bash {remote_dir}/prologue.sh'", timeout=300)
            if not result['success']:
                # the data mover half would wait forever
                remote_command(_ssh_host(), f"'echo abort > {remote_dir}/meta/control'", timeout=30)
                return {'error': result['stderr']}

            meta_dir = safe_job_path(jr_job_id, "meta")
            os.makedirs(meta_dir, exist_ok=True)
            with open(os.path.join(meta_dir, "cluster.txt"), "w") as mf:
                mf.write(cluster_name)
            with open(os.path.join(meta_dir, "executor.txt"), "w") as mf:
                mf.write(f"ssh {host}")

            return {
                'success': True,
                'job_id': None,
                'jr_job_id': jr_job_id,
                'remote_dir': remote_dir,
                'message': result['stdout'],
            }
        finally:
            _cluster.reset(token)

    app._do_ssh_submit = _do_ssh_submit

    # Monitoring routes act on the cluster the job was submitted to, not on the default one
    @bp.before_request
    def _select_cluster():
        cluster = None

        if jr_job_id := (request.view_args or {}).get("jr_job_id"):
            cluster = _job_cluster(jr_job_id)

        if cluster is None and (name := request.args.get("cluster")):
            cluster = _registered_clusters.get(name)

        if cluster is not None:
            g._cluster_token = _cluster.set(cluster)

    @bp.teardown_request
    def _restore_cluster(exc=None):
        if token := g.pop("_cluster_token", None):
            try:
                _cluster.reset(token)
            except ValueError:
                pass

    from .scheduled import scheduled_jobs_routes
    scheduled_jobs_routes(app, bp, cache, database)

    book_keeping()
    app.scheduler.add_job(book_keeping, 'interval', seconds=3600)

    @bp.route('/api/slurm/jobs/persited/old')
    def api_slurm_persisted_old():
        """Get a list of job output still available"""
        try:
            # Get running and pending jobs using JSON format
            result = remote_command(_ssh_host(), f"'ls {_remote_folder()}'")

            if not result['success']:
                return jsonify({'error': f'Failed to get jobs: {result["stderr"]}'}), 500

            jobs = list(filter(lambda x: x != "", result['stdout'].split("\n")))

            # Sort by creation time (oldest first) to preserve server send order
            def get_remote_creation_time(job_id):
                stat_result = remote_command(_ssh_host(), f"'stat -c %Y {_remote_folder()}/{job_id} 2>/dev/null || echo 0'")
                if stat_result['success']:
                    try:
                        return float(stat_result['stdout'].strip())
                    except ValueError:
                        return 0
                return 0

            jobs = sorted(jobs, key=get_remote_creation_time)

            return jsonify(jobs)

        except Exception as e:
            traceback.print_exec()
            return jsonify({'error': str(e)}), 500

    @bp.route('/api/slurm/jobs/persited')
    def api_slurm_persisted():
        return api_slurm_persisted_limited(100)

    @bp.route("/api/slurm/status")
    def api_slurm_status():
        # this works even during maintenance
        # nc -z -w 2 login.server.mila.quebec 2222
        result = remote_command(_ssh_host(), f"sinfo -h")

        if result['success']:
            return {
                "status": "online"
            }

        return {
            "status": "offline",
            "reason": result["stderr"]
        }

    @bp.route('/api/slurm/jobs/persited/<int:limit>')
    def api_slurm_persisted_limited(limit=None):
        """Get a list of job output still available"""
        try:
            for cluster in _clusters_in_use():
                with use_cluster(cluster):
                    if rsync_jobrunner_folder() != 0:
                        print(f"Stale {cluster.name}")

            # jobs = os.listdir(_local_folder())
            # jobs.remove(".git")
            def load_info(dir_path, modification_time):
                # ssh steps: no info.json (written by slurm jobs), their state changes inside meta/
                # without touching the folder mtime, so it is not cached
                if (ssh_info := _ssh_step_info(dir_path)) is not None:
                    return ssh_info

                key = f"{dir_path}:{modification_time}"

                if value := cache.get(key):
                    return value

                info_path = os.path.join(dir_path, "meta", "info.json")

                if os.path.exists(info_path):
                    with open(info_path, "r") as fp:
                        try:
                            info = json.load(fp)
                            cache.set(key, info, timeout=3600)
                            return info
                        except Exception:
                            return {}
                return {}

            def load_acc(dir_path, jr_job_id, job_id):
                # Fallback: read job_id from job_id.txt if not in info.json
                if job_id is None:
                    job_id_file = os.path.join(dir_path, "meta", "job_id.txt")
                    if os.path.exists(job_id_file):
                        try:
                            with open(job_id_file, "r") as f:
                                job_id = f.read().strip()
                        except Exception:
                            pass

                key = dir_path
                def queue_update():
                    if job_id is not None:
                        import threading

                        def update():
                            acc = fetch_latest_job_acc_cached(jr_job_id, job_id)
                            cache.set(key, acc, timeout=3600)

                        # a new thread does not inherit the cluster of the request
                        threading.Thread(target=contextvars.copy_context().run, args=(update,)).start()

                if (value := cache.get(key)) and _belongs_to_job(jr_job_id, value):
                    if not is_acc_terminal(value):
                        print("Job acc not terminal, updating")
                        queue_update()
                    return value

                acc_path = os.path.join(dir_path, "meta", "acc.json")


                # Note that the job acc info might be out dated
                # We could check the job status make sure it is a terminal state
                if os.path.exists(acc_path):
                    with open(acc_path, "r") as fp:
                        try:
                            info = json.load(fp)

                            if not _belongs_to_job(jr_job_id, info):
                                print(f"Job acc of {jr_job_id} belongs to another job, updating")
                                queue_update()
                                return {}

                            if not is_acc_terminal(info):
                                print("Job acc not terminal, updating")
                                queue_update()
                            else:
                                cache.set(key, info, timeout=3600)
                            return info
                        except Exception:
                            print(acc_path)
                            traceback.print_exc()
                            queue_update()
                            return {}

                if job_id is not None:
                    print("Job acc missing, loading")
                    queue_update()

                return {}

            def load_job_acc(dir_path, jr_job_id, job_id, cluster_name):
                with use_cluster(_registered_clusters.get(cluster_name, mila)):
                    return load_acc(dir_path, jr_job_id, job_id)

            # Get all job directories and sort by creation time (oldest first) to preserve server send order
            job_dirs = []
            for item in os.listdir(_local_folder()):
                item_path = safe_job_path(item)
                if os.path.isdir(item_path) and item[0] != '.':
                    stat= os.stat(item_path)
                    info = load_info(item_path, stat.st_mtime)

                    cluster = 'mila'
                    cluster_file = os.path.join(item_path, "meta", "cluster.txt")
                    if os.path.exists(cluster_file):
                        try:
                            with open(cluster_file, "r") as f:
                                cluster = f.read().strip()
                        except Exception:
                            pass

                    job_dirs.append({
                        "name": item,
                        "cluster": cluster,
                        "creation_time": stat.st_ctime,
                        "last_modified": stat.st_mtime,
                        "last_accessed": stat.st_atime,
                        "freshness": time.time() - stat.st_mtime,
                        "info": info,
                        # submitted by an agent (MCP server): session, name, reason
                        "agent": read_agent_tag(item_path),
                        # info.json of another job (copied by a rerun): its job id is not ours,
                        # load_acc falls back to job_id.txt
                        "acc": load_job_acc(item_path, item, info.get("job_id") if _belongs_to_job(item, info) else None, cluster)
                    })

            # Sort by creation time (oldest first) to maintain server send order
            jobs = sorted(job_dirs, key=lambda x: x["freshness"], reverse=False)

            if limit is None:
                return jobs

            return jobs[:limit]

        except Exception as e:
            traceback.print_exc()
            return jsonify({'error': str(e)}), 500

    @bp.route('/api/slurm/jobs/all')
    def api_slurm_all_jobs():
        """Get list of all slurm jobs"""
        try:
            # Get running and pending jobs using JSON format
            result = remote_command(_ssh_host(), "'sacct -u $USER --json'")

            if not result['success']:
                return jsonify({'error': f'Failed to get jobs: {result["stderr"]}'}), 404

            jobs = json.loads(result['stdout'])["jobs"]

            return jsonify(jobs)

        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @bp.route('/api/slurm/jobs/<int:job_id>')
    def api_slurm_active_job_status(job_id):
        """Get list of all slurm jobs"""
        job_id = validate_slurm_job_id(job_id)

        try:
            # Get running and pending jobs using JSON format
            result = remote_command(_ssh_host(), f"'squeue -u $USER -j {job_id} --json'")

            if not result['success']:
                return jsonify({'error': f'Failed to get jobs: {result["stderr"]}'}), 404

            jobs = json.loads(result['stdout'])["jobs"][0]

            return jsonify(jobs)

        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @bp.route('/api/slurm/jobs/old/<int:job_id>')
    def api_slurm_old_job_status(job_id):
        """Get list of all slurm jobs"""
        job_id = validate_slurm_job_id(job_id)

        try:
            # Get running and pending jobs using JSON format
            result = remote_command(_ssh_host(), f"'sacct -u $USER -j {job_id} --json'")

            if not result['success']:
                return jsonify({'error': f'Failed to get jobs: {result["stderr"]}'}), 404

            jobs = json.loads(result['stdout'])["jobs"][0]

            return jsonify(jobs)

        except Exception as e:
            return jsonify({'error': str(e)}), 500

    # List jobs
    @bp.route('/api/slurm/jobs')
    def api_slurm_jobs():
        """Get list of pending slurm jobs of one cluster (?cluster=) or of all the clusters in use"""
        def cluster_jobs(cluster):
            with use_cluster(cluster):
                result = remote_command(_ssh_host(), "'squeue --json -u $USER'")

                if not result['success']:
                    return cluster.name, None, result["stderr"]

                jobs = json.loads(result['stdout'])["jobs"]

                # Extract jr_job_id from comment field for each job
                for job in jobs:
                    job['jr_job_id'] = None
                    job['cluster'] = cluster.name

                    if (comment := job.get('comment')) is not None:
                        kv_dict = comment.split(';')

                        for kv in kv_dict:
                            try:
                                k, v = kv.split("=")
                                job[k] = v
                            except ValueError:
                                pass

                    job['agent'] = None
                    if job['jr_job_id']:
                        try:
                            job['agent'] = read_agent_tag(safe_path(_local_folder(), job['jr_job_id']))
                        except Exception:
                            pass
                return cluster.name, jobs, None

        try:
            if name := request.args.get('cluster'):
                if name not in _registered_clusters:
                    return jsonify({'error': f'Unknown cluster: {name}'}), 400
                clusters = [_registered_clusters[name]]
            else:
                clusters = _clusters_in_use()

            # Every cluster is a separate ssh, do not wait for them one after the other
            with ThreadPoolExecutor(max_workers=len(clusters)) as pool:
                results = list(pool.map(cluster_jobs, clusters))

            jobs = []
            errors = []
            for cluster_name, found, error in results:
                if error is not None:
                    errors.append(f"{cluster_name}: {error}")
                else:
                    jobs.extend(found)

            # A cluster that is down should not hide the jobs of the others
            if errors and not jobs and len(errors) == len(results):
                return jsonify({'error': f'Failed to get jobs: {"; ".join(errors)}'}), 500

            return jsonify(jobs)

        except Exception as e:
            traceback.print_exc()
            return jsonify({'error': str(e)}), 500

    @bp.route('/api/slurm/job/save/<string:jr_job_id>/<string:message>')
    def api_slurm_save_job(jr_job_id: str, message: str):
        try:
            if rsync_jobrunner_job(jr_job_id) == 0:
                cache_dir = safe_job_path(jr_job_id)

                cmd = f"git add {cache_dir} && git commit -m \"{message}\" && git push origin main"

                subprocess.check_call(cmd, shell=True, cwd=cache_dir)

            return jsonify({})
        except Exception as e:
            return jsonify({'error': str(e)}), 500


    @bp.route('/api/slurm/rerun/<string:jr_job_id>')
    def api_slurm_rerun(jr_job_id: str):
        """Rerun a previous job"""

        old_jr_job_id = jr_job_id
        new_jr_job_id = generate_unique_job_name(from_job_id=jr_job_id)

        old_local_dir = f"{_local_folder()}/{old_jr_job_id}"
        new_local_dir = f"{_local_folder()}/{new_jr_job_id}"
        new_remote_dir = f"{_remote_folder()}/{new_jr_job_id}"

        old_local_script = f"{old_local_dir}/script.sbatch"
        new_local_script = f"{new_local_dir}/script.sbatch"

        old_cmd_path = f"{old_local_dir}/cmd.sh"

        # Create remote directory and copy script
        result = local_command("mkdir", "-p", new_local_dir)

        if not result['success']:
            return jsonify({'error': f'Failed to create job directory: {result["stderr"]}'}), 500

        # Copy old_remote_script to new job
        result = local_command('cp', old_local_script, new_local_script)
        if not result['success']:
            return jsonify({'error': f'Failed to copy script: {result["stderr"]}'}), 500

        # Resolve secrets in the copied script before sending to cluster
        try:
            with open(new_local_script, "r") as fp:
                script_text = fp.read()
            resolved_text = resolve_secrets(script_text, app.secret_store)
            # The epilogue hook embeds the job folder, point it to the new job
            resolved_text = resolved_text.replace(old_jr_job_id, new_jr_job_id)
            with open(new_local_script, "w") as fp:
                fp.write(resolved_text)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400

        result = local_command('cat', old_cmd_path)
        if not result['success']:
            return jsonify({'error': f'Failed to retrieve previous job command: {result["stderr"]}'}), 500

        old_cmd = result["stdout"]

        # Remove old dependency requirements
        old_cmd = re.sub(r'--dependency=[a-z:0-9,\?]*', '', old_cmd)

        # Older jobs wrote home-relative log paths, the submit prologue now cd's into the job folder
        old_cmd = re.sub(r'--output=\S+', '--output=log.stdout', old_cmd)
        old_cmd = re.sub(r'--error=\S+', '--error=log.stderr', old_cmd)

        new_cmd = "'" + old_cmd.replace(old_jr_job_id, new_jr_job_id) + "'"

        with open(f"{new_local_dir}/cmd.sh", "w") as fp:
            fp.write(new_cmd[1:-1])
            fp.flush()

        # Carry over the login node hooks (older jobs do not have them)
        has_prologue = os.path.exists(f"{old_local_dir}/prologue.sh")
        for name in ("prologue.sh", "epilogue.sh"):
            old_hook = f"{old_local_dir}/{name}"
            if os.path.exists(old_hook):
                with open(old_hook) as fp:
                    hook_text = fp.read().replace(old_jr_job_id, new_jr_job_id)
                with open(f"{new_local_dir}/{name}", "w") as fp:
                    fp.write(hook_text)

        # rsync the job to remote
        result = local_command("rsync", "-az", new_local_dir + "/", f"{_ssh_host()}:{new_remote_dir}")
        if not result['success']:
            return jsonify({'error': f'Failed to retrieve previous job command: {result["stderr"]}'}), 500

        # Submit job, through the prologue on the login node when there is one
        if has_prologue:
            result = remote_command(_ssh_host(), f"'bash {new_remote_dir}/prologue.sh'", timeout=300)
        else:
            result = remote_command(_ssh_host(), new_cmd)

        if result['success']:
            # Extract job ID from output
            job_id_match = re.search(r'Submitted batch job (\d+)', result['stdout'])
            job_id = job_id_match.group(1) if job_id_match else None

            # like a submission: the monitoring routes find the cluster and job id of the job
            meta_dir = os.path.join(new_local_dir, "meta")
            os.makedirs(meta_dir, exist_ok=True)
            with open(os.path.join(meta_dir, "cluster.txt"), "w") as mf:
                mf.write(_cluster.get().name)
            if job_id:
                with open(os.path.join(meta_dir, "job_id.txt"), "w") as mf:
                    mf.write(job_id)

            return jsonify({
                'success': True,
                'job_id': job_id,
                "jr_job_id": new_jr_job_id,
                'message': result['stdout']
            })
        else:
            return jsonify({'error': result['stderr']}), 500

    @bp.route('/api/slurm/jobs/<string:jr_job_id>/script')
    def api_slurm_job_script(jr_job_id: str):
        """Get the script and sbatch args used for a previous job"""
        try:
            local_dir = f"{_local_folder()}/{jr_job_id}"
            script_path = f"{local_dir}/script.sbatch"
            cmd_path = f"{local_dir}/cmd.sh"

            script_content = ""
            if os.path.exists(script_path):
                with open(script_path, "r") as fp:
                    script_content = fp.read()

            sbatch_args = []
            job_name = ""
            if os.path.exists(cmd_path):
                with open(cmd_path, "r") as fp:
                    cmd_content = fp.read().strip()

                # Parse sbatch args from cmd.sh: "sbatch --arg1=val1 --arg2 ... -- /path/to/script"
                # Split on " -- " to separate args from the script path
                parts = cmd_content.split(" -- ", 1)
                if parts:
                    args_str = parts[0]
                    # Remove 'sbatch' prefix
                    args_str = re.sub(r'^sbatch\s+', '', args_str).strip()
                    try:
                        tokens = shlex.split(args_str)
                    except ValueError:
                        tokens = args_str.split()

                    for token in tokens:
                        if token.startswith('--job-name='):
                            job_name = token.split('=', 1)[1]
                        elif token.startswith('--comment='):
                            continue
                        elif token.startswith('--output='):
                            continue
                        elif token.startswith('--error='):
                            continue
                        else:
                            sbatch_args.append(token)

            return jsonify({
                'script': script_content,
                'sbatch_args': sbatch_args,
                'job_name': job_name,
            })
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @bp.route('/api/slurm/jobs/<jr_job_id>/earlysync/<job_id>')
    def api_early_sync(jr_job_id, job_id):
        # This can happen quite frequently because it is (compute node -> local)
        squeue_info = safe_job_path(jr_job_id, "meta", "info.json")
        if os.path.exists(squeue_info):
            with open(squeue_info, "r") as fp:
                info = json.load(fp)

            # FIXME
            host = info.get("batch_host")
            compute_node = f"{host}.server.mila.quebec"

            result = local_command(
                "rsync", "-az", f"{compute_node}:/tmp/{job_id}/cuda/results/runs/", f"{_local_folder()}/{jr_job_id}/runs"
            )

            if result['success']:
                return {"status": "ok"}

        return {"status": "notok"}


    # Submit job
    @bp.route('/api/slurm/submit', methods=['POST'])
    def api_slurm_submit():
        """Submit a new Slurm job"""
        try:
            data = request.json
            if not data:
                return jsonify({'error': 'No data provided'}), 400

            result = _do_slurm_submit(data)

            if result.get('success'):
                return jsonify(result)
            else:
                return jsonify(result), 500
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    # Cancel job
    @bp.route('/api/slurm/cancel/<job_id>', methods=['POST'])
    def api_slurm_cancel(job_id):
        """Cancel a Slurm job"""
        job_id = validate_slurm_job_id(job_id)
        try:
            # ?cluster= when the caller knows it, else from the jobs we submitted
            if "cluster" not in request.args and (cluster := _find_cluster_of_slurm_job(job_id)):
                _cluster.set(cluster)

            result = remote_command(_ssh_host(), f'scancel {job_id}')

            if result['success']:
                return jsonify({'success': True, 'message': f'Job {job_id} cancelled successfully'})
            else:
                return jsonify({'error': result['stderr']}), 500

        except Exception as e:
            return jsonify({'error': str(e)}), 500

    # Synchronization mechanism for fetch_latest_job_acc
    _fetch_lock = threading.Lock()
    _last_fetch_time = 0
    _min_interval = 2.0  # 2 seconds minimum between executions

    def fetch_latest_job_acc(job_id):
        nonlocal _last_fetch_time

        with _fetch_lock:
            # Calculate time since last execution
            current_time = time.time()
            time_since_last = current_time - _last_fetch_time

            # If less than 2 seconds have passed, wait for the remaining time
            if time_since_last < _min_interval:
                sleep_time = _min_interval - time_since_last
                time.sleep(sleep_time)

            # Update the last execution time
            _last_fetch_time = time.time()

            print(f"Fetching job acc for {job_id}")
            # Try to get job logs using scontrol
            result = remote_command(_ssh_host(), f'sacct --json -j {job_id}')

            if not result['success']:
                return {}

            jobs = json.loads(result['stdout'])["jobs"]

            if len(jobs) > 0:
                return jobs[0]

            return {}

    def fetch_latest_job_acc_cached(jr_job_id, job_id):
        data = fetch_latest_job_acc(job_id)

        if len(data) != 0:
            p = safe_job_path(jr_job_id, "meta", "acc.json")
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as fp:
                json.dump(data, fp)

        return data

    @bp.route('/api/slurm/jobs/<jr_job_id>/acc/<job_id>')
    @local_cache("acc.json", "jr_job_id", check_validation=job_acc_cache_status)
    def api_slurm_job_acc(jr_job_id, job_id=None):
        """Get logs for a specific job"""
        try:
            if job_id is None:
                return ({})

            job_id = validate_slurm_job_id(job_id)
            return fetch_latest_job_acc(job_id)

        except Exception as e:
            return ({'error': str(e)}), 500

    def job_info_cache_status(filename: str):
        """Return True if the cached info.json is still valid (terminal state)."""
        try:
            with open(filename, "r") as fp:
                info = json.load(fp)
            state = get_info_state(info)
            return state is not None and is_state_terminal(state) and _belongs_to_job(_owner_of_meta_file(filename), info)
        except Exception:
            return False

    @bp.route('/api/slurm/jobs/<jr_job_id>/info/<job_id>')
    @local_cache("info.json", "jr_job_id", check_validation=job_info_cache_status)
    def api_slurm_job_info(jr_job_id, job_id=None):
        """Get logs for a specific job"""
        try:
            if job_id is None:
                return jsonify({})

            # Try to get job logs using scontrol
            job_id = validate_slurm_job_id(job_id)
            result = remote_command(_ssh_host(), f'scontrol show job --json {job_id}')
            # result = remote_command(_ssh_host(), f'sacct --json -j {job_id}')

            if not result['success']:
                return jsonify({'error': f'Failed to get job info: {result["stderr"]}'}), 500

            jobs = json.loads(result['stdout'])["jobs"]

            if len(jobs) > 0:
                return jsonify(jobs[0])

            return jsonify({})

        except Exception as e:
            return jsonify({'error': str(e)}), 500
    
    def get_cached_state(jr_job_id, job_id):
        # If job_id not provided, try to read from job_id.txt
        if job_id is None or job_id == 0:
            job_id_file = safe_job_path(jr_job_id, "meta", "job_id.txt")
            if os.path.exists(job_id_file):
                try:
                    with open(job_id_file, "r") as f:
                        job_id = int(f.read().strip())
                except Exception:
                    pass

        with cache_invalidator(jr_job_id, "acc.json", limit=30) as is_old:
            if not is_old:
                sacct_info = safe_job_path(jr_job_id, "meta", "acc.json")
                squeue_info = safe_job_path(jr_job_id, "meta", "info.json")

                if os.path.exists(sacct_info):
                    try:
                        with open(sacct_info, "r") as fp:
                            sacct = json.load(fp)
                            state = get_acc_state(sacct)
                            if state and is_state_terminal(state) and _belongs_to_job(jr_job_id, sacct):
                                return state
                    except:
                        pass

                if os.path.exists(squeue_info):
                    try:
                        with open(squeue_info, "r") as fp:
                            squeue = json.load(fp)
                            state = get_info_state(squeue)
                            if state and is_state_terminal(state) and _belongs_to_job(jr_job_id, squeue):
                                return state
                    except:
                        pass

        # Cached state is non-terminal or missing -- query sacct for the real state
        sacct = fetch_latest_job_acc_cached(jr_job_id, job_id)
        return get_acc_state(sacct)

    def is_job_state_terminal(jr_job_id, job_id):
        return is_state_terminal(get_cached_state(jr_job_id, job_id))

    @bp.route('/api/slurm/jobs/<string:jr_job_id>/status/<int:job_id>')
    def api_slurm_job_status(jr_job_id, job_id):
        """Get the job Status"""

        cached_state = get_cached_state(jr_job_id, job_id)

        return {
            "status": cached_state
        }
  
    @bp.route('/api/slurm/jobs/<string:jr_job_id>/ssh/status')
    def api_slurm_ssh_job_status(jr_job_id):
        """Status of an ssh step (no slurm job id), read from its job folder on the cluster"""
        # it goes in a shell command
        if not re.fullmatch(r"[A-Za-z0-9._-]+", jr_job_id):
            return jsonify({'error': 'Invalid job id'}), 400
        result = remote_command(_ssh_host(), f"'cat {_remote_folder()}/{jr_job_id}/meta/state'", timeout=15)
        if result['success'] and result['stdout'].strip():
            state = result['stdout'].strip()
        else:
            # folder removed by the bookkeeping once finished: the synced copy
            info = _ssh_step_info(safe_job_path(jr_job_id)) or {}
            state = info.get("ssh_state")
            if state is None:
                return jsonify({'error': f'{jr_job_id} is not an ssh step'}), 404
        return jsonify({"status": _ssh_state_as_slurm(state), "state": state})

    @bp.route('/api/slurm/jobs/<jr_job_id>/cluster')
    def api_slurm_job_cluster(jr_job_id):
        """Cluster the job was submitted to (mila for the jobs saved before multi cluster support)"""
        cluster = _job_cluster(jr_job_id) or mila
        executor = "slurm"
        try:
            with open(safe_job_path(jr_job_id, "meta", "executor.txt")) as fp:
                executor = fp.read().strip().split()[0] or "slurm"
        except (OSError, IndexError):
            pass
        return jsonify({"cluster": cluster.name, "login": cluster.login, "executor": executor})

    @bp.route('/api/slurm/jobs/<jr_job_id>/info')
    @local_cache("info.json", "jr_job_id", check_validation=job_info_cache_status)
    def api_slurm_job_info_cached(jr_job_id):
        return api_slurm_job_info(jr_job_id=jr_job_id, job_id=None)

    @bp.route('/api/slurm/jobs/<jr_job_id>/stdout/size')
    def api_slurm_job_stdout_size(jr_job_id):
        """Get logs for a specific job"""
        try:
            cache_dir = safe_job_path(jr_job_id)
            cache_file = os.path.join(cache_dir, "log.stdout")

            size = 0
            if os.path.exists(cache_file):
                size = os.path.getsize(cache_file)

            return jsonify({"size": size})

        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @bp.route('/api/slurm/jobs/<jr_job_id>/stdout')
    def api_slurm_job_stdout_base(jr_job_id):
        """Get logs for a specific job"""
        return api_slurm_job_stdout_extended(jr_job_id=jr_job_id)

    @bp.route('/api/slurm/jobs/<jr_job_id>/stdout/<int:start>/<int:end>')
    @job_rsync_load("log.stdout", "jr_job_id")
    def api_slurm_job_stdout_extended(jr_job_id, start=None, end=None):
        """Get logs for a specific job"""
        try:
            return jsonify({
                "size": 0,
                "data": "",
                "status": "NA"
            })

        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @bp.route('/api/slurm/jobs/<jr_job_id>/stderr/size')
    def api_slurm_job_stderr_size(jr_job_id):
        """Get logs for a specific job"""
        try:
            cache_dir = safe_job_path(jr_job_id)
            cache_file = os.path.join(cache_dir, "log.stderr")
            size = 0
            if os.path.exists(cache_file):
                size = os.path.getsize(cache_file)

            return jsonify({"size": size})


        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @bp.route('/api/slurm/jobs/<jr_job_id>/stderr')
    @job_rsync_load("log.stderr", "jr_job_id")
    def api_slurm_job_stderr_base(jr_job_id):
        """Get logs for a specific job"""
        return api_slurm_job_stderr_extend(jr_job_id=jr_job_id)

    @bp.route('/api/slurm/jobs/<jr_job_id>/stderr/<int:start>/<int:end>')
    @job_rsync_load("log.stderr", "jr_job_id")
    def api_slurm_job_stderr_extend(jr_job_id, start=None, end=None):
        """Get logs for a specific job"""
        try:
            return jsonify({
                "size": 0,
                "data": "",
                "status": "NA"
            })
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @bp.route('/api/slurm/jobs/<jr_job_id>/stdout/tail')
    def api_slurm_job_stdout_tail(jr_job_id):
        """Get logs for a specific job"""
        try:
            log_path = f"{_remote_folder()}/{jr_job_id}/log.stdout"

            result = remote_command(_ssh_host(), f"'tail -n 100 {log_path}'")

            return jsonify(result["stdout"])

        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @bp.route('/api/slurm/jobs/<jr_job_id>/stderr/tail')
    def api_slurm_job_stderr_tail(jr_job_id):
        """Get logs for a specific job"""
        try:
            log_path = f"{_remote_folder()}/{jr_job_id}/log.stderr"

            result = remote_command(_ssh_host(), f"'tail -n 100 {log_path}'")

            return jsonify(result["stdout"])

        except Exception as e:
            return jsonify({'error': str(e)}), 500

    # Get available templates from slurm folder
    @bp.route('/api/slurm/templates')
    def api_slurm_templates():
        """Scripts of slurm/<cluster>/ and milabench/scripts/slurm (see templates.py)"""
        try:
            return jsonify(templates.list_templates())

        except Exception as e:
            return jsonify({'error': f'Failed to load templates: {str(e)}'}), 500

    # Get specific template content
    @bp.route('/api/slurm/templates/<path:template_name>')
    def api_slurm_template_content(template_name):
        """Get content of a specific template"""
        try:
            script_file = templates.find_template(template_name)

            if script_file is None:
                return jsonify({'error': f'Template {template_name} not found'}), 404

            with open(script_file, "r") as fp:
                content = fp.read()

            return jsonify({
                'name': template_name,
                'content': content
            })

        except Exception as e:
            return jsonify({'error': f'Failed to load template: {str(e)}'}), 500

    # Save custom template
    @bp.route('/api/slurm/save-template', methods=['POST'])
    def api_slurm_save_template():
        """Save a custom template to the templates folder"""
        try:
            data = request.json
            template_name = data.get('name')
            content = data.get('content', '')

            if not template_name:
                return jsonify({'error': 'Template name is required'}), 400

            if not content:
                return jsonify({'error': 'Template content is required'}), 400

            # over the existing one, a new "<cluster>/<name>" goes to slurm/<cluster>/
            script_file = templates.template_save_path(template_name)

            with open(script_file, "w") as fp:
                fp.write(content)

            return jsonify({
                'success': True,
                'message': f'Template {template_name} saved successfully'
            })

        except Exception as e:
            return jsonify({'error': f'Failed to save template: {str(e)}'}), 500

    # Get available clusters
    @bp.route('/api/slurm/clusters')
    def api_slurm_clusters():
        """Get available cluster configurations"""
        clusters = []
        for name, ctx in _registered_clusters.items():
            clusters.append({
                'name': name,
                'ssh': ctx.ssh,
                'login': ctx.login,
                'proxy': ctx.proxy,
            })
        return jsonify(clusters)

    # Get available Slurm config profiles
    @bp.route('/api/slurm/profiles')
    def api_slurm_profiles():
        """Get available Slurm configuration profiles"""
        try:
            return jsonify(_all_profiles())

        except Exception as e:
            return jsonify({'error': f'Failed to load profiles: {str(e)}'}), 500

    # Save custom profile
    @bp.route('/api/slurm/save-profile', methods=['POST'])
    def api_slurm_save_profile():
        """Save a custom profile to the YAML file"""
        try:
            data = request.json
            profile_name = data.get('name')
            sbatch_args = data.get('sbatch_args', [])
            cluster = data.get('cluster')

            if not profile_name:
                return jsonify({'error': 'Profile name is required'}), 400

            # Filter out dependency-related arguments (safety check)
            filtered_args = [arg for arg in sbatch_args if not arg.startswith('--dependency')]

            # Read existing config
            with open(SLURM_PROFILES, 'r') as f:
                configs = yaml.safe_load(f) or {}

            # Store as dict with cluster info if cluster is specified
            if cluster:
                configs[profile_name] = {
                    'cluster': cluster,
                    'args': filtered_args
                }
            else:
                configs[profile_name] = filtered_args

            # Write back to file
            with open(SLURM_PROFILES, 'w') as f:
                yaml.dump(configs, f, default_flow_style=False, sort_keys=False)

            return jsonify({
                'success': True,
                'message': f'Profile {profile_name} saved successfully'
            })

        except Exception as e:
            return jsonify({'error': f'Failed to save profile: {str(e)}'}), 500


    #
    # Secrets management routes
    #
    @bp.route('/api/slurm/secrets/list')
    def api_slurm_secrets_list():
        """List available secret names (never values)."""
        return jsonify(app.secret_store.list_available())

    @bp.route('/api/slurm/secrets/test/<string:name>')
    def api_slurm_secrets_test(name):
        """Resolve a secret and return a masked preview."""
        value = app.secret_store.get(name)
        if not value:
            return jsonify({'error': f'Secret "{name}" not found'}), 404
        return jsonify({'name': name, 'masked': mask_value(value)})

    @bp.route('/api/slurm/secrets/set', methods=['POST'])
    def api_slurm_secrets_set():
        """Add or update a secret in the .secrets file."""
        data = request.json
        key = data.get('key', '').strip()
        value = data.get('value', '')

        if not key:
            return jsonify({'error': 'key is required'}), 400

        fp = app.secret_store.file_provider()
        if fp is None:
            return jsonify({'error': 'File provider not configured'}), 500

        fp.set(key, value)
        app.secret_store.clear_cache()
        return jsonify({'success': True, 'message': f'Secret "{key}" saved'})

    @bp.route('/api/slurm/secrets/delete/<string:name>', methods=['DELETE'])
    def api_slurm_secrets_delete(name):
        """Remove a secret from the .secrets file."""
        fp = app.secret_store.file_provider()
        if fp is None:
            return jsonify({'error': 'File provider not configured'}), 500

        if not fp.delete(name):
            return jsonify({'error': f'Secret "{name}" not found in file'}), 404

        app.secret_store.clear_cache()
        return jsonify({'success': True, 'message': f'Secret "{name}" deleted'})

    #
    # Pipeline routes
    #
    @bp.route('/api/slurm/pipeline/template/list')
    def api_pipeline_list():
        try:
            return jsonify(templates.list_pipelines())

        except Exception as e:
            return jsonify({'error': f'Failed to list pipeline: {str(e)}'}), 500

    @bp.route('/api/slurm/pipeline/template/save', methods=['POST'])
    def api_pipeline_save():
        try:
            data = request.json

            pipeline_name = data.get("name")

            with open(templates.pipeline_save_path(pipeline_name), "w") as fp:
                json.dump(data, fp, indent=2)

            return jsonify({"status": "ok"})
        except Exception as e:
            traceback.print_exc()
            return jsonify({'error': f'Failed to save pipeline: {str(e)}'}), 500

    @bp.route('/api/slurm/pipeline/template/load/<path:name>')
    def api_pipeline_load(name: str):
        try:
            path = templates.find_pipeline(name)
            if path is None:
                return jsonify({'error': f'Pipeline {name} not found'}), 404
            return send_file(path, mimetype="application/json")

        except Exception as e:
            return jsonify({'error': f'Failed to save pipeline: {str(e)}'}), 500

    class _JobRunnerScheduler(Scheduler):
        def __init__(self):
            self.profiles = _all_profiles()

        def profile(self, key):
            # "<cluster>/<node>/<name>", "<cluster>/<name>" or "<name>" (first match):
            # chunk names repeat between clusters and between the node types of a cluster
            parts = key.split("/")
            name = parts[-1]
            cluster = parts[0] if len(parts) > 1 else None
            node = parts[1] if len(parts) > 2 else None
            for profile in self.profiles:
                if (profile['name'] == name
                        and (cluster is None or profile['cluster'] == cluster)
                        and (node is None or profile.get('node') == node)):
                    return profile
            raise KeyError(f"Unknown profile: {key}")

        def script(self, name):
            return templates.read_template(name)

        def reserve(self, cluster, job_name):
            jr_job_id = generate_unique_job_name({"job_name": job_name})
            return jr_job_id, f"{_registered_clusters[cluster].remote_folder}/{jr_job_id}"

        def submit_slurm(self, data):
            return _do_slurm_submit(data)

        def submit_ssh(self, data):
            return _do_ssh_submit(data)

        def cancel(self, cluster, slurm_ids):
            ctx = _registered_clusters[cluster]
            remote_command(ctx.ssh, f"'scancel {' '.join(str(i) for i in slurm_ids)}'", timeout=30)

        def pipeline_log(self, cluster, run_id):
            return f"{_registered_clusters[cluster].remote_folder}/{PIPELINE_RUNS}/{run_id}/pipeline.log"

        def on_submitted(self, pipeline):
            """Start the pipeline log with what was submitted, before the ssh steps start"""
            now = datetime.now().astimezone().isoformat(timespec="seconds")
            steps = pipeline.step_links()

            for cluster in {job.cluster for _, job in steps}:
                lines = [f"{now} pipeline {pipeline.job_id} ({pipeline.name}) submitted on {cluster}"]
                for _, job in steps:
                    if job.cluster != cluster:
                        continue
                    if job.executor == "ssh":
                        what = f"ssh on {job.host}"
                    else:
                        what = f"slurm {job.slurm_jobid}" + (", held" if job.held else "")
                    after = f", after {' '.join(job.after)}" if job.after else ""
                    lines.append(f"{now} [{job.step}] {what} ({job.profile}){after} -> {job.job_id}")

                log = self.pipeline_log(cluster, pipeline.job_id)
                text = "\n".join(lines) + "\n"
                cmd = f"mkdir -p {os.path.dirname(log)} && printf %s {shlex.quote(text)} >> {log}"
                result = remote_command(_registered_clusters[cluster].ssh, shlex.quote(cmd), timeout=30)
                if not result['success']:
                    print(f"Failed to write the pipeline log on {cluster}: {result['stderr']}")

    # Pipeline runs live next to the job folders, the leading dot keeps them out of the job list.
    # Same layout locally and in the remote_folder of the clusters, with relative links:
    #
    #   .pipelines/<run id>/pipeline.json
    #   .pipelines/<run id>/0.install      -> ../../<job id>
    #   .pipelines/<run id>/1.runs/0.runA  -> ../../../<job id>
    #
    PIPELINE_RUNS = ".pipelines"

    def _persist_pipeline_run(pipeline):
        """Write the run file and link every step of the pipeline to its job folder (best effort)"""
        run = pipeline.__json__()
        run_dir = f"{PIPELINE_RUNS}/{pipeline.job_id}"
        steps = pipeline.step_links()

        # Locally: every cluster has its own local folder under the cache
        local_run = safe_path(JOBRUNNER_LOCAL_CACHE, run_dir)
        os.makedirs(local_run, exist_ok=True)
        with open(os.path.join(local_run, "pipeline.json"), "w") as fp:
            json.dump(run, fp, indent=2)

        for path, job in steps:
            try:
                ctx = _registered_clusters[job.cluster]
                link = os.path.join(local_run, *path)
                target = os.path.join(JOBRUNNER_LOCAL_CACHE, ctx.local_folder, job.job_id)
                os.makedirs(os.path.dirname(link), exist_ok=True)
                if os.path.lexists(link):
                    os.unlink(link)
                os.symlink(os.path.relpath(target, os.path.dirname(link)), link)
            except Exception:
                traceback.print_exc()

        # On each cluster: link the jobs it runs
        clusters = {job.cluster for _, job in steps}
        for cluster in clusters:
            ctx = _registered_clusters[cluster]
            commands = []
            for path, job in steps:
                if job.cluster != cluster:
                    continue
                link = "/".join((run_dir,) + path)
                target = "../" * (len(path) + 1) + job.job_id
                commands.append(f"mkdir -p {shlex.quote(os.path.dirname(link))}")
                commands.append(f"ln -sfn {shlex.quote(target)} {shlex.quote(link)}")

            script = f"cd {ctx.remote_folder} && " + " && ".join(commands)
            result = remote_command(ctx.ssh, shlex.quote(script), timeout=30)
            if not result['success']:
                print(f"Failed to link pipeline {pipeline.job_id} on {cluster}: {result['stderr']}")
                continue

            result = _upload_text(ctx.ssh, json.dumps(run, indent=2), f"{ctx.remote_folder}/{run_dir}/pipeline.json")
            if not result['success']:
                print(f"Failed to upload pipeline {pipeline.job_id} on {cluster}: {result['stderr']}")

        return run

    # Runs being submitted: submitting a pipeline takes a while (uploads, ssh steps through the
    # login node), it happens in a thread and the UI polls the run status.
    #   run id -> {"status": submitting | submitted | failed, "error", "name", "started"}
    _pipeline_submissions = {}
    _pipeline_status_cache = {}

    def _submit_pipeline(pipeline):
        entry = _pipeline_submissions[pipeline.job_id]
        try:
            # Submit the jobs, slurm ones first, ssh steps once their held jobs are known
            pipeline.schedule(_JobRunnerScheduler())

            # The jobs are submitted, a failure here must not fail the run
            try:
                _persist_pipeline_run(pipeline)
            except Exception:
                traceback.print_exc()
            entry["status"] = "submitted"
        except Exception as e:
            traceback.print_exc()
            entry["status"] = "failed"
            entry["error"] = str(e)

    def pipeline_definition_run(definition, context):
        # context: reserved for values shared by the jobs of the run
        try:
            pipeline = JobNode.from_json(definition)
            if not isinstance(pipeline, Pipeline):
                pipeline = Pipeline(definition.get("name", "pipeline"), pipeline)

            pipeline.job_id = generate_unique_job_name({"job_name": pipeline.name})
        except Exception as e:
            traceback.print_exc()
            return jsonify({'error': f'Invalid pipeline: {str(e)}'}), 400

        _pipeline_submissions[pipeline.job_id] = {
            "status": "submitting",
            "error": None,
            "name": pipeline.name,
            "started": time.time(),
        }
        threading.Thread(target=_submit_pipeline, args=(pipeline,), daemon=True).start()

        # Returns right away, the progress is at /api/slurm/pipeline/runs/<run_id>
        return jsonify({"success": True, "run_id": pipeline.job_id, "name": pipeline.name})

    def _run_steps(node):
        """The jobs of a run (pipeline.json definition), in order"""
        if node.get("type") == "job":
            return [node]
        return [job for child in node.get("jobs", []) for job in _run_steps(child)]

    # sacct state -> step state; held jobs are PENDING with reason JobHeldUser
    _FINAL_STATES = {"COMPLETED", "FAILED", "DEPENDENCY_FAILED", "CANCELLED", "TIMEOUT",
                     "OUT_OF_MEMORY", "NODE_FAIL", "PREEMPTED", "BOOT_FAIL", "DEADLINE"}

    def _fetch_run_status(run_id, run):
        """State of every step and the pipeline log, one ssh call per cluster"""
        steps = [dict(job) for job in _run_steps(run["definition"])]
        log_parts = []

        for cluster in sorted({job.get("cluster") for job in steps if job.get("cluster")}):
            ctx = _registered_clusters.get(cluster)
            if ctx is None:
                continue
            on_cluster = [job for job in steps if job.get("cluster") == cluster]
            slurm_ids = [str(job["slurm_jobid"]) for job in on_cluster if job.get("slurm_jobid")]

            cmd = [f"cat {ctx.remote_folder}/{PIPELINE_RUNS}/{run_id}/pipeline.log 2>/dev/null", "echo @@STATES@@"]
            for job in on_cluster:
                if job.get("executor") == "ssh":
                    folder = f"{ctx.remote_folder}/{job['job_id']}"
                    # MISSING: the folder of a finished step is removed by the bookkeeping (synced locally first)
                    cmd.append(
                        f"if [ -d {folder} ]; then echo \"{job['job_id']} $(cat {folder}/meta/state 2>/dev/null || echo STARTING)\"; "
                        f"else echo \"{job['job_id']} MISSING\"; fi"
                    )
            if slurm_ids:
                ids = ",".join(slurm_ids)
                cmd.append(f"sacct -X -n -P -o JobID,State,Reason -j {ids} 2>/dev/null")
                # queued jobs: squeue has the pending reason (JobHeldUser), sacct does not
                cmd.append(f"squeue -h -o '%i|%T|%r' -j {ids} 2>/dev/null")

            result = remote_command(ctx.ssh, shlex.quote("; ".join(cmd)), timeout=30)
            if not result['success'] and not result['stdout']:
                for job in on_cluster:
                    job.setdefault("state", "UNKNOWN")
                log_parts.append(f"[{cluster}] could not reach the cluster: {result['stderr'].strip()}")
                continue

            log, _, states = result['stdout'].partition("@@STATES@@\n")
            log_parts.append(log)

            by_job = {}
            by_slurm = {}
            for line in states.splitlines():
                if "|" in line:
                    jid, state, reason = (line.split("|") + ["", ""])[:3]
                    state = state.split()[0] if state else "UNKNOWN"
                    if state == "PENDING" and reason == "JobHeldUser":
                        state = "HELD"
                    by_slurm[jid] = state
                elif line.strip():
                    jid, _, state = line.strip().rpartition(" ")
                    by_job[jid] = state

            for job in on_cluster:
                if job.get("executor") == "ssh":
                    state = by_job.get(job["job_id"], "UNKNOWN")
                    if state == "MISSING":
                        local_state = os.path.join(JOBRUNNER_LOCAL_CACHE, ctx.local_folder, job["job_id"], "meta", "state")
                        try:
                            with open(local_state) as fp:
                                state = fp.read().strip() or "UNKNOWN"
                        except OSError:
                            state = "UNKNOWN"
                    job["state"] = state
                else:
                    job["state"] = by_slurm.get(str(job.get("slurm_jobid")), "SUBMITTED")

        states = [job.get("state", "UNKNOWN") for job in steps]
        if any(st in _FINAL_STATES and st != "COMPLETED" for st in states):
            # a failed step: the run is over once nothing is left running or waiting
            overall = "failed" if all(st in _FINAL_STATES for st in states) else "failing"
        elif states and all(st == "COMPLETED" for st in states):
            overall = "completed"
        else:
            overall = "running"

        return {"state": overall, "steps": steps, "log": "".join(log_parts)}

    @bp.route('/api/slurm/pipeline/runs')
    def api_pipeline_runs():
        """Pipeline runs, most recent first"""
        runs = {}
        root = safe_path(JOBRUNNER_LOCAL_CACHE, PIPELINE_RUNS)
        if os.path.isdir(root):
            for run_id in os.listdir(root):
                path = os.path.join(root, run_id, "pipeline.json")
                if not os.path.exists(path):
                    continue
                try:
                    with open(path) as fp:
                        name = json.load(fp).get("name", run_id)
                except Exception:
                    name = run_id
                runs[run_id] = {"run_id": run_id, "name": name, "started": os.path.getmtime(path), "status": "submitted"}

        for run_id, entry in _pipeline_submissions.items():
            runs[run_id] = {**runs.get(run_id, {}), "run_id": run_id, "name": entry["name"],
                            "started": entry["started"], "status": entry["status"], "error": entry["error"]}

        return jsonify(sorted(runs.values(), key=lambda r: r["started"], reverse=True))

    @bp.route('/api/slurm/pipeline/runs/<string:run_id>')
    def api_pipeline_run_status(run_id):
        """Progress of a run: submission status, state of every step, pipeline log"""
        if not re.fullmatch(r"[A-Za-z0-9._-]+", run_id):
            return jsonify({'error': 'Invalid run id'}), 400

        entry = _pipeline_submissions.get(run_id, {})
        status = entry.get("status", "submitted")
        response = {"run_id": run_id, "status": status, "error": entry.get("error"), "name": entry.get("name")}

        path = safe_path(JOBRUNNER_LOCAL_CACHE, PIPELINE_RUNS, run_id, "pipeline.json")
        if status != "submitted" or not os.path.exists(path):
            if not entry and not os.path.exists(path):
                return jsonify({'error': f'Unknown run {run_id}'}), 404
            return jsonify(response)

        with open(path) as fp:
            run = json.load(fp)
        response["name"] = run.get("name")

        # a few seconds of cache: several viewers poll the same run
        cached = _pipeline_status_cache.get(run_id)
        if cached and time.time() - cached[0] < 5:
            progress = cached[1]
        else:
            try:
                progress = _fetch_run_status(run_id, run)
            except Exception as e:
                traceback.print_exc()
                progress = {"state": "unknown", "steps": _run_steps(run["definition"]), "log": f"error: {e}"}
            _pipeline_status_cache[run_id] = (time.time(), progress)

        response.update(progress)
        return jsonify(response)

    @bp.route('/api/slurm/pipeline/run/<path:name>', methods=['POST'])
    def api_pipeline_run_template(name):
        context = (request.json or {}).get("context", {})

        path = templates.find_pipeline(name)
        if path is None:
            return jsonify({'error': f'Pipeline {name} not found'}), 404
        with open(path, "r") as fp:
            definition = json.load(fp)

        return pipeline_definition_run(definition, context)

    @bp.route('/api/slurm/pipeline/run', methods=['POST'])
    def api_pipeline_run():
        context = request.json.get("context", {})
        definition = request.json["definition"]

        return pipeline_definition_run(definition, context)

    #
    # Agents (MCP server): activity log and job tags
    #
    def _job_dir_of(jr_job_id):
        cluster = _job_cluster(jr_job_id) or _cluster.get()
        return safe_path(os.path.join(JOBRUNNER_LOCAL_CACHE, cluster.local_folder), jr_job_id)

    def _job_slurm_id_of(jr_job_id):
        try:
            with open(os.path.join(_job_dir_of(jr_job_id), "meta", "job_id.txt")) as fp:
                return fp.read().strip() or None
        except Exception:
            return None

    agent_routes(app, bp, _job_dir_of, _job_slurm_id_of)




def jobrunner_result_handler(app):
    # 
    # 
    #
    
    @bp.route('/api/slurm/job/<string:jr_job_id>/runs')
    def api_slurm_job_runs(jr_job_id):
        try:
            return jsonify({})
        except Exception as e:
            return jsonify({'error': str(e)}), 500
