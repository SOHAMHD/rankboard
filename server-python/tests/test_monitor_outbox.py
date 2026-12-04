"""Tests for app/monitor/outbox.

A small stateful fake DB enforces the two constraints that matter here — one open
incident per (project, kind) and the outbox dedupe_key — so OPS-07/08/09 are
exercised behaviourally, not just by inspecting SQL. email_service._deliver is
mocked; no network, no real DB.
"""

from datetime import datetime, timedelta, timezone

import pytest

from app.monitor import config as mcfg
from app.monitor import email_templates, outbox, watchdog

UTC = timezone.utc
NOW = datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC)
PERIOD = "2026-11"
DIRECTOR = "director@agency.example"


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
    def __init__(self, *, obs=None, blog=None, report=None, enabled=True, run_summary=None, projects=None):
        self.obs = obs
        self.blog = blog
        self.report = report
        self.enabled = enabled
        self.run_summary = run_summary
        self.projects = projects or []
        self.incidents = []
        self.outbox = []
        self._iid = 0
        self._oid = 0

    def execute(self, sql, params=()):
        u = " ".join(sql.split()).upper()
        p = tuple(params)

        # ── SELECTs ──
        if "FROM MONITOR_OBSERVATIONS" in u:
            return _Cur(one=self.obs)
        if "FROM MONITOR_SETTINGS" in u:
            return _Cur(one={"enabled": self.enabled})
        if "SELECT SUMMARY FROM MONITOR_RUNS" in u:
            return _Cur(one={"summary": self.run_summary})
        if "FROM MONITOR_RUNS" in u:
            return _Cur()
        if "FROM PROJECTS" in u:
            return _Cur(many=[project for project in self.projects if project["id"] in p])
        if "FROM MONITOR_PERIOD_RESULTS" in u and "'BLOGS'" in u:
            return _Cur(one=self.blog)
        if "FROM MONITOR_PERIOD_RESULTS" in u and "'REPORTS'" in u:
            return _Cur(one=self.report)
        if u.startswith("SELECT") and "FROM MONITOR_INCIDENTS" in u and "KIND = ?" in u:
            pid, kind = p
            for r in self.incidents:
                if r["project_id"] == pid and r["kind"] == kind and r["status"] == "open":
                    return _Cur(one=r)
            return _Cur(one=None)
        if u.startswith("SELECT") and "FROM MONITOR_INCIDENTS" in u and "STATUS = 'OPEN'" in u:
            pid = p[0]
            return _Cur(many=[r for r in self.incidents
                              if r["project_id"] == pid and r["status"] == "open"])
        if u.startswith("SELECT") and "FROM MONITOR_OUTBOX" in u and "STATUS = 'PENDING'" in u:
            return _Cur(many=[r for r in self.outbox if r["status"] == "pending"])

        # ── incident writes ──
        if u.startswith("INSERT INTO MONITOR_INCIDENTS"):
            self._iid += 1
            pid, kind, sev, opened_at, detail = p
            self.incidents.append({"id": self._iid, "project_id": pid, "kind": kind,
                                   "severity": sev, "status": "open", "opened_at": opened_at,
                                   "resolved_at": None, "detail": detail})
            return _Cur(lastrowid=self._iid)
        if u.startswith("UPDATE MONITOR_INCIDENTS") and "RESOLVED" in u:
            resolved_at, iid = p
            for r in self.incidents:
                if r["id"] == iid and r["status"] == "open":
                    r["status"] = "resolved"
                    r["resolved_at"] = resolved_at
            return _Cur()
        if u.startswith("UPDATE MONITOR_INCIDENTS"):
            detail, iid = p
            for r in self.incidents:
                if r["id"] == iid:
                    r["detail"] = detail
            return _Cur()

        # ── outbox writes ──
        if u.startswith("INSERT INTO MONITOR_OUTBOX"):
            dk, pid, to_email, subject, body, html_body = p
            if any(o["dedupe_key"] == dk for o in self.outbox):
                return _Cur(lastrowid=None)          # ON CONFLICT DO NOTHING
            self._oid += 1
            self.outbox.append({"id": self._oid, "dedupe_key": dk, "project_id": pid,
                                "to_email": to_email, "subject": subject, "body": body, "html_body": html_body,
                                "status": "pending", "email_id": None, "sent_at": None})
            return _Cur(lastrowid=self._oid)
        if u.startswith("UPDATE MONITOR_OUTBOX") and "FAILED" in u:
            oid = p[-1]
            for o in self.outbox:
                if o["id"] == oid:
                    o["status"] = "failed"
                    if len(p) == 2:
                        o["email_id"] = p[0]
            return _Cur()
        if u.startswith("UPDATE MONITOR_OUTBOX") and "SKIPPED" in u:
            for o in self.outbox:
                if o["id"] == p[0]:
                    o["status"] = "skipped"
            return _Cur()
        if u.startswith("UPDATE MONITOR_OUTBOX"):            # sent
            sent_at, email_id, oid = p
            for o in self.outbox:
                if o["id"] == oid:
                    o["status"] = "sent"
                    o["sent_at"] = sent_at
                    o["email_id"] = email_id
            return _Cur()
        return _Cur()


