"""Tests for app/monitor/blogs (WordPress discovery).

Pure seams (parse_wp_posts / normalise_url / period_key_from / select_articles)
are tested directly. The discover() IO path uses a fake DB and a monkeypatched
fetch_core.fetch returning crafted FetchResults — no real network or DB.
"""

import json
import sqlite3
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import pytest

from app.monitor import blogs
from app.monitor import fetch_core as fc
from app.monitor.schema import MONITOR_OPTIONAL_DDL

NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
HOSTS = {"blog.acme.com", "www.blog.acme.com"}


def _post(wp_id, slug, *, status="publish", type="post", date_gmt="2026-11-15T10:00:00",
          host="blog.acme.com", query=""):
    link = f"https://{host}/{slug}/{query}"
    return {"id": wp_id, "link": link, "title": {"rendered": f"Post {wp_id}"},
            "date_gmt": date_gmt, "status": status, "type": type}


def _ok(posts):
    return fc.FetchResult(outcome="ok", http_status=200,
                          body=json.dumps(posts).encode(), content_type="application/json",
                          final_url="https://blog.acme.com/")


def _wp_fetch(pages_by_number):
    """fetch mock: route by the ?page= query param to a crafted FetchResult."""
    def fetch(url, **kwargs):
        page = int(parse_qs(urlsplit(url).query).get("page", ["1"])[0])
        return pages_by_number.get(page, fc.FetchResult(outcome="ok", http_status=400,
                                                        body=b"[]"))
    return fetch


class _FakeCursor:
    def __init__(self, row):
        self._row = row
        self.lastrowid = 1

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


def _db():
    return _FakeDB(project={"name": "Acme", "domain": "acme.com"},
                   settings={"website_url": None, "wp_api_base": "https://blog.acme.com"})


def _inserts(db):
    return [(s, p) for s, p in db.statements
            if s.strip().upper().startswith("INSERT")]


# ── Pure seams ────────────────────────────────────────────────────────────────

def test_parse_wp_posts_valid():
    posts = blogs.parse_wp_posts(json.dumps([{"id": 1}, "junk", {"id": 2}]).encode())
    assert posts == [{"id": 1}, {"id": 2}]


@pytest.mark.parametrize("body", [b"<!doctype html><html>", b"{\"code\":\"x\"}", b"not json"])
def test_parse_wp_posts_rejects_non_array(body):
    with pytest.raises(ValueError):
        blogs.parse_wp_posts(body)


def test_period_key_from():
    assert blogs.period_key_from("2026-11-15T10:00:00") == "2026-11"
    assert blogs.period_key_from("2026-01-02T00:00:00Z") == "2026-01"


# BLOG-06: tracking query + fragment + host case collapse to one identity.
def test_normalise_url_collapses_aliases():
    a = blogs.normalise_url("https://Blog.Acme.com/Post-1/?utm_source=news&x=1#top")
    b = blogs.normalise_url("https://blog.acme.com/Post-1/")
    c = blogs.normalise_url("https://blog.acme.com:443/Post-1/#frag")
    assert a == b == c == "https://blog.acme.com/Post-1/"


# ── BLOG-04: exclude future / non-publish / type != post ─────────────────────

def test_blog04_excludes_non_public():
    posts = [
        _post(1, "good"),                                  # kept
        _post(2, "draft", status="draft"),                 # excluded
        _post(3, "page", type="page"),                     # excluded
        _post(4, "future", date_gmt="2027-06-01T00:00:00"),  # excluded (future)
    ]
    selected = blogs.select_articles(posts, approved_host_set=HOSTS, now=NOW)
    assert [a["evidence"]["wp_id"] for a in selected] == [1]
    assert selected[0]["period_key"] == "2026-11"


def test_select_articles_skips_offdomain_host():
    posts = [_post(1, "elsewhere", host="evil.example")]
    assert blogs.select_articles(posts, approved_host_set=HOSTS, now=NOW) == []


# ── BLOG-10: pagination — two pages then empty → all discovered ──────────────

