"""Tests for app/monitor/feeds (RSS/Atom adapter) and its blogs.py integration.

The safe parser is tested directly against RSS, Atom and modification-only
documents; the discover() IO path uses a fake DB and a mocked fetch_core — no real
network or DB. The "unknown, never zero" rule and the publication-date-only rule
are the focus.
"""

import json
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import pytest

from app.monitor import blogs, feeds
from app.monitor import fetch_core as fc

NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
FEED_URL = "https://blog.acme.com/feed"
HOSTS = {"blog.acme.com", "www.blog.acme.com"}


# ── Feed builders ─────────────────────────────────────────────────────────────

def _rss(items, *, last_build="Tue, 01 Dec 2026 00:00:00 +0000"):
    body = "".join(items)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/"><channel>'
        '<title>Acme Blog</title>'
        f'<lastBuildDate>{last_build}</lastBuildDate>'   # must NEVER be used as pub date
        f'{body}</channel></rss>'
    ).encode()


def _rss_item(slug, *, pubdate=None, dc_date=None, extra=""):
    date = f"<pubDate>{pubdate}</pubDate>" if pubdate else ""
    dc = f"<dc:date>{dc_date}</dc:date>" if dc_date else ""
    return (f"<item><title>Post {slug}</title>"
            f"<link>https://blog.acme.com/{slug}/</link>{date}{dc}{extra}</item>")


def _atom(entries, *, updated="2026-12-01T00:00:00Z"):
    body = "".join(entries)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        '<title>Acme Blog</title>'
        f'<updated>{updated}</updated>'                 # feed-level modified: ignored
        f'{body}</feed>'
    ).encode()


def _atom_entry(slug, *, published=None, updated=None):
    pub = f"<published>{published}</published>" if published else ""
    upd = f"<updated>{updated}</updated>" if updated else ""
    return (f'<entry><title>Post {slug}</title>'
            f'<link href="https://blog.acme.com/{slug}/" rel="alternate"/>'
            f'{pub}{upd}</entry>')


def _feed_result(body, *, status=200, ct="application/rss+xml", outcome="ok"):
    return fc.FetchResult(outcome=outcome, http_status=status, body=body,
                          content_type=ct, final_url=FEED_URL)


class _FakeCursor:
    def __init__(self, row):
        self._row = row
        self.lastrowid = 1

    def fetchone(self):
        return self._row


class _FakeDB:
    def __init__(self, project=None, settings=None):
        self.statements = []
        self._project = project or {"name": "Acme", "domain": "acme.com"}
        self._settings = settings

    def execute(self, sql, params=()):
        self.statements.append((sql, params))
        upper = sql.upper()
        if "FROM PROJECTS" in upper:
            return _FakeCursor(self._project)
        if "FROM MONITOR_SETTINGS" in upper:
            return _FakeCursor(self._settings)
        return _FakeCursor(None)


def _inserts(db):
    return [(s, p) for s, p in db.statements if s.strip().upper().startswith("INSERT")]


# ── parse_feed: publication date comes only from publication fields ──────────

def test_parse_feed_rss_dates():
    body = _rss([
        _rss_item("a", pubdate="Sun, 15 Nov 2026 10:00:00 +0000"),
        _rss_item("b", dc_date="2026-10-02T08:30:00Z"),      # Dublin Core date
    ])
    entries = feeds.parse_feed(body)
    assert len(entries) == 2
    assert entries[0]["link"] == "https://blog.acme.com/a/"
    assert entries[0]["published"].strftime("%Y-%m") == "2026-11"
    assert entries[1]["published"].strftime("%Y-%m") == "2026-10"


def test_parse_feed_atom_uses_published_not_updated():
    body = _atom([_atom_entry("a", published="2026-11-15T10:00:00Z",
                              updated="2026-12-20T00:00:00Z")])
    entries = feeds.parse_feed(body)
    assert entries[0]["published"].strftime("%Y-%m") == "2026-11"   # NOT 2026-12


