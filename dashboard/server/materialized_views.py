"""Materialized view definitions and management.

Provides a registry of all materialized views used by the dashboard,
plus helpers to create, refresh, and drop them - usable from both
the server startup path and the CLI.
"""

from sqlalchemy import text


VIEWS = {}


def register_view(name, sql, indexes=None, expected_columns=None):
    """Register a materialized view definition."""
    VIEWS[name] = {
        "sql": sql,
        "indexes": indexes or [],
        "expected_columns": set(expected_columns) if expected_columns else None,
    }


def _view_exists(sess, name):
    result = sess.execute(
        text("SELECT 1 FROM pg_matviews WHERE matviewname = :name"),
        {"name": name},
    )
    return result.scalar() is not None


def _view_columns(sess, name):
    """Return the set of column names for a materialized view."""
    result = sess.execute(
        text(
            "SELECT attname FROM pg_attribute "
            "WHERE attrelid = :name::regclass AND attnum > 0 AND NOT attisdropped"
        ),
        {"name": name},
    )
    return {row[0] for row in result}


def _view_schema_ok(sess, name, defn):
    """Check if the existing view has the expected columns."""
    expected = defn.get("expected_columns")
    if expected is None:
        return True
    actual = _view_columns(sess, name)
    missing = expected - actual
    if missing:
        print(f"[matview] {name} is missing columns: {missing}")
        return False
    return True



GPU_SUMMARY_VIEW = "gpu_summary_mv"

