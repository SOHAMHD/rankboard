"""Tests for the internal Monitor API (app/routers/monitor).

A standalone FastAPI app mounts the router; get_db and require_active_user are
overridden so auth logic (require_roles / require_project_access) runs for real
against a fake user and a fake DB. No live DB, no network.
"""

import json
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.db import get_db
from app.security import require_active_user
from app.routers import monitor as mon
from app.monitor import blogs, outbox, reconcile, reports_check, website


class _Cur:
    def __init__(self, one=None, many=None, lastrowid=None):
        self._one = one
        self._many = many or []
        self.lastrowid = lastrowid

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._many


class FakeDB:
    def __init__(self, *, projects=None, settings=None, join_rows=None, obligations=None,
                 observations=None, period_results=None, articles=None, incidents=None, runs=None):
        self.projects = projects or {}
        self.settings = settings or {}
        self.join_rows = join_rows or []
        self.obligations = dict(obligations or {})
        self.observations = observations or []
        self.period_results = period_results or []
        self.articles = articles or []
        self.incidents = incidents or []
        self.runs = runs or []
        self.audit = []
        self.writes = []
        self._rid = max([r["id"] for r in self.runs], default=0)

    def execute(self, sql, params=()):
        u = " ".join(sql.split()).upper()
        p = tuple(params)
        if u.startswith(("INSERT", "UPDATE", "DELETE")):
            self.writes.append((u, p))

        if "FROM PROJECTS WHERE ID = ?" in u:
            return _Cur(one=self.projects.get(p[0]))
        if "FROM MONITOR_SETTINGS S JOIN PROJECTS P" in u:
            return _Cur(many=self.join_rows)
        if "FROM MONITOR_SETTINGS WHERE PROJECT_ID = ?" in u:
            return _Cur(one=self.settings.get(p[0]))

        # /months: distinct period keys across results + articles, newest first.
        if "UNION SELECT PERIOD_KEY FROM MONITOR_ARTICLES" in u:
            keys = {r["period_key"] for r in self.period_results if r.get("period_key")}
            keys |= {a["period_key"] for a in self.articles if a.get("period_key")}
            return _Cur(many=[{"period_key": k} for k in sorted(keys, reverse=True)])

        if "FROM MONITOR_OBSERVATIONS" in u:
            rows = [o for o in self.observations if o["project_id"] == p[0]]
            # Month-window filter: observed_at >= ? AND observed_at < ? (p[1], p[2]).
            if "OBSERVED_AT >= ? AND OBSERVED_AT < ?" in u:
                lo, hi = p[1], p[2]
                rows = [o for o in rows if lo <= o["observed_at"] < hi]
            if "CHECK_TYPE = 'HTTP_STATUS'" in u:
                rows = [o for o in rows if o["check_type"] == "http_status"]
            rows = sorted(rows, key=lambda o: o["observed_at"], reverse=True)  # ORDER BY DESC
            if "LIMIT 1" in u:
                return _Cur(one=rows[0] if rows else None)
            return _Cur(many=rows)
        if "FROM MONITOR_PERIOD_RESULTS" in u:
            rows = [r for r in self.period_results if r["project_id"] == p[0]]
            if "PERIOD_KEY = ?" in u:                      # month filter (p[1])
                rows = [r for r in rows if r["period_key"] == p[1]]
            if "DIMENSION = 'BLOGS'" in u:
                rows = [r for r in rows if r["dimension"] == "blogs"]
            elif "DIMENSION = 'REPORTS'" in u:
                rows = [r for r in rows if r["dimension"] == "reports"]
            # _project_status reads a single row (LIMIT 1); project_detail reads
            # many (LIMIT ?). Distinguish on the literal LIMIT 1.
            if "LIMIT 1" in u:
                return _Cur(one=rows[0] if rows else None)
            return _Cur(many=rows)
        if "SELECT TARGET_COUNT FROM MONITOR_OBLIGATIONS" in u:
            # blog_summary / reconcile read: (project_id, period_key, 'blog')
            tc = self.obligations.get((p[0], p[1], "blog"))
            return _Cur(one=({"target_count": tc} if tc is not None else None))
        if "COUNT(*) FROM MONITOR_ARTICLES" in u:
            n = len([a for a in self.articles
                     if a["project_id"] == p[0] and a["period_key"] == p[1]])
            return _Cur(one=(n,))
        if "FROM MONITOR_ARTICLES" in u:
            rows = [a for a in self.articles if a["project_id"] == p[0]]
            if "PERIOD_KEY = ?" in u:                      # month filter (p[1])
                rows = [a for a in rows if a["period_key"] == p[1]]
            return _Cur(many=rows)
        if "COUNT(*) FROM MONITOR_INCIDENTS" in u:
            # Active-in-month: opened before next_start (p[1]) and not resolved
            # before month_start (p[2]).
            next_start, month_start = p[1], p[2]
            n = len([i for i in self.incidents
                     if i["project_id"] == p[0]
                     and i["opened_at"] < next_start
                     and (i.get("resolved_at") is None or i["resolved_at"] >= month_start)])
            return _Cur(one=(n,))
        if "FROM MONITOR_INCIDENTS" in u:
            if "WHERE STATUS = ?" in u:
                return _Cur(many=[i for i in self.incidents if i["status"] == p[0]])
            if "WHERE PROJECT_ID = ?" in u:
                rows = [i for i in self.incidents if i["project_id"] == p[0]]
                if "OPENED_AT < ?" in u:                   # active-in-month window
                    next_start, month_start = p[1], p[2]
                    rows = [i for i in rows
                            if i["opened_at"] < next_start
                            and (i.get("resolved_at") is None or i["resolved_at"] >= month_start)]
                return _Cur(many=rows)
            return _Cur(many=list(self.incidents))
        if "FROM MONITOR_RUNS WHERE RUN_KEY = ?" in u:
            return _Cur(one=next((r for r in self.runs if r["run_key"] == p[0]), None))
        if "FROM MONITOR_RUNS" in u:
            ordered = sorted(self.runs, key=lambda r: r["id"], reverse=True)
            return _Cur(one=ordered[0] if ordered else None) if "LIMIT 1" in u else _Cur(many=ordered)

        if u.startswith("INSERT INTO MONITOR_SETTINGS"):
            self.settings[p[0]] = {"enabled": p[1], "website_url": p[2], "wp_api_base": p[3],
                                   "monthly_blog_target": p[4], "report_due_day": p[5],
                                   "report_due_time": p[6], "timezone": p[7], "config": p[8]}
            return _Cur(lastrowid=p[0])
        if u.startswith("INSERT INTO MONITOR_OBLIGATIONS"):
            self.obligations[(p[0], p[1], "blog")] = p[2]
            return _Cur(lastrowid=1)
        if u.startswith("INSERT INTO MONITOR_AUDIT"):
            self.audit.append({"actor": p[0], "project_id": p[1], "detail": p[2]})
            return _Cur(lastrowid=1)
        if u.startswith("INSERT INTO MONITOR_RUNS"):
            if any(r["run_key"] == p[0] for r in self.runs):
                return _Cur(lastrowid=None)
            self._rid += 1
            self.runs.append({"id": self._rid, "run_key": p[0], "kind": "recheck",
                              "status": "running", "started_at": p[1], "finished_at": None,
                              "summary": None})
            return _Cur(lastrowid=self._rid)
        return _Cur()