def _fail_obs(observed_at="2026-12-01 08:00:00"):
    return {"status": "fail", "evidence": {"http_status": 503}, "observed_at": observed_at}


def _ok_obs(observed_at="2026-12-01 08:30:00"):
    return {"status": "ok", "evidence": {"http_status": 200}, "observed_at": observed_at}


def _blocked_obs(code=403, observed_at="2026-12-01 08:00:00"):
    # What website.classify() now emits for a 401/403/408/429/451 (WEB-06).
    return {"status": "warn",
            "evidence": {"http_status": code, "blocked_or_limited": True,
                         "reason": f"access blocked/limited (HTTP {code}) — likely bot "
                                   "protection, WAF or rate limit; not a confirmed outage"},
            "observed_at": observed_at}


# ── WEB-06: a blocked/limited (warn) http_status opens no website_down ───────

@pytest.mark.parametrize("code", [401, 403, 429])
def test_web06_blocked_warn_opens_no_website_down_incident(code):
    db = _FakeDB(obs=_blocked_obs(code))
    # Condition detection must not see a website_down for a warn observation.
    active = outbox.detect_active_conditions(db, project_id=3, period_key=PERIOD)
    assert "website_down" not in active

    # And the full driver opens no incident and enqueues no Critical alert.
    s = outbox.process_incidents(db, project_id=3, period_key=PERIOD, now=NOW,
                                 project_name="Acme", director_email=DIRECTOR)
    assert s["opened"] == []
    assert db.incidents == []
    assert db.outbox == []


# ── decide_transitions (pure) ────────────────────────────────────────────────

def test_decide_transitions_opened_ongoing_resolved():
    assert outbox.decide_transitions({"website_down": {}}, set()) == [("website_down", "opened")]
    assert outbox.decide_transitions({"website_down": {}}, {"website_down"}) == [("website_down", "ongoing")]
    assert outbox.decide_transitions({}, {"website_down"}) == [("website_down", "resolved")]
    mixed = outbox.decide_transitions({"website_down": {}}, {"report_late"})
    assert ("website_down", "opened") in mixed and ("report_late", "resolved") in mixed


# ── OPS-07: one alert per open incident ──────────────────────────────────────

def test_ops07_one_alert_per_open_incident():
    db = _FakeDB(obs=_fail_obs())
    s1 = outbox.process_incidents(db, project_id=3, period_key=PERIOD, now=NOW,
                                  project_name="Acme", director_email=DIRECTOR)
    assert s1["opened"] == ["website_down"]
    assert len([o for o in db.outbox]) == 1

    s2 = outbox.process_incidents(db, project_id=3, period_key=PERIOD, now=NOW + timedelta(hours=1),
                                  project_name="Acme", director_email=DIRECTOR)
    assert s2["ongoing"] == ["website_down"]
    assert s2["enqueued"] == []
    assert len(db.outbox) == 1                    # no new alert while it stays open


# ── OPS-08: recovery once; later recurrence re-alerts ────────────────────────