def test_blog10_pagination(monkeypatch):
    pages = {
        1: _ok([_post(1, "a"), _post(2, "b")]),
        2: _ok([_post(3, "c")]),
        3: _ok([]),            # empty array → genuine end
    }
    seen_pages = []
    inner = _wp_fetch(pages)

    def fetch(url, **kwargs):
        seen_pages.append(int(parse_qs(urlsplit(url).query)["page"][0]))
        return inner(url, **kwargs)

    monkeypatch.setattr(fc, "fetch", fetch)

    db = _db()
    res = blogs.discover(db, project_id=3, now=NOW)

    assert res["coverage"] == "complete"
    assert res["discovered_count"] == 3
    assert res["pages_read"] == 3
    assert seen_pages == [1, 2, 3]
    assert len(_inserts(db)) == 3


def test_complete_zero_is_not_unknown(monkeypatch):
    # A WordPress site with no published posts: enumerated successfully -> a real
    # zero (coverage complete), distinct from 'unknown'.
    monkeypatch.setattr(fc, "fetch", _wp_fetch({1: _ok([])}))
    db = _db()
    res = blogs.discover(db, project_id=3, now=NOW)
    assert res["coverage"] == "complete"
    assert res["discovered_count"] == 0
    assert _inserts(db) == []


# ── BLOG-11: unknown, never a false zero ─────────────────────────────────────

@pytest.mark.parametrize("first_page", [
    fc.FetchResult(outcome="blocked", reason="host not in allowlist"),
    fc.FetchResult(outcome="unreachable", reason="dns"),
    fc.FetchResult(outcome="timeout", reason="slow"),
    fc.FetchResult(outcome="ok", http_status=200, body=b"<!doctype html><html></html>"),
    fc.FetchResult(outcome="ok", http_status=404, body=b""),
])
def test_blog11_unknown_writes_nothing(monkeypatch, first_page):
    monkeypatch.setattr(fc, "fetch", _wp_fetch({1: first_page}))
    db = _db()
    res = blogs.discover(db, project_id=3, now=NOW)
    assert res["coverage"] == "unknown"
    assert res["discovered_count"] == 0
    assert _inserts(db) == []          # no article implying a zero


def test_partial_when_later_page_fails(monkeypatch):
    pages = {
        1: _ok([_post(1, "a")]),
        2: _ok([_post(2, "b")]),
        3: fc.FetchResult(outcome="unreachable", reason="dropped"),
    }
    monkeypatch.setattr(fc, "fetch", _wp_fetch(pages))
    db = _db()
    res = blogs.discover(db, project_id=3, now=NOW)
    assert res["coverage"] == "partial"
    assert res["discovered_count"] == 2
    assert len(_inserts(db)) == 2


# ── Idempotent re-scan ───────────────────────────────────────────────────────

def test_rescan_idempotent(monkeypatch):
    pages = {1: _ok([_post(1, "a"), _post(2, "b")]), 2: _ok([])}
    monkeypatch.setattr(fc, "fetch", _wp_fetch(pages))

    db1 = _db()
    first = blogs.discover(db1, project_id=3, now=NOW)
    db2 = _db()
    second = blogs.discover(db2, project_id=3, now=NOW)

    assert first == second                       # same count/coverage both runs
    ins1 = _inserts(db1)
    ins2 = _inserts(db2)
    # Same urls and same published_at both runs (first reliable date is stable).
    assert [p[1] for p in ins1] == [p[1] for p in ins2]
    # The upsert preserves published_at and discovered_at, retitling and
    # re-deriving period_key from the preserved published_at.
    sql = " ".join(ins1[0][0].split()).upper()        # collapse concatenation whitespace
    do_update = sql.split("DO UPDATE")[1]
    assert "ON CONFLICT (PROJECT_ID, URL) DO UPDATE SET TITLE" in sql
    assert "PUBLISHED_AT =" not in do_update          # published_at never reassigned
    assert "DISCOVERED_AT" not in do_update            # discovered_at left untouched
    # period_key re-derived from the PRESERVED published_at, not EXCLUDED.
    assert "PERIOD_KEY = SUBSTR(MONITOR_ARTICLES.PUBLISHED_AT, 1, 7)" in do_update


def test_blog06_alias_posts_collapse_to_one_insert(monkeypatch):
    # Two posts whose links differ only by tracking params collapse to one row.
    p1 = _post(1, "same", query="?utm_source=a")
    p2 = _post(2, "same", query="?utm_source=b#frag")
    monkeypatch.setattr(fc, "fetch", _wp_fetch({1: _ok([p1, p2]), 2: _ok([])}))
    db = _db()
    res = blogs.discover(db, project_id=3, now=NOW)
    assert res["discovered_count"] == 1
    assert len(_inserts(db)) == 1


