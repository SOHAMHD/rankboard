"""Incidents, the Director outbox, and message composition — sending GATED OFF.

This module turns the rows website.py / reconcile.py / reports_check.py already
wrote (monitor_observations, monitor_period_results) into incidents and queued
Director messages. It does NOT run any check itself; the Step-9 runner calls it.

Fairness, as everywhere: only a *confirmed* condition raises an incident — a
website_down from a real 'fail' observation, a blog_shortfall only on 'missed'
(never 'short'/'unknown'), a report_late only on 'late'/'missed' (never
'pending'/'unknown').

Sending is double-gated. flush() sends only when MONITOR_SEND_ENABLED is on AND
MONITOR_DIRECTOR_EMAIL is set, and it always sends to that Director address —
never to a project or client address (OPS-12). With the flag off (the default)
rows stay 'pending' so you can inspect what *would* go out.

Dedupe keys make a flapping site unable to spam: 'incident:<kind>:<pid>:<opened
date>' means one alert per open incident, and an 'ongoing' re-detection enqueues
nothing. A recurrence after resolution opens a NEW incident with a new opened
date, which is a new key and so a new alert.

WRITES monitor_incidents + monitor_outbox (and, only when actually sending,
emails via email_service._deliver — the Monitor's own category='monitor' mail).
READS monitor_observations / monitor_period_results read-only. No mutation of any
existing table; no monitor_runs.

Remote-derived strings (URLs, titles, reasons) are html.escape'd in composed
bodies so a malicious blog title can never render as markup (OPS-13).
"""

import html
import json
import logging
import sqlite3
from datetime import datetime, timezone

from . import config as mcfg
from ..services import email_service

logger = logging.getLogger(__name__)

#: Default severities, overridable from monitor_settings.config['severity'].
_DEFAULT_SEVERITY = {"website_down": "critical", "report_late": "warn", "blog_shortfall": "warn"}

_KIND_TITLE = {
    "website_down": "Website down",
    "blog_shortfall": "Blog shortfall",
    "report_late": "Report delivery late",
}


def _now_str(now: datetime) -> str:
    return now.strftime("%Y-%m-%d %H:%M:%S")


# ── Condition detection (read-only) ──────────────────────────────────────────

def detect_active_conditions(db: sqlite3.Connection, *, project_id: int,
                             period_key: str, config: dict | None = None) -> dict:
    """Currently-active, CONFIRMED incident conditions for one project/period.

    Returns {kind: {"severity": ..., "detail": {...}}}. Read-only.
    """
    config = config or {}
    severity = dict(_DEFAULT_SEVERITY)
    for key, value in (config.get("severity") or {}).items():
        if key in severity and value in ("info", "warn", "critical"):
            severity[key] = value

    conditions: dict = {}

    obs = db.execute(
        "SELECT status, evidence, observed_at FROM monitor_observations"
        " WHERE project_id = ? AND check_type = 'http_status'"
        " ORDER BY observed_at DESC, id DESC LIMIT 1",
        (project_id,),
    ).fetchone()
    if obs is not None and obs["status"] == "fail":
        conditions["website_down"] = {
            "severity": severity["website_down"],
            "detail": {"observed_at": obs["observed_at"], "evidence": obs["evidence"]},
        }

    blog = db.execute(
        "SELECT status, detail FROM monitor_period_results"
        " WHERE project_id = ? AND period_key = ? AND dimension = 'blogs'",
        (project_id, period_key),
    ).fetchone()
    if blog is not None and blog["status"] == "missed":
        conditions["blog_shortfall"] = {
            "severity": severity["blog_shortfall"],
            "detail": {"period_key": period_key, "result": blog["detail"]},
        }

    report = db.execute(
        "SELECT status, detail FROM monitor_period_results"
        " WHERE project_id = ? AND period_key = ? AND dimension = 'reports'",
        (project_id, period_key),
    ).fetchone()
    if report is not None and report["status"] in ("late", "missed"):
        conditions["report_late"] = {
            "severity": severity["report_late"],
            "detail": {"period_key": period_key, "status": report["status"],
                       "result": report["detail"]},
        }

    return conditions