def test_parse_feed_modification_only_has_no_publication_date():
    # BLOG-12: an entry carrying ONLY a modification field is undated for our
    # purposes — <updated>/<lastBuildDate>/lastmod are never a publication date.
    body = _atom([_atom_entry("a", updated="2026-11-20T00:00:00Z")])  # no <published>
    entries = feeds.parse_feed(body)
    assert entries[0]["published"] is None


def test_parse_feed_non_feed_raises():
    with pytest.raises(ValueError):
        feeds.parse_feed(b"<!doctype html><html><body>hi</body></html>")


def test_parse_feed_rejects_xxe():
    xxe = (b'<?xml version="1.0"?>'
           b'<!DOCTYPE rss [ <!ENTITY x SYSTEM "file:///etc/passwd"> ]>'
           b'<rss><channel><item><link>&x;</link></item></channel></rss>')
    with pytest.raises(ValueError):
        feeds.parse_feed(xxe)


# ── RSS happy path: 4 dated entries -> 4 articles with correct period_key ────

def test_rss_happy_path_four_articles():
    body = _rss([
        _rss_item("a", pubdate="Sun, 15 Nov 2026 10:00:00 +0000"),
        _rss_item("b", pubdate="Mon, 02 Nov 2026 09:00:00 +0000"),
        _rss_item("c", pubdate="Fri, 02 Oct 2026 09:00:00 +0000"),
        _rss_item("d", pubdate="Wed, 16 Sep 2026 09:00:00 +0000"),
    ])
    db = _FakeDB()
    res = feeds.discover(db, project_id=3, feed_url=FEED_URL, now=NOW,
                         fetch=lambda *a, **k: _feed_result(body))
    assert res["discovered_count"] == 4
    assert res["coverage"] == "partial"            # a feed window is never 'complete'
    months = sorted(p[1][4] for p in _inserts(db))  # period_key is the 5th param
    assert months == ["2026-09", "2026-10", "2026-11", "2026-11"]
    assert all(p[1][5] == "rss" for p in _inserts(db))   # source recorded as rss


# ── BLOG-11 / BLOG-12: dateless feed -> unknown, never a false zero ──────────

def test_blog11_feed_without_dates_is_unknown_not_zero():
    body = _rss([_rss_item("a"), _rss_item("b")])   # entries present, no pubDate
    db = _FakeDB()
    res = feeds.discover(db, project_id=3, feed_url=FEED_URL, now=NOW,
                         fetch=lambda *a, **k: _feed_result(body))
    assert res["coverage"] == "unknown"
    assert res["discovered_count"] == 0
    assert _inserts(db) == []                       # nothing implying a zero


def test_blog12_modification_only_entry_unverified_not_complete():
    body = _atom([
        _atom_entry("dated", published="2026-11-10T00:00:00Z"),
        _atom_entry("modonly", updated="2026-11-25T00:00:00Z"),   # only a mod date
    ])
    db = _FakeDB()
    res = feeds.discover(db, project_id=3, feed_url=FEED_URL, now=NOW,
                         fetch=lambda *a, **k: _feed_result(body))
    assert res["coverage"] != "complete"            # cannot be a clean full verify
    assert res["discovered_count"] == 1             # only the genuinely-dated one
    urls = [p[1][1] for p in _inserts(db)]
    assert urls == ["https://blog.acme.com/dated/"]  # the mod-only entry is skipped


# ── Non-feed / blocked / missing -> unknown, zero written ────────────────────

def test_non_feed_html_is_unknown_zero():
    html = fc.FetchResult(outcome="ok", http_status=200,
                          body=b"<html><body>Welcome</body></html>",
                          content_type="text/html", final_url=FEED_URL)
    db = _FakeDB()
    res = feeds.discover(db, project_id=3, feed_url=FEED_URL, now=NOW,
                         fetch=lambda *a, **k: html)
    assert res["coverage"] == "unknown" and res["discovered_count"] == 0
    assert _inserts(db) == []


