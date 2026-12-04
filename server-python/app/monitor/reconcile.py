"""Blog compliance reconciliation for one project + period.

Objectives 2 & 3: the monthly blog commitment (target) versus what the team
reported (posts, kind='blog') versus what was actually found published live
(monitor_articles, from the WordPress scan).

Fairness is the whole point. The verdict never calls a shortfall when it cannot
prove one:
  * if blog discovery for the period is 'unknown' (we could not enumerate the
    site), the status is 'unknown' — never 'missed';
  * while the period is still open, a low count is 'short' (pending), not a miss;
  * a confirmed miss needs the period closed AND coverage 'complete'; on
    'partial' data a closed under-target is still only 'short'.

The pure core `reconcile_blogs(...)` takes the three sets and the coverage and
returns the verdict with no DB, network, or clock read (now is passed in). The IO
wrapper reads posts / monitor_articles / monitor_obligations / projects read-only
and writes exactly one monitor_period_results row — it never mutates posts or
monitor_articles, and sends no email.
"""

import json
import sqlite3
from datetime import datetime, timezone

from . import blogs


def _period_end(period_key: str) -> datetime:
    """First instant after the period — i.e. start of the following month, UTC."""
    year_str, month_str = period_key.split("-")
    year, month = int(year_str), int(month_str)
    if month == 12:
        return datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    return datetime(year, month + 1, 1, tzinfo=timezone.utc)


def _norm_set(urls) -> set[str]:
    out = set()
    for url in urls or []:
        normalised = blogs.normalise_url(url)
        if normalised:
            out.add(normalised)
    return out


# ── Pure core ─────────────────────────────────────────────────────────────────

def reconcile_blogs(target, team_urls, verified_urls, coverage, *,
                    now: datetime, period_key: str) -> dict:
    """Compute the blog compliance verdict. Pure: no DB/network/clock.

    Returns {status, expected, actual, detail}. `target` is None when no blog
    obligation is configured.
    """
    team = _norm_set(team_urls)
    verified = _norm_set(verified_urls)
    team_count = len(team)
    verified_count = len(verified)

    missing_from_dashboard = sorted(verified - team)   # published live, not logged
    unverified_team = sorted(team - verified)          # logged, not found live

    if coverage == "unknown":
        status = "unknown"
    elif target is None:
        status = "not_configured"
    elif verified_count >= target:
        status = "met"
    elif now < _period_end(period_key):
        status = "short"                               # period open: pending, not missed
    elif coverage == "complete":
        status = "missed"                              # closed + fully enumerated
    else:
        status = "short"                               # closed but coverage 'partial'

    detail = {
        "team_count": team_count,
        "verified_count": verified_count,
        "target": target,
        "coverage": coverage,
        "missing_from_dashboard": missing_from_dashboard,
        "unverified_team": unverified_team,
    }
    return {"status": status, "expected": target, "actual": verified_count, "detail": detail}


# ── IO wrapper ─────────────────────────────────────────────────────────────────

def reconcile(db: sqlite3.Connection, *, project_id: int, period_key: str,
              coverage: str, now: datetime | None = None) -> dict | None:
    """Reconcile blogs for one project/period and upsert the result. Read-only
    on every source table; the only write is one monitor_period_results row."""
    now = now or datetime.now(timezone.utc)

    project = db.execute("SELECT id FROM projects WHERE id = ?", (project_id,)).fetchone()
    if project is None:
        return None

    obligation = db.execute(
        "SELECT target_count FROM monitor_obligations"
        " WHERE project_id = ? AND period_key = ? AND kind = 'blog'",
        (project_id, period_key),
    ).fetchone()
    target = obligation["target_count"] if obligation is not None else None

    team_rows = db.execute(
        "SELECT url FROM posts"
        " WHERE project_id = ? AND kind = 'blog'"
        "   AND COALESCE(month, substr(created_at, 1, 7)) = ?",
        (project_id, period_key),
    ).fetchall()
    team_urls = [r["url"] for r in team_rows]

    verified_rows = db.execute(
        "SELECT url FROM monitor_articles WHERE project_id = ? AND period_key = ?",
        (project_id, period_key),
    ).fetchall()
    verified_urls = [r["url"] for r in verified_rows]

    result = reconcile_blogs(target, team_urls, verified_urls, coverage,
                             now=now, period_key=period_key)

    db.execute(
        "INSERT INTO monitor_period_results"
        "   (project_id, period_key, dimension, expected, actual, status, detail, computed_at)"
        " VALUES (?, ?, 'blogs', ?, ?, ?, ?::jsonb,"
        "         to_char((now() AT TIME ZONE 'UTC'), 'YYYY-MM-DD HH24:MI:SS'))"
        " ON CONFLICT (project_id, period_key, dimension) DO UPDATE SET"
        "     expected = EXCLUDED.expected, actual = EXCLUDED.actual,"
        "     status = EXCLUDED.status, detail = EXCLUDED.detail,"
        "     computed_at = EXCLUDED.computed_at",
        (project_id, period_key, result["expected"], result["actual"],
         result["status"], json.dumps(result["detail"], default=str)),
    )
    return result
