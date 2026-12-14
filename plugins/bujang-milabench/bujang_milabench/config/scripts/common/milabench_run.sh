#!/bin/bash
#SBATCH --nodes=1
#SBATCH --ntasks-per-node=1
#SBATCH --exclusive
#SBATCH --time=4:00:00
#
# milabench: run the benchmarks of an environment (milabench_prepare.sh) on the nodes of the job. The same script
# on every cluster; step 2 of the <cluster>_milabench pipelines.
#
# Shows:
#   - the whole suite of the environment, or the benchmarks of SELECT (one benchmark: SELECT=resnet50)
#   - one node or more: the profile decides (a 2x8 GPU profile runs the multi-node benchmarks,
#     SELECT=multinode); `milabench slurm system` describes the nodes of the job to milabench
#   - nothing is installed nor downloaded: OFFLINE=1 where the compute nodes have no internet keeps every
#     library from trying (Hugging Face, pip, wandb)
#   - the run is written on the node ($BUJANG_TMP_DIR/output) and synced back while it runs: the job page
#     plots the rates, GPUs and progress of each benchmark (the milabench plugin reads the .data files)
#   - output/runs/<RUN_PREFIX>.<job id>/: the run (<bench>.D<n>.data, one per benchmark and GPU),
#     output/report.txt: the milabench report (score, rates per benchmark), output/system.yaml
#
# Change: ENV_NAME to the environment you prepared, SELECT / EXTRA_ARGS for what you run.

# ---- Arguments
# the environment of milabench_prepare.sh (its ENV_NAME)
export ENV_NAME=main
# benchmark suite, relative to the milabench checkout (the one the environment was prepared for)
export CONFIG=config/standard.yaml
# benchmarks to run, comma separated (empty: every benchmark of CONFIG)
export SELECT=""
# benchmarks to leave out, comma separated
export EXCLUDE=""
# more arguments of milabench run, space separated (--override key=value, --repeat 2)
export EXTRA_ARGS=""
# 1: compute nodes without internet, every library offline
export OFFLINE=0
# the run is named <RUN_PREFIX>.<slurm job id>
export RUN_PREFIX=milabench
# folder of the environments on the scratch, relative to your home (or absolute)
export MILABENCH_DIR=scratch/milabench
# the name of the job in the job list, {NAME} is the value of the argument NAME
export BUJANG_JOB_LABEL="milabench run {RUN_PREFIX} {SELECT}"

# {START}
set -euo pipefail

# ---- Script
# the same folder for the ssh steps and the Slurm jobs ($SCRATCH is not set in both)
case $MILABENCH_DIR in /*) ROOT=$MILABENCH_DIR ;; *) ROOT=$HOME/$MILABENCH_DIR ;; esac
ENV=$ROOT/envs/$ENV_NAME
if [ ! -f "$ENV/prepared" ]; then
    echo "no milabench environment in $ENV: run milabench_prepare.sh with ENV_NAME=$ENV_NAME first" >&2
    exit 1
fi
# shellcheck disable=SC1091
source "$ENV/venv/bin/activate"
export MILABENCH_BASE=$ENV/base
export MILABENCH_CONFIG=$ENV/milabench/$CONFIG
MILABENCH_GPU_ARCH=$(sed -n 's/^arch=//p' "$ENV/prepared")
export MILABENCH_GPU_ARCH
MILABENCH_USE_TOML_DEPS=1
PYTHONUNBUFFERED=1
export MILABENCH_USE_TOML_DEPS PYTHONUNBUFFERED
RESULTS=$BUJANG_TMP_DIR/output   # on the node, synced back while the job runs, copied to output/ at the end
export MILABENCH_DIRS_RUNS=$RESULTS/runs
RUN_NAME=$RUN_PREFIX.${SLURM_JOB_ID:-$BUJANG_JOB_ID}

if [ "$OFFLINE" = 1 ]; then
    HF_HUB_OFFLINE=1 HF_DATASETS_OFFLINE=1 TRANSFORMERS_OFFLINE=1 UV_OFFLINE=1 PIP_NO_INDEX=1 WANDB_MODE=offline
    export HF_HUB_OFFLINE HF_DATASETS_OFFLINE TRANSFORMERS_OFFLINE UV_OFFLINE PIP_NO_INDEX WANDB_MODE
    # the SOCKS proxy of the job (proxy: true clusters) is of no use offline, and huggingface_hub fails on it
    unset ALL_PROXY all_proxy HTTPS_PROXY https_proxy HTTP_PROXY http_proxy
fi

args=(--config "$MILABENCH_CONFIG" --base "$MILABENCH_BASE")
if [ -n "$SELECT" ]; then args+=(--select "$SELECT"); fi
if [ -n "$EXCLUDE" ]; then args+=(--exclude "$EXCLUDE"); fi
read -ra extra <<< "$EXTRA_ARGS"

mkdir -p "$MILABENCH_DIRS_RUNS"
cp "$ENV/prepared" "$RESULTS/prepared.txt"
# the nodes of the job and their GPUs
milabench slurm system > "$RESULTS/system.yaml"
nvidia-smi -L || true

status=0
milabench run "${args[@]}" --system "$RESULTS/system.yaml" --run-name "$RUN_NAME" "${extra[@]}" || status=$?
milabench report --config "$MILABENCH_CONFIG" --runs "$MILABENCH_DIRS_RUNS/$RUN_NAME" > "$RESULTS/report.txt" 2>&1 || true
cat "$RESULTS/report.txt"

cp -r "$RESULTS/." "$BUJANG_OUTPUT_DIR/"
rm -rf "$RESULTS"
[ "$status" = 0 ] || exit "$status"

# {END}
