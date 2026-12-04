"""Step 7: internal Monitor mail (category='monitor') is kept out of the Email
Log and its /stats by default, and shown only when explicitly filtered.

The endpoint functions are called directly (bypassing the router-level auth
dependency); because that bypasses FastAPI's Query defaults, every parameter is
passed explicitly. A fake DB captures the SQL so we can confirm the exclusion
reaches the list query, its COUNT(*) OVER (), and both /stats queries.
"""

import pytest
from fastapi import HTTPException

from app.routers import email_log
from app.services.email_tracking import CATEGORIES


# ── _filters (pure) ──────────────────────────────────────────────────────────

def test_filters_excludes_monitor_by_default():
    clause, _params = email_log._filters(None, None, None, 90)
    assert "e.category <> 'monitor'" in clause


def test_filters_shows_monitor_when_explicit():
    clause, params = email_log._filters(None, None, "monitor", 90)
    assert "e.category <> 'monitor'" not in clause
    assert "e.category = ?" in clause
    assert "monitor" in params


def test_filters_other_category_still_excludes_monitor():
    clause, params = email_log._filters(None, None, "report", 90)
    assert "e.category = ?" in clause and "e.category <> 'monitor'" in clause
    assert "report" in params


def test_monitor_is_a_valid_category_no_422():
    assert "monitor" in CATEGORIES
    email_log._filters(None, None, "monitor", 90)   # must not raise


def test_unknown_category_still_422():
    with pytest.raises(HTTPException):
        email_log._filters(None, None, "bogus", 90)


# ── Capture test across list + count + stats ─────────────────────────────────

class _Result:
    def __init__(self, rows=None, one=None):
        self._rows = rows or []
        self._one = one

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._one


class _FakeDB:
    """Records every query; returns shapes each endpoint can consume."""

    def __init__(self):
        self.queries = []

    def execute(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        upper = sql.upper()
        if "COUNT(*) OVER ()" in sql:                 # the list query (list + count)
            return _Result(rows=[])
        if "GROUP BY" in upper:                        # /stats daily series
            return _Result(rows=[])
        if "FILTER (WHERE" in upper:                   # /stats headline row
            return _Result(one={"total": 0, "delivered": 0, "opened": 0,
                                "clicked": 0, "failed": 0, "pending": 0})
        return _Result(rows=[])


def test_list_and_stats_exclude_monitor_by_default():
    db = _FakeDB()
    email_log.list_emails(q=None, status=None, category=None, days=90, limit=50, offset=0, db=db)
    email_log.email_stats(q=None, status=None, category=None, days=90, db=db)

    assert len(db.queries) == 3                        # list(+count) + stats headline + series
    for sql, _ in db.queries:
        assert "e.category <> 'monitor'" in sql        # all three inherit the exclusion


def test_explicit_monitor_filter_shows_them_everywhere():
    db = _FakeDB()
    email_log.list_emails(q=None, status=None, category="monitor", days=90, limit=50, offset=0, db=db)
    email_log.email_stats(q=None, status=None, category="monitor", days=90, db=db)

    for sql, params in db.queries:
        assert "e.category <> 'monitor'" not in sql
        assert "e.category = ?" in sql
        assert "monitor" in params


def test_other_category_filter_unchanged_and_excludes_monitor():
    db = _FakeDB()
    email_log.list_emails(q=None, status=None, category="report", days=90, limit=50, offset=0, db=db)
    for sql, params in db.queries:
        assert "e.category = ?" in sql
        assert "e.category <> 'monitor'" in sql
        assert "report" in params