# Standard-config runs only (config RunGroup "baseline"), one row per
# *hardware* RunGroup (see database/grouping.py: GPU product ×
# count × memory × CPU brand/count × OS arch). Within a group, the run shown
# is the one with the most successfully-run benchmarks; ties go to the
# *earliest* run. A bench counts as successful when at least one of its
# (non-invalidated) worker packs ended "done"/"early_stop" and recorded a
# "rate" metric — same rule as grouping.pack_status_by_exec, so a
# `milabench prepare` push (all packs "done", no rates) never wins.
#
# Shared verbatim by the materialized view and the live fallback
# (gpu_summary._live_query) so both always pick the same run.
# Execs with no hardware group yet need `dashboard db groups backfill`.
GPU_SUMMARY_SELECT = """
    WITH hw_group AS (
        SELECT m.exec_id, g._id AS group_id, g.label AS group_label,
               -- canonical product name (aliases resolved by grouping.py)
               g.meta -> 'gpu_products' ->> 0 AS gpu
        FROM run_group_members m
        JOIN run_groups g ON g._id = m.group_id
        WHERE g.strategy = 'hardware'
    ),
    standard_config AS (
        -- standard runs only: config group "baseline" (no sizer override,
        -- default all.yaml suite); resized / optimized / other-suite
        -- (training, inference, custom, ...) runs are left out
        SELECT m.exec_id
        FROM run_group_members m
        JOIN run_groups g ON g._id = m.group_id
        WHERE g.strategy = 'config'
          AND g.meta ->> 'kind' = 'baseline'
          AND g.meta ->> 'suite' IS NULL
    ),
    exec_base AS (
        SELECT
            e._id,
            e.name,
            e.created_time,
            hw.group_id,
            hw.group_label,
            hw.gpu,
            coalesce(e.meta -> 'os' ->> 'machine', 'unknown') AS cpu_arch,
            (SELECT count(*) FROM json_object_keys(e.meta -> 'accelerators' -> 'gpus')) AS gpu_count,
            (e.meta -> 'accelerators' -> 'gpus' -> '0' -> 'memory' ->> 'total')::float AS gpu_memory
        FROM execs e
        JOIN hw_group hw ON hw.exec_id = e._id
        JOIN standard_config sc ON sc.exec_id = e._id
        WHERE e.visibility = 0
          AND e.invalidated = false
          AND (e.meta -> 'accelerators' -> 'gpus' -> '0' ->> 'product') IS NOT NULL
          AND (e.meta -> 'accelerators' -> 'gpus' -> '0' ->> 'product') != 'null'
    ),
    bench_success AS (
        SELECT p.exec_id, count(DISTINCT p.name) AS n_success
        FROM packs p
        WHERE p.exec_id IN (SELECT _id FROM exec_base)
          AND p.invalidated = false
          AND p.status IN ('done', 'early_stop')
          AND EXISTS (
              SELECT 1 FROM metrics mt
              WHERE mt.pack_id = p._id AND mt.name = 'rate'
          )
        GROUP BY p.exec_id
    ),
    ranked AS (
        SELECT
            eb.*,
            coalesce(bs.n_success, 0) AS n_success,
            row_number() OVER (
                PARTITION BY eb.group_id
                ORDER BY coalesce(bs.n_success, 0) DESC, eb.created_time ASC, eb._id ASC
            ) AS rn
        FROM exec_base eb
        LEFT JOIN bench_success bs ON bs.exec_id = eb._id
    ),
    best AS (
        SELECT group_id, group_label, gpu, cpu_arch, gpu_count, gpu_memory,
               _id AS exec_id, created_time AS latest_date, name AS run_name, n_success
        FROM ranked WHERE rn = 1
    ),
    bench_status AS (
        SELECT exec_id, name AS bench,
               avg(CASE WHEN status IN ('done', 'early_stop') THEN 1.0 ELSE 0.0 END) AS pass_rate
        FROM packs
        WHERE exec_id IN (SELECT exec_id FROM best)
          AND invalidated = false
        GROUP BY exec_id, name
    )
    SELECT
        b.group_id,
        b.group_label,
        b.gpu,
        b.cpu_arch,
        b.gpu_count,
        b.gpu_memory,
        b.exec_id,
        b.latest_date,
        b.run_name,
        b.n_success,
        e.meta -> 'pytorch' ->> 'torch' AS pytorch,
        e.meta -> 'accelerators' ->> 'arch' AS arch,
        -- Prefer torch.version.cuda / .hip (always set by milabench); fall back to
        -- build_settings which often lack HIP_VERSION on ROCm builds.
        -- nullif(..., 'null') drops JSON-null values that cast to the text 'null'.
        coalesce(
            nullif(nullif(e.meta -> 'pytorch' ->> 'cuda', ''), 'null'),
            nullif(nullif(e.meta -> 'pytorch' ->> 'hip', ''), 'null'),
            nullif(nullif(e.meta -> 'pytorch' -> 'build_settings' ->> 'CUDA_VERSION', ''), 'null'),
            nullif(nullif(e.meta -> 'pytorch' -> 'build_settings' ->> 'HIP_VERSION', ''), 'null')
        ) AS accel_version,
        e.meta -> 'milabench' ->> 'tag' AS milabench_tag,
        e.meta -> 'milabench' ->> 'commit' AS milabench_commit,
        e.meta ->> 'contributor' AS contributor,
        count(bs.bench) AS total,
        coalesce(round(sum(bs.pass_rate)::numeric, 2), 0) AS passed
    FROM best b
    JOIN execs e ON e._id = b.exec_id
    LEFT JOIN bench_status bs ON bs.exec_id = b.exec_id
    GROUP BY b.group_id, b.group_label, b.gpu, b.cpu_arch, b.gpu_count, b.gpu_memory,
             b.exec_id, b.latest_date, b.run_name, b.n_success,
             pytorch, arch, accel_version, milabench_tag, milabench_commit, contributor
    ORDER BY b.gpu, b.cpu_arch, b.group_label
"""

register_view(
    GPU_SUMMARY_VIEW,
    f"CREATE MATERIALIZED VIEW IF NOT EXISTS {GPU_SUMMARY_VIEW} AS {GPU_SUMMARY_SELECT}",
    indexes=[
        f"CREATE UNIQUE INDEX IF NOT EXISTS {GPU_SUMMARY_VIEW}_exec_id ON {GPU_SUMMARY_VIEW} (exec_id)",
    ],
    expected_columns=[
        "group_id", "group_label",
        "gpu", "cpu_arch", "gpu_count", "gpu_memory",
        "exec_id", "latest_date", "run_name", "n_success",
        "pytorch", "arch", "accel_version",
        "milabench_tag", "milabench_commit", "contributor",
        "total", "passed",
    ],
)