def _client(db, role="Super Admin"):
    app = FastAPI()
    app.include_router(mon.router, prefix="/api/monitor")
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_active_user] = lambda: {"id": 1, "email": "a@b.com",
                                                             "role": role, "status": "active"}
    return TestClient(app)


def _obligation_for(db, pid, target):
    return [k for k, v in db.obligations.items() if k[0] == pid and v == target]


# ── validate_settings (pure) ──────────────────────────────────────────────────

def test_validate_settings_ok():
    values, config_updates, errors = mon.validate_settings(
        {"enabled": True, "website_url": "acme.com", "monthly_blog_target": 4,
         "report_due_day": 5, "report_due_time": "18:00", "timezone": "Asia/Kolkata",
         "blog_enabled": True})
    assert errors == {}
    assert values["enabled"] == 1 and values["monthly_blog_target"] == 4
    assert config_updates["blog_enabled"] is True


@pytest.mark.parametrize("payload,bad_key", [
    ({"monthly_blog_target": -1}, "monthly_blog_target"),
    ({"report_due_day": 45}, "report_due_day"),
    ({"report_due_time": "9am"}, "report_due_time"),
    ({"website_url": "has spaces bad"}, "website_url"),
    ({"blog_method": "medium"}, "blog_method"),       # not an allowed adapter
    ({"feed_url": "not a url"}, "feed_url"),           # malformed feed URL
    ({"request_timeout_s": 0}, "request_timeout_s"),   # below 1
    ({"request_timeout_s": 61}, "request_timeout_s"),  # above 60
    ({"request_timeout_s": "20"}, "request_timeout_s"),  # not an int
])
def test_validate_settings_errors(payload, bad_key):
    _v, _c, errors = mon.validate_settings(payload)
    assert bad_key in errors


