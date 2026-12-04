"""Monthly report delivery vs deadline (objective 4).

For one project + period_key, decide whether the monthly report was delivered to
its required recipients on time, and persist the verdict as one
monitor_period_results row (dimension='reports').

Fairness, as everywhere in the Monitor: we never call a 'missed' we cannot prove.
A report that was sent but whose delivery events have not been polled yet is
'pending' / 'overdue_unconfirmed', not 'missed'; a message with no delivery
events at all is 'unknown'.

The deadline for reporting month M falls in M+1 at the project's configured day
and local time (stdlib zoneinfo). The link between an Email Log row and the report
period is the emails.report_version_id column added in this step — which is what
makes REP-10 structurally true: a dispatch for another project or month simply
does not carry this project's sent version id, so it can never be credited here.

REP-13 (fixed here): the required-recipient set and due settings are SNAPSHOTTED
into the period's 'report' obligation when it freezes (freeze_report_obligation).
reports_check then uses the frozen snapshot for a frozen period, so a later
recipient or settings edit cannot retroactively change a closed period's verdict;
the edit is recorded in monitor_audit, never applied. An unfrozen current period
(or a pre-migration NULL snapshot) falls back to the current recipients/settings.

Pure helpers (compute_due_at / classify_report) take `now` and do no DB, network,
or clock read. reports_check reads report_version / emails / email_events /
project_recipients / monitor_settings / monitor_obligations / projects read-only
and writes ONLY the one monitor_period_results row. The separate
freeze_report_obligation is the only writer of the snapshot: it writes
monitor_obligations (and, on a post-freeze change, monitor_audit) and reads the
rest read-only. No email, no monitor_runs.
"""

import calendar
import json
import sqlite3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .config import MONITOR_DEFAULT_TZ
from ..services.email_tracking import EVENT_STATUS


# ── Pure helpers ───────────────────────────────────────────────────────────────

def _iso(dt: datetime | None) -> str | None:
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt is not None else None


def _resolve_tz(_tz=None):
    """The single report zone (IST / MONITOR_DEFAULT_TZ). Per-project timezones are
    no longer honoured, so any argument is ignored; the second tuple element stays
    True to mean 'the single configured zone was used'."""
    return ZoneInfo(MONITOR_DEFAULT_TZ), True


def _parse_hhmm(value) -> tuple[int, int]:
    try:
        hours, minutes = str(value or "18:00").split(":")
        h, m = int(hours), int(minutes)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    except (ValueError, AttributeError):
        pass
    return 18, 0


def compute_due_at(period_key: str, due_day, due_time, tz=None) -> datetime:
    """The reporting deadline for month `period_key`, as an aware UTC datetime.

    ALL deadlines are evaluated in IST (Asia/Kolkata), the single configured zone
    (config.MONITOR_DEFAULT_TZ). Any per-project `tz` is accepted for call
    compatibility but IGNORED. The deadline lands in the following month on
    `due_day` at `due_time` (interpreted as IST); a due_day past that month's
    length clamps to the last day.
    """
    year, month = (int(part) for part in period_key.split("-"))
    if month == 12:
        next_year, next_month = year + 1, 1
    else:
        next_year, next_month = year, month + 1

    last_day = calendar.monthrange(next_year, next_month)[1]
    day = max(1, min(int(due_day) if due_day else 5, last_day))
    hour, minute = _parse_hhmm(due_time)
    zone = ZoneInfo(MONITOR_DEFAULT_TZ)                 # IST only; per-project tz ignored
    local = datetime(next_year, next_month, day, hour, minute, tzinfo=zone)
    return local.astimezone(timezone.utc)


