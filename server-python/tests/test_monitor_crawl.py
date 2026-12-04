"""Tests for app/monitor/website_crawl.

fetch_core is mocked at the boundary (a fake `Site` that maps canonical URLs to
FetchResults), so no socket is ever opened; the hardened XML parser is tested
directly against hostile payloads. host_spacing defaults to 0 here (we are not
testing real sleeping) which makes the clock deterministic — a dedicated test
covers per-host spacing with a fake clock/sleep.
"""

import gzip
from datetime import datetime, timezone

import pytest

from app.monitor import fetch_core as fc
from app.monitor import website_crawl as crawl

NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
ORIGIN = "https://acme.test/"
HOSTS = {"acme.test", "www.acme.test"}


# ── Fake fetch boundary ───────────────────────────────────────────────────────

def _fr(status=200, body=b"", ct="text/html; charset=utf-8", outcome="ok",
        final=None, latency=50, reason=""):
    return fc.FetchResult(outcome=outcome, http_status=status, body=body,
                          content_type=ct, final_url=final, latency_ms=latency,
                          reason=reason)


def _urlset(paths):
    locs = "".join(f"<url><loc>{ORIGIN.rstrip('/')}{p}</loc></url>" for p in paths)
    return (f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{locs}</urlset>'
            ).encode()


def _index(sitemap_urls):
    locs = "".join(f"<sitemap><loc>{u}</loc></sitemap>" for u in sitemap_urls)
    return (f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{locs}'
            f'</sitemapindex>').encode()


def _html(links=()):
    anchors = "".join(f'<a href="{href}">x</a>' for href in links)
    return (f"<html><body>{anchors}</body></html>").encode()


class Site:
    """Maps a canonical URL to a FetchResult, a list (popped per call), or a
    callable. Unknown URLs default to a 404. Records every call."""

    def __init__(self, routes=None, default=None):
        self.routes = {crawl._canonical(u): v for u, v in (routes or {}).items()}
        self.default = default if default is not None else _fr(status=404)
        self.calls = []

    def set(self, url, value):
        self.routes[crawl._canonical(url)] = value

    def fetch(self, url, **_kw):
        self.calls.append(crawl._canonical(url))
        value = self.routes.get(crawl._canonical(url), self.default)
        if callable(value):
            return value(url)
        if isinstance(value, list):
            return value.pop(0) if value else self.default
        return value

    def count(self, url):
        return self.calls.count(crawl._canonical(url))


def _run(site, **caps):
    caps.setdefault("host_spacing", 0.0)
    caps.setdefault("clock", lambda: 0.0)
    caps.setdefault("sleep", lambda _s: None)
    return crawl.crawl_site(origin=ORIGIN, hosts=HOSTS, do_fetch=site.fetch,
                            now=NOW, **caps)


def _coverage(observations):
    return next(o for o in observations if o[0] == "coverage")


def _pages(observations):
    return [o for o in observations if o[0] == "page"]


# ── WEB-01: homepage + 10 sitemap pages all 200 -> all checked, complete ─────

def test_web01_homepage_and_ten_sitemap_pages_all_checked():
    paths = [f"/p{i}" for i in range(1, 11)]
    routes = {
        ORIGIN: _fr(body=_html()),
        ORIGIN + "robots.txt": _fr(ct="text/plain",
                                   body=f"Sitemap: {ORIGIN}sitemap.xml".encode()),
        ORIGIN + "sitemap.xml": _fr(ct="application/xml", body=_urlset(paths)),
    }
    for p in paths:
        routes[ORIGIN.rstrip("/") + p] = _fr(body=_html())
    site = Site(routes)

    obs = _run(site)
    cov = _coverage(obs)
    assert cov[1] == "ok" and cov[2]["coverage"] == "complete"
    assert cov[2]["checked"] == 11                 # homepage + 10 sitemap pages
    assert all(o[1] == "ok" for o in _pages(obs))
    for p in paths:                                # each sitemap page fetched once
        assert site.count(ORIGIN.rstrip("/") + p) == 1


# ── WEB-02: nested sitemap index + duplicate URLs -> each page once ──────────

def test_web02_nested_index_and_duplicates_each_page_once():
    child1 = ORIGIN + "sm-1.xml"
    child2 = ORIGIN + "sm-2.xml"
    routes = {
        ORIGIN: _fr(body=_html(links=["/p1"])),          # homepage also links p1
        ORIGIN + "robots.txt": _fr(ct="text/plain",
                                   body=f"Sitemap: {ORIGIN}sitemap_index.xml".encode()),
        ORIGIN + "sitemap_index.xml": _fr(ct="application/xml",
                                          body=_index([child1, child2])),
        child1: _fr(ct="application/xml", body=_urlset(["/p1", "/p2", "/p1"])),  # dup /p1
        child2: _fr(ct="application/xml", body=_urlset(["/p2", "/p3"])),          # dup /p2
        ORIGIN.rstrip("/") + "/p1": _fr(body=_html()),
        ORIGIN.rstrip("/") + "/p2": _fr(body=_html()),
        ORIGIN.rstrip("/") + "/p3": _fr(body=_html()),
    }
    site = Site(routes)

    obs = _run(site)
    cov = _coverage(obs)
    assert cov[2]["coverage"] == "complete"
    for p in ("/p1", "/p2", "/p3"):
        assert site.count(ORIGIN.rstrip("/") + p) == 1   # deduped despite repeats
    # Three distinct content pages + homepage = 4 page observations, all ok.
    assert len(_pages(obs)) == 4
    assert all(o[1] == "ok" for o in _pages(obs))


