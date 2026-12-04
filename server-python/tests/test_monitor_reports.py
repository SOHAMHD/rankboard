"""Tests for app/monitor/reports_check.

Verdict logic and deadline maths are tested through the pure classify_report /
compute_due_at. IO tests use a fake DB (no network, no real DB) to prove the
report_version_id join (REP-10), dedupe handling (REP-11), and write isolation.
"""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.monitor import reports_check as rc

UTC = timezone.utc
DUE = datetime(2026, 12, 5, 18, 0, 0, tzinfo=UTC)
PERIOD = "2026-11"
A = "client@acme.com"
B = "ops@acme.com"
CC = "cc@acme.com"


def _delivered(dt, bounced=False):
    return {"delivered_at": dt, "bounced": bounced}


# ── compute_due_at ──────────────────────────────────────────────────────────────

def test_due_at_normal():
    # Always IST (Asia/Kolkata), even when a tz arg is passed: 18:00 IST == 12:30 UTC.
    assert rc.compute_due_at("2026-11", 5, "18:00", "UTC") == datetime(2026, 12, 5, 12, 30, tzinfo=UTC)


def test_due_at_clamps_day_past_month_length():
    # Reporting month 2026-01 -> deadline in 2026-02 (28 days); 12:00 IST == 06:30 UTC.
    assert rc.compute_due_at("2026-01", 31, "12:00", "UTC") == datetime(2026, 2, 28, 6, 30, tzinfo=UTC)


def test_due_at_ignores_any_project_timezone():
    # The per-project timezone is no longer honoured — every value yields the IST deadline.
    ist = datetime(2026, 12, 5, 12, 30, tzinfo=UTC)          # 18:00 Asia/Kolkata
    for tz in (None, "UTC", "America/New_York", "Australia/Sydney", "Not/AZone"):
        assert rc.compute_due_at("2026-11", 5, "18:00", tz) == ist


def test_resolve_tz_is_always_the_single_zone():
    zone, used_default = rc._resolve_tz("America/New_York")   # argument ignored
    assert used_default is True
    assert str(zone) == "Asia/Kolkata"


def test_deadline_boundary_is_ist_not_utc():
    # Proves the zone is IST: 18:00 IST is on time, 18:01 IST is late.
    due = rc.compute_due_at("2026-11", 5, "18:00", "UTC")     # tz ignored -> IST
    assert due == datetime(2026, 12, 5, 12, 30, tzinfo=UTC)
    ist = ZoneInfo("Asia/Kolkata")
    on_dot = {A: _delivered(datetime(2026, 12, 5, 18, 0, tzinfo=ist))}    # 18:00 IST
    one_min = {A: _delivered(datetime(2026, 12, 5, 18, 1, tzinfo=ist))}   # 18:01 IST
    after = due + timedelta(days=1)
    s_ok, _, _ = rc.classify_report(report_state="sent", required_recipients=[A],
                                    deliveries=on_dot, due_at=due, now=after)
    s_late, _, _ = rc.classify_report(report_state="sent", required_recipients=[A],
                                      deliveries=one_min, due_at=due, now=after)
    assert s_ok == "on_time" and s_late == "late"


# ── classify_report ─────────────────────────────────────────────────────────────

def test_rep01_on_time():
    status, actual, detail = rc.classify_report(
        report_state="sent", required_recipients=[A],
        deliveries={A: _delivered(DUE - timedelta(days=1))}, due_at=DUE, now=DUE + timedelta(days=1))
    assert status == "on_time" and actual == 1
    assert detail["completion_at"] == "2026-12-04 18:00:00"


def test_rep02_exactly_at_cutoff_is_on_time():
    status, _, _ = rc.classify_report(
        report_state="sent", required_recipients=[A],
        deliveries={A: _delivered(DUE)}, due_at=DUE, now=DUE + timedelta(hours=1))
    assert status == "on_time"