def classify_report(*, report_state, required_recipients, deliveries, due_at, now,
                    configured: bool = True):
    """Return (status, actual, detail) for one report period. Pure.

    deliveries = {recipient: {"delivered_at": datetime|None, "bounced": bool}},
    containing only recipients that have at least one delivery event; an empty
    mapping for a sent report means no events were seen at all.
    """
    if not configured:
        return ("not_configured", 0,
                {"reason": "not_configured", "per_recipient": {}, "completion_at": None})

    if report_state in ("none", "draft", "in_review"):
        reason = "not_generated" if report_state == "none" else "draft"
        status = "missed" if now >= due_at else "pending"
        return (status, 0, {"reason": reason, "per_recipient": {}, "completion_at": None})

    # report_state == 'sent'
    if not deliveries:
        return ("unknown", 0,
                {"reason": "no_delivery_events", "per_recipient": {}, "completion_at": None})

    per_recipient: dict = {}
    delivered_times: list = []
    missing: list = []
    failed: list = []
    for recipient in required_recipients:
        state = deliveries.get(recipient)
        delivered_at = state.get("delivered_at") if state else None
        bounced = bool(state.get("bounced")) if state else False
        if delivered_at is not None:
            # A successful delivery supersedes any earlier bounce.
            per_recipient[recipient] = {"delivered_at": _iso(delivered_at), "bounced": False}
            delivered_times.append(delivered_at)
        elif bounced:
            per_recipient[recipient] = {"delivered_at": None, "bounced": True}
            failed.append(recipient)
        else:
            per_recipient[recipient] = {"delivered_at": None, "bounced": False}
            missing.append(recipient)

    if not missing and not failed:
        completion = max(delivered_times)
        status = "on_time" if completion <= due_at else "late"
        return (status, 1, {"per_recipient": per_recipient, "completion_at": _iso(completion)})

    if failed:
        return ("failed", 0, {"reason": "recipient_bounced", "per_recipient": per_recipient,
                              "completion_at": None, "missing": missing, "failed": failed})

    # Some required recipient has no delivered event, none failed.
    reason = "awaiting_delivery" if now < due_at else "overdue_unconfirmed"
    return ("pending", 0, {"reason": reason, "per_recipient": per_recipient,
                           "completion_at": None, "missing": missing})


# ── IO wrapper ─────────────────────────────────────────────────────────────────

def _next_period(period_key: str) -> str:
    year, month = (int(part) for part in period_key.split("-"))
    return f"{year + 1}-01" if month == 12 else f"{year}-{month + 1:02d}"