# ── Transition core (pure) ───────────────────────────────────────────────────

def decide_transitions(active_conditions, open_incidents) -> list[tuple[str, str]]:
    """Pure. (kind, transition) for each kind, transition in {opened, ongoing, resolved}.

    `active_conditions` is any iterable/mapping of currently-active kinds;
    `open_incidents` is any iterable of currently-open kinds (strings) or rows
    with a 'kind' field. An active kind already open is 'ongoing'; a new active
    kind is 'opened'; an open kind no longer active is 'resolved'.
    """
    active = set(active_conditions)
    open_kinds = {i if isinstance(i, str) else i["kind"] for i in open_incidents}

    transitions = []
    for kind in active:
        transitions.append((kind, "ongoing" if kind in open_kinds else "opened"))
    for kind in open_kinds - active:
        transitions.append((kind, "resolved"))
    return sorted(transitions)


# ── Incident lifecycle (IO) ──────────────────────────────────────────────────

def open_or_update(db, *, project_id, kind, severity, detail, now) -> tuple[int, str]:
    """Insert a new open incident, or refresh last_seen/detail on the existing
    one (the partial-unique index guarantees one open per project+kind).
    Returns (incident_id, opened_at)."""
    now_s = _now_str(now)
    existing = db.execute(
        "SELECT id, opened_at, detail FROM monitor_incidents"
        " WHERE project_id = ? AND kind = ? AND status = 'open' LIMIT 1",
        (project_id, kind),
    ).fetchone()

    merged = dict(detail or {})
    merged["last_seen_at"] = now_s

    if existing is not None:
        db.execute(
            "UPDATE monitor_incidents SET detail = ?::jsonb WHERE id = ?",
            (json.dumps(merged, default=str), existing["id"]),
        )
        return existing["id"], existing["opened_at"]

    merged["first_seen_at"] = now_s
    cur = db.execute(
        "INSERT INTO monitor_incidents (project_id, kind, severity, status, opened_at, detail)"
        " VALUES (?, ?, ?, 'open', ?, ?::jsonb)",
        (project_id, kind, severity, now_s, json.dumps(merged, default=str)),
    )
    return cur.lastrowid, now_s


def resolve(db, *, incident_id, now) -> None:
    db.execute(
        "UPDATE monitor_incidents SET status = 'resolved', resolved_at = ?"
        " WHERE id = ? AND status = 'open'",
        (_now_str(now), incident_id),
    )


# ── Outbox enqueue (dedupe) ──────────────────────────────────────────────────

def enqueue(db, *, dedupe_key, project_id, to_email, subject, body) -> bool:
    """Queue one pending Director message; a duplicate dedupe_key is a no-op.
    Returns True if a new row was written."""
    cur = db.execute(
        "INSERT INTO monitor_outbox (dedupe_key, project_id, to_email, subject, body, status)"
        " VALUES (?, ?, ?, ?, ?, 'pending')"
        " ON CONFLICT (dedupe_key) DO NOTHING",
        (dedupe_key, project_id, to_email, subject, body),
    )
    return cur.lastrowid is not None


# ── Composition (pure; remote strings escaped) ───────────────────────────────

def _render_detail(detail, indent: int = 0) -> list[str]:
    pad = "  " * indent
    lines: list[str] = []
    if isinstance(detail, dict):
        for key, value in detail.items():
            if isinstance(value, (dict, list)):
                lines.append(f"{pad}{html.escape(str(key))}:")
                lines += _render_detail(value, indent + 1)
            else:
                lines.append(f"{pad}{html.escape(str(key))}: {html.escape(str(value))}")
    elif isinstance(detail, list):
        for item in detail:
            if isinstance(item, (dict, list)):
                lines += _render_detail(item, indent + 1)
            else:
                lines.append(f"{pad}- {html.escape(str(item))}")
    else:
        lines.append(f"{pad}{html.escape(str(detail))}")
    return lines


def _project_label(incident) -> str:
    return incident.get("project_name") or f"project {incident.get('project_id')}"


