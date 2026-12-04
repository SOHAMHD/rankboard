"""WordPress-first discovery of published articles into monitor_articles.

Scope for this step: the WordPress REST API only (`/wp-json/wp/v2/posts`, JSON).
RSS/Atom and HTML-scrape fallbacks — and the XML external-entity / gzip-bomb
safety those bring (SEC-05) — are a LATER step; this module parses JSON only and
pulls in no XML parser.

The guiding rule is **unknown, not zero.** If the site is not WordPress, the
fetch is blocked/unreachable/non-2xx, or the body is not valid posts JSON, this
returns coverage 'unknown' (or 'partial' when some pages succeeded then a later
one failed) and writes NO articles that would imply zero. reconcile (Step 5) can
then tell "0 verified / complete" apart from "could not enumerate."

Discovery can never be pointed off the project's own domain: the approved-host
allowlist handed to fetch_core is built solely from monitor_settings.wp_api_base
(else website_url / projects.domain) and its www/apex counterpart — reusing
website._origin_and_hosts — never from a link in the response.

This module:
  * READS projects and monitor_settings read-only;
  * WRITES only monitor_articles (idempotent upsert on UNIQUE(project_id, url));
  * does NOT create monitor_runs, send email, or read posts/report_version.
"""

import json
import sqlite3
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit

from . import fetch_core, website

#: Safety cap: 20 pages x per_page 100 = <=2000 posts per project scan.
_MAX_PAGES = 20
_PER_PAGE = 100
_FIELDS = "id,link,title,date_gmt,status,type"


# ── Pure seams (no DB, no network) ───────────────────────────────────────────

def parse_wp_posts(body: bytes) -> list[dict]:
    """Decode a WordPress posts response into a list of post dicts.

    Raises ValueError when the body is not a JSON array — which is exactly how a
    non-WordPress page (HTML, a JSON error object) is detected upstream and turned
    into coverage 'unknown' rather than a false zero.
    """
    try:
        raw = body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else body
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"not valid JSON: {exc}") from exc
    if not isinstance(data, list):
        raise ValueError("WordPress posts response was not a JSON array")
    return [item for item in data if isinstance(item, dict)]


def normalise_url(link: str) -> str:
    """Canonical identity for an article URL.

    Lowercases scheme and host, drops every query parameter (tracking and
    otherwise) and the fragment, and drops a default port — so aliases that
    differ only by those collapse to one identity (BLOG-06). The path is left
    untouched. Returns "" for an unusable link.
    """
    parts = urlsplit((link or "").strip())
    scheme = (parts.scheme or "https").lower()
    host = (parts.hostname or "").lower()
    if not host:
        return ""
    netloc = host
    if parts.port and not (
        (scheme == "http" and parts.port == 80) or (scheme == "https" and parts.port == 443)
    ):
        netloc = f"{host}:{parts.port}"
    return urlunsplit((scheme, netloc, parts.path or "/", "", ""))


def _parse_wp_date(date_gmt) -> datetime:
    """WordPress date_gmt (naive UTC, or ISO with offset) -> aware UTC datetime."""
    text = (date_gmt or "").strip()
    if not text:
        raise ValueError("empty date_gmt")
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def period_key_from(date_gmt) -> str:
    return _parse_wp_date(date_gmt).strftime("%Y-%m")


def select_articles(posts: list[dict], *, approved_host_set: set[str],
                    now: datetime) -> list[dict]:
    """Keep only genuinely public, published blog posts, normalised for storage.

    Excludes anything that is not status=publish, type=post, or whose date_gmt is
    in the future. A post whose normalised host is not an approved host is skipped
    (never merged across hosts). Pure: no DB, no network.
    """
    out: list[dict] = []
    for post in posts:
        if post.get("status") != "publish" or post.get("type") != "post":
            continue
        link = post.get("link")
        if not link:
            continue
        try:
            published = _parse_wp_date(post.get("date_gmt"))
        except (ValueError, TypeError):
            continue
        if published > now:            # future-dated / scheduled: not yet public
            continue
        url = normalise_url(link)
        if not url:
            continue
        if (urlsplit(url).hostname or "").lower() not in approved_host_set:
            continue                   # off-domain alias: flag by exclusion, never merge
        title = post.get("title")
        if isinstance(title, dict):
            title = title.get("rendered")
        out.append({
            "url": url,
            "title": title,
            "published_at": published.strftime("%Y-%m-%d %H:%M:%S"),
            "period_key": published.strftime("%Y-%m"),
            "evidence": {
                "wp_id": post.get("id"),
                "type": post.get("type"),
                "status": post.get("status"),
                "raw_link": link,
            },
        })
    return out


