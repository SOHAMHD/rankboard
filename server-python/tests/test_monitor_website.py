"""Tests for app/monitor/website.

The classifier tests are pure (no DB, no network): FetchResults are crafted by
hand. The IO tests use a fake DB that records SQL and a monkeypatched fetch, so
no real connection or socket is opened — the same "mock at the boundary" model as
conftest.
"""

from datetime import datetime, timedelta, timezone

import pytest

from app.monitor import fetch_core as fc
from app.monitor import website

NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
THRESHOLDS = {"slow_ms": 3000, "tls_warn_days": 30, "tls_crit_days": 7}


def _ts(days_from_now):
    return (NOW + timedelta(days=days_from_now)).strftime("%Y-%m-%d %H:%M:%S")


def _result(**kw):
    kw.setdefault("outcome", "ok")
    return fc.FetchResult(**kw)


def _only(obs, check_type):
    return [o for o in obs if o[0] == check_type]


def _status(obs, check_type):
    rows = _only(obs, check_type)
    return rows[0][1] if rows else None


# ── http_status classification (WEB-04/05/07/09/10) ──────────────────────────

def test_web04_200_ok():
    obs = website.classify(
        _result(http_status=200, latency_ms=120, final_url="https://x.example/"),
        now=NOW, thresholds=THRESHOLDS)
    assert _status(obs, "http_status") == "ok"


def test_web05_slow_200_warn():
    obs = website.classify(
        _result(http_status=200, latency_ms=5000, final_url="https://x.example/"),
        now=NOW, thresholds=THRESHOLDS)
    assert _status(obs, "http_status") == "warn"
    ev = _only(obs, "http_status")[0][2]
    assert ev["latency_ms"] == 5000 and ev["slow_ms"] == 3000


def test_web07_500_fail():
    obs = website.classify(
        _result(http_status=500, latency_ms=80, final_url="https://x.example/"),
        now=NOW, thresholds=THRESHOLDS)
    assert _status(obs, "http_status") == "fail"
    assert _only(obs, "http_status")[0][2]["http_status"] == 500


def test_web07_404_fail():
    obs = website.classify(
        _result(http_status=404, latency_ms=80, final_url="https://x.example/"),
        now=NOW, thresholds=THRESHOLDS)
    assert _status(obs, "http_status") == "fail"


# ── WEB-06: blocked/rate-limited 4xx is 'warn' (not a confirmed outage) ──────

@pytest.mark.parametrize("code", [401, 403, 408, 429, 451])
def test_web06_blocked_or_limited_4xx_is_warn_not_fail(code):
    # Bot protection / WAF / rate limit: the Monitor was blocked or throttled,
    # which is NOT a confirmed outage (real users still reach the site).
    obs = website.classify(
        _result(http_status=code, latency_ms=80, final_url="https://x.example/"),
        now=NOW, thresholds=THRESHOLDS)
    assert _status(obs, "http_status") == "warn"
    ev = _only(obs, "http_status")[0][2]
    assert ev["blocked_or_limited"] is True
    assert ev["http_status"] == code
    # Evidence records it as blocked/limited and explicitly not an outage.
    assert "blocked/limited" in ev["reason"]
    assert "not a confirmed outage" in ev["reason"]


@pytest.mark.parametrize("code", [400, 404, 410, 500, 502, 503])
def test_web06_genuine_errors_still_fail(code):
    # A real client/server error (404/410) or any 5xx remains a fail.
    obs = website.classify(
        _result(http_status=code, latency_ms=80, final_url="https://x.example/"),
        now=NOW, thresholds=THRESHOLDS)
    assert _status(obs, "http_status") == "fail"
    assert "blocked_or_limited" not in _only(obs, "http_status")[0][2]


@pytest.mark.parametrize("outcome", ["timeout", "unreachable"])
def test_web09_timeout_unreachable_fail(outcome):
    obs = website.classify(
        _result(outcome=outcome, reason="boom", final_url="https://x.example/"),
        now=NOW, thresholds=THRESHOLDS)
    assert _status(obs, "http_status") == "fail"


def test_web10_blocked_warn():
    obs = website.classify(
        _result(outcome="blocked", reason="host not in allowlist",
                final_url="http://169.254.169.254/"),
        now=NOW, thresholds=THRESHOLDS)
    assert _status(obs, "http_status") == "warn"
    assert "allowlist" in _only(obs, "http_status")[0][2]["reason"]