def compose_alert(incident) -> tuple[str, str]:
    kind = incident["kind"]
    title = _KIND_TITLE.get(kind, kind.replace("_", " "))
    label = _project_label(incident)
    subject = f"[Monitor] {title}: {label}"
    body = "\n".join([
        f"Monitor alert — {title}",
        f"Project: {label}",
        f"Severity: {incident.get('severity')}",
        f"Opened: {incident.get('opened_at')}",
        "",
        "Details:",
        *_render_detail(incident.get("detail") or {}),
        "",
        "— SEO Monitor (internal)",
    ])
    return subject, body


def compose_recovery(incident) -> tuple[str, str]:
    kind = incident["kind"]
    title = _KIND_TITLE.get(kind, kind.replace("_", " "))
    label = _project_label(incident)
    subject = f"[Monitor] Resolved — {title}: {label}"
    body = "\n".join([
        f"Monitor recovery — {title}",
        f"Project: {label}",
        f"Resolved: {incident.get('resolved_at')}",
        "",
        "Details:",
        *_render_detail(incident.get("detail") or {}),
        "",
        "— SEO Monitor (internal)",
    ])
    return subject, body


def compose_daily(summary) -> tuple[str, str]:
    date = summary.get("date") if isinstance(summary, dict) else None
    subject = f"[Monitor] Daily summary — {date}"
    body = "\n".join([
        f"SEO Monitor daily summary — {date}",
        "",
        *_render_detail(summary or {}),
        "",
        "— SEO Monitor (internal)",
    ])
    return subject, body


# ── Weekly / monthly compliance composers (pure; remote strings escaped) ──────

def _esc(value) -> str:
    return html.escape(str(value))


def _compose_project_block(project) -> list[str]:
    """Per-project compliance lines for the weekly/monthly digest.

    Every remote-derived string (project name, blog URLs, recipient addresses,
    report reasons) is html.escape'd so a malicious value can never render as
    markup (OPS-13).
    """
    project = project or {}
    name = project.get("project_name") or f"project {project.get('project_id')}"
    lines = [f"• {_esc(name)}"]

    blogs = project.get("blogs")
    if blogs:
        lines.append(
            f"    Blogs — target {blogs.get('target')}, verified "
            f"{blogs.get('verified')}, team-logged {blogs.get('team')} "
            f"[{_esc(blogs.get('status'))}]"
        )
        unverified = blogs.get("unverified_team") or []
        if unverified:
            lines.append("    Team-vs-verified exceptions (logged, not found live):")
            lines += [f"      - {_esc(url)}" for url in unverified]
        missing = blogs.get("missing_from_dashboard") or []
        if missing:
            lines.append("    Published live but not logged:")
            lines += [f"      - {_esc(url)}" for url in missing]

    reports = project.get("reports")
    if reports:
        line = f"    Report delivery — {_esc(reports.get('status'))}"
        if reports.get("due_at"):
            line += f" (due {_esc(reports.get('due_at'))})"
        lines.append(line)
        if reports.get("reason"):
            lines.append(f"      reason: {_esc(reports.get('reason'))}")
        for key in ("missing", "failed"):
            vals = reports.get(key) or []
            if vals:
                lines.append(f"      {key}: " + ", ".join(_esc(v) for v in vals))

    incidents = project.get("incidents") or []
    if incidents:
        lines.append("    Incidents (recurring / still open):")
        for inc in incidents:
            lines.append(
                f"      - {_esc(inc.get('kind'))} "
                f"[{_esc(inc.get('severity'))}/{_esc(inc.get('status'))}] "
                f"opened {_esc(inc.get('opened_at'))}"
            )

    if not (blogs or reports or incidents):
        lines.append("    No compliance exceptions.")
    return lines