# ── WEB-03: persistent internal 404 -> confirmed broken, referrer retained ──

def test_web03_persistent_404_confirmed_with_referrer():
    routes = {
        ORIGIN: _fr(body=_html(links=["/broken"])),
        ORIGIN + "robots.txt": _fr(status=404),
        ORIGIN + "sitemap.xml": _fr(status=404),
        ORIGIN.rstrip("/") + "/broken": _fr(status=404),   # 404 on both attempts
    }
    site = Site(routes)

    obs = _run(site)
    broken = [o for o in _pages(obs) if o[1] == "fail"]
    assert len(broken) == 1
    ev = broken[0][2]
    assert ev["url"] == ORIGIN.rstrip("/") + "/broken"
    assert ev["referrer"] == ORIGIN                    # WEB-03: referring page kept
    assert ev["confirmed"] is True
    assert site.count(ORIGIN.rstrip("/") + "/broken") == 2   # fetched + confirming retry
    cov = _coverage(obs)
    assert cov[2]["broken"] == 1 and cov[2]["coverage"] == "complete"


def test_transient_5xx_is_not_a_false_alarm():
    # First hit 503, confirming retry 200 -> recorded ok, never broken.
    routes = {
        ORIGIN: _fr(body=_html(links=["/flaky"])),
        ORIGIN + "robots.txt": _fr(status=404),
        ORIGIN + "sitemap.xml": _fr(status=404),
        ORIGIN.rstrip("/") + "/flaky": [_fr(status=503), _fr(status=200, body=_html())],
    }
    site = Site(routes)

    obs = _run(site)
    assert [o for o in _pages(obs) if o[1] == "fail"] == []
    flaky = [o for o in _pages(obs) if o[2]["url"].endswith("/flaky")][0]
    assert flaky[1] == "ok" and flaky[2].get("transient") is True
    assert _coverage(obs)[2]["broken"] == 0


# ── WEB-11: no sitemap -> bounded HTML-link discovery, coverage labelled ─────

def test_web11_no_sitemap_html_link_discovery():
    routes = {
        ORIGIN: _fr(body=_html(links=["/a", "/b"])),
        ORIGIN + "robots.txt": _fr(status=404),        # no sitemaps declared
        ORIGIN + "sitemap.xml": _fr(status=404),       # guessed fallback absent
        ORIGIN.rstrip("/") + "/a": _fr(body=_html(links=["/c"])),
        ORIGIN.rstrip("/") + "/b": _fr(body=_html()),
        ORIGIN.rstrip("/") + "/c": _fr(body=_html()),
    }
    site = Site(routes)

    obs = _run(site)
    cov = _coverage(obs)
    # A missing GUESSED sitemap is normal, not a partial; the link crawl exhausts.
    assert cov[2]["coverage"] == "complete"
    assert cov[2]["sitemap_partial"] is False
    for p in ("/a", "/b", "/c"):
        assert site.count(ORIGIN.rstrip("/") + p) == 1
    # /c was only reachable by following a link from /a.
    c_obs = [o for o in _pages(obs) if o[2]["url"].endswith("/c")][0]
    assert c_obs[2]["referrer"] == ORIGIN.rstrip("/") + "/a"


# ── WEB-13: URL cap / time budget -> partial, no false all-clear ─────────────

def test_web13_url_cap_yields_partial():
    paths = [f"/p{i}" for i in range(1, 11)]        # 10 sitemap pages
    routes = {
        ORIGIN: _fr(body=_html()),
        ORIGIN + "robots.txt": _fr(status=404),
        ORIGIN + "sitemap.xml": _fr(ct="application/xml", body=_urlset(paths)),
    }
    for p in paths:
        routes[ORIGIN.rstrip("/") + p] = _fr(body=_html())
    site = Site(routes)

    obs = _run(site, max_urls=5)                    # cap below the discovered set
    cov = _coverage(obs)
    assert cov[2]["checked"] == 5
    assert cov[2]["coverage"] == "partial"          # NOT a false all-clear
    assert cov[1] == "warn"
    assert cov[2]["stopped_reason"] == "url_cap"


def test_web13_time_budget_yields_partial():
    paths = [f"/p{i}" for i in range(1, 11)]
    routes = {
        ORIGIN: _fr(body=_html()),
        ORIGIN + "robots.txt": _fr(status=404),
        ORIGIN + "sitemap.xml": _fr(ct="application/xml", body=_urlset(paths)),
    }
    for p in paths:
        routes[ORIGIN.rstrip("/") + p] = _fr(body=_html())
    site = Site(routes)

    ticks = iter([0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0])   # clock advances +1/call
    obs = _run(site, crawl_budget_s=2.0, clock=lambda: next(ticks))
    cov = _coverage(obs)
    assert cov[2]["coverage"] == "partial"
    assert cov[2]["stopped_reason"] == "time_budget"
    assert cov[2]["checked"] >= 1 and cov[1] == "warn"


