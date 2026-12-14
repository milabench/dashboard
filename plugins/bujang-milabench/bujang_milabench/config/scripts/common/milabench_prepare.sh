#!/bin/bash
#SBATCH --nodes=1
#SBATCH --ntasks-per-node=1
#SBATCH --time=12:00:00
#
# milabench: install the benchmarks and download their data (models, datasets), once per environment. The same
# script on every cluster; step 1 of the <cluster>_milabench pipelines.
#
# Shows:
#   - an environment is a folder on the scratch of the cluster, ~/<MILABENCH_DIR>/envs/<ENV_NAME>: the
#     milabench checkout, its virtualenv and MILABENCH_BASE (the virtualenvs of the benchmarks, data/,
#     cache/). milabench_run.sh, milabench_sweep.sh use it by its ENV_NAME, from any job of the cluster
#   - it needs internet, not a GPU: run it on the data mover of the cluster (ssh step, the profile
#     <cluster>/datamover/datamover) where the compute nodes have no internet, else in a CPU job
#   - running it again updates the checkout to MILABENCH_BRANCH and installs / downloads what is missing;
#     FORCE=1 reinstalls the virtualenvs. Two jobs on one environment: the second waits for the first
#   - the gated models need a Hugging Face token: the secret HF_TOKEN (Settings > Secrets)
#   - output/prepared.txt: what the environment holds (commit, config, selection)
#
# Change: MILABENCH_BRANCH / CONFIG / SELECT for what you benchmark, ENV_NAME to keep several environments.

# ---- Arguments
# git repository of milabench
export MILABENCH_REPO=https://github.com/milabench/milabench.git
# its branch (or tag)
export MILABENCH_BRANCH=main
# name of the environment, the runs use it by this name
export ENV_NAME=main
# benchmark suite, relative to the milabench checkout (config/all.yaml: every benchmark)
export CONFIG=config/standard.yaml
# benchmarks to install, comma separated (empty: every benchmark of CONFIG)
export SELECT=""
# accelerator of the cluster: cuda, rocm, xpu, hpu or cpu
export GPU_ARCH=cuda
# versions given to milabench install --set (e.g. "cuda=132 torch=2.15.0"), empty: the pinned ones
export VERSIONS=""
# python of the virtualenvs
export PYTHON_VERSION=3.12
# 1: reinstall the virtualenvs from scratch
export FORCE=0
# folder of the environments on the scratch, relative to your home (or absolute)
export MILABENCH_DIR=scratch/milabench
# Hugging Face token of the gated models (a secret, never written in the job folder)
export HF_TOKEN="{{ secrets.HF_TOKEN }}"
# the name of the job in the job list, {NAME} is the value of the argument NAME
export BUJANG_JOB_LABEL="milabench prepare {ENV_NAME} {SELECT}"

# {START}
set -euo pipefail

# ---- Script
# the same folder for the ssh steps and the Slurm jobs ($SCRATCH is not set in both)
case $MILABENCH_DIR in /*) ROOT=$MILABENCH_DIR ;; *) ROOT=$HOME/$MILABENCH_DIR ;; esac
ENV=$ROOT/envs/$ENV_NAME
SOURCE=$ENV/milabench
VENV=$ENV/venv
export MILABENCH_BASE=$ENV/base
export MILABENCH_CONFIG=$SOURCE/$CONFIG
export MILABENCH_GPU_ARCH=$GPU_ARCH
export MILABENCH_HF_TOKEN=$HF_TOKEN
MILABENCH_USE_TOML_DEPS=1
PYTHONUNBUFFERED=1
export MILABENCH_USE_TOML_DEPS PYTHONUNBUFFERED

# uv, its python and its cache on the scratch: the compute nodes see them, the next environments reuse them
export PATH="$HOME/.local/bin:$ROOT/.uv/bin:$PATH"
export UV_CACHE_DIR=$ROOT/.uv/cache UV_PYTHON_INSTALL_DIR=$ROOT/.uv/python

args=(--config "$MILABENCH_CONFIG" --base "$MILABENCH_BASE")
if [ -n "$SELECT" ]; then args+=(--select "$SELECT"); fi
install_args=()
if [ "$FORCE" = 1 ]; then install_args+=(--force); fi
read -ra versions <<< "$VERSIONS"
if [ "${#versions[@]}" -gt 0 ]; then install_args+=(--set "${versions[@]}"); fi

prepare() {
    command -v uv >/dev/null ||
        curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$ROOT/.uv/bin" UV_NO_MODIFY_PATH=1 sh

    if [ -d "$SOURCE/.git" ]; then
        git -C "$SOURCE" fetch --quiet origin "$MILABENCH_BRANCH"
        git -C "$SOURCE" checkout --quiet -f -B "$MILABENCH_BRANCH" FETCH_HEAD
    else
        git clone --quiet -b "$MILABENCH_BRANCH" "$MILABENCH_REPO" "$SOURCE"
    fi

    if [ "$FORCE" = 1 ]; then rm -rf "$VENV"; fi
    if [ ! -x "$VENV/bin/python" ]; then
        uv venv --quiet --python "$PYTHON_VERSION" --python-preference only-managed "$VENV"
    fi
    uv pip install --quiet --python "$VENV/bin/python" -e "$SOURCE[$GPU_ARCH]"

    # shellcheck disable=SC1091
    source "$VENV/bin/activate"
    milabench install "${args[@]}" "${install_args[@]}"
    milabench prepare "${args[@]}"

    {
        echo "repo=$MILABENCH_REPO"
        echo "branch=$MILABENCH_BRANCH"
        echo "commit=$(git -C "$SOURCE" rev-parse HEAD)"
        echo "config=$CONFIG"
        echo "select=$SELECT"
        echo "arch=$GPU_ARCH"
        echo "versions=$VERSIONS"
        echo "prepared=$(date -Iseconds)"
    } > "$ENV/prepared"
}

# one job at a time on an environment (mkdir is atomic on every filesystem, flock is not on all the
# network ones); a lock older than a day is left by a job that was killed: taken over
mkdir -p "$ENV"
lock=$ENV/.prepare.lock
until mkdir "$lock" 2>/dev/null; do
    if [ -n "$(find "$lock" -maxdepth 0 -mmin +1440 2>/dev/null)" ]; then rmdir "$lock" 2>/dev/null || true; continue; fi
    echo "waiting for the job preparing $ENV"
    sleep 30
done
status=0
# in the background so that set -e still stops it at the first error, and the lock is released after
prepare &
wait $! || status=$?
rmdir "$lock"

if [ -f "$ENV/prepared" ]; then cp "$ENV/prepared" "$BUJANG_OUTPUT_DIR/prepared.txt"; fi
[ "$status" = 0 ] || exit "$status"

# {END}