@pytest.mark.parametrize("seconds", [1, 20, 60])
def test_validate_settings_request_timeout_persists(seconds):
    _v, config_updates, errors = mon.validate_settings({"request_timeout_s": seconds})
    assert errors == {} and config_updates["request_timeout_s"] == seconds


def test_validate_settings_ignores_timezone():
    # Per-project timezone is no longer accepted: it never errors and is not
    # persisted (all deadlines are IST). Even a nonsense zone is simply ignored.
    values, config_updates, errors = mon.validate_settings({"timezone": "Not/AZone"})
    assert errors == {}
    assert "timezone" not in values and "timezone" not in config_updates


@pytest.mark.parametrize("method", ["wordpress", "rss", "auto"])
def test_validate_settings_blog_method_persists(method):
    _v, config_updates, errors = mon.validate_settings({"blog_method": method})
    assert errors == {} and config_updates["blog_method"] == method


def test_validate_settings_feed_url_persists_and_clears():
    _v, c_set, errors = mon.validate_settings({"feed_url": "https://site.com/blog?format=rss"})
    assert errors == {} and c_set["feed_url"] == "https://site.com/blog?format=rss"
    _v, c_clear, errors = mon.validate_settings({"feed_url": ""})   # clearing is allowed
    assert errors == {} and c_clear["feed_url"] is None


# ── CFG-01: enable a valid project ────────────────────────────────────────────

def test_cfg01_enable_persists_settings_and_obligation():
    db = FakeDB(projects={5: {"id": 5, "name": "Acme"}})
    r = _client(db).patch("/api/monitor/projects/5/settings",
                          json={"enabled": True, "website_url": "acme.com",
                                "monthly_blog_target": 4, "website_enabled": True})
    assert r.status_code == 200
    body = r.json()
    assert body["enabled"] is True and body["monthly_blog_target"] == 4
    assert db.settings[5]["enabled"] == 1
    assert _obligation_for(db, 5, 4)                 # obligation snapshot written
    assert len(db.audit) == 1                        # audited


# ── CFG-05: invalid input → 422, nothing persisted ───────────────────────────

@pytest.mark.parametrize("payload", [
    {"monthly_blog_target": -1},
    {"report_due_day": 45},
    {"website_url": "has spaces bad"},
    {"blog_method": "medium"},                       # invalid adapter
    {"feed_url": "has spaces bad"},                  # malformed feed URL
])
def test_cfg05_invalid_422_nothing_written(payload):
    db = FakeDB(projects={5: {"id": 5, "name": "Acme"}})
    r = _client(db).patch("/api/monitor/projects/5/settings", json=payload)
    assert r.status_code == 422
    assert db.writes == []                           # no settings/obligation/audit write
    assert db.audit == []


def test_rss_blog_method_configurable_from_settings():
    # A non-WordPress blog can be set to RSS with a feed URL entirely via the API.
    db = FakeDB(projects={5: {"id": 5, "name": "Acme"}})
    r = _client(db).patch("/api/monitor/projects/5/settings",
                          json={"enabled": True, "blog_enabled": True,
                                "blog_method": "rss",
                                "feed_url": "https://acme.com/blog?format=rss"})
    assert r.status_code == 200
    body = r.json()
    assert body["blog_method"] == "rss"
    assert body["feed_url"] == "https://acme.com/blog?format=rss"
    assert body["config"]["blog_method"] == "rss"
    assert body["config"]["feed_url"] == "https://acme.com/blog?format=rss"


def test_settings_default_blog_method_is_wordpress():
    # Existing behaviour unchanged: a project that never set a method reads back
    # the WordPress default and no feed URL.
    db = FakeDB(projects={5: {"id": 5, "name": "Acme"}})
    r = _client(db).patch("/api/monitor/projects/5/settings",
                          json={"enabled": True, "website_url": "acme.com"})
    assert r.status_code == 200
    body = r.json()
    assert body["blog_method"] == "wordpress" and body["feed_url"] is None


# ── CFG-06: effective-dating protects a closed month ─────────────────────────

def test_cfg06_closed_month_obligation_unchanged():
    db = FakeDB(projects={5: {"id": 5, "name": "Acme"}},
                obligations={(5, "2000-01", "blog"): 4})   # a closed month
    r = _client(db).patch("/api/monitor/projects/5/settings",
                          json={"monthly_blog_target": 6, "reason": "new SOW"})
    assert r.status_code == 200
    assert db.obligations[(5, "2000-01", "blog")] == 4     # closed month untouched
    assert _obligation_for(db, 5, 6)                       # current period set to 6
    assert len(db.audit) == 1
    detail = json.loads(db.audit[0]["detail"])
    assert detail["reason"] == "new SOW"