def test_rep03_after_cutoff_is_late():
    status, actual, _ = rc.classify_report(
        report_state="sent", required_recipients=[A],
        deliveries={A: _delivered(DUE + timedelta(minutes=1))}, due_at=DUE, now=DUE + timedelta(days=1))
    assert status == "late" and actual == 1


@pytest.mark.parametrize("state,reason", [("none", "not_generated"), ("draft", "draft"),
                                          ("in_review", "draft")])
def test_rep04_not_sent_after_cutoff_is_missed(state, reason):
    status, actual, detail = rc.classify_report(
        report_state=state, required_recipients=[A], deliveries={},
        due_at=DUE, now=DUE + timedelta(days=1))
    assert status == "missed" and actual == 0
    assert detail["reason"] == reason


def test_rep05_sent_undelivered_pending_then_overdue():
    before = rc.classify_report(report_state="sent", required_recipients=[A],
                                deliveries={A: _delivered(None)}, due_at=DUE, now=DUE - timedelta(days=1))
    after = rc.classify_report(report_state="sent", required_recipients=[A],
                               deliveries={A: _delivered(None)}, due_at=DUE, now=DUE + timedelta(days=1))
    assert before[0] == "pending" and before[2]["reason"] == "awaiting_delivery"
    assert after[0] == "pending" and after[2]["reason"] == "overdue_unconfirmed"  # never 'missed'


def test_rep06_bounce_then_success_counts_via_success():
    status, actual, detail = rc.classify_report(
        report_state="sent", required_recipients=[A],
        deliveries={A: _delivered(DUE - timedelta(hours=1), bounced=True)},
        due_at=DUE, now=DUE + timedelta(days=1))
    assert status == "on_time" and actual == 1
    assert detail["per_recipient"][A]["bounced"] is False


def test_rep07_two_required_one_delivered_names_missing():
    status, actual, detail = rc.classify_report(
        report_state="sent", required_recipients=[A, B],
        deliveries={A: _delivered(DUE - timedelta(hours=1))}, due_at=DUE, now=DUE - timedelta(days=1))
    assert status == "pending" and actual == 0
    assert detail["missing"] == [B]


def test_rep09_required_cc_missing_not_complete():
    status, _, detail = rc.classify_report(
        report_state="sent", required_recipients=[A, CC],
        deliveries={A: _delivered(DUE - timedelta(hours=1))}, due_at=DUE, now=DUE - timedelta(days=1))
    assert status == "pending"
    assert CC in detail["missing"]


def test_failed_when_required_bounced_no_success():
    status, actual, detail = rc.classify_report(
        report_state="sent", required_recipients=[A],
        deliveries={A: _delivered(None, bounced=True)}, due_at=DUE, now=DUE + timedelta(days=1))
    assert status == "failed" and actual == 0
    assert detail["failed"] == [A]


def test_rep12_no_events_is_unknown():
    status, actual, detail = rc.classify_report(
        report_state="sent", required_recipients=[A], deliveries={},
        due_at=DUE, now=DUE + timedelta(days=1))
    assert status == "unknown" and actual == 0
    assert detail["reason"] == "no_delivery_events"


def test_rep14_before_due_is_pending_not_overdue():
    status, _, detail = rc.classify_report(
        report_state="none", required_recipients=[A], deliveries={},
        due_at=DUE, now=DUE - timedelta(days=4))
    assert status == "pending"            # not 'missed': the deadline has not passed
    assert detail["reason"] == "not_generated"


def test_not_configured():
    status, actual, _ = rc.classify_report(
        report_state="sent", required_recipients=[], deliveries={},
        due_at=DUE, now=DUE, configured=False)
    assert status == "not_configured" and actual == 0


# ── IO: fake DB ─────────────────────────────────────────────────────────────────

class _Cur:
    def __init__(self, one=None, many=None):
        self._one = one
        self._many = many or []
        self.lastrowid = 1

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._many


