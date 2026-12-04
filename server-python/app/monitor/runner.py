"""The scheduled tick: ties website / blogs / reconcile / reports / incidents into
one run. The runner records the scheduled checks in monitor_runs and flushes the
outbox after queuing the digests.

Each slot is claimed transactionally (INSERT ... ON CONFLICT (run_key) DO NOTHING
RETURNING id), so two instances firing in the same minute cannot both run
(OPS-01). Each project is wrapped in its own try/except, so one project's failure
records an error and downgrades the run to 'partial' without aborting the others
(OPS-06). The daily heartbeat is enqueued with a 'daily:<date>' dedupe key, so it
goes out once a day even though the tick runs every 15 minutes (OPS-05).

Sending stays gated: outbox.flush only sends when MONITOR_SEND_ENABLED is on (it
is off through the pilot dry run), otherwise rows simply stay pending.

Period selection: incident detection runs against the PREVIOUS calendar month —
the most recently closed period, the one a shortfall or a late report can actually
be confirmed for. Blogs reconcile and report delivery run against BOTH the previous
month (confirmed compliance) AND the current, still-open month (in-progress
status for the Status tab), reusing this run's blog discovery so the month is only
scanned once. Website health is not period-scoped.
"""

import json
import logging
from datetime import datetime, timezone

from . import blogs, config as mcfg, outbox, reconcile, reports_check, website

logger = logging.getLogger(__name__)


def _now_str(now: datetime) -> str:
    return now.strftime("%Y-%m-%d %H:%M:%S")


def _previous_period(now: datetime) -> str:
    if now.month == 1:
        return f"{now.year - 1}-12"
    return f"{now.year}-{now.month - 1:02d}"


def _coerce_config(config) -> dict:
    if isinstance(config, dict):
        return config
    try:
        return json.loads(config) if config else {}
    except (ValueError, TypeError):
        return {}


def _assemble_compliance(db, *, eligible, period_key, include_incidents) -> list[dict]:
    """Read-only per-project compliance blocks for the weekly/monthly digest.

    Reads monitor_period_results (blogs/reports) and, for the weekly digest,
    monitor_incidents — no writes, same read-only pattern as the daily summary.
    """
    projects: list[dict] = []
    for proj in eligible:
        pid = proj["project_id"]
        block: dict = {"project_id": pid, "project_name": proj["project_name"]}

        blog_row = db.execute(
            "SELECT status, detail FROM monitor_period_results"
            " WHERE project_id = ? AND period_key = ? AND dimension = 'blogs'",
            (pid, period_key),
        ).fetchone()
        if blog_row is not None:
            d = _coerce_config(blog_row["detail"])
            block["blogs"] = {
                "status": blog_row["status"],
                "target": d.get("target"),
                "verified": d.get("verified_count"),
                "team": d.get("team_count"),
                "missing_from_dashboard": d.get("missing_from_dashboard") or [],
                "unverified_team": d.get("unverified_team") or [],
            }

        report_row = db.execute(
            "SELECT status, detail FROM monitor_period_results"
            " WHERE project_id = ? AND period_key = ? AND dimension = 'reports'",
            (pid, period_key),
        ).fetchone()
        if report_row is not None:
            d = _coerce_config(report_row["detail"])
            block["reports"] = {
                "status": report_row["status"],
                "due_at": d.get("due_at"),
                "reason": d.get("reason"),
                "missing": d.get("missing") or [],
                "failed": d.get("failed") or [],
            }

        if include_incidents:
            inc_rows = db.execute(
                "SELECT kind, severity, status, opened_at FROM monitor_incidents"
                " WHERE project_id = ? AND status = 'open' ORDER BY opened_at",
                (pid,),
            ).fetchall()
            block["incidents"] = [
                {"kind": r["kind"], "severity": r["severity"],
                 "status": r["status"], "opened_at": r["opened_at"]}
                for r in inc_rows
            ]

        projects.append(block)
    return projects


def _finalise(db, run_id, status, now, summary) -> None:
    db.execute(
        "UPDATE monitor_runs SET status = ?, finished_at = ?, summary = ?::jsonb WHERE id = ?",
        (status, _now_str(now), json.dumps(summary, default=str), run_id),
    )


