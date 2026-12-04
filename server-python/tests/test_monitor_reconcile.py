"""Tests for app/monitor/reconcile.

The verdict logic is tested through the pure reconcile_blogs(...). One IO test
uses a fake DB to prove isolation: only monitor_period_results is written, and
posts / monitor_articles / monitor_obligations / projects are read-only.
"""

from datetime import datetime, timezone

import pytest

from app.monitor import reconcile

PERIOD = "2026-11"
OPEN = datetime(2026, 11, 15, tzinfo=timezone.utc)    # within the period
CLOSED = datetime(2026, 12, 15, tzinfo=timezone.utc)  # after the period

U = [f"https://blog.acme.com/post-{i}/" for i in range(1, 9)]


def _call(target, team, verified, coverage, now):
    return reconcile.reconcile_blogs(target, team, verified, coverage,
                                     now=now, period_key=PERIOD)


# ── Status verdicts ────────────────────────────────────────────────────────────

def test_blog01_met():
    res = _call(4, U[:4], U[:4], "complete", CLOSED)
    assert res["status"] == "met"
    assert res["expected"] == 4 and res["actual"] == 4


def test_blog02_open_is_short_not_missed():
    res = _call(4, U[:2], U[:2], "complete", OPEN)
    assert res["status"] == "short"


def test_blog03_closed_complete_is_missed():
    res = _call(4, U[:2], U[:2], "complete", CLOSED)
    assert res["status"] == "missed"


def test_closed_partial_is_short_not_missed():
    res = _call(4, U[:2], U[:2], "partial", CLOSED)
    assert res["status"] == "short"


def test_coverage_unknown_is_unknown():
    # Even closed and well under target, unknown coverage never calls a miss.
    res = _call(4, U[:2], U[:1], "unknown", CLOSED)
    assert res["status"] == "unknown"


def test_no_obligation_is_not_configured():
    res = _call(None, U[:2], U[:2], "complete", CLOSED)
    assert res["status"] == "not_configured"
    assert res["expected"] is None


def test_target_zero_is_met():
    res = _call(0, [], [], "complete", CLOSED)
    assert res["status"] == "met"


# ── Diff sets ──────────────────────────────────────────────────────────────────

def test_blog07_equal_counts_different_urls():
    team = U[0:4]        # posts 1-4
    verified = U[4:8]    # posts 5-8, all different
    res = _call(4, team, verified, "complete", CLOSED)
    assert res["actual"] == 4 and res["detail"]["team_count"] == 4
    assert res["status"] == "met"                       # verified_count >= target
    assert sorted(res["detail"]["missing_from_dashboard"]) == sorted(verified)
    assert sorted(res["detail"]["unverified_team"]) == sorted(team)


def test_blog08_unverified_team_listed():
    team = U[:4]
    verified = U[:2]     # only 2 of the 4 reported were found live
    res = _call(4, team, verified, "complete", CLOSED)
    assert res["detail"]["unverified_team"] == sorted(U[2:4])
    assert res["detail"]["missing_from_dashboard"] == []


def test_blog09_missing_from_dashboard_listed():
    team = U[:2]
    verified = U[:4]     # 2 extra published live that were never logged
    res = _call(2, team, verified, "complete", CLOSED)
    assert res["detail"]["missing_from_dashboard"] == sorted(U[2:4])
    assert res["detail"]["unverified_team"] == []


def test_blog06_normalisation_makes_comparison_fair():
    # Tracking params / host case must not create phantom diffs.
    team = ["https://Blog.Acme.com/post-1/?utm_source=x"]
    verified = ["https://blog.acme.com/post-1/"]
    res = _call(1, team, verified, "complete", CLOSED)
    assert res["status"] == "met"
    assert res["detail"]["missing_from_dashboard"] == []
    assert res["detail"]["unverified_team"] == []


# ── IO isolation ───────────────────────────────────────────────────────────────

class _Cur:
    def __init__(self, one=None, many=None):
        self._one = one
        self._many = many or []

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._many


class _FakeDB:
    def __init__(self, *, target_row, team_rows, verified_rows, project_row):
        self.statements = []
        self._target = target_row
        self._team = team_rows
        self._verified = verified_rows
        self._project = project_row

    def execute(self, sql, params=()):
        self.statements.append((sql, params))
        upper = sql.upper()
        if "FROM MONITOR_OBLIGATIONS" in upper:
            return _Cur(one=self._target)
        if "FROM POSTS" in upper:
            return _Cur(many=self._team)
        if "FROM MONITOR_ARTICLES" in upper:
            return _Cur(many=self._verified)
        if "FROM PROJECTS" in upper:
            return _Cur(one=self._project)
        return _Cur()


def test_reconcile_writes_only_period_results_and_reads_readonly():
    db = _FakeDB(
        target_row={"target_count": 4},
        team_rows=[{"url": u} for u in U[:4]],
        verified_rows=[{"url": u} for u in U[:2]],
        project_row={"id": 3},
    )
    res = reconcile.reconcile(db, project_id=3, period_key=PERIOD,
                              coverage="complete", now=CLOSED)

    assert res["status"] == "missed"

    writes = [s for s, _ in db.statements
              if s.strip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
    reads = [s for s, _ in db.statements if s.strip().upper().startswith("SELECT")]
    assert writes and all("monitor_period_results" in s for s in writes)
    # Never touches posts or monitor_articles as a write.
    assert not any("POSTS" in s.upper() and
                   s.strip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
                   for s in writes)
    assert not any("MONITOR_ARTICLES" in s.upper() and
                   s.strip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
                   for s in writes)
    assert all(any(t in s for t in
                   ("projects", "monitor_obligations", "posts", "monitor_articles"))
               for s in reads)


def test_reconcile_missing_project_returns_none():
    db = _FakeDB(target_row=None, team_rows=[], verified_rows=[], project_row=None)
    assert reconcile.reconcile(db, project_id=99, period_key=PERIOD,
                               coverage="complete", now=CLOSED) is None
    writes = [s for s, _ in db.statements
              if s.strip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
    assert writes == []