class _FakeDB:
    def __init__(self, *, project={"id": 1}, settings=None, version=None,
                 recipients=None, emails_rows=None, events=None):
        self.statements = []
        self.project = project
        self.settings = settings
        self.version = version
        self.recipients = recipients
        self.emails_rows = emails_rows or []
        self.events = events or []

    def execute(self, sql, params=()):
        self.statements.append((sql, params))
        upper = sql.upper()
        stripped = upper.strip()
        if stripped.startswith(("INSERT", "UPDATE", "DELETE")):
            return _Cur()
        if "FROM PROJECTS" in upper:
            return _Cur(one=self.project)
        if "FROM MONITOR_SETTINGS" in upper:
            return _Cur(one=self.settings)
        if "FROM REPORT_VERSION" in upper:
            return _Cur(one=self.version)
        if "FROM PROJECT_RECIPIENTS" in upper:
            return _Cur(one=self.recipients)
        if "FROM EMAILS" in upper:
            return _Cur(many=self.emails_rows)
        if "FROM EMAIL_EVENTS" in upper:
            return _Cur(many=self.events)
        return _Cur()


def _io_db(**overrides):
    base = dict(
        project={"id": 3},
        settings={"report_due_day": 5, "report_due_time": "18:00", "timezone": "UTC", "config": {}},
        version={"id": 100, "status": "sent"},
        recipients={"primary_email": A, "cc_emails": []},
        emails_rows=[{"id": 1, "message_id": "<m1>"}],
        events=[{"recipient": A, "event": "delivered", "occurred_at": "2026-12-05 10:00:00"}],
    )
    base.update(overrides)
    return _FakeDB(**base)


