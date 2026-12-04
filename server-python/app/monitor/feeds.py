"""RSS / Atom feed adapter for non-WordPress blogs.

blogs.py verifies WordPress sites via the REST API; a non-WordPress blog that
publishes a feed is verified here instead. The feed is fetched through fetch_core
(so the SSRF / host-allowlist / size / redirect controls apply, with the approved
hosts tied to the feed's own host) and parsed with the Step-13 XXE-safe XML parser
(website_crawl._hardened_parser / _bounded_gunzip) — no new XML library, DTDs and
entity expansion disabled.

The "unknown, never zero" rule carries over verbatim: a missing / blocked /
non-feed response, or entries without a reliable PUBLICATION date, yields coverage
'unknown' (or 'partial') and writes no article that would imply a zero. A Wix or
custom site with no supported feed stays 'unknown'.

Publication date fairness (critical): the month an article counts toward comes
ONLY from an original publication field — RSS <pubDate>, Atom <published>, or
Dublin Core <dc:date>. A modification field — <lastBuildDate>, Atom <updated>,
any …modified, or a sitemap <lastmod> — is NEVER read as the publication date, so
an edited-this-month post never looks published-this-month.

Because a feed is a recent window, not a full history, a successful parse yields
coverage 'partial' (presence verified, absence not), never 'complete' — so
reconcile can credit verified posts but never raise a shortfall from a feed alone.

This module:
  * READS nothing from the DB itself (blogs passes project_id); it fetches the
    feed over the network and WRITES only monitor_articles (idempotent upsert,
    source='rss'), reusing blogs._upsert_articles.
"""

import xml.parsers.expat as expat
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from . import blogs, fetch_core, website, website_crawl

_FEED_MAX_BYTES = 5_000_000
_MAX_FEED_ELEMENTS = 200_000
_MAX_TEXT_CHARS = 8192
_MAX_ENTRIES = 5000

#: Entry containers.
_ITEM_TAGS = frozenset({"item", "entry"})
#: PUBLICATION-date tags only. Deliberately excludes every modification field —
#: 'lastbuilddate', 'updated', '…modified', sitemap 'lastmod' are never here.
_PUB_DATE_TAGS = frozenset({"pubdate", "published", "date"})
_TEXT_TAGS = frozenset({"title", "link"}) | _PUB_DATE_TAGS


def _local(name: str) -> str:
    """Local element/attr name, namespace- and prefix-stripped, lowercased."""
    return name.rsplit("}", 1)[-1].rsplit(":", 1)[-1].lower()


# ── SEC-05-safe feed parsing (reuses the Step-13 hardened parser) ─────────────

def parse_feed(xml_bytes, *, max_entries: int = _MAX_ENTRIES,
               max_bytes: int = _FEED_MAX_BYTES) -> list[dict]:
    """Parse RSS/Atom bytes into [{title, link, published}] with no entity
    resolution (XXE / billion-laughs impossible) and bounded input.

    `published` is a parsed original publication date (aware UTC) or None when no
    reliable publication field was present or parseable. Raises ValueError on a
    non-feed / malformed / oversized document.
    """
    data = xml_bytes if isinstance(xml_bytes, (bytes, bytearray)) else str(xml_bytes).encode()
    data = website_crawl._bounded_gunzip(bytes(data), max_bytes)
    if len(data) > max_bytes:
        raise ValueError("feed exceeds the byte cap")

    parser = website_crawl._hardened_parser()     # DOCTYPE/entities refused
    entries: list[dict] = []
    state = {
        "in_item": False, "cur": None, "capture": None,
        "buf": [], "buf_len": 0, "elements": 0, "link_locked": False,
    }

    def start(name, attrs):
        state["elements"] += 1
        if state["elements"] > _MAX_FEED_ELEMENTS:
            raise ValueError("feed has too many elements")
        local = _local(name)
        if local in _ITEM_TAGS and not state["in_item"]:
            state["in_item"] = True
            state["cur"] = {"title": None, "link": None, "_pub_raw": None}
            state["link_locked"] = False
            state["capture"] = None
            return
        if not state["in_item"]:
            return
        if local == "link":
            # Atom links carry the URL in href (prefer rel=alternate / unspecified);
            # RSS links carry it as text, captured on the end tag.
            href = rel = None
            for key, value in (attrs or {}).items():
                lk = _local(key)
                if lk == "href":
                    href = value
                elif lk == "rel":
                    rel = (value or "").lower()
            if href and not state["link_locked"] and rel in (None, "", "alternate"):
                state["cur"]["link"] = href
                state["link_locked"] = True
            state["capture"] = "link"
            state["buf"] = []
            state["buf_len"] = 0
        elif local in _TEXT_TAGS:
            state["capture"] = local
            state["buf"] = []
            state["buf_len"] = 0
        else:
            state["capture"] = None

    def char(text):
        if state["in_item"] and state["capture"] is not None:
            state["buf_len"] += len(text)
            if state["buf_len"] > _MAX_TEXT_CHARS:
                raise ValueError("feed text node is too long")
            state["buf"].append(text)

    def end(name):
        local = _local(name)
        if local in _ITEM_TAGS and state["in_item"]:
            if len(entries) < max_entries:
                entries.append(state["cur"])
            state["in_item"] = False
            state["cur"] = None
            state["capture"] = None
            return
        if not state["in_item"] or state["cur"] is None:
            return
        text = "".join(state["buf"]).strip()
        capture = state["capture"]
        state["buf"] = []
        state["buf_len"] = 0
        state["capture"] = None
        cur = state["cur"]
        if capture == "title":
            if cur["title"] is None and text:
                cur["title"] = text
        elif capture == "link":
            if not cur["link"] and text:          # RSS text link (no href was set)
                cur["link"] = text
        elif capture in _PUB_DATE_TAGS:
            if cur["_pub_raw"] is None and text:  # first publication date wins
                cur["_pub_raw"] = text

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = char

    try:
        parser.Parse(data, True)
    except ValueError:
        raise
    except expat.ExpatError as exc:
        raise ValueError(f"malformed feed XML: {exc}") from exc

    out: list[dict] = []
    for entry in entries:
        raw = entry.pop("_pub_raw")
        published = None
        if raw:
            try:
                published = _parse_pub_date(raw)
            except ValueError:
                published = None
        out.append({"title": entry["title"], "link": entry["link"], "published": published})
    return out


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _parse_pub_date(value: str) -> datetime:
    """Parse an RSS (RFC-822) or Atom/Dublin-Core (ISO-8601) date to aware UTC.
    Raises ValueError when neither format applies."""
    text = (value or "").strip()
    if not text:
        raise ValueError("empty date")
    try:
        dt = parsedate_to_datetime(text)          # RSS <pubDate>
        if dt is not None:
            return _as_utc(dt)
    except (TypeError, ValueError):
        pass
    try:
        return _as_utc(datetime.fromisoformat(text.replace("Z", "+00:00")))
    except ValueError:
        pass
    raise ValueError(f"unparseable publication date: {text!r}")