def test_ops08_recovery_then_recurrence():
    db = _FakeDB(obs=_fail_obs())
    outbox.process_incidents(db, project_id=3, period_key=PERIOD, now=NOW,
                             project_name="Acme", director_email=DIRECTOR)
    assert len(db.outbox) == 1                    # initial alert

    # Condition clears -> resolution -> one recovery message.
    db.obs = _ok_obs()
    s = outbox.process_incidents(db, project_id=3, period_key=PERIOD, now=NOW + timedelta(hours=2),
                                 project_name="Acme", director_email=DIRECTOR)
    assert s["resolved"] == ["website_down"]
    assert len(db.outbox) == 2
    assert any(o["dedupe_key"].startswith("recovery:website_down:3:") for o in db.outbox)

    # Re-running while still resolved emits nothing further.
    outbox.process_incidents(db, project_id=3, period_key=PERIOD, now=NOW + timedelta(hours=3),
                             project_name="Acme", director_email=DIRECTOR)
    assert len(db.outbox) == 2

    # Recurrence on a later day -> NEW incident (new opened date) -> new alert.
    db.obs = _fail_obs(observed_at="2026-12-02 08:00:00")
    s2 = outbox.process_incidents(db, project_id=3, period_key=PERIOD,
                                  now=NOW + timedelta(days=1), project_name="Acme",
                                  director_email=DIRECTOR)
    assert s2["opened"] == ["website_down"]
    assert len(db.outbox) == 3
    assert any(o["dedupe_key"] == "incident:website_down:3:2026-12-02" for o in db.outbox)


# ── OPS-09: digest dedupe ────────────────────────────────────────────────────

def test_ops09_daily_dedupe():
    db = _FakeDB()
    summary = {"date": "2026-12-01", "projects": 4}
    assert outbox.enqueue_daily(db, summary=summary, to_email=DIRECTOR, now=NOW) is True
    assert outbox.enqueue_daily(db, summary=summary, to_email=DIRECTOR, now=NOW) is False
    assert len([o for o in db.outbox if o["dedupe_key"] == "daily:2026-12-01"]) == 1


# ── OPS-11 / OPS-12: send gate ───────────────────────────────────────────────

def test_ops11_dry_run_sends_nothing(monkeypatch):
    monkeypatch.setattr(mcfg, "MONITOR_SEND_ENABLED", False)
    monkeypatch.setattr(mcfg, "MONITOR_DIRECTOR_EMAIL", DIRECTOR)
    called = []
    monkeypatch.setattr(outbox.email_service, "_deliver",
                        lambda *a, **k: called.append(k) or {"id": 1, "delivery": "sent"})

    db = _FakeDB(obs=_fail_obs())
    outbox.process_incidents(db, project_id=3, period_key=PERIOD, now=NOW,
                             project_name="Acme", director_email=DIRECTOR)
    res = outbox.flush(db, now=NOW)

    assert called == []                           # _deliver never invoked
    assert res["sent"] == 0 and res["skipped"] == 1
    assert all(o["status"] == "pending" for o in db.outbox)


def test_ops11_12_flag_on_sends_to_director_only(monkeypatch):
    monkeypatch.setattr(mcfg, "MONITOR_SEND_ENABLED", True)
    monkeypatch.setattr(mcfg, "MONITOR_DIRECTOR_EMAIL", DIRECTOR)
    recipients = []

    def fake_deliver(db, *, email, subject, body, html=None, category=None, project_id=None):
        recipients.append(email)
        assert category == "monitor"
        assert "Website down" in html
        assert "HTTP response — 503" in body
        return {"id": 555, "delivery": "sent"}

    monkeypatch.setattr(outbox.email_service, "_deliver", fake_deliver)

    db = _FakeDB(obs=_fail_obs())
    outbox.process_incidents(db, project_id=3, period_key=PERIOD, now=NOW,
                             project_name="Acme", director_email=DIRECTOR)
    res = outbox.flush(db, now=NOW)

    assert res["sent"] == 1
    assert recipients == [DIRECTOR]               # OPS-12: only ever the Director
    row = db.outbox[0]
    assert row["status"] == "sent" and row["email_id"] == 555


def test_flush_unset_director_leaves_pending(monkeypatch):
    monkeypatch.setattr(mcfg, "MONITOR_SEND_ENABLED", True)
    monkeypatch.setattr(mcfg, "MONITOR_DIRECTOR_EMAIL", "")
    monkeypatch.setattr(outbox.email_service, "_deliver",
                        lambda *a, **k: pytest.fail("must not send without a Director"))

    db = _FakeDB(obs=_fail_obs())
    outbox.process_incidents(db, project_id=3, period_key=PERIOD, now=NOW, director_email="")
    res = outbox.flush(db, now=NOW)
    assert res["sent"] == 0 and res["skipped"] == 1
    assert db.outbox[0]["status"] == "pending"


