"""Tests for app/monitor/runner and app/monitor/watchdog.

The four check functions and process_incidents are monkeypatched (so no DB/network
behind them); enqueue_daily and flush run for real against a fake DB so the daily
dedupe (OPS-05) and the send gate are genuinely exercised.
"""

from datetime import datetime, timedelta, timezone

import pytest

from app.monitor import config as mcfg
from app.monitor import blogs, reconcile, reports_check, website, outbox, runner, watchdog

UTC = timezone.utc
NOW = datetime(2026, 12, 4, 7, 30, 0, tzinfo=UTC)


class _Cur:
    def __init__(self, one=None, many=None, lastrowid=None):
        self._one = one
        self._many = many or []
        self.lastrowid = lastrowid

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._many


class _FakeDB:
    def __init__(self, settings_rows=None, last_run=None):
        self.settings_rows = settings_rows or []
        self.last_run = last_run
        self.runs = []
        self.outbox = []
        self._rid = 0
        self._oid = 0

    def execute(self, sql, params=()):
        u = " ".join(sql.split()).upper()
        p = tuple(params)

        if u.startswith("INSERT INTO MONITOR_RUNS"):
            run_key = p[0]
            if any(r["run_key"] == run_key for r in self.runs):
                return _Cur(lastrowid=None)            # ON CONFLICT DO NOTHING
            self._rid += 1
            self.runs.append({"id": self._rid, "run_key": run_key, "status": "running",
                              "summary": None})
            return _Cur(lastrowid=self._rid)
        if u.startswith("UPDATE MONITOR_RUNS"):
            status, _finished, summary, rid = p
            for r in self.runs:
                if r["id"] == rid:
                    r["status"] = status
                    r["summary"] = summary
            return _Cur()
        if "FROM MONITOR_RUNS" in u:                   # watchdog's last-run read
            return _Cur(one=self.last_run)
        if "FROM MONITOR_SETTINGS" in u and "JOIN PROJECTS" in u:
            rows = self.settings_rows
            if "WHERE S.ENABLED = 1" in u:              # honour the real enabled filter
                rows = [r for r in rows if r.get("enabled", 1)]
            return _Cur(many=rows)

        if u.startswith("INSERT INTO MONITOR_OUTBOX"):
            dk, project_id, to_email, subject, body, html_body = p
            if any(o["dedupe_key"] == dk for o in self.outbox):
                return _Cur(lastrowid=None)
            self._oid += 1
            self.outbox.append({"id": self._oid, "dedupe_key": dk, "project_id": project_id,
                                "to_email": to_email, "subject": subject, "body": body,
                                "html_body": html_body, "status": "pending"})
            return _Cur(lastrowid=self._oid)
        if u.startswith("SELECT") and "FROM MONITOR_OUTBOX" in u and "PENDING" in u:
            return _Cur(many=[o for o in self.outbox if o["status"] == "pending"])
        if u.startswith("SELECT") and "FROM MONITOR_OUTBOX" in u:   # watchdog digest probe
            dk = p[0]
            return _Cur(one=(1 if any(o["dedupe_key"] == dk for o in self.outbox) else None))
        if u.startswith("UPDATE MONITOR_OUTBOX"):
            return _Cur()
        return _Cur()


@pytest.fixture(autouse=True)
def _patch_checks(monkeypatch):
    """Healthy, side-effect-free stand-ins for the heavy checks."""
    monkeypatch.setattr(website, "check_website", lambda db, **k: [("http_status", "ok", {})])
    monkeypatch.setattr(blogs, "discover", lambda db, **k: {"coverage": "complete", "discovered_count": 2})
    monkeypatch.setattr(reconcile, "reconcile", lambda db, **k: {"status": "met"})
    monkeypatch.setattr(reports_check, "reports_check", lambda db, **k: {"status": "on_time"})
    monkeypatch.setattr(outbox, "process_incidents",
                        lambda db, **k: {"opened": [], "ongoing": [], "resolved": [], "enqueued": []})
    monkeypatch.setattr(mcfg, "MONITOR_SEND_ENABLED", False)   # pilot: send OFF
    monkeypatch.setattr(mcfg, "MONITOR_DIRECTOR_EMAIL", "director@agency.example")


