# bujang-milabench

[bujang](https://github.com/milabench/bujang) plugin for [milabench](https://github.com/milabench/milabench): job templates for its
tasks, the node profiles of the benchmark runs, and the views of a milabench run on the job page. It goes on top
of [bujang-mila](https://github.com/milabench/bujang/tree/main/plugins/bujang-mila), whose clusters it uses.

```bash
pip install -e plugins/bujang-milabench     # from the dashboard checkout; brings bujang-mila
```

## Job templates

One template per task, the same on every cluster (`bujang_milabench/config/scripts/common/`). Their arguments
are the form of the Submit page; read their header for what they do and what to change.

| Template | Task |
|---|---|
| `milabench_prepare.sh` | install the benchmarks and download their data into an environment, once (needs internet, no GPU) |
| `milabench_run.sh` | run the suite, or the benchmarks of `SELECT`, on the nodes of the job (one node or more: the profile decides) |
| `milabench_sweep.sh` | batch size sweep of some benchmarks, a run per batch size, and the scaling file of the sizer |
| `milabench_container.sh` | prepare and run in the milabench image (podman or docker), nothing installed on the cluster |

An *environment* is a folder on the scratch, `~/<MILABENCH_DIR>/envs/<ENV_NAME>`: the milabench checkout, its
virtualenv and `MILABENCH_BASE` (the virtualenvs of the benchmarks, the data). Prepare it once, then every run
of the cluster uses it by its `ENV_NAME`; keep several (branches, suites) under other names.

Each cluster has a `<cluster>_milabench` pipeline: `milabench_prepare.sh` where there is internet (the data mover
of rorqual, tamia, trillium-gpu and lynx, a CPU job on mila, fir and nibi), then `milabench_run.sh` on a full GPU
node, offline where the compute nodes have no internet. Copy one and change its profiles for other GPUs.

The gated models need a Hugging Face token: add the secret `HF_TOKEN` (Settings > Secrets) before submitting
`milabench_prepare.sh` or `milabench_container.sh`.

## Profiles

`bujang_milabench/config/profiles/mila.yaml`: the Mila node requests of the benchmarks that bujang-mila has no
profile for, as `mila/<group>/<profile>`: `milabench` (the A100 80GB nodes of the milabench partition), `l40s`
(full L40S nodes), `staff-idt` (H100, V100, RTX8000). The other clusters use the profiles of bujang-mila
(`lynx/b200/1x8xB200`, `trillium-gpu/b200/8-gpu`, ...).

## Job page

The `.data` files of a run (`<bench>.D<n>.data`, the voir events of a benchmark on a GPU) are read as the
events `rate`, `loss`, `gpu` (a row per GPU), `progress`, `torchmem`, `process` and `log` (the output of the
benchmark), each row with its `bench` and `device` (`bujang_milabench/processor.py`). Any job with such files
gets the milabench Overview (`config/layouts/milabench.yaml`): the progress of each benchmark, its rate
(items/s, what milabench scores), the GPUs, the loss and the logs.

The runs of the templates are in `output/runs/`; `runs/` at the root of a job folder (where older scripts
put them) is read too (`artifact_dirs: [output, runs]`, `config/settings.yaml`).