def test_flush_skips_alert_if_project_was_disabled(monkeypatch):
    monkeypatch.setattr(mcfg, "MONITOR_SEND_ENABLED", True)
    monkeypatch.setattr(mcfg, "MONITOR_DIRECTOR_EMAIL", DIRECTOR)
    monkeypatch.setattr(outbox.email_service, "_deliver",
                        lambda *a, **k: pytest.fail("must not send for a disabled project"))
    db = _FakeDB(obs=_fail_obs(), enabled=False)
    outbox.process_incidents(db, project_id=3, period_key=PERIOD, now=NOW)

    assert outbox.flush(db, now=NOW) == {"sent": 0, "failed": 0, "skipped": 1}
    assert db.outbox[0]["status"] == "skipped"


def _daily_summary():
    return {
        "date": "2026-12-04", "period": "2026-11", "run_key": "tick:2026-12-04T08:15",
        "projects": 2, "errors": 1,
        "per_project": [{
            "project_id": 28, "project_name": "Galactic & Co",
            "website": [["http_status", "ok"], ["tls", "warn"]],
            "blog_coverage": "partial", "blog_discovered": 20,
            "blog_status": "not_configured", "blog_status_current": "short",
            "report_status": "on_time", "report_status_current": "pending",
            "incidents": {"opened": [], "resolved": ["website_down"], "enqueued": 1},
        }, {"project_id": 12, "project_name": "Can Estimating", "error": "TimeoutError: details"}],
    }


def test_daily_digest_shows_project_names_and_distinct_periods():
    message = email_templates.compose_daily(_daily_summary())
    assert "Galactic &amp; Co" in message.html_body
    assert "Homepage — Operational\nSSL certificate — Warning" in message.body
    assert "Blogs · December 2026 — Below target" in message.body
    assert "Blogs · November 2026 — Not configured" in message.body
    assert "Blog discovery coverage — Partial" in message.body
    assert "Articles found in the scan — 20" in message.body
    assert "Report delivery · December 2026 — Pending" in message.body
    assert "Report delivery · November 2026 — On time" in message.body
    assert "Resolved incidents — Website down" in message.body
    assert "Can Estimating\nChecks — Could not complete" in message.body
    assert "Projects with check errors — 1" in message.body
    assert "per_project:" not in message.body and "tick:" not in message.body


def test_pending_legacy_daily_is_rebuilt_from_its_saved_run(monkeypatch):
    monkeypatch.setattr(mcfg, "MONITOR_SEND_ENABLED", True)
    monkeypatch.setattr(mcfg, "MONITOR_DIRECTOR_EMAIL", DIRECTOR)
    sent = []
    monkeypatch.setattr(outbox.email_service, "_deliver",
                        lambda *a, **k: sent.append(k) or {"id": 1, "delivery": "sent"})
    summary = _daily_summary()
    summary["per_project"][0].pop("project_name")
    db = _FakeDB(run_summary=summary, projects=[{"id": 28, "name": "Galactic & Co"}])
    db.outbox.append({
        "id": 1, "dedupe_key": "daily:2026-12-04", "project_id": None, "status": "pending",
        "subject": "[Monitor] Daily summary — 2026-12-04", "html_body": None,
        "body": "run_key: tick:2026-12-04T08:15\nper_project:\n  project_id: 28",
    })

    assert outbox.flush(db, now=NOW)["sent"] == 1
    assert "Galactic & Co" in sent[0]["body"]
    assert "Galactic &amp; Co" in sent[0]["html"]
    assert "per_project:" not in sent[0]["body"]


@pytest.mark.parametrize("delivery", ["failed", "outbox"])
def test_unsent_provider_result_is_recorded_as_failed(monkeypatch, delivery):
    monkeypatch.setattr(mcfg, "MONITOR_SEND_ENABLED", True)
    monkeypatch.setattr(mcfg, "MONITOR_DIRECTOR_EMAIL", DIRECTOR)
    monkeypatch.setattr(outbox.email_service, "_deliver", lambda *a, **k: {"id": 31, "delivery": delivery})
    db = _FakeDB()
    outbox.enqueue_daily(db, summary=_daily_summary(), to_email=DIRECTOR, now=NOW)

    assert outbox.flush(db, now=NOW) == {"sent": 0, "failed": 1, "skipped": 0}
    assert db.outbox[0]["status"] == "failed"
    assert db.outbox[0]["email_id"] == 31