# ── CFG-08: Super Admin writes (audited); Admin cannot; Admin reads ──────────

def test_cfg08_admin_cannot_write_but_can_read():
    db = FakeDB(projects={5: {"id": 5, "name": "Acme"}})
    # Admin PATCH → 403, nothing written.
    w = _client(db, role="Admin").patch("/api/monitor/projects/5/settings",
                                        json={"enabled": True})
    assert w.status_code == 403
    assert db.writes == []
    # Admin GET settings → 200.
    r = _client(db, role="Admin").get("/api/monitor/projects/5/settings")
    assert r.status_code == 200


# ── CFG-09: Team/Client denied, no evidence leaked ───────────────────────────

@pytest.mark.parametrize("role", ["Team", "Client"])
def test_cfg09_team_client_denied_no_evidence(role):
    db = FakeDB(projects={5: {"id": 5, "name": "Acme"}},
                observations=[{"project_id": 5, "check_type": "http_status", "status": "fail",
                               "observed_at": "2026-12-01 00:00:00", "evidence": {"secret": 1}}])
    r = _client(db, role=role).get("/api/monitor/projects/5")
    assert r.status_code == 403
    assert "observations" not in r.text and "evidence" not in r.text


# ── CFG-10: unknown project rejected server-side ─────────────────────────────

def test_cfg10_unknown_project_404():
    db = FakeDB(projects={5: {"id": 5, "name": "Acme"}})
    r = _client(db).get("/api/monitor/projects/999")
    assert r.status_code == 404


# ── month filter: project detail scopes every section to the chosen month ────

def _two_month_db():
    return FakeDB(
        projects={5: {"id": 5, "name": "Acme"}},
        observations=[
            {"project_id": 5, "check_type": "http_status", "status": "ok",
             "observed_at": "2026-11-10 08:00:00", "evidence": {}},
            {"project_id": 5, "check_type": "http_status", "status": "fail",
             "observed_at": "2026-10-10 08:00:00", "evidence": {}},
        ],
        articles=[
            {"project_id": 5, "url": "https://a/nov", "title": "Nov",
             "published_at": "2026-11-05 00:00:00", "period_key": "2026-11"},
            {"project_id": 5, "url": "https://a/oct", "title": "Oct",
             "published_at": "2026-10-05 00:00:00", "period_key": "2026-10"},
        ],
        period_results=[
            {"project_id": 5, "dimension": "blogs", "period_key": "2026-11",
             "status": "met", "expected": 4, "actual": 4, "detail": {}, "computed_at": None},
            {"project_id": 5, "dimension": "blogs", "period_key": "2026-10",
             "status": "short", "expected": 4, "actual": 1, "detail": {}, "computed_at": None},
        ],
    )


def test_project_detail_month_filters_all_sections():
    db = _two_month_db()
    nov = _client(db).get("/api/monitor/projects/5?month=2026-11").json()
    assert nov["month"] == "2026-11"
    assert [a["period_key"] for a in nov["articles"]] == ["2026-11"]
    assert [r["period_key"] for r in nov["period_results"]] == ["2026-11"]
    assert [o["observed_at"] for o in nov["observations"]] == ["2026-11-10 08:00:00"]

    # A different month returns different rows (same DB, no stale carry-over).
    oct_ = _client(db).get("/api/monitor/projects/5?month=2026-10").json()
    assert oct_["month"] == "2026-10"
    assert [a["period_key"] for a in oct_["articles"]] == ["2026-10"]
    assert [r["period_key"] for r in oct_["period_results"]] == ["2026-10"]
    assert [o["observed_at"] for o in oct_["observations"]] == ["2026-10-10 08:00:00"]


# ── blog_summary: the month's commitment, independent of reconcile ───────────

def _blog_settings(target):
    """A monitor_settings row carrying a monthly_blog_target (or None)."""
    return {5: {"enabled": 1, "website_url": "acme.com", "wp_api_base": None,
                "monthly_blog_target": target, "report_due_day": 5,
                "report_due_time": "18:00", "timezone": None,
                "config": json.dumps({"blog_enabled": True})}}


def _articles(n, period="2026-12"):
    return [{"project_id": 5, "url": f"https://a/{period}/{i}", "title": f"P{i}",
             "published_at": f"{period}-0{i+1} 00:00:00", "period_key": period}
            for i in range(n)]


