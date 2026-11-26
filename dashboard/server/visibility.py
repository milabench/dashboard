"""Run visibility helpers (public vs private / share-token access)."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy
from sqlalchemy import select

from dashboard.server.database.models import Exec, Pack

VISIBILITY_PUBLIC = 0
VISIBILITY_PRIVATE = 1


def public_exec_filter():
    """SQLAlchemy filter clause: public, non-invalidated runs only.

    Every read/aggregation path (breakdown, gpu_summary, run_groups,
    scaling_live_compute, bench_doc, the pivot/summary views in view.py, ...)
    uses this as its base Exec condition, so excluding invalidated runs here
    propagates everywhere at once — see database/invalidation.py for how
    Exec.invalidated gets set.
    """
    return sqlalchemy.and_(Exec.visibility == VISIBILITY_PUBLIC, Exec.invalidated.is_(False))


def visible_exec_clause(visibility=VISIBILITY_PUBLIC, allowed_private=()):
    """SQLAlchemy clause: ``Exec.visibility == visibility``, plus an explicit
    bypass for ``allowed_private`` exec ids.

    The visibility filter is always applied; ``allowed_private`` only adds
    the specific runs the caller has already authorized (e.g. resolved from
    a share token), so a private run that was not shared can never leak
    through this clause.
    """
    clause = Exec.visibility == visibility
    allowed = [int(x) for x in allowed_private or ()]
    if allowed:
        clause = sqlalchemy.or_(clause, Exec._id.in_(allowed))
    return clause


def valid_pack_filter():
    """SQLAlchemy filter clause: non-invalidated packs only.

    Companion to public_exec_filter() for the finer-grained case — a bug
    that only tainted one benchmark within an otherwise-fine run. Apply
    alongside public_exec_filter() wherever Pack rows are aggregated.
    """
    return Pack.invalidated.is_(False)


def is_public(exec_row: Exec | None) -> bool:
    if exec_row is None:
        return False
    return (exec_row.visibility or VISIBILITY_PUBLIC) == VISIBILITY_PUBLIC


def can_access_by_id(exec_row: Exec | None) -> bool:
    """Numeric exec id access is allowed only for public runs."""
    return is_public(exec_row)


def lookup_by_share_token(sess, token: str | None) -> Exec | None:
    if not token:
        return None
    return sess.execute(
        select(Exec).where(Exec.share_token == token)
    ).scalar_one_or_none()


def require_public_exec(sess, exec_id) -> Exec | None:
    """Return exec if publicly accessible by id, else None."""
    exec_row = sess.get(Exec, int(exec_id))
    if not can_access_by_id(exec_row):
        return None
    return exec_row


def share_url_for(token: str, base_url: str | None = None) -> str:
    """Build an obfuscated share path (no exec id)."""
    path = f"/share/{token}"
    if base_url:
        return f"{base_url.rstrip('/')}{path}"
    return path


def parse_release_at(raw: str | None) -> datetime | None:
    if not raw or not str(raw).strip():
        return None
    text = str(raw).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise ValueError(f"Invalid release_at datetime: {raw!r}")


def release_due_runs(sess) -> int:
    """Promote private runs whose release_at has passed. Returns rows updated."""
    now = datetime.utcnow()
    result = sess.execute(
        sqlalchemy.update(Exec)
        .where(Exec.visibility == VISIBILITY_PRIVATE)
        .where(Exec.release_at.isnot(None))
        .where(Exec.release_at <= now)
        .values(visibility=VISIBILITY_PUBLIC)
    )
    return int(result.rowcount or 0)