def test_all_monitor_email_types_deliver_their_rendered_html(monkeypatch):
    monkeypatch.setattr(mcfg, "MONITOR_SEND_ENABLED", True)
    monkeypatch.setattr(mcfg, "MONITOR_DIRECTOR_EMAIL", DIRECTOR)
    sent = []
    monkeypatch.setattr(outbox.email_service, "_deliver",
                        lambda *a, **k: sent.append(k) or {"id": len(sent), "delivery": "sent"})
    db = _FakeDB(obs=_fail_obs())
    outbox.process_incidents(db, project_id=3, period_key=PERIOD, now=NOW)
    db.obs = _ok_obs()
    outbox.process_incidents(db, project_id=3, period_key=PERIOD, now=NOW)
    outbox.enqueue_daily(db, summary=_daily_summary(), to_email=DIRECTOR, now=NOW)
    outbox.enqueue_weekly(db, summary={"week": "2026-W49", "period": PERIOD}, to_email=DIRECTOR, now=NOW)
    outbox.enqueue_monthly(db, summary={"month": PERIOD}, to_email=DIRECTOR, now=NOW)
    result = watchdog.check_heartbeat(db, now=NOW)

    assert result["flush"]["sent"] == 6
    for delivery, heading in zip(sent, [
        "Website down", "SEO Monitor incident resolved", "Daily SEO Monitor summary",
        "Weekly SEO compliance", "Monthly SEO compliance", "SEO Monitor watchdog alert",
    ], strict=True):
        assert f"<title>{heading}</title>" in delivery["html"]
        assert delivery["body"].startswith(heading)
        assert delivery["email"] == DIRECTOR


# ── OPS-13: escaping of remote strings ───────────────────────────────────────

def test_ops13_malicious_title_is_escaped():
    incident = {
        "kind": "blog_shortfall", "project_id": 3, "project_name": "Acme",
        "severity": "warn", "opened_at": "2026-12-01 09:00:00",
        "detail": {"result": {"unverified_team": ["https://x/<script>alert(1)</script>"]}},
    }
    message = email_templates.compose_alert(incident)
    assert "<script>" not in message.html_body
    assert "&lt;script&gt;" in message.html_body
    assert "https://x/<script>alert(1)</script>" in message.body


def test_blog_shortfall_only_on_missed():
    # 'short' / 'unknown' must NOT raise a blog incident.
    for status in ("short", "unknown", "met", "not_configured"):
        db = _FakeDB(blog={"status": status, "detail": {}})
        s = outbox.process_incidents(db, project_id=3, period_key=PERIOD, now=NOW,
                                     director_email=DIRECTOR)
        assert s["opened"] == []
    db = _FakeDB(blog={"status": "missed", "detail": {"expected": 4, "actual": 1}})
    s = outbox.process_incidents(db, project_id=3, period_key=PERIOD, now=NOW, director_email=DIRECTOR)
    assert s["opened"] == ["blog_shortfall"]


def test_report_late_only_on_late_or_missed():
    for status in ("pending", "unknown", "on_time", "not_configured"):
        db = _FakeDB(report={"status": status, "detail": {}})
        s = outbox.process_incidents(db, project_id=3, period_key=PERIOD, now=NOW,
                                     director_email=DIRECTOR)
        assert s["opened"] == []
    for status in ("late", "missed"):
        db = _FakeDB(report={"status": status, "detail": {}})
        s = outbox.process_incidents(db, project_id=3, period_key=PERIOD, now=NOW,
                                     director_email=DIRECTOR)
        assert s["opened"] == ["report_late"]


# ── Weekly / monthly cadence helpers (pure) ──────────────────────────────────

# 2026-11-30 is a Monday (ISO 2026-W49); 2026-12-01 is the 1st of the month.
MONDAY_8 = datetime(2026, 11, 30, 8, 0, 0, tzinfo=UTC)
FIRST_8 = datetime(2026, 12, 1, 8, 0, 0, tzinfo=UTC)


def test_is_weekly_slot_only_monday_after_hour():
    assert outbox.is_weekly_slot(MONDAY_8) is True
    assert outbox.is_weekly_slot(MONDAY_8.replace(hour=9)) is True
    assert outbox.is_weekly_slot(MONDAY_8.replace(hour=7)) is False       # before the hour
    assert outbox.is_weekly_slot(MONDAY_8 + timedelta(days=1)) is False    # Tuesday
    assert outbox.is_weekly_slot(datetime(2026, 11, 29, 10, tzinfo=UTC)) is False  # Sunday


def test_is_monthly_slot_only_first_after_hour():
    assert outbox.is_monthly_slot(FIRST_8) is True
    assert outbox.is_monthly_slot(FIRST_8.replace(hour=9)) is True
    assert outbox.is_monthly_slot(FIRST_8.replace(hour=7)) is False        # before the hour
    assert outbox.is_monthly_slot(datetime(2026, 12, 2, 10, tzinfo=UTC)) is False  # 2nd


