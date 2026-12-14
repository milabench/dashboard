"""Regroup runs, rebuild gpu_summary_mv: one row per hardware RunGroup

The "Latest GPU runs" view now keeps standard-config runs only (config group
"baseline"), partitions them by hardware RunGroup and shows, per group, the
run with the most successful benches (earliest on ties).

It relies on the grouping being right, so every run is regrouped first:

* config: a run whose benches match no suite is "custom", not "baseline"
  (pushes used to be grouped before their packs existed, so all of them
  ended up "baseline")
* hardware: GPU product aliases (MI355 OAM == MI355X) share one group
* each run keeps a single group per strategy (stale memberships removed)

The view's columns changed (group_id, group_label, n_success), so it is
dropped and recreated from the current definition in materialized_views.py.

Revision ID: b5c6d7e8f9a0
Revises: a7b3c9d2e1f4
Create Date: 2026-12-14 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.orm import Session


revision: str = 'b5c6d7e8f9a0'
down_revision: Union[str, None] = 'a7b3c9d2e1f4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

VIEW = "gpu_summary_mv"
# App role owns the view so the dashboard can REFRESH it after a push.
OWNER = "milabench_write"
READERS = ("milabench_write", "milabench_read", "milabench_migration")


def _regroup(conn) -> None:
    from dashboard.server.database.grouping import _load_suite_benchmark_sets, assign_groups

    if not _load_suite_benchmark_sets():
        # without them every suite run would be regrouped as plain "baseline"
        raise RuntimeError("milabench suite configs could not be loaded: cannot regroup runs")

    execs = conn.execute(sa.text("SELECT _id, meta FROM execs ORDER BY _id")).all()
    print(f"[migration] regrouping {len(execs)} run(s)")
    with Session(bind=conn) as sess:
        for exec_id, meta in execs:
            assign_groups(exec_id, meta or {}, sess)


def _existing_roles(conn, roles):
    rows = conn.execute(
        sa.text("SELECT rolname FROM pg_roles WHERE rolname = ANY(:roles)"),
        {"roles": list(roles)},
    )
    return {r[0] for r in rows}


def upgrade() -> None:
    from dashboard.server.materialized_views import VIEWS

    conn = op.get_bind()
    _regroup(conn)

    defn = VIEWS[VIEW]
    op.execute(f"DROP MATERIALIZED VIEW IF EXISTS {VIEW}")
    op.execute(defn["sql"])
    for idx in defn["indexes"]:
        op.execute(idx)

    roles = _existing_roles(conn, READERS)
    if OWNER in roles:
        op.execute(f'ALTER MATERIALIZED VIEW {VIEW} OWNER TO "{OWNER}"')
    if roles:
        op.execute(f"GRANT SELECT ON {VIEW} TO " + ", ".join(f'"{r}"' for r in sorted(roles)))


def downgrade() -> None:
    # Regrouping is not undone (it only corrects memberships). The previous
    # view definition is not kept: drop it and let the server's startup
    # (gpu_summary._ensure_view) recreate whatever it ships with.
    op.execute(f"DROP MATERIALIZED VIEW IF EXISTS {VIEW}")