def test_io_on_time_and_write_isolation():
    db = _io_db()
    res = rc.reports_check(db, project_id=3, period_key=PERIOD, now=datetime(2026, 12, 6, tzinfo=UTC))
    assert res["status"] == "on_time"
    assert res["expected"] == 1 and res["actual"] == 1

    writes = [s for s, _ in db.statements
              if s.strip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
    reads = [s for s, _ in db.statements if s.strip().upper().startswith("SELECT")]
    assert writes and all("monitor_period_results" in s for s in writes)
    allowed = ("projects", "monitor_settings", "report_version", "project_recipients",
               "emails", "email_events", "monitor_obligations")  # frozen-snapshot read
    assert all(any(t in s for t in allowed) for s in reads)


def test_rep10_join_is_by_report_version_id():
    db = _io_db()
    rc.reports_check(db, project_id=3, period_key=PERIOD, now=datetime(2026, 12, 6, tzinfo=UTC))
    # The delivery lookup is scoped to the sent version's id (100), so an unrelated
    # dispatch (different project/month/version) can never be credited here.
    emails_q = [(s, p) for s, p in db.statements
                if "FROM emails" in s and "report_version_id = ?" in s]
    assert emails_q and emails_q[0][1][0] == 100


def test_rep10_unrelated_dispatch_gets_no_credit():
    # No emails row carries this sent version id -> no deliveries -> unknown, not credited.
    db = _io_db(emails_rows=[])
    res = rc.reports_check(db, project_id=3, period_key=PERIOD, now=datetime(2026, 12, 6, tzinfo=UTC))
    assert res["status"] == "unknown" and res["actual"] == 0


def test_rep11_duplicate_events_collapse():
    deliveries = rc._collect_deliveries(
        _FakeDB(emails_rows=[{"id": 1, "message_id": "<m1>"}], events=[
            {"recipient": A, "event": "delivered", "occurred_at": "2026-12-05 10:00:00"},
            {"recipient": A, "event": "delivered", "occurred_at": "2026-12-05 10:00:00"},
            {"recipient": A, "event": "delivered", "occurred_at": "2026-12-04 09:00:00"},
        ]),
        sent_version_id=100, project_id=3, period_key=PERIOD)
    assert set(deliveries) == {A}
    assert deliveries[A]["delivered_at"] == datetime(2026, 12, 4, 9, 0, tzinfo=UTC)  # earliest


def test_io_not_configured_without_settings():
    db = _io_db(settings=None)
    res = rc.reports_check(db, project_id=3, period_key=PERIOD, now=datetime(2026, 12, 6, tzinfo=UTC))
    assert res["status"] == "not_configured"
    assert res["expected"] == 0


def test_io_missing_project_returns_none():
    db = _io_db(project=None)
    assert rc.reports_check(db, project_id=99, period_key=PERIOD) is None
    assert not any(s.strip().upper().startswith("INSERT") for s, _ in db.statements)


# ── REP-13: frozen recipient-set snapshot ────────────────────────────────────

C = "new-client@acme.com"           # a recipient introduced AFTER the freeze
EVAL = datetime(2026, 12, 6, tzinfo=UTC)
_SETTINGS = {"report_due_day": 5, "report_due_time": "18:00", "timezone": "UTC", "config": {}}


class _StatefulDB:
    """A small stateful fake: recipients are mutable, and monitor_obligations /
    monitor_audit are honoured (freeze never overwrites; audit dedupes per period)."""

    def __init__(self, *, recipients, project={"id": 3}, settings=None,
                 version={"id": 100, "status": "sent"},
                 emails_rows=None, events=None):
        self.project = project
        self.settings = settings if settings is not None else dict(_SETTINGS)
        self.recipients = recipients
        self.version = version
        self.emails_rows = emails_rows if emails_rows is not None else [{"id": 1, "message_id": "<m1>"}]
        self.events = events if events is not None else [
            {"recipient": A, "event": "delivered", "occurred_at": "2026-12-05 10:00:00"}]
        self.obligations = {}       # (pid, period, 'report') -> row
        self.audit = []
        self.statements = []

    def execute(self, sql, params=()):
        self.statements.append((sql, params))
        up = " ".join(sql.split()).upper()
        p = tuple(params)
        if up.startswith("SELECT"):
            if "FROM PROJECTS" in up:
                return _Cur(one=self.project)
            if "FROM MONITOR_SETTINGS" in up:
                return _Cur(one=self.settings)
            if "FROM MONITOR_OBLIGATIONS" in up:
                return _Cur(one=self.obligations.get((p[0], p[1], "report")))
            if "FROM REPORT_VERSION" in up:
                return _Cur(one=self.version)
            if "FROM PROJECT_RECIPIENTS" in up:
                return _Cur(one=self.recipients)
            if "FROM EMAILS" in up:
                return _Cur(many=self.emails_rows)
            if "FROM EMAIL_EVENTS" in up:
                return _Cur(many=self.events)
            return _Cur()
        if up.startswith("INSERT INTO MONITOR_OBLIGATIONS"):
            pid, period, req, snap, frozen_at = p
            key = (pid, period, "report")
            existing = self.obligations.get(key)
            if existing is None or existing.get("frozen_at") is None:   # never re-freeze
                self.obligations[key] = {"required_recipients": req,
                                         "config_snapshot": snap, "frozen_at": frozen_at}
            return _Cur()
        if up.startswith("INSERT INTO MONITOR_AUDIT"):
            pid, period = p[0], p[-1]
            action = "report_recipients_change_after_freeze"
            if not any(a["project_id"] == pid and a["period"] == period for a in self.audit):
                self.audit.append({"project_id": pid, "action": action,
                                   "period": period, "detail": p[1]})
            return _Cur()
        return _Cur()


def test_rep13_frozen_set_used_change_is_only_audited():
    # Frozen required set is [A]; the report was delivered to A on time.
    db = _StatefulDB(recipients={"primary_email": A, "cc_emails": []})
    assert db.obligations == {}
    first = rc.freeze_report_obligation(db, project_id=3, period_key=PERIOD, now=EVAL)
    assert first["frozen"] and first.get("created")

    # Recipient is changed AFTER the freeze. A re-freeze must NOT overwrite; it
    # records the change in monitor_audit and keeps the frozen set.
    db.recipients = {"primary_email": C, "cc_emails": []}
    second = rc.freeze_report_obligation(db, project_id=3, period_key=PERIOD, now=EVAL)
    assert second["frozen"] and second["drift"] is True
    assert A in db.obligations[(3, PERIOD, "report")]["required_recipients"]  # still [A]
    assert C not in db.obligations[(3, PERIOD, "report")]["required_recipients"]

    res = rc.reports_check(db, project_id=3, period_key=PERIOD, now=EVAL)
    assert res["detail"]["required_recipients"] == [A]       # frozen set, not [C]
    assert res["detail"]["recipients_source"] == "frozen"
    assert res["status"] == "on_time"                        # verdict unchanged by the edit

    drift_rows = [a for a in db.audit if a["action"] == "report_recipients_change_after_freeze"]
    assert len(drift_rows) == 1                              # the change is recorded, once


def test_rep13_audit_is_deduped_across_ticks():
    db = _StatefulDB(recipients={"primary_email": A, "cc_emails": []})
    rc.freeze_report_obligation(db, project_id=3, period_key=PERIOD, now=EVAL)
    db.recipients = {"primary_email": C, "cc_emails": []}
    rc.freeze_report_obligation(db, project_id=3, period_key=PERIOD, now=EVAL)
    rc.freeze_report_obligation(db, project_id=3, period_key=PERIOD, now=EVAL)  # tick again
    assert len([a for a in db.audit]) == 1                   # one audit row, not one per tick


def test_current_period_freezes_on_first_eval_and_stays_consistent():
    db = _StatefulDB(recipients={"primary_email": A, "cc_emails": []})
    rc.freeze_report_obligation(db, project_id=3, period_key=PERIOD, now=EVAL)
    res1 = rc.reports_check(db, project_id=3, period_key=PERIOD, now=EVAL)
    assert res1["detail"]["recipients_source"] == "frozen"
    assert res1["detail"]["required_recipients"] == [A]

    # A later recipient edit does not change the frozen period's evaluation.
    db.recipients = {"primary_email": C, "cc_emails": []}
    res2 = rc.reports_check(db, project_id=3, period_key=PERIOD, now=EVAL)
    assert res2["detail"]["required_recipients"] == [A]
    assert res2["status"] == res1["status"] == "on_time"


def test_backward_compatible_null_snapshot_falls_back_to_current():
    # A pre-migration obligation row: present but with no frozen snapshot.
    db = _StatefulDB(recipients={"primary_email": A, "cc_emails": []})
    db.obligations[(3, PERIOD, "report")] = {
        "required_recipients": None, "config_snapshot": None, "frozen_at": None}
    res = rc.reports_check(db, project_id=3, period_key=PERIOD, now=EVAL)
    assert res["detail"]["recipients_source"] == "current"
    assert res["detail"]["required_recipients"] == [A]
    assert res["status"] == "on_time"


def test_freeze_writes_only_obligations_and_audit():
    db = _StatefulDB(recipients={"primary_email": A, "cc_emails": []})
    rc.freeze_report_obligation(db, project_id=3, period_key=PERIOD, now=EVAL)
    db.recipients = {"primary_email": C, "cc_emails": []}
    rc.freeze_report_obligation(db, project_id=3, period_key=PERIOD, now=EVAL)
    writes = [s for s, _ in db.statements
              if s.strip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
    assert writes and all(("monitor_obligations" in s or "monitor_audit" in s) for s in writes)


def test_freeze_noop_without_recipient():
    db = _StatefulDB(recipients=None)                       # nothing to snapshot
    res = rc.freeze_report_obligation(db, project_id=3, period_key=PERIOD, now=EVAL)
    assert res["frozen"] is False
    assert db.obligations == {}