# ── Weekly / monthly composers (pure; remote strings escaped) ────────────────

def test_compose_weekly_content_and_escaping():
    summary = {
        "week": "2026-W49", "period": "2026-12",
        "projects": [{
            "project_id": 3, "project_name": "Acme",
            "blogs": {"status": "short", "target": 4, "verified": 2, "team": 3,
                      "unverified_team": ["https://x/<script>alert(1)</script>"],
                      "missing_from_dashboard": []},
            "reports": {"status": "pending", "reason": "awaiting_delivery",
                        "missing": ["lead@client.test"], "failed": []},
            "incidents": [{"kind": "website_down", "severity": "critical",
                           "status": "open", "opened_at": "2026-11-30 08:00:00"}],
        }],
    }
    message = email_templates.compose_weekly(summary)
    assert "Weekly" in message.subject and "2026-W49" in message.subject
    assert "Target — 4" in message.body and "Verified live — 2" in message.body and "Logged by team — 3" in message.body
    assert "Report delivery — Pending" in message.body and "lead@client.test" in message.body
    assert "Open incident — Website down" in message.body
    # OPS-13: a malicious blog title never renders as markup.
    assert "<script>" not in message.html_body
    assert "&lt;script&gt;" in message.html_body


def test_compose_monthly_shows_pending_and_escapes():
    summary = {
        "month": "2026-11",
        "projects": [{
            "project_id": 5, "project_name": "<b>Beta</b>",
            "blogs": {"status": "missed", "target": 4, "verified": 1, "team": 1,
                      "unverified_team": [], "missing_from_dashboard": []},
            "reports": {"status": "pending", "reason": "overdue_unconfirmed",
                        "due_at": "2026-12-05 18:00:00", "missing": [], "failed": []},
        }],
    }
    message = email_templates.compose_monthly(summary)
    assert "Monthly" in message.subject and "2026-11" in message.subject
    assert "Target — 4" in message.body and "Blog commitment — Missed" in message.body
    assert "Report delivery — Pending" in message.body and "Report deadline — 2026-12-05 18:00:00" in message.body
    assert "<b>" not in message.html_body
    assert "&lt;b&gt;" in message.html_body


def test_compose_weekly_empty_projects():
    message = email_templates.compose_weekly({"week": "2026-W49", "period": "2026-12", "projects": []})
    assert "No eligible projects." in message.body


# ── Weekly / monthly dedupe (once per period across many ticks) ──────────────

def test_weekly_dedupe_once_per_iso_week():
    db = _FakeDB()
    summary = {"week": "2026-W49", "period": "2026-12", "projects": []}
    assert outbox.enqueue_weekly(db, summary=summary, to_email=DIRECTOR, now=MONDAY_8) is True
    # A later tick the same Monday must NOT enqueue a second weekly row.
    assert outbox.enqueue_weekly(db, summary=summary, to_email=DIRECTOR,
                                 now=MONDAY_8.replace(minute=15)) is False
    weekly = [o for o in db.outbox if o["dedupe_key"].startswith("weekly:")]
    assert len(weekly) == 1
    assert weekly[0]["dedupe_key"] == "weekly:2026-W49"
    assert weekly[0]["project_id"] is None


def test_monthly_dedupe_once_per_period():
    db = _FakeDB()
    summary = {"month": "2026-11", "projects": []}
    assert outbox.enqueue_monthly(db, summary=summary, to_email=DIRECTOR, now=FIRST_8) is True
    assert outbox.enqueue_monthly(db, summary=summary, to_email=DIRECTOR,
                                  now=FIRST_8.replace(minute=30)) is False
    monthly = [o for o in db.outbox if o["dedupe_key"].startswith("monthly:")]
    assert len(monthly) == 1
    assert monthly[0]["dedupe_key"] == "monthly:2026-11"   # previous month of Dec 1


def test_monthly_key_previous_month_across_year_boundary():
    db = _FakeDB()
    jan1 = datetime(2027, 1, 1, 8, 0, 0, tzinfo=UTC)
    outbox.enqueue_monthly(db, summary={"month": "2026-12", "projects": []},
                           to_email=DIRECTOR, now=jan1)
    assert db.outbox[0]["dedupe_key"] == "monthly:2026-12"  # Jan 1 -> prior December