# ── writes only monitor_articles, reads only projects/monitor_settings ───────

def test_writes_only_articles_reads_readonly(monkeypatch):
    monkeypatch.setattr(fc, "fetch", _wp_fetch({1: _ok([_post(1, "a")]), 2: _ok([])}))
    db = _db()
    blogs.discover(db, project_id=3, now=NOW)

    writes = [s for s, _ in db.statements
              if s.strip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
    reads = [s for s, _ in db.statements if s.strip().upper().startswith("SELECT")]
    assert writes and all("monitor_articles" in s for s in writes)
    assert all(("projects" in s or "monitor_settings" in s) for s in reads)


# ── Folder-based WordPress install (path preserved; allowlist host-only) ──────

def _db_for(*, wp_api_base=None, website_url=None, domain="client.com"):
    return _FakeDB(project={"name": "Client", "domain": domain},
                   settings={"website_url": website_url, "wp_api_base": wp_api_base, "config": {}})


def _capture_fetch(monkeypatch):
    """Capture the first posts URL + approved_hosts; return an empty page to end."""
    seen = {}

    def fetch(url, **kwargs):
        seen.setdefault("url", url)
        seen.setdefault("hosts", kwargs.get("approved_hosts"))
        return fc.FetchResult(outcome="ok", http_status=200, body=b"[]")

    monkeypatch.setattr(fc, "fetch", fetch)
    return seen


def test_blog_base_root_and_folder_forms():
    assert blogs._blog_base("https://client.com", None) == "https://client.com/"
    assert blogs._blog_base("client.com", None) == "https://client.com/"              # scheme added
    assert blogs._blog_base("https://client.com/blog", None) == "https://client.com/blog/"
    assert blogs._blog_base("https://client.com/blog/", None) == "https://client.com/blog/"  # trailing /
    # A pasted full endpoint or /wp-json suffix is stripped back to the base.
    assert blogs._blog_base("https://client.com/blog/wp-json/wp/v2/posts", None) == "https://client.com/blog/"
    assert blogs._blog_base("https://client.com/wp-json", None) == "https://client.com/"
    assert blogs._blog_base("", "client.com") == "https://client.com/"                # domain fallback
    assert blogs._blog_base("", "") == ""


def test_root_install_posts_url_unchanged(monkeypatch):
    seen = _capture_fetch(monkeypatch)
    db = _FakeDB(project={"name": "Acme", "domain": "acme.com"},
                 settings={"website_url": None, "wp_api_base": "https://blog.acme.com", "config": {}})
    blogs.discover(db, project_id=3, now=NOW)
    assert seen["url"].startswith("https://blog.acme.com/wp-json/wp/v2/posts?")   # unchanged
    assert seen["hosts"] == {"blog.acme.com", "www.blog.acme.com"}


def test_folder_install_posts_url_and_host_only_allowlist(monkeypatch):
    seen = _capture_fetch(monkeypatch)
    db = _db_for(wp_api_base="https://client.com/blog")
    blogs.discover(db, project_id=3, now=NOW)
    assert seen["url"].startswith("https://client.com/blog/wp-json/wp/v2/posts?")
    # A folder path must NEVER widen the SSRF host allowlist.
    assert seen["hosts"] == {"client.com", "www.client.com"}


def test_trailing_slash_and_pasted_endpoint_resolve_identically(monkeypatch):
    urls = []
    for base in ("https://client.com/blog/", "https://client.com/blog/wp-json/wp/v2/posts"):
        def fetch(url, **kwargs):
            urls.append(url)
            return fc.FetchResult(outcome="ok", http_status=200, body=b"[]")
        monkeypatch.setattr(fc, "fetch", fetch)
        blogs.discover(_db_for(wp_api_base=base), project_id=3, now=NOW)
    assert urls[0] == urls[-1]
    assert urls[0].startswith("https://client.com/blog/wp-json/wp/v2/posts?")


def test_folder_path_does_not_widen_allowlist():
    base, hosts, _config = blogs._load_blog_target(
        _db_for(wp_api_base="https://client.com/blog/sub"), 3)
    assert base == "https://client.com/blog/sub/"
    assert hosts == {"client.com", "www.client.com"}       # host-only, path ignored


def test_folder_base_falls_back_to_website_url(monkeypatch):
    seen = _capture_fetch(monkeypatch)
    db = _db_for(wp_api_base=None, website_url="https://client.com/news")
    blogs.discover(db, project_id=3, now=NOW)
    assert seen["url"].startswith("https://client.com/news/wp-json/wp/v2/posts?")
    assert seen["hosts"] == {"client.com", "www.client.com"}


# ── period_key stays in step with published_at (legacy-drift self-heal) ───────

class _UpsertDB:
    """Emulates the monitor_articles upsert so the self-heal runs end-to-end: a
    first INSERT stores the row; a conflicting INSERT keeps the stored
    published_at/discovered_at and re-derives period_key from it — exactly the
    rule the production ON CONFLICT clause expresses."""

    def __init__(self, rows=None):
        self.rows = {(r["project_id"], r["url"]): dict(r) for r in (rows or [])}

    def execute(self, sql, params=()):
        if " ".join(sql.split()).upper().startswith("INSERT INTO MONITOR_ARTICLES"):
            pid, url, title, published_at, period_key, source, evidence = params
            key = (pid, url)
            existing = self.rows.get(key)
            if existing is None:
                self.rows[key] = {"project_id": pid, "url": url, "title": title,
                                  "published_at": published_at, "period_key": period_key,
                                  "source": source, "evidence": evidence}
            else:                                       # ON CONFLICT DO UPDATE
                existing["title"] = title               # retitle
                existing["period_key"] = (existing["published_at"] or "")[:7]  # re-derive
        return _FakeCursor(None)


def _rescan(db, url):
    blogs._upsert_articles(db, 3, [{
        "url": url, "title": "New title",
        "published_at": "ignored-on-conflict",         # upsert preserves the stored date
        "period_key": "ignored-on-conflict", "evidence": {},
    }])


def test_upsert_self_heals_mismatched_period_key():
    # Legacy row: published in December but filed under November.
    url = "https://blog.acme.com/post-1/"
    db = _UpsertDB(rows=[{"project_id": 3, "url": url, "title": "Old",
                          "published_at": "2026-12-01 06:08:54", "period_key": "2026-11",
                          "source": "wordpress", "evidence": "{}"}])
    _rescan(db, url)
    row = db.rows[(3, url)]
    assert row["period_key"] == "2026-12"              # corrected to the published month
    assert row["published_at"] == "2026-12-01 06:08:54"  # publication date unchanged
    assert row["title"] == "New title"                # still retitled


def test_upsert_leaves_correct_period_key_untouched():
    url = "https://blog.acme.com/post-2/"
    db = _UpsertDB(rows=[{"project_id": 3, "url": url, "title": "Old",
                          "published_at": "2026-11-15 10:00:00", "period_key": "2026-11",
                          "source": "wordpress", "evidence": "{}"}])
    _rescan(db, url)
    row = db.rows[(3, url)]
    assert row["period_key"] == "2026-11"             # already in step, stays
    assert row["published_at"] == "2026-11-15 10:00:00"


def test_realignment_ddl_fixes_mismatch_and_is_idempotent():
    # Run the actual boot-time realignment statement against a minimal table.
    stmt = next(s for s in MONITOR_OPTIONAL_DDL if "UPDATE monitor_articles" in s)
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE monitor_articles (id INTEGER PRIMARY KEY,"
                     " project_id INTEGER, url TEXT, published_at TEXT, period_key TEXT)")
        conn.executemany(
            "INSERT INTO monitor_articles (project_id, url, published_at, period_key)"
            " VALUES (?, ?, ?, ?)",
            [(3, "u1", "2026-12-01 06:08:54", "2026-11"),   # mismatched → fixed
             (3, "u2", "2026-11-15 10:00:00", "2026-11"),   # correct → untouched
             (3, "u3", None, "2026-10")],                   # no date → skipped
        )
        conn.execute(stmt)
        rows = dict(conn.execute("SELECT url, period_key FROM monitor_articles").fetchall())
        assert rows == {"u1": "2026-12", "u2": "2026-11", "u3": "2026-10"}
        assert conn.execute(stmt).rowcount == 0           # idempotent: second pass is a no-op
    finally:
        conn.close()