def test_too_large_warn_and_tls_error_fail():
    warn = website.classify(_result(outcome="too_large", http_status=200, reason="big"),
                            now=NOW, thresholds=THRESHOLDS)
    assert _status(warn, "http_status") == "warn"

    fail = website.classify(_result(outcome="tls_error", reason="cert verify failed",
                                    final_url="https://x.example/"),
                            now=NOW, thresholds=THRESHOLDS)
    assert _status(fail, "http_status") == "fail"
    assert _status(fail, "tls") == "fail"


def test_redirect_chain_ending_200_records_final_url():
    obs = website.classify(
        _result(http_status=200, latency_ms=100,
                final_url="https://www.x.example/home",
                redirect_chain=["https://x.example/"]),
        now=NOW, thresholds=THRESHOLDS)
    assert _status(obs, "http_status") == "ok"
    ev = _only(obs, "http_status")[0][2]
    assert ev["final_url"] == "https://www.x.example/home"
    assert ev["redirect_chain"] == ["https://x.example/"]


# ── TLS expiry classification ────────────────────────────────────────────────

def test_tls_healthy_ok():
    obs = website.classify(
        _result(http_status=200, latency_ms=100, tls_expires_at=_ts(200)),
        now=NOW, thresholds=THRESHOLDS)
    assert _status(obs, "tls") == "ok"


def test_tls_expiring_20_days_warn():
    obs = website.classify(
        _result(http_status=200, latency_ms=100, tls_expires_at=_ts(20)),
        now=NOW, thresholds=THRESHOLDS)
    assert _status(obs, "tls") == "warn"


def test_tls_expiring_3_days_fail():
    obs = website.classify(
        _result(http_status=200, latency_ms=100, tls_expires_at=_ts(3)),
        now=NOW, thresholds=THRESHOLDS)
    assert _status(obs, "tls") == "fail"


def test_tls_expired_fail():
    obs = website.classify(
        _result(http_status=200, latency_ms=100, tls_expires_at=_ts(-5)),
        now=NOW, thresholds=THRESHOLDS)
    assert _status(obs, "tls") == "fail"


def test_no_tls_observation_for_http_only():
    obs = website.classify(
        _result(http_status=200, latency_ms=100, tls_expires_at=None),
        now=NOW, thresholds=THRESHOLDS)
    assert _only(obs, "tls") == []


# ── approved_hosts derivation (stays tied to the project domain) ─────────────

@pytest.mark.parametrize("stored,expected_host,expected_hosts", [
    ("acme.com", "https://acme.com/", {"acme.com", "www.acme.com"}),
    ("www.acme.com", "https://www.acme.com/", {"www.acme.com", "acme.com"}),
    ("http://acme.com/some/path", "https://acme.com/", {"acme.com", "www.acme.com"}),
])
def test_origin_and_hosts(stored, expected_host, expected_hosts):
    origin, hosts = website._origin_and_hosts(stored, None)
    assert origin == expected_host
    assert hosts == expected_hosts


def test_origin_prefers_website_url_over_domain():
    origin, hosts = website._origin_and_hosts("override.example", "acme.com")
    assert origin == "https://override.example/"
    assert hosts == {"override.example", "www.override.example"}


# ── IO: reads read-only, writes only monitor_observations ────────────────────

class _FakeCursor:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _FakeDB:
    def __init__(self, project, settings):
        self.statements = []
        self._project = project
        self._settings = settings

    def execute(self, sql, params=()):
        self.statements.append((sql, params))
        upper = sql.upper()
        if "FROM PROJECTS" in upper:
            return _FakeCursor(self._project)
        if "FROM MONITOR_SETTINGS" in upper:
            return _FakeCursor(self._settings)
        return _FakeCursor(None)