def test_blog_summary_target_set_none_published():
    db = FakeDB(projects={5: {"id": 5, "name": "Acme"}}, settings=_blog_settings(6))
    bs = _client(db).get("/api/monitor/projects/5?month=2026-12").json()["blog_summary"]
    assert bs == {"target": 6, "published": 0, "remaining": 6}


def test_blog_summary_partial_published():
    db = FakeDB(projects={5: {"id": 5, "name": "Acme"}}, settings=_blog_settings(6),
                articles=_articles(2))
    bs = _client(db).get("/api/monitor/projects/5?month=2026-12").json()["blog_summary"]
    assert bs == {"target": 6, "published": 2, "remaining": 4}


def test_blog_summary_target_met_remaining_zero():
    db = FakeDB(projects={5: {"id": 5, "name": "Acme"}}, settings=_blog_settings(6),
                articles=_articles(7))                   # over target
    bs = _client(db).get("/api/monitor/projects/5?month=2026-12").json()["blog_summary"]
    assert bs == {"target": 6, "published": 7, "remaining": 0}   # never negative


def test_blog_summary_no_target_configured():
    db = FakeDB(projects={5: {"id": 5, "name": "Acme"}}, settings=_blog_settings(None),
                articles=_articles(3))
    bs = _client(db).get("/api/monitor/projects/5?month=2026-12").json()["blog_summary"]
    assert bs == {"target": None, "published": 3, "remaining": None}


def test_blog_summary_prefers_frozen_obligation():
    # A frozen obligation for the period wins over monitor_settings.monthly_blog_target.
    db = FakeDB(projects={5: {"id": 5, "name": "Acme"}}, settings=_blog_settings(6),
                obligations={(5, "2026-12", "blog"): 8}, articles=_articles(2))
    bs = _client(db).get("/api/monitor/projects/5?month=2026-12").json()["blog_summary"]
    assert bs == {"target": 8, "published": 2, "remaining": 6}   # 8 (obligation), not 6


def test_blog_summary_is_month_aware():
    # December obligation 6; November settings target 6. Each month sees its own
    # target, its own published count, and no stale carry-over.
    db = FakeDB(projects={5: {"id": 5, "name": "Acme"}}, settings=_blog_settings(6),
                obligations={(5, "2026-12", "blog"): 4},
                articles=_articles(1, "2026-12") + _articles(5, "2026-11"))
    dec = _client(db).get("/api/monitor/projects/5?month=2026-12").json()["blog_summary"]
    nov = _client(db).get("/api/monitor/projects/5?month=2026-11").json()["blog_summary"]
    assert dec == {"target": 4, "published": 1, "remaining": 3}   # Dec obligation + 1 post
    assert nov == {"target": 6, "published": 5, "remaining": 1}   # Nov settings + 5 posts


# ── Status view: report shown under its DUE month, blogs under calendar month ──

@pytest.mark.parametrize("m,prev", [
    ("2026-12", "2026-11"), ("2026-11", "2026-10"),
    ("2027-01", "2026-12"),                  # January rolls back to prior December
    ("2026-03", "2026-02"),
])
def test_previous_month_helper(m, prev):
    assert mon._previous_month(m) == prev


def _results_db():
    """Blogs results for Oct–Dec; report results keyed by REPORTING month
    (Oct, Nov, Dec) — each due on the 5th of the following month."""
    return FakeDB(
        projects={5: {"id": 5, "name": "Acme"}},
        period_results=[
            {"project_id": 5, "dimension": "blogs", "period_key": "2026-12",
             "status": "short", "expected": 4, "actual": 1, "detail": {}, "computed_at": None},
            {"project_id": 5, "dimension": "blogs", "period_key": "2026-11",
             "status": "met", "expected": 4, "actual": 4, "detail": {}, "computed_at": None},
            {"project_id": 5, "dimension": "blogs", "period_key": "2026-10",
             "status": "met", "expected": 4, "actual": 5, "detail": {}, "computed_at": None},
            {"project_id": 5, "dimension": "reports", "period_key": "2026-12",
             "status": "pending", "expected": 1, "actual": 0,
             "detail": {"due_at": "2027-01-05 18:00:00"}, "computed_at": None},
            {"project_id": 5, "dimension": "reports", "period_key": "2026-11",
             "status": "on_time", "expected": 1, "actual": 1,
             "detail": {"due_at": "2026-12-05 18:00:00"}, "computed_at": None},
            {"project_id": 5, "dimension": "reports", "period_key": "2026-10",
             "status": "late", "expected": 1, "actual": 1,
             "detail": {"due_at": "2026-11-05 18:00:00"}, "computed_at": None},
        ],
    )