@pytest.mark.parametrize("result", [
    fc.FetchResult(outcome="blocked", reason="host not in allowlist"),
    fc.FetchResult(outcome="unreachable", reason="dns"),
    fc.FetchResult(outcome="ok", http_status=404, body=b""),
])
def test_feed_fetch_failures_are_unknown(result):
    db = _FakeDB()
    res = feeds.discover(db, project_id=3, feed_url=FEED_URL, now=NOW,
                         fetch=lambda *a, **k: result)
    assert res["coverage"] == "unknown" and res["discovered_count"] == 0
    assert _inserts(db) == []


def test_no_feed_url_is_unknown():
    db = _FakeDB()
    res = feeds.discover(db, project_id=3, feed_url=None, now=NOW,
                         fetch=lambda *a, **k: pytest.fail("must not fetch"))
    assert res["coverage"] == "unknown" and res["discovered_count"] == 0


# ── 'auto' method via blogs.discover: WP success skips RSS; failure falls back ─

def _settings(method, *, wp_api_base="https://blog.acme.com", feed_url=FEED_URL):
    return {"website_url": None, "wp_api_base": wp_api_base,
            "config": {"blog_method": method, "feed_url": feed_url}}


def _wp_ok(posts):
    return fc.FetchResult(outcome="ok", http_status=200,
                          body=json.dumps(posts).encode(),
                          content_type="application/json", final_url="https://blog.acme.com/")


def test_auto_wordpress_success_skips_rss():
    posts = [{"id": 1, "link": "https://blog.acme.com/x/", "title": {"rendered": "X"},
              "date_gmt": "2026-11-15T10:00:00", "status": "publish", "type": "post"}]
    fetched = []

    def fetch(url, **kw):
        fetched.append(url)
        if "wp-json" in url:
            page = int(parse_qs(urlsplit(url).query).get("page", ["1"])[0])
            return _wp_ok(posts) if page == 1 else fc.FetchResult(outcome="ok", http_status=200, body=b"[]")
        pytest.fail(f"RSS feed must not be fetched: {url}")

    db = _FakeDB(settings=_settings("auto"))
    res = blogs.discover(db, project_id=3, now=NOW, fetch=fetch)
    assert res["coverage"] == "complete"            # WordPress verified it
    assert res["discovered_count"] == 1
    assert not any(u == FEED_URL for u in fetched)   # RSS skipped


def test_auto_wordpress_failure_falls_back_to_rss():
    rss_body = _rss([_rss_item("a", pubdate="Sun, 15 Nov 2026 10:00:00 +0000")])

    def fetch(url, **kw):
        if "wp-json" in url:
            return fc.FetchResult(outcome="blocked", reason="host not in allowlist")
        if url == FEED_URL:
            return _feed_result(rss_body)
        return fc.FetchResult(outcome="ok", http_status=404, body=b"")

    db = _FakeDB(settings=_settings("auto"))
    res = blogs.discover(db, project_id=3, now=NOW, fetch=fetch)
    assert res["coverage"] == "partial"             # RSS fallback verified one post
    assert res["discovered_count"] == 1
    assert [p[1][5] for p in _inserts(db)] == ["rss"]


def test_method_rss_uses_feed_directly():
    rss_body = _rss([_rss_item("a", pubdate="Sun, 15 Nov 2026 10:00:00 +0000")])

    def fetch(url, **kw):
        if url == FEED_URL:
            return _feed_result(rss_body)
        pytest.fail(f"only the feed should be fetched, got {url}")

    db = _FakeDB(settings=_settings("rss"))
    res = blogs.discover(db, project_id=3, now=NOW, fetch=fetch)
    assert res["coverage"] == "partial" and res["discovered_count"] == 1


def test_auto_both_fail_stays_unknown():
    def fetch(url, **kw):
        if "wp-json" in url:
            return fc.FetchResult(outcome="ok", http_status=200,
                                  body=b"<html></html>")       # not WP JSON
        return fc.FetchResult(outcome="ok", http_status=200,
                              body=b"<html></html>")           # not a feed either
    db = _FakeDB(settings=_settings("auto"))
    res = blogs.discover(db, project_id=3, now=NOW, fetch=fetch)
    assert res["coverage"] == "unknown"
    assert _inserts(db) == []
