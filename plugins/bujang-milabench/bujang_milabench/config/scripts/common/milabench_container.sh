#!/bin/bash
#SBATCH --nodes=1
#SBATCH --ntasks-per-node=1
#SBATCH --exclusive
#SBATCH --time=8:00:00
#
# milabench in its container image: prepare then run, in one job, nothing to install on the cluster but
# podman (or docker). The same script on every cluster where the compute nodes run containers.
#
# Shows:
#   - the image holds milabench and the virtualenvs of the benchmarks; the data, the cache and the runs are
#     mounted from the scratch (~/<MILABENCH_DIR>/container/), so the next jobs download nothing
#   - prepare needs internet (the image's own data download); PREPARE=0 skips it once the data is there
#   - the run is written on the node and synced back while it runs, the job page plots it like a run of
#     milabench_run.sh: output/runs/<RUN_PREFIX>.<job id>/, output/report.txt
#   - the gated models need a Hugging Face token: the secret HF_TOKEN (Settings > Secrets)
#
# Change: IMAGE (its tag is the milabench version and the accelerator), SELECT, RUNTIME.

# ---- Arguments
# milabench image
export IMAGE=ghcr.io/mila-iqia/milabench:cuda-nightly
# podman or docker
export RUNTIME=podman
# benchmarks, comma separated (empty: every benchmark of the image's suite)
export SELECT=""
# 1: download the data first (needs internet), 0: it is there already
export PREPARE=1
# the run is named <RUN_PREFIX>.<slurm job id>
export RUN_PREFIX=container
# folder of the data, cache and runs on the scratch, relative to your home (or absolute)
export MILABENCH_DIR=scratch/milabench
# Hugging Face token of the gated models (a secret, never written in the job folder)
export HF_TOKEN="{{ secrets.HF_TOKEN }}"
# the name of the job in the job list, {NAME} is the value of the argument NAME
export BUJANG_JOB_LABEL="milabench container {SELECT}"

# {START}
set -euo pipefail

# ---- Script
case $MILABENCH_DIR in /*) SHARED=$MILABENCH_DIR/container ;; *) SHARED=$HOME/$MILABENCH_DIR/container ;; esac
RESULTS=$BUJANG_TMP_DIR/output   # on the node, synced back while the job runs, copied to output/ at the end
RUN_NAME=$RUN_PREFIX.${SLURM_JOB_ID:-$BUJANG_JOB_ID}
mkdir -p "$SHARED/data" "$SHARED/cache" "$RESULTS/runs"

options=(--rm --ipc=host --security-opt=label=disable -e HF_TOKEN -e MILABENCH_HF_TOKEN="$HF_TOKEN"
    -v "$SHARED/data:/milabench/envs/data" -v "$SHARED/cache:/milabench/envs/cache"
    -v "$RESULTS/runs:/milabench/envs/runs")
# the GPUs of the job: CDI devices for podman, --gpus for docker
if [ "$RUNTIME" = docker ]; then options+=(--gpus all); else options+=(--device nvidia.com/gpu=all); fi
args=()
if [ -n "$SELECT" ]; then args+=(--select "$SELECT"); fi

"$RUNTIME" pull "$IMAGE"
if [ "$PREPARE" = 1 ]; then
    "$RUNTIME" run "${options[@]}" "$IMAGE" /milabench/.env/bin/milabench prepare "${args[@]}"
fi
status=0
"$RUNTIME" run "${options[@]}" -e HF_HUB_OFFLINE=1 "$IMAGE" \
    /milabench/.env/bin/milabench run --run-name "$RUN_NAME" "${args[@]}" || status=$?
"$RUNTIME" run "${options[@]}" "$IMAGE" \
    /milabench/.env/bin/milabench report --runs "/milabench/envs/runs/$RUN_NAME" > "$RESULTS/report.txt" 2>&1 || true
cat "$RESULTS/report.txt"

cp -r "$RESULTS/." "$BUJANG_OUTPUT_DIR/"
rm -rf "$RESULTS"
[ "$status" = 0 ] || exit "$status"

# {END}
