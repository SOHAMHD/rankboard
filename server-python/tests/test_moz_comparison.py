"""Moz / Domain Authority month-over-month comparison.

Regression for the bug where the report compared DA (and linking domains /
inbound links) against the *last Moz check* instead of the *previous month*.

Moz is polled on its own cadence and can be refreshed by hand, so a project
routinely has more than one snapshot in a month. `_pick_prev_moz` used to pick
the snapshot immediately before the current one — which for such a project is an
earlier reading from the SAME month — and the report presented that intra-month
difference as a month-over-month delta.

These tests exercise the two picker functions directly against an in-memory
SQLite table. Production is PostgreSQL, but these functions issue only standard
`?`-placeholder SQL with `row["col"]` access (db.py swaps `?`→`%s`), so SQLite
with `sqlite3.Row` reproduces their behaviour exactly — including the lexical
`fetched_at < 'YYYY-MM'` month-boundary comparison they rely on.
"""

import sqlite3

import pytest

from app.services import report_service


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE moz_metrics (
               id               INTEGER PRIMARY KEY AUTOINCREMENT,
               project_id       INTEGER NOT NULL,
               domain           TEXT NOT NULL,
               domain_authority INTEGER,
               linking_domains  INTEGER,
               inbound_links    INTEGER,
               raw_json         TEXT,
               fetched_at       TEXT NOT NULL
           )"""
    )
    return conn


def _insert(db, fetched_at, da, ld=0, il=0, project_id=1, domain="example.com"):
    cur = db.execute(
        "INSERT INTO moz_metrics (project_id, domain, domain_authority,"
        " linking_domains, inbound_links, fetched_at) VALUES (?, ?, ?, ?, ?, ?)",
        (project_id, domain, da, ld, il, fetched_at),
    )
    return cur.lastrowid


def test_previous_month_beats_a_later_same_month_check(db):
    """The core regression: a mid-month refresh must not become the baseline."""
    _insert(db, "2026-09-15T12:00:00+00:00", da=40)   # previous month
    _insert(db, "2026-10-05T12:00:00+00:00", da=42)   # this month, early
    _insert(db, "2026-10-20T12:00:00+00:00", da=42)   # this month, current

    moz = report_service._pick_moz(db, 1, "2026-10")
    prev = report_service._pick_prev_moz(db, 1, moz, "2026-09")

    assert moz["domain_authority"] == 42          # latest October reading
    assert prev["domain_authority"] == 40         # September, not the Oct-05 check
    assert report_service._delta(
        moz["domain_authority"], prev["domain_authority"]
    ) == 2


def test_old_code_would_have_picked_the_same_month_check(db):
    """Guards against a regression back to 'previous check' semantics.

    With two October snapshots, the previous *check* is the earlier October row
    (delta 0); the previous *month* is September (delta 2). We must get the
    latter.
    """
    _insert(db, "2026-09-15T12:00:00+00:00", da=40)
    early_oct = _insert(db, "2026-10-05T12:00:00+00:00", da=42)
    _insert(db, "2026-10-20T12:00:00+00:00", da=42)

    moz = report_service._pick_moz(db, 1, "2026-10")
    prev = report_service._pick_prev_moz(db, 1, moz, "2026-09")

    assert prev["id"] != early_oct


def test_no_previous_month_data_yields_none(db):
    """Only current-month snapshots → no month-over-month baseline → delta None."""
    _insert(db, "2026-10-05T12:00:00+00:00", da=42)
    _insert(db, "2026-10-20T12:00:00+00:00", da=43)

    moz = report_service._pick_moz(db, 1, "2026-10")
    prev = report_service._pick_prev_moz(db, 1, moz, "2026-09")

    assert moz["domain_authority"] == 43
    assert prev is None
    assert report_service._delta(moz["domain_authority"], None) is None


def test_carry_forward_does_not_compare_a_snapshot_against_itself(db):
    """Report month with no capture must not show a spurious zero delta.

    When October has no snapshot, the current figure is September carried
    forward. Resolving the previous month then lands on that same September row;
    the guard turns that into 'no previous' rather than delta 0.
    """
    sept = _insert(db, "2026-09-15T12:00:00+00:00", da=40)

    moz = report_service._pick_moz(db, 1, "2026-10")   # carries September forward
    prev = report_service._pick_prev_moz(db, 1, moz, "2026-09")

    assert moz["id"] == sept
    assert prev is None


def test_boundary_snapshot_on_first_of_month_belongs_to_that_month(db):
    """A snapshot at 00:00 on the 1st is this month's, not the previous month's."""
    _insert(db, "2026-09-20T12:00:00+00:00", da=40)
    _insert(db, "2026-10-01T00:00:00+00:00", da=41)

    moz = report_service._pick_moz(db, 1, "2026-10")
    prev = report_service._pick_prev_moz(db, 1, moz, "2026-09")

    assert moz["domain_authority"] == 41    # the Oct-01 row is October's
    assert prev["domain_authority"] == 40


def test_no_moz_data_at_all(db):
    moz = report_service._pick_moz(db, 1, "2026-10")
    assert moz is None
    assert report_service._pick_prev_moz(db, 1, moz, "2026-09") is None