def _parse_ts(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _collect_deliveries(db, *, sent_version_id, project_id, period_key) -> dict:
    """Per-recipient delivery state from email_events for the sent report message.

    email_events is deduped on (message_id, event, recipient, occurred_at), so a
    replayed or out-of-order batch is idempotent here (REP-11).
    """
    rows = db.execute(
        "SELECT id, message_id FROM emails"
        " WHERE report_version_id = ? AND category = 'report'",
        (sent_version_id,),
    ).fetchall()
    if not rows:
        # Legacy bridge: rows written before report_version_id existed. Matched by
        # project + category + the month the report would have gone out in.
        rows = db.execute(
            "SELECT id, message_id FROM emails"
            " WHERE project_id = ? AND category = 'report' AND report_version_id IS NULL"
            "   AND substr(sent_at, 1, 7) IN (?, ?)",
            (project_id, period_key, _next_period(period_key)),
        ).fetchall()

    deliveries: dict = {}
    for row in rows:
        message_id = row["message_id"]
        if not message_id:
            continue
        events = db.execute(
            "SELECT recipient, event, occurred_at FROM email_events WHERE message_id = ?",
            (message_id,),
        ).fetchall()
        for event in events:
            recipient = (event["recipient"] or "").strip().lower()
            if not recipient:
                continue
            status = EVENT_STATUS.get(event["event"])
            timestamp = _parse_ts(event["occurred_at"])
            entry = deliveries.setdefault(recipient, {"delivered_at": None, "bounced": False})
            if status == "delivered" and timestamp is not None:
                if entry["delivered_at"] is None or timestamp < entry["delivered_at"]:
                    entry["delivered_at"] = timestamp
            elif status in ("bounced", "failed"):
                entry["bounced"] = True
    return deliveries


def _col(row, key, default=None):
    """Read a column from a DB Row or test dict, tolerating its absence."""
    try:
        value = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return value if value is not None else default


def _coerce(value, default):
    """A jsonb column may arrive as a Python object (psycopg) or a JSON string."""
    if isinstance(value, (dict, list)):
        return value
    if value in (None, ""):
        return default
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return default


def _required_recipients(primary, ccs, cc_required: bool) -> list[str]:
    """The set a report must reach: the primary, plus the CCs when CC is required."""
    required: list[str] = []
    if primary:
        required.append(str(primary).strip().lower())
    if cc_required:
        required.extend(str(c).strip().lower() for c in (ccs or []) if c)
    return required


def _audit_recipient_drift(db, *, project_id, period_key, frozen, current, now_s) -> None:
    """Record (once per project+period) that recipients/settings changed after the
    period froze. The frozen snapshot is kept; the change is only noted."""
    detail = {
        "period_key": period_key, "kind": "report",
        "frozen_required_recipients": frozen,
        "current_required_recipients": current,
        "note": "recipient/settings change after freeze; frozen set retained, not applied",
    }
    db.execute(
        "INSERT INTO monitor_audit (actor, action, project_id, detail, created_at)"
        " SELECT 'monitor', 'report_recipients_change_after_freeze', ?, ?::jsonb, ?"
        " WHERE NOT EXISTS ("
        "   SELECT 1 FROM monitor_audit"
        "    WHERE project_id = ? AND action = 'report_recipients_change_after_freeze'"
        "      AND detail->>'period_key' = ?)",
        (project_id, json.dumps(detail, default=str), now_s, project_id, period_key),
    )


def freeze_report_obligation(db: sqlite3.Connection, *, project_id: int,
                             period_key: str, now: datetime | None = None) -> dict:
    """Snapshot the CURRENT required recipients + report settings into the period's
    'report' obligation, exactly once (REP-13).

    A frozen snapshot is NEVER overwritten: a later recipient/settings change to a
    frozen period is recorded via monitor_audit instead of applied. Returns a small
    status dict. Writes only monitor_obligations / monitor_audit; reads elsewhere
    read-only.
    """
    now = now or datetime.now(timezone.utc)
    now_s = now.strftime("%Y-%m-%d %H:%M:%S")

    settings = db.execute(
        "SELECT report_due_day, report_due_time, timezone, config"
        " FROM monitor_settings WHERE project_id = ?",
        (project_id,),
    ).fetchone()
    if settings is None:
        return {"frozen": False, "reason": "no settings to snapshot"}
    config = _coerce(_col(settings, "config"), {})

    recipients = db.execute(
        "SELECT primary_email, cc_emails FROM project_recipients WHERE project_id = ?",
        (project_id,),
    ).fetchone()
    primary = _col(recipients, "primary_email") if recipients is not None else None
    if not primary:
        return {"frozen": False, "reason": "no recipient to snapshot"}
    ccs = _col(recipients, "cc_emails", []) if recipients is not None else []
    cc_required = bool(config.get("report_cc_required"))
    required = _required_recipients(primary, ccs, cc_required)
    snapshot = {
        "report_due_day": _col(settings, "report_due_day"),
        "report_due_time": _col(settings, "report_due_time"),
        "timezone": _col(settings, "timezone"),
        "report_cc_required": cc_required,
    }

    existing = db.execute(
        "SELECT required_recipients, frozen_at FROM monitor_obligations"
        " WHERE project_id = ? AND period_key = ? AND kind = 'report'",
        (project_id, period_key),
    ).fetchone()
    if existing is not None and _col(existing, "frozen_at") is not None:
        frozen_required = _coerce(_col(existing, "required_recipients"), []) or []
        drift = sorted(str(r).lower() for r in frozen_required) != sorted(required)
        if drift:
            _audit_recipient_drift(db, project_id=project_id, period_key=period_key,
                                   frozen=frozen_required, current=required, now_s=now_s)
        return {"frozen": True, "drift": drift}

    # Create/freeze. ON CONFLICT ... WHERE frozen_at IS NULL => an already-frozen
    # row is never re-frozen even under a concurrent tick.
    db.execute(
        "INSERT INTO monitor_obligations"
        "   (project_id, period_key, kind, target_count, required_recipients,"
        "    config_snapshot, frozen_at)"
        " VALUES (?, ?, 'report', 0, ?::jsonb, ?::jsonb, ?)"
        " ON CONFLICT (project_id, period_key, kind) DO UPDATE SET"
        "     required_recipients = EXCLUDED.required_recipients,"
        "     config_snapshot = EXCLUDED.config_snapshot,"
        "     frozen_at = EXCLUDED.frozen_at"
        "   WHERE monitor_obligations.frozen_at IS NULL",
        (project_id, period_key, json.dumps(required),
         json.dumps(snapshot, default=str), now_s),
    )
    return {"frozen": True, "created": True, "drift": False}


def reports_check(db: sqlite3.Connection, *, project_id: int, period_key: str,
                  now: datetime | None = None) -> dict | None:
    """Reconcile report delivery vs deadline for one project/period.

    When the period's 'report' obligation is frozen (REP-13), the required
    recipients and due settings come from that snapshot, so a later recipient or
    settings edit cannot change a closed period's verdict. An unfrozen period (or a
    pre-migration NULL snapshot) falls back to the current recipients/settings.
    """
    now = now or datetime.now(timezone.utc)

    project = db.execute("SELECT id FROM projects WHERE id = ?", (project_id,)).fetchone()
    if project is None:
        return None

    settings = db.execute(
        "SELECT report_due_day, report_due_time, timezone, config"
        " FROM monitor_settings WHERE project_id = ?",
        (project_id,),
    ).fetchone()
    config = _coerce(_col(settings, "config"), {}) if settings is not None else {}

    # REP-13: prefer the frozen snapshot for the required set and due settings.
    obligation = db.execute(
        "SELECT required_recipients, config_snapshot, frozen_at FROM monitor_obligations"
        " WHERE project_id = ? AND period_key = ? AND kind = 'report'",
        (project_id, period_key),
    ).fetchone()
    frozen_required = _coerce(_col(obligation, "required_recipients"), None) if obligation is not None else None
    is_frozen = (obligation is not None and _col(obligation, "frozen_at") is not None
                 and isinstance(frozen_required, list))

    if is_frozen:
        snapshot = _coerce(_col(obligation, "config_snapshot"), {})
        required = [str(r).strip().lower() for r in frozen_required if r]
        due_day = snapshot.get("report_due_day", _col(settings, "report_due_day", 5))
        due_time = snapshot.get("report_due_time", _col(settings, "report_due_time", "18:00"))
        # Enrolled at freeze time with a known recipient set.
        configured = bool(required)
    else:
        due_day = _col(settings, "report_due_day", 5)
        due_time = _col(settings, "report_due_time", "18:00")
        recipients = db.execute(
            "SELECT primary_email, cc_emails FROM project_recipients WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        primary = _col(recipients, "primary_email") if recipients is not None else None
        ccs = _col(recipients, "cc_emails", []) if recipients is not None else []
        cc_required = bool(config.get("report_cc_required"))
        required = _required_recipients(primary, ccs, cc_required)
        # Configured = enrolled in monitoring AND we know whom the report must reach.
        configured = settings is not None and bool(primary)

    # Deadlines are evaluated in IST only; any stored per-project timezone is unused.
    due_at = compute_due_at(period_key, due_day, due_time)

    version = db.execute(
        "SELECT id, status FROM report_version"
        " WHERE project_id = ? AND period_key = ?"
        " ORDER BY created_at DESC, id DESC LIMIT 1",
        (project_id, period_key),
    ).fetchone()
    report_state = version["status"] if version is not None else "none"
    sent_version_id = version["id"] if (version is not None and version["status"] == "sent") else None

    deliveries: dict = {}
    if configured and sent_version_id is not None:
        deliveries = _collect_deliveries(db, sent_version_id=sent_version_id,
                                         project_id=project_id, period_key=period_key)

    status, actual, cdetail = classify_report(
        report_state=report_state, required_recipients=required,
        deliveries=deliveries, due_at=due_at, now=now, configured=configured,
    )
    expected = 1 if configured else 0

    detail = {
        "report_version_id": sent_version_id,
        "report_status": report_state,
        "due_at": _iso(due_at),
        "used_tz": MONITOR_DEFAULT_TZ,
        "required_recipients": required,
        "recipients_source": "frozen" if is_frozen else "current",
        "per_recipient": cdetail.get("per_recipient", {}),
        "completion_at": cdetail.get("completion_at"),
    }
    for key in ("reason", "missing", "failed"):
        if key in cdetail:
            detail[key] = cdetail[key]

    db.execute(
        "INSERT INTO monitor_period_results"
        "   (project_id, period_key, dimension, expected, actual, status, detail, computed_at)"
        " VALUES (?, ?, 'reports', ?, ?, ?, ?::jsonb,"
        "         to_char((now() AT TIME ZONE 'UTC'), 'YYYY-MM-DD HH24:MI:SS'))"
        " ON CONFLICT (project_id, period_key, dimension) DO UPDATE SET"
        "     expected = EXCLUDED.expected, actual = EXCLUDED.actual,"
        "     status = EXCLUDED.status, detail = EXCLUDED.detail,"
        "     computed_at = EXCLUDED.computed_at",
        (project_id, period_key, expected, actual, status,
         json.dumps(detail, default=str)),
    )
    return {"status": status, "expected": expected, "actual": actual, "detail": detail}