# ── Discovery (IO: fetch the feed, upsert verified articles) ──────────────────

def discover(db, *, project_id: int, feed_url, now: datetime | None = None,
             fetch=None) -> dict:
    """Verify articles from the configured RSS/Atom feed for one project.

    Returns the same {coverage, discovered_count, pages_read, reason} shape as the
    WordPress path. Never a false zero: anything that cannot be confirmed is
    'unknown'/'partial'.
    """
    now = now or datetime.now(timezone.utc)
    do_fetch = fetch or fetch_core.fetch

    if not feed_url:
        return blogs._result("unknown", 0, 0, "no feed URL configured")

    # Approved hosts tied to the FEED's own host — never a response-supplied one.
    _origin, hosts = website._origin_and_hosts(feed_url, None)
    if not hosts:
        return blogs._result("unknown", 0, 0, "invalid feed URL")

    result = do_fetch(feed_url, approved_hosts=hosts)
    if result.outcome != "ok":
        return blogs._result("unknown", 0, 1, f"feed {result.outcome}: {result.reason}")
    status = result.http_status or 0
    if not (200 <= status < 300):
        return blogs._result("unknown", 0, 1, f"feed HTTP {status}")

    try:
        entries = parse_feed(result.body)
    except ValueError as exc:
        return blogs._result("unknown", 0, 1, f"not a parseable feed: {exc}")

    if not entries:
        return blogs._result("unknown", 0, 1, "feed contained no entries")

    seen: set[str] = set()
    articles: list[dict] = []
    undated = 0
    for entry in entries:
        link = entry.get("link")
        if not link:
            continue
        published = entry.get("published")
        if published is None:                     # BLOG-12: no reliable pub date
            undated += 1
            continue
        if published > now:                       # future-dated: not yet public
            continue
        url = blogs.normalise_url(link)
        if not url:
            continue
        if (urlsplit(url).hostname or "").lower() not in hosts:
            continue                              # off-host alias: never merge
        if url in seen:
            continue
        seen.add(url)
        pub_str = published.strftime("%Y-%m-%d %H:%M:%S")
        articles.append({
            "url": url,
            "title": entry.get("title"),
            "published_at": pub_str,
            "period_key": published.strftime("%Y-%m"),
            "evidence": {"source": "rss", "raw_link": link, "published_at": pub_str},
        })

    if not articles:
        # Entries existed but none carried a usable publication date -> unknown,
        # NOT a zero (BLOG-11): the feed simply could not verify anything.
        reason = ("feed entries lacked reliable publication dates"
                  if undated else "no in-range dated entries")
        return blogs._result("unknown", 0, 1, reason)

    blogs._upsert_articles(db, project_id, articles, source="rss")
    # A feed is a recent window, not a full enumeration: 'partial', never 'complete'.
    reason = f"rss feed: {len(articles)} dated entries"
    if undated:
        reason += f", {undated} undated skipped"
    return blogs._result("partial", len(articles), 1, reason)