def compose_weekly(summary) -> tuple[str, str]:
    """Weekly (Monday) compliance summary. Pure.

    Per project: month-to-date blog target vs verified counts, team-vs-verified
    reconciliation exceptions, report-delivery exceptions, and recurring/still-open
    incidents for the week.
    """
    summary = summary if isinstance(summary, dict) else {}
    week = summary.get("week")
    period = summary.get("period")
    subject = f"[Monitor] Weekly compliance — {week}"
    lines = [
        f"SEO Monitor weekly compliance summary — {week}",
        f"Month-to-date period: {period}",
        "",
    ]
    projects = summary.get("projects") or []
    if not projects:
        lines.append("No eligible projects.")
    for project in projects:
        lines += _compose_project_block(project)
    lines += ["", "— SEO Monitor (internal)"]
    return subject, "\n".join(lines)


def compose_monthly(summary) -> tuple[str, str]:
    """Monthly (1st) compliance summary for the PREVIOUS month. Pure.

    Per project: the closed month's blog commitment vs verification with
    exceptions, and report deadlines (a report still awaited is shown as pending).
    """
    summary = summary if isinstance(summary, dict) else {}
    month = summary.get("month")
    subject = f"[Monitor] Monthly compliance — {month}"
    lines = [
        f"SEO Monitor monthly compliance summary — {month}",
        "",
    ]
    projects = summary.get("projects") or []
    if not projects:
        lines.append("No eligible projects.")
    for project in projects:
        lines += _compose_project_block(project)
    lines += ["", "— SEO Monitor (internal)"]
    return subject, "\n".join(lines)


# ── Cadence helpers (pure) ────────────────────────────────────────────────────

def is_weekly_slot(now: datetime, hour: int = 8) -> bool:
    """True only on Monday at/after the digest hour (UTC). The dedupe key still
    guarantees once-per-week even though this stays true for several ticks."""
    return now.weekday() == 0 and now.hour >= hour


def is_monthly_slot(now: datetime, hour: int = 8) -> bool:
    """True only on the 1st of the month at/after the digest hour (UTC). Dedupe
    guarantees once-per-month across the several ticks it stays true."""
    return now.day == 1 and now.hour >= hour


def _prev_month_key(now: datetime) -> str:
    """'YYYY-MM' of the month before `now` (Jan -> December of the prior year)."""
    if now.month == 1:
        return f"{now.year - 1}-12"
    return f"{now.year}-{now.month - 1:02d}"


# ── Per-project driver ───────────────────────────────────────────────────────

def process_incidents(db, *, project_id, period_key, now, project_name=None,
                      config=None, director_email=None) -> dict:
    """Detect conditions, drive incident transitions, enqueue alerts/recoveries.

    Enqueues an alert only on a newly-opened incident and a recovery only on a
    resolution; an 'ongoing' re-detection enqueues nothing.
    """
    config = config or {}
    to_email = director_email or ""
    summary = {"opened": [], "ongoing": [], "resolved": [], "enqueued": []}

    active = detect_active_conditions(db, project_id=project_id, period_key=period_key,
                                      config=config)
    open_rows = db.execute(
        "SELECT id, kind, severity, opened_at, detail FROM monitor_incidents"
        " WHERE project_id = ? AND status = 'open'",
        (project_id,),
    ).fetchall()
    open_by_kind = {row["kind"]: row for row in open_rows}

    for kind, transition in decide_transitions(active, open_by_kind):
        if transition == "opened":
            cond = active[kind]
            _, opened_at = open_or_update(db, project_id=project_id, kind=kind,
                                          severity=cond["severity"], detail=cond["detail"], now=now)
            summary["opened"].append(kind)
            subject, body = compose_alert({
                "kind": kind, "project_id": project_id, "project_name": project_name,
                "severity": cond["severity"], "opened_at": opened_at, "detail": cond["detail"],
            })
            dedupe_key = f"incident:{kind}:{project_id}:{opened_at[:10]}"
            if enqueue(db, dedupe_key=dedupe_key, project_id=project_id,
                       to_email=to_email, subject=subject, body=body):
                summary["enqueued"].append(dedupe_key)

        elif transition == "ongoing":
            cond = active[kind]
            open_or_update(db, project_id=project_id, kind=kind,
                           severity=cond["severity"], detail=cond["detail"], now=now)
            summary["ongoing"].append(kind)

        else:  # resolved
            row = open_by_kind[kind]
            resolve(db, incident_id=row["id"], now=now)
            summary["resolved"].append(kind)
            resolved_at = _now_str(now)
            subject, body = compose_recovery({
                "kind": kind, "project_id": project_id, "project_name": project_name,
                "resolved_at": resolved_at, "detail": _coerce_detail(row["detail"]),
            })
            dedupe_key = f"recovery:{kind}:{project_id}:{resolved_at[:10]}"
            if enqueue(db, dedupe_key=dedupe_key, project_id=project_id,
                       to_email=to_email, subject=subject, body=body):
                summary["enqueued"].append(dedupe_key)

    return summary


