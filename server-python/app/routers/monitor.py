"""Internal SEO Monitor API.

Mounted only when MONITOR_ENABLED (see app/main.py). Read endpoints are for
Super Admin + Admin; settings writes and the manual recheck are Super-Admin-only
(configuration is Super-Admin-only — CFG-08). Team/Client are refused by
require_roles before any handler runs, so no evidence ever reaches an
unauthorized caller (CFG-09). A project id that does not exist is rejected
server-side with a 404 (CFG-10), and only pilot (allowlisted) projects appear in
the summary.

Writes are limited to monitor_settings / monitor_obligations / monitor_audit
(settings PATCH) and monitor_runs (a recheck's claim + finalisation); everything
else is read-only. Sending stays governed by the send gate in outbox.flush.
"""

import json
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

import sqlite3

from fastapi import APIRouter, Body, Depends, HTTPException, Query

from ..db import get_db
from ..security import require_project_access, require_roles
from ..monitor import outbox, runner, watchdog
from ..monitor.config import (
    MONITOR_DIRECTOR_EMAIL,
    MONITOR_ENABLED,
    MONITOR_PILOT_PROJECT_IDS,
)

router = APIRouter()

READ_ROLES = ("Super Admin", "Admin")
WRITE_ROLES = ("Super Admin",)

_SETTINGS_COLUMNS = ("enabled", "website_url", "wp_api_base", "monthly_blog_target",
                     "report_due_day", "report_due_time", "timezone")
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_STALE_MINUTES = 60


# ── small helpers ────────────────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_str(now: datetime) -> str:
    return now.strftime("%Y-%m-%d %H:%M:%S")


def _current_period(now: datetime) -> str:
    return now.strftime("%Y-%m")


def _previous_period(now: datetime) -> str:
    if now.month == 1:
        return f"{now.year - 1}-12"
    return f"{now.year}-{now.month - 1:02d}"


def _previous_month(month: str) -> str:
    """The 'YYYY-MM' calendar month before `month` (January rolls to prior Dec).

    Used to map a report shown under month X to the reporting month (X-1) whose
    report is DUE in X — results are still stored keyed by their reporting month.
    """
    year, mon = int(month[:4]), int(month[5:7])
    if mon == 1:
        return f"{year - 1}-12"
    return f"{year}-{mon - 1:02d}"


def _resolve_month(month: str | None, now: datetime) -> str:
    """Validate a 'YYYY-MM' filter, or default to the current period when absent.

    An absent filter preserves the previous current-period-only behaviour; a
    malformed one is rejected with 422 (the handler never guesses a month).
    """
    if month is None:
        return _current_period(now)
    if not _MONTH.match(month):
        raise HTTPException(422, "month must be in 'YYYY-MM' format.")
    return month


def _month_window(month: str) -> tuple[str, str]:
    """Return (month_start, next_month_start) as TEXT UTC timestamps for `month`.

    Timestamps are stored as 'YYYY-MM-DD HH24:MI:SS', so a lexicographic TEXT
    compare against these bounds (>= start, < next start) selects exactly the
    rows that fall inside the month.
    """
    year, mon = int(month[:4]), int(month[5:7])
    month_start = f"{month}-01 00:00:00"
    if mon == 12:
        next_start = f"{year + 1}-01-01 00:00:00"
    else:
        next_start = f"{year}-{mon + 1:02d}-01 00:00:00"
    return month_start, next_start


def _parse_ts(value):
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _coerce_json(value) -> dict:
    if isinstance(value, dict):
        return value
    try:
        return json.loads(value) if value else {}
    except (ValueError, TypeError):
        return {}


