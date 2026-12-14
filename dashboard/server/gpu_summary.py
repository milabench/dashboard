"""GPU summary: materialized view + real-time fallback.

Provides two endpoints:
  GET  /api/gpu/summary          - fast read from materialized view (falls back to live query)
  GET  /api/gpu/summary/live     - always compute the summary live
"""

from flask import jsonify
from sqlalchemy import text

from .materialized_views import GPU_SUMMARY_SELECT, GPU_SUMMARY_VIEW as VIEW_NAME, _view_exists
from dashboard.cli.database.views import create_views, refresh_views


def _rows_to_json(rows):
    return [
        {
            "group_id": row["group_id"],
            "group_label": row["group_label"],
            "n_success": row["n_success"],
            "gpu": row["gpu"],
            "cpu_arch": row["cpu_arch"],
            "exec_id": row["exec_id"],
            "latest_date": row["latest_date"].isoformat() if row["latest_date"] else None,
            "run_name": row["run_name"],
            "pytorch": row["pytorch"],
            "arch": row["arch"],
            "accel_version": row["accel_version"],
            "milabench_tag": row["milabench_tag"],
            "milabench_commit": row["milabench_commit"],
            "contributor": row["contributor"],
            "gpu_count": row["gpu_count"],
            "gpu_memory": row["gpu_memory"],
            "total": row["total"],
            "passed": float(row["passed"]),
            "pass_rate": round(float(row["passed"]) / row["total"], 4) if row["total"] else 0,
        }
        for row in rows
    ]


def _live_query(sqlexec):
    """Compute the GPU summary in real time (no materialized view).

    Runs the exact SELECT behind the materialized view: one row per hardware
    RunGroup, showing its run with the most successful benches (earliest
    wins ties).
    """
    with sqlexec() as sess:
        return sess.execute(text(GPU_SUMMARY_SELECT)).mappings().all()


def refresh_gpu_summary(sqlexec):
    """Refresh the materialized view after new benchmark data is committed."""
    try:
        with sqlexec() as sess:
            refresh_views(sess, [VIEW_NAME])
        return True
    except Exception as err:
        print(f"[gpu_summary] Refresh failed: {err}")
        return False


def gpu_summary_routes(bp, sqlexec):
    """Register GPU summary endpoints on the Flask app."""

    _has_view = False

    def _ensure_view():
        nonlocal _has_view
        try:
            with sqlexec() as sess:
                if _view_exists(sess, VIEW_NAME):
                    _has_view = True
                    print("[gpu_summary] Materialized view found")
                    return
                create_views(sess, [VIEW_NAME])
                _has_view = True
        except Exception as err:
            print(f"[gpu_summary] Could not ensure materialized view: {err}")

    _ensure_view()

    @bp.route('/api/gpu/summary')
    def api_gpu_summary():
        """Read GPU summary - from materialized view if available, otherwise live."""
        if _has_view:
            with sqlexec() as sess:
                rows = sess.execute(text(f"SELECT * FROM {VIEW_NAME}")).mappings().all()
        else:
            rows = _live_query(sqlexec)

        return jsonify(_rows_to_json(rows))

    @bp.route('/api/gpu/summary/live')
    def api_gpu_summary_live():
        """Always compute the GPU summary in real time."""
        rows = _live_query(sqlexec)
        return jsonify(_rows_to_json(rows))