def enqueue_daily(db, *, summary, to_email, now) -> bool:
    subject, body = compose_daily(summary)
    dedupe_key = f"daily:{now.strftime('%Y-%m-%d')}"
    return enqueue(db, dedupe_key=dedupe_key, project_id=None,
                   to_email=to_email or "", subject=subject, body=body)


def enqueue_weekly(db, *, summary, to_email, now) -> bool:
    """Queue the weekly digest once per ISO week (dedupe 'weekly:<ISO-year>-W<week>')."""
    subject, body = compose_weekly(summary)
    iso = now.isocalendar()
    dedupe_key = f"weekly:{iso[0]}-W{iso[1]:02d}"
    return enqueue(db, dedupe_key=dedupe_key, project_id=None,
                   to_email=to_email or "", subject=subject, body=body)


def enqueue_monthly(db, *, summary, to_email, now) -> bool:
    """Queue the monthly digest once per period (dedupe 'monthly:<prev YYYY-MM>')."""
    subject, body = compose_monthly(summary)
    dedupe_key = f"monthly:{_prev_month_key(now)}"
    return enqueue(db, dedupe_key=dedupe_key, project_id=None,
                   to_email=to_email or "", subject=subject, body=body)


def _coerce_detail(detail):
    if isinstance(detail, (dict, list)):
        return detail
    try:
        return json.loads(detail) if detail else {}
    except (ValueError, TypeError):
        return {}


# ── Send gate ─────────────────────────────────────────────────────────────────

def flush(db, *, now: datetime | None = None) -> dict:
    """Send (or dry-run) pending Director messages.

    Sends only when MONITOR_SEND_ENABLED is on AND MONITOR_DIRECTOR_EMAIL is set,
    and always to that Director address. Otherwise rows are left 'pending'.
    """
    now = now or datetime.now(timezone.utc)
    now_s = _now_str(now)
    result = {"sent": 0, "failed": 0, "skipped": 0}

    rows = db.execute(
        "SELECT id, subject, body, project_id, to_email FROM monitor_outbox"
        " WHERE status = 'pending' ORDER BY id",
    ).fetchall()

    for row in rows:
        if not mcfg.MONITOR_SEND_ENABLED:
            result["skipped"] += 1           # dry-run: leave pending
            continue
        director = mcfg.MONITOR_DIRECTOR_EMAIL
        if not director:
            logger.warning("Monitor outbox row %s left pending: MONITOR_DIRECTOR_EMAIL "
                           "is not set.", row["id"])
            result["skipped"] += 1           # leave pending, reason logged
            continue
        try:
            sent = email_service._deliver(
                db, email=director, subject=row["subject"], body=row["body"],
                html=None, category="monitor", project_id=row["project_id"],
            )
        except Exception:                    # noqa: BLE001 — reconcile before any retry
            logger.exception("Monitor send failed for outbox row %s", row["id"])
            db.execute("UPDATE monitor_outbox SET status = 'failed' WHERE id = ?", (row["id"],))
            result["failed"] += 1
            continue
        email_id = sent.get("id") if isinstance(sent, dict) else None
        db.execute(
            "UPDATE monitor_outbox SET status = 'sent', sent_at = ?, email_id = ? WHERE id = ?",
            (now_s, email_id, row["id"]),
        )
        result["sent"] += 1

    return result