def _settings(*ids, config=None, enabled=()):
    """Build monitor_settings rows. By default every id is enabled; pass
    ``enabled={id: 0, ...}`` to mark some as disabled (the real query filters
    these out via ``WHERE s.enabled = 1``)."""
    en = dict(enabled)
    return [{"project_id": i, "config": (config or {}), "project_name": f"P{i}",
             "enabled": en.get(i, 1)} for i in ids]


def _daily_rows(db):
    return [o for o in db.outbox if o["dedupe_key"].startswith("daily:")]


# ── OPS-01: one run per slot ─────────────────────────────────────────────────

def test_ops01_one_run_per_slot(monkeypatch):
    monkeypatch.setattr(mcfg, "MONITOR_PILOT_PROJECT_IDS", [1])
    db = _FakeDB(settings_rows=_settings(1))

    first = runner.run_tick(db, now=NOW)
    second = runner.run_tick(db, now=NOW)            # same minute-slot

    assert first["status"] == "ok"
    assert second["status"] == "skipped"
    assert len(db.runs) == 1


# ── OPS-02: an erroring tick doesn't block the next slot ─────────────────────

def test_ops02_next_slot_proceeds_after_failure(monkeypatch):
    monkeypatch.setattr(mcfg, "MONITOR_PILOT_PROJECT_IDS", [1])
    monkeypatch.setattr(website, "check_website",
                        lambda db, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    db = _FakeDB(settings_rows=_settings(1))

    first = runner.run_tick(db, now=NOW)
    assert first["status"] == "partial"             # caught per-project

    # New slot, now healthy again.
    monkeypatch.setattr(website, "check_website", lambda db, **k: [("http_status", "ok", {})])
    second = runner.run_tick(db, now=NOW + timedelta(minutes=15))
    assert second["status"] == "ok"
    assert len(db.runs) == 2 and all(r["status"] != "running" for r in db.runs)


def test_catastrophic_failure_marks_run_error(monkeypatch):
    monkeypatch.setattr(mcfg, "MONITOR_PILOT_PROJECT_IDS", [1])
    monkeypatch.setattr(outbox, "flush",
                        lambda db, **k: (_ for _ in ()).throw(RuntimeError("flush died")))
    db = _FakeDB(settings_rows=_settings(1))
    res = runner.run_tick(db, now=NOW)
    assert res["status"] == "error"
    assert db.runs[0]["status"] == "error"          # finalised, not stuck 'running'


# ── OPS-05: daily digest enqueued exactly once per day ───────────────────────

def test_ops05_daily_digest_once_per_day(monkeypatch):
    monkeypatch.setattr(mcfg, "MONITOR_PILOT_PROJECT_IDS", [1])
    db = _FakeDB(settings_rows=_settings(1))

    runner.run_tick(db, now=NOW)
    runner.run_tick(db, now=NOW + timedelta(minutes=15))   # later slot, same day
    assert len(_daily_rows(db)) == 1


# ── OPS-06: one project throws, others still processed ───────────────────────

def test_ops06_one_project_fails_run_partial(monkeypatch):
    monkeypatch.setattr(mcfg, "MONITOR_PILOT_PROJECT_IDS", [1, 2])

    def flaky(db, *, run_id, project_id, now):
        if project_id == 2:
            raise RuntimeError("project 2 down")
        return [("http_status", "ok", {})]

    monkeypatch.setattr(website, "check_website", flaky)
    db = _FakeDB(settings_rows=_settings(1, 2))

    res = runner.run_tick(db, now=NOW)
    assert res["status"] == "partial"
    by_id = {p["project_id"]: p for p in res["summary"]["per_project"]}
    assert "error" not in by_id[1]                  # project 1 still processed
    assert "error" in by_id[2]                      # project 2's error recorded


# ── allowlist ∩ enabled ──────────────────────────────────────────────────────

def test_only_allowlisted_projects_processed(monkeypatch):
    monkeypatch.setattr(mcfg, "MONITOR_PILOT_PROJECT_IDS", [1])     # 2 enabled but not allowlisted
    seen = []
    monkeypatch.setattr(website, "check_website",
                        lambda db, *, run_id, project_id, now: seen.append(project_id) or [])
    db = _FakeDB(settings_rows=_settings(1, 2))

    res = runner.run_tick(db, now=NOW)
    assert seen == [1]
    assert [p["project_id"] for p in res["summary"]["per_project"]] == [1]


def test_empty_allowlist_monitors_all_enabled(monkeypatch):
    # New semantics: an empty/unset allowlist is NOT "monitor nothing" — it means
    # every enabled project is monitored. A disabled project is still skipped
    # (filtered out by the WHERE s.enabled = 1 query).
    monkeypatch.setattr(mcfg, "MONITOR_PILOT_PROJECT_IDS", [])
    seen = []
    monkeypatch.setattr(website, "check_website",
                        lambda db, *, run_id, project_id, now: seen.append(project_id) or [])
    db = _FakeDB(settings_rows=_settings(1, 2, 3, enabled={2: 0}))   # 2 is disabled

    res = runner.run_tick(db, now=NOW)
    assert res["status"] == "ok"
    assert seen == [1, 3]                               # both enabled projects monitored
    assert [p["project_id"] for p in res["summary"]["per_project"]] == [1, 3]


def test_no_enabled_projects_finishes_ok(monkeypatch):
    # Empty allowlist, but nothing enabled => nothing to monitor, clean finish.
    monkeypatch.setattr(mcfg, "MONITOR_PILOT_PROJECT_IDS", [])
    db = _FakeDB(settings_rows=_settings(1, enabled={1: 0}))
    res = runner.run_tick(db, now=NOW)
    assert res["status"] == "ok"
    assert res["summary"]["projects"] == 0


def test_runner_never_sends_with_flag_off(monkeypatch):
    monkeypatch.setattr(mcfg, "MONITOR_PILOT_PROJECT_IDS", [1])
    monkeypatch.setattr(outbox.email_service, "_deliver",
                        lambda *a, **k: pytest.fail("send must stay off"))
    db = _FakeDB(settings_rows=_settings(1))
    res = runner.run_tick(db, now=NOW)
    assert res["summary"]["flush"]["sent"] == 0
    assert all(o["status"] == "pending" for o in db.outbox)


# ── current-month reconcile alongside the previous month ─────────────────────

def test_current_and_previous_month_both_reconciled(monkeypatch):
    # In December the tick reconciles BOTH the closed previous month (2026-11)
    # and the open current month (2026-12), from a single blog discovery.
    monkeypatch.setattr(mcfg, "MONITOR_PILOT_PROJECT_IDS", [1])
    periods = []

    def rec(db, *, project_id, period_key, coverage, now):
        periods.append(period_key)
        return {"status": "short" if period_key == now.strftime("%Y-%m") else "met"}

    discovered = []
    monkeypatch.setattr(reconcile, "reconcile", rec)
    monkeypatch.setattr(blogs, "discover",
                        lambda db, **k: discovered.append(k["project_id"])
                        or {"coverage": "complete", "discovered_count": 2})
    db = _FakeDB(settings_rows=_settings(1, config={"blog_enabled": True}))

    res = runner.run_tick(db, now=NOW)                 # NOW = 2026-12-04
    assert set(periods) == {"2026-11", "2026-12"}      # both periods written
    assert discovered == [1]                           # discovery computed once, fed to both
    p = res["summary"]["per_project"][0]
    assert p["blog_status"] == "met"                   # previous month: confirmed compliance
    assert p["blog_status_current"] == "short"         # current month: in-progress


def test_current_month_blog_status_in_progress_not_missed(monkeypatch):
    # Drive the REAL compliance ladder through the runner: under target with
    # complete coverage, the closed previous month is a confirmed 'missed' while
    # the still-open current month is only 'short' — never a miss.
    monkeypatch.setattr(mcfg, "MONITOR_PILOT_PROJECT_IDS", [1])

    def rec(db, *, project_id, period_key, coverage, now):
        return reconcile.reconcile_blogs(4, [], [], coverage,
                                         now=now, period_key=period_key)

    monkeypatch.setattr(reconcile, "reconcile", rec)
    monkeypatch.setattr(blogs, "discover",
                        lambda db, **k: {"coverage": "complete", "discovered_count": 0})
    db = _FakeDB(settings_rows=_settings(1, config={"blog_enabled": True}))

    p = runner.run_tick(db, now=NOW)["summary"]["per_project"][0]
    assert p["blog_status"] == "missed"                # previous (closed) month
    assert p["blog_status_current"] == "short"         # current (open) month: pending
    assert p["blog_status_current"] != "missed"        # an open month is never a miss


# ── shared per-project helper (used by both the tick and Recheck) ────────────

def test_run_project_checks_shared_contract(monkeypatch):
    # The single helper both run_tick and the Recheck endpoint call: one blog
    # scan feeding reconcile for the previous AND current month, reports for both
    # months, and incident detection for the previous month only.
    rec_periods, rep_periods, inc_periods, scans = [], [], [], []
    monkeypatch.setattr(website, "check_website", lambda db, **k: [("http_status", "ok", {})])
    monkeypatch.setattr(blogs, "discover",
                        lambda db, **k: scans.append(k["project_id"])
                        or {"coverage": "complete", "discovered_count": 1})
    monkeypatch.setattr(reconcile, "reconcile",
                        lambda db, *, project_id, period_key, coverage, now:
                        rec_periods.append(period_key) or {"status": "met"})
    monkeypatch.setattr(reports_check, "freeze_report_obligation", lambda db, **k: None)
    monkeypatch.setattr(reports_check, "reports_check",
                        lambda db, *, project_id, period_key, now:
                        rep_periods.append(period_key) or {"status": "pending"})

    def proc(db, *, project_id, period_key, now, project_name, config, director_email):
        inc_periods.append(period_key)
        return {"opened": [], "resolved": [], "enqueued": []}

    monkeypatch.setattr(outbox, "process_incidents", proc)

    psum = runner.run_project_checks(
        _FakeDB(), run_id=1, project_id=7, project_name="P7",
        config={"website_enabled": True, "blog_enabled": True, "report_enabled": True},
        now=NOW, director="d@e.example")                # NOW = 2026-12-04

    assert scans == [7]                                 # exactly one blog scan
    assert set(rec_periods) == {"2026-11", "2026-12"}   # reconcile: both months
    assert set(rep_periods) == {"2026-11", "2026-12"}   # reports: both months
    assert inc_periods == ["2026-11"]                    # incidents: previous month only
    assert psum["blog_status_current"] == "met" and psum["report_status_current"] == "pending"


# ── Weekly / monthly compliance digests via the runner ───────────────────────

# 2026-11-30 Monday 08:00 (ISO 2026-W49); 2026-12-01 08:00 is the 1st of a month.
MONDAY_8 = datetime(2026, 11, 30, 8, 0, 0, tzinfo=UTC)
FIRST_8 = datetime(2026, 12, 1, 8, 0, 0, tzinfo=UTC)


def test_weekly_digest_enqueued_once_across_ticks(monkeypatch):
    monkeypatch.setattr(mcfg, "MONITOR_PILOT_PROJECT_IDS", [1])
    db = _FakeDB(settings_rows=_settings(1))

    runner.run_tick(db, now=MONDAY_8)
    runner.run_tick(db, now=MONDAY_8 + timedelta(minutes=15))   # later slot, same Monday

    weekly = [o for o in db.outbox if o["dedupe_key"].startswith("weekly:")]
    assert len(weekly) == 1                      # deduped once-per-ISO-week
    assert weekly[0]["dedupe_key"] == "weekly:2026-W49"
    assert all(o["status"] == "pending" for o in db.outbox)   # send gated off


def test_monthly_digest_enqueued_once_and_not_on_other_days(monkeypatch):
    monkeypatch.setattr(mcfg, "MONITOR_PILOT_PROJECT_IDS", [1])
    db = _FakeDB(settings_rows=_settings(1))

    runner.run_tick(db, now=FIRST_8)
    runner.run_tick(db, now=FIRST_8 + timedelta(minutes=15))

    monthly = [o for o in db.outbox if o["dedupe_key"].startswith("monthly:")]
    assert len(monthly) == 1
    assert monthly[0]["dedupe_key"] == "monthly:2026-11"       # the just-closed month

    # A later, ordinary slot (not the 1st, not a Monday) enqueues no new digest.
    runner.run_tick(db, now=datetime(2026, 12, 4, 9, 0, 0, tzinfo=UTC))
    assert len([o for o in db.outbox if o["dedupe_key"].startswith("monthly:")]) == 1
    assert [o for o in db.outbox if o["dedupe_key"].startswith("weekly:")] == []


def test_no_weekly_or_monthly_on_ordinary_tick(monkeypatch):
    monkeypatch.setattr(mcfg, "MONITOR_PILOT_PROJECT_IDS", [1])
    db = _FakeDB(settings_rows=_settings(1))
    runner.run_tick(db, now=NOW)                 # 2026-12-04 07:30 — Friday, before hour
    assert [o for o in db.outbox if o["dedupe_key"].startswith(("weekly:", "monthly:"))] == []


# ── Watchdog ──────────────────────────────────────────────────────────────────

def test_is_stale_unit():
    now = NOW
    assert watchdog.is_stale(None, now, 60) is True
    assert watchdog.is_stale(now - timedelta(minutes=120), now, 60) is True
    assert watchdog.is_stale(now - timedelta(minutes=10), now, 60) is False


def test_watchdog_stale_enqueues(monkeypatch):
    monkeypatch.setattr(mcfg, "MONITOR_SEND_ENABLED", False)
    monkeypatch.setattr(mcfg, "MONITOR_DIRECTOR_EMAIL", "director@agency.example")
    db = _FakeDB(last_run=None)                      # never ran -> stale
    res = watchdog.check_heartbeat(db, now=NOW, max_age_minutes=60)
    assert res["status"] == "alerted"
    assert any(o["dedupe_key"] == f"watchdog:{NOW.strftime('%Y-%m-%d')}" for o in db.outbox)


def test_watchdog_fresh_does_nothing(monkeypatch):
    monkeypatch.setattr(mcfg, "MONITOR_DIRECTOR_EMAIL", "director@agency.example")
    db = _FakeDB(last_run={"finished_at": (NOW - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S"),
                           "started_at": None})
    res = watchdog.check_heartbeat(db, now=NOW, max_age_minutes=60)
    assert res["status"] == "ok"
    assert db.outbox == []


def test_watchdog_dedupes_same_day(monkeypatch):
    monkeypatch.setattr(mcfg, "MONITOR_SEND_ENABLED", False)
    db = _FakeDB(last_run=None)
    watchdog.check_heartbeat(db, now=NOW, max_age_minutes=60)
    watchdog.check_heartbeat(db, now=NOW + timedelta(minutes=30), max_age_minutes=60)
    assert len([o for o in db.outbox if o["dedupe_key"].startswith("watchdog:")]) == 1