def _split(body):
    pr = body["period_results"]
    return ([r for r in pr if r["dimension"] == "blogs"],
            [r for r in pr if r["dimension"] == "reports"])


def test_report_under_december_is_novembers():
    # Under December: blogs are December's; the report is the one DUE in December,
    # i.e. reporting-month November (due 5 Dec).
    blogs, reports = _split(_client(_results_db()).get("/api/monitor/projects/5?month=2026-12").json())
    assert [r["period_key"] for r in blogs] == ["2026-12"]
    assert len(reports) == 1
    assert reports[0]["period_key"] == "2026-11"            # reporting month
    assert reports[0]["reporting_month"] == "2026-11"
    assert reports[0]["due_month"] == "2026-12"
    assert reports[0]["detail"]["due_at"] == "2026-12-05 18:00:00"


def test_report_under_november_is_octobers():
    blogs, reports = _split(_client(_results_db()).get("/api/monitor/projects/5?month=2026-11").json())
    assert [r["period_key"] for r in blogs] == ["2026-11"]  # blogs stay on calendar month
    assert len(reports) == 1
    assert reports[0]["period_key"] == "2026-10"            # October's report, due in Nov
    assert reports[0]["due_month"] == "2026-11"


def test_report_january_rollover_uses_previous_december():
    # Selected January -> the report due in January is December's (period '2026-12');
    # no year-math bug. No January blogs result exists, so blogs are empty.
    blogs, reports = _split(_client(_results_db()).get("/api/monitor/projects/5?month=2027-01").json())
    assert blogs == []
    assert len(reports) == 1
    assert reports[0]["period_key"] == "2026-12"
    assert reports[0]["reporting_month"] == "2026-12"
    assert reports[0]["due_month"] == "2027-01"


def test_report_absent_when_no_prior_result_blogs_still_shown():
    # September selected -> the report would come from August (none present);
    # reports are simply absent, no error, and the September blogs row still shows.
    db = FakeDB(projects={5: {"id": 5, "name": "Acme"}},
                period_results=[
                    {"project_id": 5, "dimension": "blogs", "period_key": "2026-09",
                     "status": "met", "expected": 4, "actual": 4, "detail": {},
                     "computed_at": None}])
    blogs, reports = _split(_client(db).get("/api/monitor/projects/5?month=2026-09").json())
    assert reports == []                                    # no prior report, no error
    assert [r["period_key"] for r in blogs] == ["2026-09"]


@pytest.mark.parametrize("bad", ["2026-13", "nov", "2026-00", "202611", ""])
def test_project_detail_invalid_month_422(bad):
    db = FakeDB(projects={5: {"id": 5, "name": "Acme"}})
    r = _client(db).get(f"/api/monitor/projects/5?month={bad}")
    assert r.status_code == 422


def test_project_detail_absent_month_defaults_to_current_period(monkeypatch):
    monkeypatch.setattr(mon, "_now",
                        lambda: datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc))
    db = _two_month_db()
    body = _client(db).get("/api/monitor/projects/5").json()   # no ?month=
    assert body["month"] == "2026-11"                          # current period
    assert [a["period_key"] for a in body["articles"]] == ["2026-11"]
    assert [o["observed_at"] for o in body["observations"]] == ["2026-11-10 08:00:00"]


def test_incident_active_in_month_boundary():
    # #1 opened in Oct and still open spans the boundary → shows for both Oct and
    # Nov, but not for Sep (before it opened). #2 resolved back in Sep never
    # shows for Nov.
    db = FakeDB(
        projects={5: {"id": 5, "name": "Acme"}},
        incidents=[
            {"project_id": 5, "id": 1, "kind": "website_down", "severity": "critical",
             "status": "open", "opened_at": "2026-10-20 09:00:00", "resolved_at": None,
             "detail": {}},
            {"project_id": 5, "id": 2, "kind": "blog_short", "severity": "warn",
             "status": "resolved", "opened_at": "2026-09-05 09:00:00",
             "resolved_at": "2026-09-30 09:00:00", "detail": {}},
        ],
    )
    nov = _client(db).get("/api/monitor/projects/5?month=2026-11").json()
    assert [i["id"] for i in nov["incidents"]] == [1]
    oct_ = _client(db).get("/api/monitor/projects/5?month=2026-10").json()
    assert [i["id"] for i in oct_["incidents"]] == [1]
    sep = _client(db).get("/api/monitor/projects/5?month=2026-09").json()
    assert [i["id"] for i in sep["incidents"]] == [2]         # only the Sep incident


