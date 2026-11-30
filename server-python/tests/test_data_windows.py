"""Date-window arithmetic, and the TOTP clock-skew detector.

Three bugs are pinned here, all of which produced numbers that looked plausible
and were wrong — the worst kind, because nobody notices for months.

1. Report deltas compared a partial month against a WHOLE previous month, so a
   report run on the 12th compared 12 days against 30 and every trend badge
   showed a collapse that had not happened.
2. Search Console dates were clamped against UTC while the viewer picked them in
   local time, trimming a day for anyone east of UTC.
3. TOTP codes were rejected with no indication that the cause was the server's
   own clock.
"""

from datetime import date, datetime, timedelta, timezone

import pytest

from app.services import report_google as rg
from app.services import totp


def _days(window: tuple[str, str]) -> int:
    return (date.fromisoformat(window[1]) - date.fromisoformat(window[0])).days + 1


# ── comparison windows ────────────────────────────────────────────────

def test_a_partial_month_is_compared_against_the_same_number_of_days():
    # The bug: 1-12 October vs 1-30 September. A client reading that saw a 60%
    # drop in every metric and no such drop had occurred.
    now = datetime(2026, 10, 12, tzinfo=timezone.utc)
    cur = rg.report_window("2026-10", now)
    prev = rg.comparison_window("2026-10", now)
    assert cur == ("2026-10-01", "2026-10-12")
    assert prev == ("2026-09-01", "2026-09-12")
    assert _days(cur) == _days(prev) == 12


def test_the_first_of_the_month_compares_one_day_to_one_day():
    now = datetime(2026, 10, 1, tzinfo=timezone.utc)
    assert _days(rg.report_window("2026-10", now)) == 1
    assert _days(rg.comparison_window("2026-10", now)) == 1


def test_a_finished_month_still_compares_to_the_whole_previous_month():
    # Deliberately NOT length-matched once the month is complete. September (30)
    # against August (31) is the month-on-month comparison everyone expects, and
    # clipping it would silently drop 31 August from a finalised report while
    # still labelling the column "August".
    now = datetime(2026, 10, 15, tzinfo=timezone.utc)
    assert rg.comparison_window("2026-09", now) == ("2026-08-01", "2026-08-31")


def test_the_comparison_never_runs_past_the_end_of_the_previous_month():
    # A 31-day month in progress against February. There is no 31st to compare
    # to, so the window stops at the 28th rather than spilling into March.
    now = datetime(2026, 3, 31, tzinfo=timezone.utc)
    prev = rg.comparison_window("2026-03", now)
    assert prev == ("2026-02-01", "2026-02-28")


def test_the_comparison_window_is_never_inverted():
    # Guards the arithmetic generally: start must never land after end, for any
    # day of any month across a couple of years.
    for month in range(1, 13):
        for day in (1, 5, 15, 28):
            now = datetime(2026, month, day, tzinfo=timezone.utc)
            key = f"2026-{month:02d}"
            start, end = rg.comparison_window(key, now)
            assert start <= end, f"{key} on day {day} produced {start}..{end}"


# ── Search Console date clamping ──────────────────────────────────────

def test_gsc_dates_are_clamped_against_pacific_not_utc():
    from app.routers.projects import _clamp_to_gsc_today
    from app.services.search_console_provider import gsc_today

    today = gsc_today().isoformat()
    # A future date is pulled back to Search Console's today...
    assert _clamp_to_gsc_today("2099-01-01") == today
    # ...and a past one is left exactly as the user asked for it.
    assert _clamp_to_gsc_today("2020-06-15") == "2020-06-15"


def test_non_dates_pass_through_untouched():
    # GA4 accepts relative tokens; the clamp must not mangle them.
    from app.routers.projects import _clamp_to_gsc_today

    assert _clamp_to_gsc_today("28daysAgo") == "28daysAgo"
    assert _clamp_to_gsc_today(None) is None
    assert _clamp_to_gsc_today("") == ""


def test_the_default_range_is_the_requested_length():
    from app.services.search_console_provider import default_range

    for n in (7, 28, 90):
        start, end = default_range(n)
        assert _days((start, end)) == n


def test_the_latest_date_probe_fails_soft():
    # It makes a network call. If that fails for any reason the caller must get
    # None and fall back to the heuristic — never an exception, because the only
    # thing downstream wants is an end date.
    from app.services.search_console_provider import latest_available_date

    assert latest_available_date(None) is None
    assert latest_available_date("") is None


# ── TOTP clock-skew detection ─────────────────────────────────────────

def test_a_correct_code_is_accepted():
    secret = totp.generate_secret()
    now = 1790000000
    assert totp.verify(secret, totp.code_at(secret, now), at=now) is True


def test_the_previous_step_is_still_accepted():
    # ±1 step of tolerance, so a code typed as it rolls over still works.
    secret = totp.generate_secret()
    now = 1790000000
    assert totp.verify(secret, totp.code_at(secret, now - 30), at=now) is True


def test_a_code_well_outside_the_window_is_rejected():
    secret = totp.generate_secret()
    now = 1790000000
    assert totp.verify(secret, totp.code_at(secret, now + 180), at=now) is False


def test_clock_skew_is_reported(caplog):
    # The whole point: when the server's clock is the reason codes fail, say so.
    # Without this the failure is invisible — it surfaced to users as a mystery
    # logout and took a long afternoon to track down.
    secret = totp.generate_secret()
    now = 1790000000
    with caplog.at_level("WARNING"):
        totp.verify(secret, totp.code_at(secret, now + 180), at=now)
    assert any("clock looks wrong" in r.message for r in caplog.records)


def test_an_ordinary_wrong_code_does_not_cry_wolf(caplog):
    # A typo must stay silent, or the warning becomes noise and gets ignored.
    secret = totp.generate_secret()
    now = 1790000000
    with caplog.at_level("WARNING"):
        totp.verify(secret, "000000", at=now)
    assert not any("clock looks wrong" in r.message for r in caplog.records)


@pytest.mark.parametrize("bad", ["", "abcdef", "12345a", None])
def test_malformed_codes_are_rejected_quietly(bad, caplog):
    secret = totp.generate_secret()
    with caplog.at_level("WARNING"):
        assert totp.verify(secret, bad, at=1790000000) is False
    assert not any("clock looks wrong" in r.message for r in caplog.records)