# ── IO ───────────────────────────────────────────────────────────────────────

def _col(row, key, default=None):
    """Read a column from a DB Row or test dict, tolerating its absence."""
    try:
        value = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return value if value is not None else default


def _strip_wp_suffix(path: str) -> str:
    """Drop a pasted REST suffix so a full endpoint still resolves to its base.

    "/blog/wp-json/wp/v2/posts" -> "/blog"; "/wp-json" -> "". Returns without a
    trailing slash; the caller re-normalises.
    """
    trimmed = path.rstrip("/")
    low = trimmed.lower()
    for suffix in ("/wp-json/wp/v2/posts", "/wp-json"):
        if low.endswith(suffix):
            return trimmed[: len(trimmed) - len(suffix)]
    return trimmed


def _blog_base(primary, domain) -> str:
    """The blog BASE URL (scheme+host+PATH) for a folder-based WordPress install.

    Preserves the path from wp_api_base/website_url (unlike _origin_and_hosts,
    which keeps only the host), always https, and normalised to exactly one
    trailing slash — so _posts_url can append 'wp-json/...'. The path NEVER feeds
    the SSRF host allowlist; that still comes solely from _origin_and_hosts.
    Returns "" when there is no usable host.
    """
    raw = (primary or domain or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower()
    if not host:
        return ""
    path = _strip_wp_suffix(parts.path or "/").strip("/")
    path = f"/{path}/" if path else "/"
    return urlunsplit(("https", host, path, "", ""))


def _load_blog_target(db: sqlite3.Connection, project_id: int):
    """(base, approved_hosts, config) for the blog, read-only. None if no project.

    `base` is the path-preserving blog base URL (folder installs supported);
    `approved_hosts` is the host-only SSRF allowlist, unaffected by any path.
    """
    project = db.execute(
        "SELECT name, domain FROM projects WHERE id = ?", (project_id,)
    ).fetchone()
    if project is None:
        return None
    settings = db.execute(
        "SELECT website_url, wp_api_base, config FROM monitor_settings WHERE project_id = ?",
        (project_id,),
    ).fetchone()
    wp_api_base = _col(settings, "wp_api_base") if settings is not None else None
    website_url = _col(settings, "website_url") if settings is not None else None
    config = (_col(settings, "config", {}) if settings is not None else {}) or {}
    raw = wp_api_base or website_url
    # Host allowlist stays host-only via the existing derivation (path ignored);
    # the request base preserves the path for folder-based installs.
    _origin, hosts = website._origin_and_hosts(raw, project["domain"])
    base = _blog_base(raw, project["domain"])
    return base, hosts, config


def _posts_url(base: str, page: int, per_page: int) -> str:
    return (f"{base}wp-json/wp/v2/posts"
            f"?per_page={per_page}&page={page}&status=publish&_fields={_FIELDS}")


def _upsert_articles(db: sqlite3.Connection, project_id: int, articles: list[dict],
                     source: str = "wordpress") -> None:
    """Idempotent write into monitor_articles. The only write path.

    ON CONFLICT updates the title and re-derives period_key from the PRESERVED
    published_at: published_at itself is never overwritten (the first reliable
    date is kept) and discovered_at is left as the original insert set it. Keying
    period_key off the stored published_at means a row whose month drifted out of
    step (a legacy bug) self-heals on the next scan without moving the publication
    date. `source` records which adapter found the article ('wordpress' or 'rss').
    """
    for article in articles:
        db.execute(
            "INSERT INTO monitor_articles"
            "   (project_id, url, title, published_at, period_key, source, evidence)"
            " VALUES (?, ?, ?, ?, ?, ?, ?::jsonb)"
            " ON CONFLICT (project_id, url) DO UPDATE"
            "   SET title = EXCLUDED.title,"
            "       period_key = substr(monitor_articles.published_at, 1, 7)",
            (project_id, article["url"], article["title"], article["published_at"],
             article["period_key"], source, json.dumps(article["evidence"], default=str)),
        )


def _result(coverage: str, discovered_count: int, pages_read: int, reason: str) -> dict:
    return {"coverage": coverage, "discovered_count": discovered_count,
            "pages_read": pages_read, "reason": reason}


def discover(db: sqlite3.Connection, *, project_id: int, now: datetime | None = None,
             fetch=None, max_pages: int = _MAX_PAGES, per_page: int = _PER_PAGE) -> dict:
    """Discover published articles for one project, by the configured adapter.

    monitor_settings.config.blog_method selects 'wordpress' (default) | 'rss' |
    'auto' (WordPress first, else the configured RSS/Atom feed). Returns
    {coverage, discovered_count, pages_read, reason}. `fetch` is injectable for
    tests and defaults to fetch_core.fetch, resolved at call time.
    """
    now = now or datetime.now(timezone.utc)
    do_fetch = fetch or fetch_core.fetch

    target = _load_blog_target(db, project_id)
    if target is None:
        return _result("unknown", 0, 0, "project not found")
    base, hosts, config = target

    method = str(config.get("blog_method") or "wordpress").lower()
    feed_url = config.get("feed_url") or config.get("blog_url")

    if method == "rss":
        from . import feeds                       # lazy import: avoid a cycle
        return feeds.discover(db, project_id=project_id, feed_url=feed_url,
                              now=now, fetch=do_fetch)

    # 'wordpress' or 'auto'.
    if not base:
        if method == "auto" and feed_url:
            from . import feeds
            return feeds.discover(db, project_id=project_id, feed_url=feed_url,
                                  now=now, fetch=do_fetch)
        return _result("unknown", 0, 0, "no blog/website configured")

    wp = _discover_wordpress(db, project_id=project_id, base=base, hosts=hosts,
                             now=now, do_fetch=do_fetch, max_pages=max_pages, per_page=per_page)
    if method == "auto" and wp["coverage"] == "unknown" and feed_url:
        from . import feeds
        rss = feeds.discover(db, project_id=project_id, feed_url=feed_url,
                             now=now, fetch=do_fetch)
        if rss["coverage"] != "unknown":          # the feed could verify something
            return rss
    return wp


def _discover_wordpress(db: sqlite3.Connection, *, project_id: int, base: str,
                        hosts: set[str], now: datetime, do_fetch,
                        max_pages: int, per_page: int) -> dict:
    """The WordPress REST adapter (unchanged behaviour). Reads the REST API and
    upserts discovered articles; never writes a row that would imply a false zero."""
    seen: set[str] = set()
    articles: list[dict] = []
    pages_read = 0
    coverage: str | None = None
    reason = ""

    for page in range(1, max_pages + 1):
        result = do_fetch(_posts_url(base, page, per_page), approved_hosts=hosts)
        pages_read += 1

        if result.outcome != "ok":
            if page == 1:
                return _result("unknown", 0, pages_read,
                               f"first page {result.outcome}: {result.reason}")
            coverage = "partial"
            reason = f"page {page} {result.outcome}: {result.reason}"
            break

        status = result.http_status or 0
        if not (200 <= status < 300):
            if page == 1:
                return _result("unknown", 0, pages_read, f"first page HTTP {status}")
            # WordPress answers HTTP 400 for a page past the last — a clean end.
            if status == 400:
                coverage = "complete"
                reason = "reached end of posts (HTTP 400)"
            else:
                coverage = "partial"
                reason = f"page {page} HTTP {status}"
            break

        try:
            posts = parse_wp_posts(result.body)
        except ValueError as exc:
            if page == 1:
                return _result("unknown", 0, pages_read, f"not WordPress posts JSON: {exc}")
            coverage = "partial"
            reason = f"page {page} invalid JSON: {exc}"
            break

        if not posts:                  # empty array: full enumeration, genuine end
            coverage = "complete"
            reason = "reached end of posts (empty page)"
            break

        for article in select_articles(posts, approved_host_set=hosts, now=now):
            if article["url"] in seen:
                continue               # alias collapsed to an already-seen identity
            seen.add(article["url"])
            articles.append(article)
    else:
        # Ran the full page range without an end signal.
        coverage = "partial"
        reason = f"stopped at max_pages ({max_pages})"

    if coverage is None:
        coverage = "complete"

    _upsert_articles(db, project_id, articles)
    return _result(coverage, len(articles), pages_read, reason)
