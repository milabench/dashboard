#!/bin/bash
#SBATCH --nodes=1
#SBATCH --ntasks-per-node=1
#SBATCH --exclusive
#SBATCH --time=8:00:00
#
# milabench: batch size sweep of some benchmarks, one run per batch size, in one job. The same script on every
# cluster, with an environment of milabench_prepare.sh.
#
# Shows:
#   - each batch size of BATCH_SIZES is a run of its own, <RUN_PREFIX>.bs<size>.<job id>; a batch size that
#     does not fit (out of memory) fails its run, the next ones still run
#   - the sizer of milabench records the memory used at each batch size: output/scaling.yaml, the scaling
#     file a later run can size from (MILABENCH_SIZER_CONFIG, MILABENCH_SIZER_AUTO=1)
#   - AUTO=1 runs once instead, with the batch size milabench picks to fill CAPACITY of each GPU
#   - the job page compares the runs: the rate (items/s) of each benchmark per batch size
#
# Change: SELECT (keep it short: every batch size runs every benchmark), BATCH_SIZES, ENV_NAME.

# ---- Arguments
# the environment of milabench_prepare.sh (its ENV_NAME)
export ENV_NAME=main
# benchmark suite, relative to the milabench checkout
export CONFIG=config/standard.yaml
# benchmarks of the sweep, comma separated
export SELECT=resnet50
# batch sizes, space separated
export BATCH_SIZES="32 64 128 256"
# 1: one run with the batch size milabench picks for CAPACITY (BATCH_SIZES left aside)
export AUTO=0
# memory of a GPU the automatic batch size aims for (AUTO=1), e.g. "80000 MiB" or "90%"
export CAPACITY="90%"
# 1: compute nodes without internet, every library offline
export OFFLINE=0
# the runs are named <RUN_PREFIX>.bs<size>.<slurm job id>
export RUN_PREFIX=sweep
# folder of the environments on the scratch, relative to your home (or absolute)
export MILABENCH_DIR=scratch/milabench
# the name of the job in the job list, {NAME} is the value of the argument NAME
export BUJANG_JOB_LABEL="milabench sweep {SELECT} bs={BATCH_SIZES}"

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
# the memory used at each batch size
export MILABENCH_SIZER_SAVE=$RESULTS/scaling.yaml
JOB=${SLURM_JOB_ID:-$BUJANG_JOB_ID}

if [ "$OFFLINE" = 1 ]; then
    HF_HUB_OFFLINE=1 HF_DATASETS_OFFLINE=1 TRANSFORMERS_OFFLINE=1 UV_OFFLINE=1 PIP_NO_INDEX=1 WANDB_MODE=offline
    export HF_HUB_OFFLINE HF_DATASETS_OFFLINE TRANSFORMERS_OFFLINE UV_OFFLINE PIP_NO_INDEX WANDB_MODE
    unset ALL_PROXY all_proxy HTTPS_PROXY https_proxy HTTP_PROXY http_proxy
fi

mkdir -p "$MILABENCH_DIRS_RUNS"
milabench slurm system > "$RESULTS/system.yaml"
args=(--config "$MILABENCH_CONFIG" --base "$MILABENCH_BASE" --system "$RESULTS/system.yaml" --select "$SELECT")
nvidia-smi -L || true

failed=0
if [ "$AUTO" = 1 ]; then
    MILABENCH_SIZER_AUTO=1 MILABENCH_SIZER_CAPACITY="$CAPACITY" \
        milabench run "${args[@]}" --run-name "$RUN_PREFIX.auto.$JOB" || failed=1
else
    read -ra sizes <<< "$BATCH_SIZES"
    for size in "${sizes[@]}"; do
        echo "== batch size $size"
        MILABENCH_SIZER_BATCH_SIZE=$size \
            milabench run "${args[@]}" --run-name "$RUN_PREFIX.bs$size.$JOB" || failed=$((failed + 1))
    done
fi
milabench report --config "$MILABENCH_CONFIG" --runs "$MILABENCH_DIRS_RUNS"/* > "$RESULTS/report.txt" 2>&1 || true
cat "$RESULTS/report.txt"
echo "$failed run(s) failed"

cp -r "$RESULTS/." "$BUJANG_OUTPUT_DIR/"
rm -rf "$RESULTS"

# {END}