def _project_or_404(db, project_id: int):
    row = db.execute("SELECT id, name FROM projects WHERE id = ?", (project_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Project not found.")
    return row


# ── pure validator ───────────────────────────────────────────────────────────

def _valid_url(value: str) -> bool:
    s = value.strip()
    if not s or " " in s:
        return False
    if "://" not in s:
        s = "https://" + s
    parts = urlsplit(s)
    return parts.scheme in ("http", "https") and bool(parts.hostname) and "." in parts.hostname


def validate_settings(payload) -> tuple[dict, dict, dict]:
    """Pure. Returns (column_values, config_updates, errors) for the keys present.

    Partial-update semantics: only keys in `payload` are validated and returned.
    Any error leaves `errors` non-empty and the caller persists nothing.
    """
    if not isinstance(payload, dict):
        return {}, {}, {"_body": "expected a JSON object"}

    values: dict = {}
    config_updates: dict = {}
    errors: dict = {}

    def is_bool(v):
        return isinstance(v, bool)

    def is_int(v):
        return isinstance(v, int) and not isinstance(v, bool)

    if "enabled" in payload:
        if is_bool(payload["enabled"]):
            values["enabled"] = 1 if payload["enabled"] else 0
        else:
            errors["enabled"] = "must be true or false"

    for flag in ("website_enabled", "blog_enabled", "report_enabled"):
        if flag in payload:
            if is_bool(payload[flag]):
                config_updates[flag] = payload[flag]
            else:
                errors[flag] = "must be true or false"

    for url_key in ("website_url", "wp_api_base"):
        if url_key in payload:
            v = payload[url_key]
            if v in (None, ""):
                values[url_key] = None
            elif isinstance(v, str) and _valid_url(v):
                values[url_key] = v.strip()
            else:
                errors[url_key] = "malformed URL"

    # Blog adapter selection (stored in config, no column). blog_method picks the
    # discovery adapter; feed_url is the RSS/Atom endpoint for non-WordPress sites.
    if "blog_method" in payload:
        v = payload["blog_method"]
        if v in ("wordpress", "rss", "auto"):
            config_updates["blog_method"] = v
        else:
            errors["blog_method"] = "must be one of wordpress, rss, auto"

    if "feed_url" in payload:
        v = payload["feed_url"]
        if v in (None, ""):
            config_updates["feed_url"] = None
        elif isinstance(v, str) and _valid_url(v):
            config_updates["feed_url"] = v.strip()
        else:
            errors["feed_url"] = "malformed URL"

    # Per-project homepage read timeout (seconds). Lets a known-slow client use a
    # longer window before a fetch is treated as a timeout (WEB-04).
    if "request_timeout_s" in payload:
        v = payload["request_timeout_s"]
        if is_int(v) and 1 <= v <= 60:
            config_updates["request_timeout_s"] = v
        else:
            errors["request_timeout_s"] = "must be an integer 1..60"

    if "monthly_blog_target" in payload:
        v = payload["monthly_blog_target"]
        if v is None:
            values["monthly_blog_target"] = None
        elif is_int(v) and v >= 0:
            values["monthly_blog_target"] = v
        else:
            errors["monthly_blog_target"] = "must be an integer >= 0 or null"

    if "report_due_day" in payload:
        v = payload["report_due_day"]
        if is_int(v) and 1 <= v <= 31:
            values["report_due_day"] = v
        else:
            errors["report_due_day"] = "must be an integer 1..31"

    if "report_due_time" in payload:
        v = payload["report_due_time"]
        if isinstance(v, str) and _HHMM.match(v):
            values["report_due_time"] = v
        else:
            errors["report_due_time"] = "must be HH:MM (24h)"

    # Per-project timezone is no longer configurable: ALL deadlines are evaluated
    # in IST (config.MONITOR_DEFAULT_TZ). A `timezone` key is accepted but IGNORED
    # (neither validated nor written); any value already stored is simply unused.

    if "config" in payload:
        v = payload["config"]
        if isinstance(v, dict):
            config_updates.update(v)
        else:
            errors["config"] = "must be an object"

    return values, config_updates, errors


def _load_settings(db, project_id: int) -> dict:
    row = db.execute(
        "SELECT enabled, website_url, wp_api_base, monthly_blog_target, report_due_day,"
        "       report_due_time, timezone, config"
        "  FROM monitor_settings WHERE project_id = ?",
        (project_id,),
    ).fetchone()
    if row is None:
        return {"project_id": project_id, "configured": False, "enabled": False,
                "website_url": None, "wp_api_base": None, "monthly_blog_target": None,
                "report_due_day": 5, "report_due_time": "18:00", "timezone": None,
                "website_enabled": True, "blog_enabled": False, "report_enabled": False,
                "blog_method": "wordpress", "feed_url": None, "request_timeout_s": None,
                "config": {}}
    config = _coerce_json(row["config"])
    return {
        "project_id": project_id, "configured": True, "enabled": bool(row["enabled"]),
        "website_url": row["website_url"], "wp_api_base": row["wp_api_base"],
        "monthly_blog_target": row["monthly_blog_target"],
        "report_due_day": row["report_due_day"], "report_due_time": row["report_due_time"],
        "timezone": row["timezone"],
        "website_enabled": config.get("website_enabled", True),
        "blog_enabled": config.get("blog_enabled", False),
        "report_enabled": config.get("report_enabled", False),
        "blog_method": config.get("blog_method", "wordpress"),
        "feed_url": config.get("feed_url"),
        "request_timeout_s": config.get("request_timeout_s"),
        "config": config,
    }


# ── liveness ──────────────────────────────────────────────────────────────────

@router.get("/health")
def monitor_health() -> dict:
    return {"enabled": MONITOR_ENABLED}


# ── summary ───────────────────────────────────────────────────────────────────

def _project_status(db, project_id: int, month: str) -> dict:
    month_start, next_start = _month_window(month)
    obs = db.execute(
        "SELECT status, observed_at FROM monitor_observations"
        " WHERE project_id = ? AND check_type = 'http_status'"
        "   AND observed_at >= ? AND observed_at < ?"
        " ORDER BY observed_at DESC, id DESC LIMIT 1",
        (project_id, month_start, next_start),
    ).fetchone()
    blog = db.execute(
        "SELECT status, detail FROM monitor_period_results"
        " WHERE project_id = ? AND dimension = 'blogs' AND period_key = ?"
        " ORDER BY period_key DESC LIMIT 1",
        (project_id, month),
    ).fetchone()
    # The report shown for this month is the one DUE in it — the previous
    # reporting month's report (M's report is due on the 5th of M+1). Mirrors
    # the project-detail view so the Overview and Status agree.
    report = db.execute(
        "SELECT status FROM monitor_period_results"
        " WHERE project_id = ? AND dimension = 'reports' AND period_key = ?"
        " ORDER BY period_key DESC LIMIT 1",
        (project_id, _previous_month(month)),
    ).fetchone()
    # "Open within the month": active at any point in the window — opened before
    # the month ends and not resolved before it begins. For the current month
    # this still counts every genuinely-open incident.
    open_row = db.execute(
        "SELECT COUNT(*) FROM monitor_incidents WHERE project_id = ?"
        "   AND opened_at < ? AND (resolved_at IS NULL OR resolved_at >= ?)",
        (project_id, next_start, month_start),
    ).fetchone()
    coverage = _coerce_json(blog["detail"]).get("coverage") if blog is not None else None
    return {
        "website_status": obs["status"] if obs is not None else None,
        "last_observed_at": obs["observed_at"] if obs is not None else None,
        "blog_status": blog["status"] if blog is not None else None,
        "blog_coverage": coverage,
        "report_status": report["status"] if report is not None else None,
        "open_incidents": open_row[0] if open_row is not None else 0,
    }


@router.get("/summary")
def summary(month: str | None = Query(None),
            user=Depends(require_roles(*READ_ROLES)), db: sqlite3.Connection = Depends(get_db)):
    now = _now()
    month = _resolve_month(month, now)
    pilot = set(MONITOR_PILOT_PROJECT_IDS)
    rows = db.execute(
        "SELECT s.project_id, s.enabled, s.config, p.name AS project_name"
        "  FROM monitor_settings s JOIN projects p ON p.id = s.project_id",
    ).fetchall()

    projects = []
    for row in rows:
        pid = row["project_id"]
        if pilot and pid not in pilot:
            continue  # with an allowlist set, never leak a non-allowlisted project
        item = {"project_id": pid, "name": row["project_name"],
                "state": "active" if row["enabled"] else "excluded"}
        if row["enabled"]:
            item.update(_project_status(db, pid, month))
        projects.append(item)

    last = db.execute(
        "SELECT started_at, finished_at, status FROM monitor_runs ORDER BY id DESC LIMIT 1",
    ).fetchone()
    last_run = None
    stale = True
    if last is not None:
        at = last["finished_at"] or last["started_at"]
        last_run = {"at": at, "status": last["status"]}
        stale = watchdog.is_stale(_parse_ts(at), now, _STALE_MINUTES)

    return {"month": month, "last_run": last_run, "stale": stale, "projects": projects}


# ── months with data ──────────────────────────────────────────────────────────

@router.get("/months")
def list_months(user=Depends(require_roles(*READ_ROLES)),
                db: sqlite3.Connection = Depends(get_db)):
    """Distinct period keys that have any data, newest first — lets the UI offer
    only months a user can actually inspect (it falls back to the last 12
    months client-side when this returns nothing)."""
    rows = db.execute(
        "SELECT period_key FROM monitor_period_results WHERE period_key IS NOT NULL"
        " UNION SELECT period_key FROM monitor_articles WHERE period_key IS NOT NULL"
        " ORDER BY period_key DESC",
    ).fetchall()
    return {"months": [r["period_key"] for r in rows if r["period_key"]]}


# ── project detail ────────────────────────────────────────────────────────────

def _blog_summary(db, project_id: int, month: str, settings: dict) -> dict:
    """The month's blog commitment, independent of whether reconcile has run:
    how many blogs are to be posted, how many are published, how many remain.

    target  — the frozen obligation's blog target for this period if one exists,
              else monitor_settings.monthly_blog_target (may be None = not set).
    published — count of monitor_articles verified for (project, month).
    remaining — max(0, target - published) when target is a number, else None.
    """
    obligation = db.execute(
        "SELECT target_count FROM monitor_obligations"
        " WHERE project_id = ? AND period_key = ? AND kind = 'blog'",
        (project_id, month),
    ).fetchone()
    if obligation is not None:
        target = obligation["target_count"]
    else:
        target = settings.get("monthly_blog_target")

    published_row = db.execute(
        "SELECT COUNT(*) FROM monitor_articles"
        " WHERE project_id = ? AND period_key = ?",
        (project_id, month),
    ).fetchone()
    published = published_row[0] if published_row is not None else 0

    remaining = max(0, target - published) if target is not None else None
    return {"target": target, "published": published, "remaining": remaining}


@router.get("/projects/{project_id}")
def project_detail(project_id: int, limit: int = Query(50, ge=1, le=200),
                   offset: int = Query(0, ge=0),
                   month: str | None = Query(None),
                   user=Depends(require_roles(*READ_ROLES)),
                   _access=Depends(require_project_access),
                   db: sqlite3.Connection = Depends(get_db)):
    _project_or_404(db, project_id)
    now = _now()
    month = _resolve_month(month, now)
    month_start, next_start = _month_window(month)

    observations = db.execute(
        "SELECT check_type, status, observed_at, evidence FROM monitor_observations"
        " WHERE project_id = ? AND observed_at >= ? AND observed_at < ?"
        " ORDER BY observed_at DESC, id DESC LIMIT ? OFFSET ?",
        (project_id, month_start, next_start, limit, offset),
    ).fetchall()
    articles = db.execute(
        "SELECT url, title, published_at, period_key FROM monitor_articles"
        " WHERE project_id = ? AND period_key = ? ORDER BY published_at DESC LIMIT ? OFFSET ?",
        (project_id, month, limit, offset),
    ).fetchall()
    # Blogs track the selected calendar month; the report shown under month X is
    # the one DUE in X — i.e. the reporting month X-1 (results stay stored keyed
    # by their reporting month; only the detail view remaps which one it shows).
    reporting_month = _previous_month(month)
    blog_results = db.execute(
        "SELECT dimension, period_key, status, expected, actual, detail, computed_at"
        "  FROM monitor_period_results"
        " WHERE project_id = ? AND dimension = 'blogs' AND period_key = ?"
        " ORDER BY period_key DESC LIMIT ?",
        (project_id, month, limit),
    ).fetchall()
    report_results = db.execute(
        "SELECT dimension, period_key, status, expected, actual, detail, computed_at"
        "  FROM monitor_period_results"
        " WHERE project_id = ? AND dimension = 'reports' AND period_key = ?"
        " ORDER BY period_key DESC LIMIT ?",
        (project_id, reporting_month, limit),
    ).fetchall()
    incidents = db.execute(
        "SELECT id, kind, severity, status, opened_at, resolved_at, detail"
        "  FROM monitor_incidents WHERE project_id = ?"
        "   AND opened_at < ? AND (resolved_at IS NULL OR resolved_at >= ?)"
        " ORDER BY opened_at DESC, id DESC LIMIT ?",
        (project_id, next_start, month_start, limit),
    ).fetchall()

    settings = _load_settings(db, project_id)
    return {
        "month": month,
        "settings": settings,
        "blog_summary": _blog_summary(db, project_id, month, settings),
        "observations": [{"check_type": o["check_type"], "status": o["status"],
                          "observed_at": o["observed_at"], "evidence": _coerce_json(o["evidence"])}
                         for o in observations],
        "articles": [{"url": a["url"], "title": a["title"], "published_at": a["published_at"],
                      "period_key": a["period_key"]} for a in articles],
        "period_results": [
            {"dimension": r["dimension"], "period_key": r["period_key"],
             "status": r["status"], "expected": r["expected"],
             "actual": r["actual"], "detail": _coerce_json(r["detail"]),
             "computed_at": r["computed_at"]}
            for r in blog_results
        ] + [
            # The report row carries the month it COVERS (its reporting month /
            # period_key) and the month it is DUE in (the selected month), so the
            # UI can label it as "due <selected month> (covers <reporting month>)".
            {"dimension": r["dimension"], "period_key": r["period_key"],
             "status": r["status"], "expected": r["expected"],
             "actual": r["actual"], "detail": _coerce_json(r["detail"]),
             "computed_at": r["computed_at"],
             "reporting_month": r["period_key"], "due_month": month}
            for r in report_results
        ],
        "incidents": [{"id": i["id"], "kind": i["kind"], "severity": i["severity"],
                       "status": i["status"], "opened_at": i["opened_at"],
                       "resolved_at": i["resolved_at"], "detail": _coerce_json(i["detail"])}
                      for i in incidents],
        "limit": limit, "offset": offset,
    }


# ── settings read / write ─────────────────────────────────────────────────────

@router.get("/projects/{project_id}/settings")
def get_settings(project_id: int, user=Depends(require_roles(*READ_ROLES)),
                 _access=Depends(require_project_access),
                 db: sqlite3.Connection = Depends(get_db)):
    _project_or_404(db, project_id)
    return _load_settings(db, project_id)


@router.patch("/projects/{project_id}/settings")
def update_settings(project_id: int, payload: dict = Body(...),
                    user=Depends(require_roles(*WRITE_ROLES)),
                    _access=Depends(require_project_access),
                    db: sqlite3.Connection = Depends(get_db)):
    _project_or_404(db, project_id)

    values, config_updates, errors = validate_settings(payload)
    if errors:
        # Nothing is persisted on a validation failure (CFG-05).
        raise HTTPException(422, {"error": "Invalid settings", "fields": errors})

    now = _now()
    current = _load_settings(db, project_id)
    merged_values = {col: current[col] for col in _SETTINGS_COLUMNS}
    merged_values.update(values)
    merged_values["enabled"] = int(bool(merged_values["enabled"]))
    new_config = {**current["config"], **config_updates}

    db.execute(
        "INSERT INTO monitor_settings"
        "   (project_id, enabled, website_url, wp_api_base, monthly_blog_target,"
        "    report_due_day, report_due_time, timezone, config, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?::jsonb,"
        "         to_char((now() AT TIME ZONE 'UTC'), 'YYYY-MM-DD HH24:MI:SS'))"
        " ON CONFLICT (project_id) DO UPDATE SET"
        "     enabled = EXCLUDED.enabled, website_url = EXCLUDED.website_url,"
        "     wp_api_base = EXCLUDED.wp_api_base,"
        "     monthly_blog_target = EXCLUDED.monthly_blog_target,"
        "     report_due_day = EXCLUDED.report_due_day,"
        "     report_due_time = EXCLUDED.report_due_time, timezone = EXCLUDED.timezone,"
        "     config = EXCLUDED.config, updated_at = EXCLUDED.updated_at",
        (project_id, merged_values["enabled"], merged_values["website_url"],
         merged_values["wp_api_base"], merged_values["monthly_blog_target"],
         merged_values["report_due_day"], merged_values["report_due_time"],
         merged_values["timezone"], json.dumps(new_config)),
    )

    # Effective-dated obligation: writing monthly_blog_target affects the CURRENT
    # period (and so, going forward); a closed month's obligation is never touched.
    if "monthly_blog_target" in values and values["monthly_blog_target"] is not None:
        db.execute(
            "INSERT INTO monitor_obligations (project_id, period_key, kind, target_count)"
            " VALUES (?, ?, 'blog', ?)"
            " ON CONFLICT (project_id, period_key, kind)"
            " DO UPDATE SET target_count = EXCLUDED.target_count",
            (project_id, _current_period(now), values["monthly_blog_target"]),
        )

    # Do not deliver old project-specific alerts if monitoring is re-enabled later.
    if values.get("enabled") == 0:
        db.execute(
            "UPDATE monitor_outbox SET status = 'skipped'"
            " WHERE project_id = ? AND status = 'pending'",
            (project_id,),
        )

    reason = payload.get("reason") if isinstance(payload.get("reason"), str) else None
    audit = {
        "old": {**{c: current[c] for c in _SETTINGS_COLUMNS}, "config": current["config"]},
        "new": {**merged_values, "config": new_config},
        "reason": reason,
    }
    db.execute(
        "INSERT INTO monitor_audit (actor, action, project_id, detail)"
        " VALUES (?, 'settings_update', ?, ?::jsonb)",
        (f"user:{user['id']}", project_id, json.dumps(audit, default=str)),
    )

    return _load_settings(db, project_id)


# ── incidents / runs ──────────────────────────────────────────────────────────

@router.get("/incidents")
def list_incidents(status: str | None = Query(None), limit: int = Query(100, ge=1, le=500),
                   user=Depends(require_roles(*READ_ROLES)),
                   db: sqlite3.Connection = Depends(get_db)):
    if status is not None and status not in ("open", "resolved"):
        raise HTTPException(422, "Unknown status filter.")
    if status:
        rows = db.execute(
            "SELECT id, project_id, kind, severity, status, opened_at, resolved_at, detail"
            "  FROM monitor_incidents WHERE status = ? ORDER BY opened_at DESC, id DESC LIMIT ?",
            (status, limit),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT id, project_id, kind, severity, status, opened_at, resolved_at, detail"
            "  FROM monitor_incidents ORDER BY opened_at DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return {"incidents": [{"id": r["id"], "project_id": r["project_id"], "kind": r["kind"],
                           "severity": r["severity"], "status": r["status"],
                           "opened_at": r["opened_at"], "resolved_at": r["resolved_at"],
                           "detail": _coerce_json(r["detail"])} for r in rows]}