# ── month filter: summary echoes the month and defaults when absent ──────────

def test_summary_echoes_and_defaults_month(monkeypatch):
    monkeypatch.setattr(mon, "_now", lambda: datetime(2026, 11, 15, tzinfo=timezone.utc))
    monkeypatch.setattr(mon, "MONITOR_PILOT_PROJECT_IDS", [5])
    db = FakeDB(join_rows=[{"project_id": 5, "enabled": 1, "config": {},
                            "project_name": "Acme"}])
    assert _client(db).get("/api/monitor/summary").json()["month"] == "2026-11"
    assert _client(db).get("/api/monitor/summary?month=2026-08").json()["month"] == "2026-08"
    assert _client(db).get("/api/monitor/summary?month=2026-13").status_code == 422


def test_months_lists_distinct_newest_first():
    db = FakeDB(
        period_results=[{"project_id": 5, "dimension": "blogs", "period_key": "2026-11",
                         "status": "met", "expected": 4, "actual": 4, "detail": {},
                         "computed_at": None}],
        articles=[{"project_id": 5, "url": "https://a/o", "title": "O",
                   "published_at": "2026-10-05 00:00:00", "period_key": "2026-10"},
                  {"project_id": 5, "url": "https://a/o2", "title": "O2",
                   "published_at": "2026-10-06 00:00:00", "period_key": "2026-10"}],
    )
    assert _client(db).get("/api/monitor/months").json()["months"] == ["2026-11", "2026-10"]


# ── CFG-11: two rechecks in one slot → one run ───────────────────────────────

def test_cfg11_double_recheck_one_run(monkeypatch):
    from datetime import datetime, timezone
    monkeypatch.setattr(mon, "_now", lambda: datetime(2026, 12, 4, 7, 30, tzinfo=timezone.utc))
    monkeypatch.setattr(website, "check_website", lambda db, **k: [])
    monkeypatch.setattr(blogs, "discover", lambda db, **k: {"coverage": "complete"})
    monkeypatch.setattr(reconcile, "reconcile", lambda db, **k: {"status": "met"})
    monkeypatch.setattr(reports_check, "reports_check", lambda db, **k: {"status": "on_time"})
    monkeypatch.setattr(outbox, "process_incidents", lambda db, **k: {})
    monkeypatch.setattr(outbox, "flush", lambda db, **k: {"sent": 0})

    db = FakeDB(projects={5: {"id": 5, "name": "Acme"}},
                settings={5: {"enabled": 1, "website_url": "acme.com", "wp_api_base": None,
                              "monthly_blog_target": 4, "report_due_day": 5,
                              "report_due_time": "18:00", "timezone": None,
                              "config": json.dumps({"website_enabled": True})}})
    c = _client(db)
    first = c.post("/api/monitor/projects/5/recheck")
    second = c.post("/api/monitor/projects/5/recheck")
    assert first.status_code == 202 and second.status_code == 202
    assert second.json()["status"] == "already_running"
    assert len([r for r in db.runs if r["run_key"].startswith("recheck:5:")]) == 1


# ── Recheck reconciles the current month too (matches the scheduled tick) ─────

def _recheck_settings(cfg):
    return {5: {"enabled": 1, "website_url": "acme.com", "wp_api_base": None,
                "monthly_blog_target": 4, "report_due_day": 5, "report_due_time": "18:00",
                "timezone": None, "config": json.dumps(cfg)}}


def test_recheck_reconciles_current_and_previous_month(monkeypatch):
    monkeypatch.setattr(mon, "_now", lambda: datetime(2026, 12, 4, 7, 30, tzinfo=timezone.utc))
    periods, reports, discovered = [], [], []
    monkeypatch.setattr(website, "check_website", lambda db, **k: [])
    monkeypatch.setattr(blogs, "discover",
                        lambda db, **k: discovered.append(k["project_id"])
                        or {"coverage": "complete", "discovered_count": 2})

    def rec(db, *, project_id, period_key, coverage, now):
        periods.append(period_key)
        return {"status": "short" if period_key == now.strftime("%Y-%m") else "met"}

    def rep(db, *, project_id, period_key, now):
        reports.append(period_key)
        return {"status": "pending"}

    monkeypatch.setattr(reconcile, "reconcile", rec)
    monkeypatch.setattr(reports_check, "freeze_report_obligation", lambda db, **k: None)
    monkeypatch.setattr(reports_check, "reports_check", rep)
    monkeypatch.setattr(outbox, "process_incidents",
                        lambda db, **k: {"opened": [], "resolved": [], "enqueued": []})
    monkeypatch.setattr(outbox, "flush", lambda db, **k: {"sent": 0})

    db = FakeDB(projects={5: {"id": 5, "name": "Acme"}},
                settings=_recheck_settings({"website_enabled": True, "blog_enabled": True,
                                            "report_enabled": True}))
    r = _client(db).post("/api/monitor/projects/5/recheck")
    assert r.status_code == 202 and r.json()["status"] == "ok"
    assert set(periods) == {"2026-11", "2026-12"}      # reconcile both months
    assert set(reports) == {"2026-11", "2026-12"}      # reports both months
    assert discovered == [5]                            # one blog scan, fed to both