def run_project_checks(db, *, run_id, project_id: int, project_name, config: dict,
                       now: datetime, director) -> dict:
    """The per-project check block shared by the scheduled tick and the manual
    Recheck, so the two paths can never drift.

    Runs website health, then (when enabled) a SINGLE blog discovery whose
    coverage feeds reconcile for BOTH the previous (closed) and the current
    (open) month, report checks for both months, and previous-month incident
    detection. It never flushes the outbox — the caller owns sending. Returns the
    per-project summary dict; it may raise, and the caller records that per
    project without aborting the others.
    """
    period = _previous_period(now)
    current = now.strftime("%Y-%m")          # the in-progress month
    psum: dict = {"project_id": project_id, "project_name": project_name}

    if config.get("website_enabled", True):
        obs = website.check_website(db, run_id=run_id, project_id=project_id, now=now)
        psum["website"] = [[t, s] for (t, s, _ev) in (obs or [])]
    if config.get("blog_enabled", False):
        disc = blogs.discover(db, project_id=project_id, now=now)
        coverage = disc.get("coverage")
        psum["blog_coverage"] = coverage
        psum["blog_discovered"] = disc.get("discovered_count")
        # Previous (closed) month: a shortfall here can be a confirmed miss.
        rec = reconcile.reconcile(db, project_id=project_id, period_key=period,
                                  coverage=coverage, now=now)
        psum["blog_status"] = rec.get("status") if rec else None
        # Current (open) month: in-progress compliance for the Status tab. Reuses
        # this run's coverage — the site is not scanned again — and the open-period
        # ladder yields met/short/unknown/not_configured, never a confirmed 'missed'.
        rec_cur = reconcile.reconcile(db, project_id=project_id, period_key=current,
                                      coverage=coverage, now=now)
        psum["blog_status_current"] = rec_cur.get("status") if rec_cur else None
    if config.get("report_enabled", False):
        # Freeze both the period under evaluation (freeze-on-first-evaluation) and
        # the current, still-open period, so each period's recipient set is
        # snapshotted while it is current.
        reports_check.freeze_report_obligation(db, project_id=project_id,
                                               period_key=period, now=now)
        reports_check.freeze_report_obligation(db, project_id=project_id,
                                               period_key=current, now=now)
        rep = reports_check.reports_check(db, project_id=project_id, period_key=period, now=now)
        psum["report_status"] = rep.get("status") if rep else None
        # Current (open) month: typically pending / not-yet-due.
        rep_cur = reports_check.reports_check(db, project_id=project_id, period_key=current, now=now)
        psum["report_status_current"] = rep_cur.get("status") if rep_cur else None
    inc = outbox.process_incidents(db, project_id=project_id, period_key=period, now=now,
                                   project_name=project_name, config=config,
                                   director_email=director)
    psum["incidents"] = {"opened": inc.get("opened"), "resolved": inc.get("resolved"),
                         "enqueued": len(inc.get("enqueued", []))}
    return psum


def run_tick(db, *, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    now_s = _now_str(now)
    run_key = "tick:" + now.strftime("%Y-%m-%dT%H:%M")

    # Claim the slot. ON CONFLICT DO NOTHING means a second instance in the same
    # minute gets no id back and bows out — one run per slot, no lock to get stuck.
    cur = db.execute(
        "INSERT INTO monitor_runs (run_key, kind, status, started_at)"
        " VALUES (?, 'tick', 'running', ?)"
        " ON CONFLICT (run_key) DO NOTHING",
        (run_key, now_s),
    )
    run_id = cur.lastrowid
    if run_id is None:
        return {"status": "skipped", "reason": "slot already claimed", "run_key": run_key}

    try:
        period = _previous_period(now)
        director = mcfg.MONITOR_DIRECTOR_EMAIL
        pilot = set(mcfg.MONITOR_PILOT_PROJECT_IDS)

        # The allowlist is an OPTIONAL restriction: empty/unset => every enabled
        # project is monitored; non-empty => restrict to those ids.
        rows = db.execute(
            "SELECT s.project_id, s.config, p.name AS project_name"
            "  FROM monitor_settings s JOIN projects p ON p.id = s.project_id"
            " WHERE s.enabled = 1",
        ).fetchall()
        eligible = rows if not pilot else [r for r in rows if r["project_id"] in pilot]

        per_project: list = []
        errors = 0
        for proj in eligible:
            pid = proj["project_id"]
            config = _coerce_config(proj["config"])
            try:
                psum = run_project_checks(db, run_id=run_id, project_id=pid,
                                          project_name=proj["project_name"], config=config,
                                          now=now, director=director)
            except Exception as exc:  # noqa: BLE001 — one project must not abort the tick
                logger.exception("Monitor tick: project %s failed", pid)
                psum = {"project_id": pid, "project_name": proj["project_name"],
                        "error": f"{type(exc).__name__}: {exc}"}
                errors += 1
            per_project.append(psum)

        summary = {
            "date": now.strftime("%Y-%m-%d"), "period": period, "run_key": run_key,
            "projects": len(eligible), "errors": errors, "per_project": per_project,
        }
        # Daily heartbeat — dedupe makes it once per day even at a 15-minute cadence.
        outbox.enqueue_daily(db, summary=summary, to_email=director, now=now)

        # Weekly (Monday) and monthly (1st) compliance digests. The hour guard
        # opens the window; the dedupe key makes each go out once per period even
        # though several ticks fall inside the window.
        if outbox.is_weekly_slot(now):
            weekly = {
                "week": f"{now.isocalendar()[0]}-W{now.isocalendar()[1]:02d}",
                "period": now.strftime("%Y-%m"),      # current month, month-to-date
                "projects": _assemble_compliance(
                    db, eligible=eligible, period_key=now.strftime("%Y-%m"),
                    include_incidents=True),
            }
            summary["weekly_enqueued"] = outbox.enqueue_weekly(
                db, summary=weekly, to_email=director, now=now)
        if outbox.is_monthly_slot(now):
            monthly = {
                "month": period,                      # previous (just-closed) month
                "projects": _assemble_compliance(
                    db, eligible=eligible, period_key=period, include_incidents=False),
            }
            summary["monthly_enqueued"] = outbox.enqueue_monthly(
                db, summary=monthly, to_email=director, now=now)

        summary["flush"] = outbox.flush(db, now=now)

        status = "partial" if errors else "ok"
        _finalise(db, run_id, status, now, summary)
        return {"status": status, "run_id": run_id, "summary": summary}

    except Exception as exc:  # noqa: BLE001 — never leave the run stuck 'running'
        logger.exception("Monitor tick failed after claiming the slot")
        summary = {"error": f"{type(exc).__name__}: {exc}", "run_key": run_key}
        _finalise(db, run_id, "error", now, summary)
        return {"status": "error", "run_id": run_id, "summary": summary}