def test_check_website_writes_only_observations_and_reads_readonly(monkeypatch):
    captured = {}

    def fake_fetch(url, **kwargs):
        captured["url"] = url
        captured["hosts"] = kwargs.get("approved_hosts")
        return fc.FetchResult(outcome="ok", http_status=200, latency_ms=100,
                              final_url=url)

    monkeypatch.setattr(fc, "fetch", fake_fetch)

    db = _FakeDB(project={"name": "Acme", "domain": "acme.com"},
                 settings={"website_url": None, "config": {}})
    obs = website.check_website(db, run_id=7, project_id=3, now=NOW)

    # The fetch could only have been pointed at the project's own domain.
    assert captured["url"] == "https://acme.com/"
    assert captured["hosts"] == {"acme.com", "www.acme.com"}

    writes = [s for s, _ in db.statements
              if s.strip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
    reads = [s for s, _ in db.statements if s.strip().upper().startswith("SELECT")]
    assert writes, "expected at least one observation written"
    assert all("monitor_observations" in s for s in writes)
    assert all(("projects" in s or "monitor_settings" in s) for s in reads)
    assert obs and obs[0][0] == "http_status"


def test_check_website_no_domain_records_config_warning(monkeypatch):
    monkeypatch.setattr(fc, "fetch", lambda *a, **k: pytest.fail("fetch must not run"))
    db = _FakeDB(project={"name": "NoSite", "domain": None},
                 settings={"website_url": None, "config": {}})
    obs = website.check_website(db, run_id=1, project_id=9, now=NOW)
    assert obs == [("http_status", "warn", {"reason": "no website configured for project"})]
    writes = [s for s, _ in db.statements
              if s.strip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
    assert all("monitor_observations" in s for s in writes)


# ── WEB-04/05: longer configurable timeout + retry-before-failure ────────────

def _seq_fetch(results):
    """A fetch that returns the given FetchResults in order (one per attempt),
    recording the read_timeout each call was given."""
    calls = {"timeouts": [], "n": 0}

    def fetch(url, **kwargs):
        calls["timeouts"].append(kwargs.get("read_timeout"))
        r = results[min(calls["n"], len(results) - 1)]
        calls["n"] += 1
        return r

    return fetch, calls


def _db_site(config=None):
    return _FakeDB(project={"name": "Acme", "domain": "acme.com"},
                   settings={"website_url": None, "config": config or {}})


@pytest.mark.parametrize("first", [
    fc.FetchResult(outcome="timeout", reason="slow", final_url="https://acme.com/"),
    fc.FetchResult(outcome="ok", http_status=503, latency_ms=50, final_url="https://acme.com/"),
])
def test_web05_transient_then_200_is_not_fail(monkeypatch, first):
    # A timeout or 503 that clears on retry must NOT be a fail (no incident).
    good = fc.FetchResult(outcome="ok", http_status=200, latency_ms=120,
                          final_url="https://acme.com/")
    fetch, calls = _seq_fetch([first, good])
    monkeypatch.setattr(fc, "fetch", fetch)
    obs = website.check_website(_db_site(), run_id=1, project_id=3, now=NOW,
                                sleep=lambda _s: None)
    assert _status(obs, "http_status") == "ok"
    assert calls["n"] == 2                              # retried once, then succeeded


def test_web04_persistent_timeout_fails_after_retries(monkeypatch):
    # Transient on every attempt → a single fail, only after the retries.
    to = fc.FetchResult(outcome="timeout", reason="slow", final_url="https://acme.com/")
    fetch, calls = _seq_fetch([to, to, to])
    monkeypatch.setattr(fc, "fetch", fetch)
    obs = website.check_website(_db_site(), run_id=1, project_id=3, now=NOW,
                                sleep=lambda _s: None)
    assert _status(obs, "http_status") == "fail"
    assert len(_only(obs, "http_status")) == 1          # one http_status row, not three
    assert calls["n"] == 3                              # initial + 2 retries


def test_slow_but_up_is_warn_not_fail(monkeypatch):
    # 200 at 12s within a 20s timeout → 'slow' warn, and never retried.
    slow = fc.FetchResult(outcome="ok", http_status=200, latency_ms=12000,
                          final_url="https://acme.com/")
    fetch, calls = _seq_fetch([slow])
    monkeypatch.setattr(fc, "fetch", fetch)
    obs = website.check_website(_db_site(), run_id=1, project_id=3, now=NOW,
                                sleep=lambda _s: pytest.fail("no retry for a slow success"))
    assert _status(obs, "http_status") == "warn"
    assert calls["n"] == 1


def test_request_timeout_default_and_override(monkeypatch):
    ok = fc.FetchResult(outcome="ok", http_status=200, latency_ms=100,
                        final_url="https://acme.com/")
    # Default (unset) → 20s.
    fetch, calls = _seq_fetch([ok])
    monkeypatch.setattr(fc, "fetch", fetch)
    website.check_website(_db_site(config={}), run_id=1, project_id=3, now=NOW)
    assert calls["timeouts"] == [20]
    # Per-project override is passed through.
    fetch, calls = _seq_fetch([ok])
    monkeypatch.setattr(fc, "fetch", fetch)
    website.check_website(_db_site(config={"request_timeout_s": 45}),
                         run_id=1, project_id=3, now=NOW)
    assert calls["timeouts"] == [45]