@router.get("/runs")
def list_runs(limit: int = Query(50, ge=1, le=200),
              user=Depends(require_roles(*READ_ROLES)),
              db: sqlite3.Connection = Depends(get_db)):
    rows = db.execute(
        "SELECT id, run_key, kind, status, started_at, finished_at, summary"
        "  FROM monitor_runs ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return {"runs": [{"id": r["id"], "run_key": r["run_key"], "kind": r["kind"],
                      "status": r["status"], "started_at": r["started_at"],
                      "finished_at": r["finished_at"], "summary": _coerce_json(r["summary"])}
                     for r in rows]}


# ── manual recheck ────────────────────────────────────────────────────────────

def _finalise_run(db, run_id, status, now, summary) -> None:
    db.execute(
        "UPDATE monitor_runs SET status = ?, finished_at = ?, summary = ?::jsonb WHERE id = ?",
        (status, _now_str(now), json.dumps(summary, default=str), run_id),
    )


@router.post("/projects/{project_id}/recheck", status_code=202)
def recheck(project_id: int, user=Depends(require_roles(*WRITE_ROLES)),
            _access=Depends(require_project_access),
            db: sqlite3.Connection = Depends(get_db)):
    project = _project_or_404(db, project_id)
    now = _now()

    # Lease the slot: a double click in the same minute claims nothing new (CFG-11).
    run_key = f"recheck:{project_id}:{now.strftime('%Y-%m-%dT%H:%M')}"
    cur = db.execute(
        "INSERT INTO monitor_runs (run_key, kind, status, started_at)"
        " VALUES (?, 'recheck', 'running', ?) ON CONFLICT (run_key) DO NOTHING",
        (run_key, _now_str(now)),
    )
    run_id = cur.lastrowid
    if run_id is None:
        existing = db.execute("SELECT id FROM monitor_runs WHERE run_key = ?", (run_key,)).fetchone()
        return {"status": "already_running", "run_id": existing["id"] if existing else None,
                "run_key": run_key}

    settings = _load_settings(db, project_id)
    if not settings["enabled"]:
        _finalise_run(db, run_id, "ok", now, {"skipped": "project not enabled"})
        return {"status": "skipped", "run_id": run_id}

    status = "ok"
    psum = {"project_id": project_id}
    try:
        # Identical per-project work to the scheduled tick (website + blogs +
        # reconcile for previous AND current month + reports + incidents), via the
        # one shared helper so Recheck and the tick can never diverge; this path
        # owns the flush.
        psum = runner.run_project_checks(db, run_id=run_id, project_id=project_id,
                                         project_name=project["name"],
                                         config=settings["config"], now=now,
                                         director=MONITOR_DIRECTOR_EMAIL)
        outbox.flush(db, now=now)
    except Exception as exc:  # noqa: BLE001 — finalise, never leave the run 'running'
        status = "error"
        psum["error"] = f"{type(exc).__name__}: {exc}"

    _finalise_run(db, run_id, status, now, psum)
    return {"status": status, "run_id": run_id}