def test_recheck_current_month_status_not_missed(monkeypatch):
    # The real compliance ladder through the Recheck path: under target + complete
    # coverage makes the closed previous month a confirmed 'missed', while the
    # still-open current month is only 'short' — never a miss.
    monkeypatch.setattr(mon, "_now", lambda: datetime(2026, 12, 4, 7, 30, tzinfo=timezone.utc))
    statuses = {}
    monkeypatch.setattr(website, "check_website", lambda db, **k: [])
    monkeypatch.setattr(blogs, "discover",
                        lambda db, **k: {"coverage": "complete", "discovered_count": 0})

    def rec(db, *, project_id, period_key, coverage, now):
        res = reconcile.reconcile_blogs(4, [], [], coverage, now=now, period_key=period_key)
        statuses[period_key] = res["status"]
        return res

    monkeypatch.setattr(reconcile, "reconcile", rec)
    monkeypatch.setattr(outbox, "process_incidents",
                        lambda db, **k: {"opened": [], "resolved": [], "enqueued": []})
    monkeypatch.setattr(outbox, "flush", lambda db, **k: {"sent": 0})

    db = FakeDB(projects={5: {"id": 5, "name": "Acme"}},
                settings=_recheck_settings({"website_enabled": True, "blog_enabled": True,
                                            "report_enabled": False}))
    assert _client(db).post("/api/monitor/projects/5/recheck").status_code == 202
    assert statuses["2026-11"] == "missed"             # previous (closed) month
    assert statuses["2026-12"] == "short"              # current (open) month
    assert statuses["2026-12"] != "missed"


# ── /summary: excluded vs leaked ──────────────────────────────────────────────

def test_summary_excluded_and_no_leak(monkeypatch):
    monkeypatch.setattr(mon, "MONITOR_PILOT_PROJECT_IDS", [5, 6])   # 7 not allowlisted
    db = FakeDB(join_rows=[
        {"project_id": 5, "enabled": 1, "config": {}, "project_name": "Acme"},
        {"project_id": 6, "enabled": 0, "config": {}, "project_name": "Beta"},
        {"project_id": 7, "enabled": 1, "config": {}, "project_name": "Gamma"},
    ])
    body = _client(db).get("/api/monitor/summary").json()
    by_id = {p["project_id"]: p for p in body["projects"]}
    assert by_id[5]["state"] == "active"
    assert by_id[6]["state"] == "excluded"
    assert 7 not in by_id                              # non-allowlisted never shown


def test_summary_empty_allowlist_shows_all(monkeypatch):
    # New semantics: with an empty/unset allowlist every project appears —
    # enabled ones 'active', disabled ones 'excluded' — nothing is hidden by env.
    monkeypatch.setattr(mon, "MONITOR_PILOT_PROJECT_IDS", [])
    db = FakeDB(join_rows=[
        {"project_id": 5, "enabled": 1, "config": {}, "project_name": "Acme"},
        {"project_id": 6, "enabled": 0, "config": {}, "project_name": "Beta"},
        {"project_id": 7, "enabled": 1, "config": {}, "project_name": "Gamma"},
    ])
    body = _client(db).get("/api/monitor/summary").json()
    by_id = {p["project_id"]: p for p in body["projects"]}
    assert set(by_id) == {5, 6, 7}                     # all projects appear
    assert by_id[5]["state"] == "active"
    assert by_id[6]["state"] == "excluded"             # disabled => excluded, not hidden
    assert by_id[7]["state"] == "active"


def test_health_reports_flag():
    db = FakeDB()
    assert _client(db).get("/api/monitor/health").json() == {"enabled": mon.MONITOR_ENABLED}
