"""Independent heartbeat watchdog.

Deliberately NOT part of the tick: it must still fire when the tick worker is
dead. It reads monitor_runs, decides staleness with a pure helper, and uses its
own enqueue + flush path. It never creates a monitor_runs row (the runner owns
those) and, like everything else, only ever mails the Director.

Run it on its own cron line (see deploy/monitor-cron.md).
"""

import html
import logging
from datetime import datetime, timedelta, timezone

from . import config as mcfg, outbox

logger = logging.getLogger(__name__)


def is_stale(last_run_at: datetime | None, now: datetime, max_age_minutes: int) -> bool:
    """Pure. True when there has been no successful run within the window."""
    if last_run_at is None:
        return True
    return (now - last_run_at) > timedelta(minutes=max_age_minutes)


def _parse_ts(value):
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def check_heartbeat(db, *, now: datetime | None = None, max_age_minutes: int = 60,
                    digest_due_hour: int | None = None) -> dict:
    """Alert the Director if the worker looks dead or the daily digest is missing.

    Returns {"status": "ok"} when healthy, or {"status": "alerted", ...} when a
    watchdog message was enqueued (and flushed, subject to the send gate).
    """
    now = now or datetime.now(timezone.utc)

    last = db.execute(
        "SELECT finished_at, started_at FROM monitor_runs"
        " WHERE status IN ('ok', 'partial') ORDER BY id DESC LIMIT 1",
    ).fetchone()
    last_at = _parse_ts(last["finished_at"] or last["started_at"]) if last is not None else None

    reason = None
    if is_stale(last_at, now, max_age_minutes):
        reason = (f"no successful monitor run within {max_age_minutes} minutes "
                  f"(last run: {last_at or 'never'})")
    elif digest_due_hour is not None and now.hour >= digest_due_hour:
        today = now.strftime("%Y-%m-%d")
        row = db.execute(
            "SELECT 1 FROM monitor_outbox WHERE dedupe_key = ?", (f"daily:{today}",)
        ).fetchone()
        if row is None:
            reason = f"daily digest for {today} is missing after {digest_due_hour:02d}:00"

    if reason is None:
        return {"status": "ok", "last_run_at": last_at.isoformat() if last_at else None}

    logger.warning("Monitor watchdog: %s", reason)
    subject = "[Monitor] Watchdog alert"
    body = "\n".join(["SEO Monitor watchdog alert", "", html.escape(reason), "",
                      "— SEO Monitor (internal)"])
    dedupe_key = f"watchdog:{now.strftime('%Y-%m-%d')}"
    enqueued = outbox.enqueue(db, dedupe_key=dedupe_key, project_id=None,
                              to_email=mcfg.MONITOR_DIRECTOR_EMAIL or "",
                              subject=subject, body=body)
    flushed = outbox.flush(db, now=now)
    return {"status": "alerted", "reason": reason, "enqueued": enqueued, "flush": flushed}