# ── Per-host spacing respected ────────────────────────────────────────────────

def test_per_host_spacing_waits_between_requests():
    routes = {
        ORIGIN: _fr(body=_html(links=["/a"])),
        ORIGIN + "robots.txt": _fr(status=404),
        ORIGIN + "sitemap.xml": _fr(status=404),
        ORIGIN.rstrip("/") + "/a": _fr(body=_html()),
    }
    site = Site(routes)
    waits = []
    crawl.crawl_site(origin=ORIGIN, hosts=HOSTS, do_fetch=site.fetch, now=NOW,
                     clock=lambda: 0.0, sleep=waits.append, host_spacing=1.0)
    # Same host throughout: every request after the first waits the full second.
    assert waits and all(w == 1.0 for w in waits)


# ── SEC-05: safe XML parsing ─────────────────────────────────────────────────

def test_sec05_valid_sitemap_parses():
    urls = crawl.parse_sitemap(_urlset(["/a", "/b"]))
    assert urls == [ORIGIN.rstrip("/") + "/a", ORIGIN.rstrip("/") + "/b"]


def test_sec05_predefined_entities_are_fine():
    # Built-in &amp; must still work; it is not an entity DECLARATION.
    body = (b'<?xml version="1.0"?><urlset>'
            b'<url><loc>https://acme.test/a?x=1&amp;y=2</loc></url></urlset>')
    assert crawl.parse_sitemap(body) == ["https://acme.test/a?x=1&y=2"]


def test_sec05_external_entity_xxe_refused():
    xxe = (b'<?xml version="1.0"?>'
           b'<!DOCTYPE urlset [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>'
           b'<urlset><url><loc>&xxe;</loc></url></urlset>')
    with pytest.raises(ValueError):
        crawl.parse_sitemap(xxe)


def test_sec05_billion_laughs_refused_fast():
    bomb = (b'<?xml version="1.0"?>'
            b'<!DOCTYPE lolz ['
            b' <!ENTITY lol "lol">'
            b' <!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
            b' <!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">'
            b']>'
            b'<urlset><url><loc>&lol3;</loc></url></urlset>')
    with pytest.raises(ValueError):
        crawl.parse_sitemap(bomb)       # refused at the DOCTYPE; never expanded


def test_sec05_oversized_gzip_bomb_refused():
    bomb = gzip.compress(b"\x00" * (2_000_000))     # inflates well past the cap
    with pytest.raises(ValueError):
        crawl.parse_sitemap(bomb, max_bytes=100_000)


def test_sec05_normal_gzip_sitemap_parses():
    gz = gzip.compress(_urlset(["/a"]))
    assert crawl.parse_sitemap(gz) == [ORIGIN.rstrip("/") + "/a"]


def test_sec05_element_count_cap():
    assert crawl.parse_sitemap(_urlset(["/a", "/b", "/c"]), max_urls=2) == \
        [ORIGIN.rstrip("/") + "/a", ORIGIN.rstrip("/") + "/b"]


def test_sec05_malformed_xml_raises_valueerror():
    with pytest.raises(ValueError):
        crawl.parse_sitemap(b"<urlset><url><loc>nope")


# ── IO wrapper: reads read-only, writes only monitor_observations ────────────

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


def test_crawl_website_writes_only_observations_and_reads_readonly():
    routes = {
        ORIGIN: _fr(body=_html()),
        ORIGIN + "robots.txt": _fr(status=404),
        ORIGIN + "sitemap.xml": _fr(status=404),
    }
    site = Site(routes)
    db = _FakeDB(project={"name": "Acme", "domain": "acme.test"},
                 settings={"website_url": None, "config": {}})

    obs = crawl.crawl_website(db, run_id=7, project_id=3, now=NOW, fetch=site.fetch,
                              host_spacing=0.0, clock=lambda: 0.0, sleep=lambda _s: None)

    assert any(o[0] == "coverage" for o in obs)
    writes = [s for s, _ in db.statements
              if s.strip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
    reads = [s for s, _ in db.statements if s.strip().upper().startswith("SELECT")]
    assert writes and all("monitor_observations" in s for s in writes)
    assert all(("projects" in s or "monitor_settings" in s) for s in reads)


def test_crawl_website_no_site_records_unknown_coverage():
    db = _FakeDB(project={"name": "NoSite", "domain": None},
                 settings={"website_url": None, "config": {}})
    obs = crawl.crawl_website(db, run_id=1, project_id=9, now=NOW,
                              fetch=lambda *a, **k: pytest.fail("fetch must not run"))
    assert obs == [("coverage", "warn",
                    {"coverage": "unknown", "reason": "no website configured for project"})]
