"""Bounded same-host crawl for one project (handover section 04), plus SEC-05
XML safety for sitemap parsing.

Scope: discover URLs (robots.txt Sitemap: declarations, the configured/declared
sitemap and any sitemap-index children, and a bounded same-host HTML-link crawl
from the homepage), GET each permitted URL through fetch_core, and record per-page
and coverage observations. Everything reaches the network ONLY through
fetch_core.fetch, so the SSRF / host-allowlist / size / redirect controls there
govern every request here too — the approved-host set is tied to the project's own
domain (reusing website._origin_and_hosts), never to a link found in a response.

Guardrails this module adds on top of fetch_core:

  * Same-host only. A discovered link off the project's host is dropped before it
    is ever handed to fetch_core (which would refuse it anyway).
  * No POST / no forms / no external links / no query-trap URLs. Only <a href>
    anchors are followed, only with GET, only same-host, and any URL carrying a
    query string is skipped (a common infinite-crawl trap).
  * robots.txt Disallow (for '*' / our UA) is honoured.
  * Caps (handover initial values): <=200 unique HTML URLs per project, >=1s
    spacing between requests to a host, a 10s per-request timeout and <=5
    redirects (passed to fetch_core), <=15 min total crawl budget, and the body
    size cap fetch_core already enforces. Hitting ANY cap stops the crawl and
    yields coverage 'partial' — never a false all-clear.

SEC-05 — SAFE XML. Sitemaps are parsed by `parse_sitemap`, which uses the stdlib
expat parser hardened so that NO DOCTYPE is accepted at all: without a DOCTYPE
neither internal entities (billion-laughs) nor external entities (XXE) can be
defined, so neither can be expanded. External-entity and parameter-entity handling
are additionally refused, element counts are capped, and the input is size-bounded
(and bounded-gunzipped when gzip'd) so an oversized or bomb payload is rejected
rather than expanded. defusedxml is deliberately NOT used — stdlib only.

This module:
  * READS projects and monitor_settings read-only;
  * WRITES only monitor_observations (check_type 'page' / 'coverage'), against a
    run_id the caller passes; it does NOT create monitor_runs or send mail.
"""

import time
import zlib
import xml.parsers.expat as expat
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

from . import fetch_core, website

# ── Caps (handover initial values; all overridable for tests) ─────────────────
MAX_URLS = 200                 # unique URLs checked per project per crawl
HOST_SPACING_S = 1.0           # minimum gap between requests to one host
CRAWL_BUDGET_S = 15 * 60       # total wall-clock budget per project crawl
PAGE_TIMEOUT_S = 10.0          # per-request read timeout (handed to fetch_core)
MAX_REDIRECTS = 5              # per-request redirect cap (handed to fetch_core)
MAX_SITEMAPS = 50              # sitemap documents fetched (index + children)

_SITEMAP_MAX_BYTES = 5_000_000     # byte cap for a (gunzipped) sitemap document
_MAX_SITEMAP_ELEMENTS = 100_000    # element cap guarding an oversized flat sitemap
_MAX_LOC_CHARS = 8192              # cap on a single <loc> text node
_MAX_LINKS_PER_PAGE = 500          # anchors followed from one HTML page


# ── SEC-05: hardened sitemap XML parsing (stdlib only, entities disabled) ─────

class _SitemapError(ValueError):
    """Any refusal/malformation while parsing a sitemap. Subclasses ValueError so
    callers can catch ValueError; the crawl treats it as a skip + 'partial'."""


def _forbid_doctype(*_args):
    # No DOCTYPE => no internal entity definitions (billion-laughs) and no
    # external entity definitions (XXE) are even possible.
    raise _SitemapError("DOCTYPE is not allowed in sitemap XML")


def _forbid_entity(*_args):
    raise _SitemapError("entity declarations are not allowed in sitemap XML")


def _hardened_parser():
    p = expat.ParserCreate()
    p.buffer_text = True
    # Primary defence: reject the DOCTYPE outright.
    p.StartDoctypeDeclHandler = _forbid_doctype
    # Defence in depth: refuse entity declarations and any external entity ref,
    # and never parse parameter entities / external DTD subsets.
    p.EntityDeclHandler = _forbid_entity
    p.UnparsedEntityDeclHandler = _forbid_entity
    p.ExternalEntityRefHandler = lambda *_a: 0   # 0 => expat raises, never fetches
    try:
        p.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    except (AttributeError, expat.ExpatError):   # pragma: no cover - platform dependent
        pass
    return p


def _bounded_gunzip(data: bytes, max_bytes: int) -> bytes:
    """If `data` is gzip, inflate it with a hard output cap so a gzip bomb is
    refused rather than expanded; otherwise return it unchanged."""
    if not (len(data) >= 2 and data[0] == 0x1F and data[1] == 0x8B):
        return data
    dec = zlib.decompressobj(31)                 # 31 => gzip header/trailer
    out = bytearray(dec.decompress(data, max_bytes + 1))
    while dec.unconsumed_tail and len(out) <= max_bytes:
        out += dec.decompress(dec.unconsumed_tail, max_bytes + 1 - len(out))
    if len(out) > max_bytes:
        raise _SitemapError("gzip sitemap expands past the byte cap")
    return bytes(out)


def _parse(xml_bytes, *, max_urls: int, max_bytes: int) -> tuple[str | None, list[str]]:
    """Parse a sitemap safely. Returns (root_kind, locs) where root_kind is
    'urlset' | 'sitemapindex' | None. Raises _SitemapError on refusal/malformation."""
    data = xml_bytes if isinstance(xml_bytes, (bytes, bytearray)) else str(xml_bytes).encode()
    data = _bounded_gunzip(bytes(data), max_bytes)
    if len(data) > max_bytes:
        raise _SitemapError("sitemap exceeds the byte cap")

    parser = _hardened_parser()
    state = {"kind": None, "in_loc": False, "buf": [], "buf_len": 0, "elements": 0}
    locs: list[str] = []

    def _local(name: str) -> str:
        return name.rsplit("}", 1)[-1].rsplit(":", 1)[-1].lower()

    def start(name, _attrs):
        state["elements"] += 1
        if state["elements"] > _MAX_SITEMAP_ELEMENTS:
            raise _SitemapError("sitemap has too many elements")
        local = _local(name)
        if state["kind"] is None and local in ("urlset", "sitemapindex"):
            state["kind"] = local
        if local == "loc":
            state["in_loc"] = True
            state["buf"] = []
            state["buf_len"] = 0

    def char(text):
        if state["in_loc"]:
            state["buf_len"] += len(text)
            if state["buf_len"] > _MAX_LOC_CHARS:
                raise _SitemapError("sitemap <loc> value is too long")
            state["buf"].append(text)

    def end(name):
        if _local(name) == "loc" and state["in_loc"]:
            state["in_loc"] = False
            text = "".join(state["buf"]).strip()
            state["buf"] = []
            if text and len(locs) < max_urls:
                locs.append(text)

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = char

    try:
        parser.Parse(data, True)
    except _SitemapError:
        raise
    except expat.ExpatError as exc:
        raise _SitemapError(f"malformed sitemap XML: {exc}") from exc
    return state["kind"], locs


def parse_sitemap(xml_bytes, *, max_urls: int = 50_000,
                  max_bytes: int = _SITEMAP_MAX_BYTES) -> list[str]:
    """Safely parse sitemap XML bytes into a list of <loc> URLs (SEC-05).

    External entities, DTDs and billion-laughs expansion are impossible (the
    DOCTYPE is refused); input is size-bounded and gzip is bounded-inflated. A
    malicious or malformed document raises ValueError rather than hanging or
    expanding.
    """
    return _parse(xml_bytes, max_urls=max_urls, max_bytes=max_bytes)[1]


# ── robots.txt + link extraction (pure) ───────────────────────────────────────

def parse_robots(text: str) -> dict:
    """Extract Sitemap: declarations and Disallow rules (for '*' / our UA).

    Grouping is approximate but safe: a Disallow is collected whenever the most
    recent User-agent line applied to us or to '*'. An empty Disallow means
    allow-all and is dropped.
    """
    sitemaps: list[str] = []
    disallow: list[str] = []
    applies = False
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        field, _, value = line.partition(":")
        field = field.strip().lower()
        value = value.strip()
        if field == "sitemap":
            if value:
                sitemaps.append(value)
        elif field == "user-agent":
            ua = value.lower()
            applies = ua == "*" or "rankboard" in ua
        elif field == "disallow" and applies and value:
            disallow.append(value)
    return {"sitemaps": sitemaps, "disallow": disallow}


def _is_allowed(path: str, disallow: list[str]) -> bool:
    return not any(rule and path.startswith(rule) for rule in disallow)


class _LinkExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []

    def handle_starttag(self, tag, attrs):
        # Anchors only — never form actions, so a crawl can never POST or submit.
        if tag.lower() != "a":
            return
        for key, value in attrs:
            if key.lower() == "href" and value:
                self.hrefs.append(value)


def extract_links(body, base_url: str) -> list[str]:
    """Absolute URLs from <a href> anchors in an HTML body, resolved against
    base_url. Non-navigational schemes (mailto/js/tel/data) and fragments are
    dropped. Pure: no network."""
    try:
        text = body.decode("utf-8", "replace") if isinstance(body, (bytes, bytearray)) else str(body)
    except Exception:  # noqa: BLE001 - never raise on hostile markup
        return []
    parser = _LinkExtractor()
    try:
        parser.feed(text)
    except Exception:  # noqa: BLE001 - malformed HTML must not abort the crawl
        pass
    out: list[str] = []
    for href in parser.hrefs:
        href = href.strip()
        low = href.lower()
        if not href or low.startswith(("mailto:", "javascript:", "tel:", "data:", "#")):
            continue
        out.append(urljoin(base_url, href))
    return out


# ── URL canonicalisation (pure) ───────────────────────────────────────────────

def _canonical(url: str) -> str:
    """Lowercase scheme/host, drop query and fragment, drop a default port, keep
    the path. Returns '' for an unusable URL."""
    parts = urlsplit((url or "").strip())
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


def _same_host(url: str, hosts: set[str]) -> bool:
    return (urlsplit(url).hostname or "").lower() in hosts


def _has_query(url: str) -> bool:
    return bool(urlsplit(url).query)


# ── Broken-page classification (pure) ─────────────────────────────────────────

def _is_broken(res) -> bool:
    """A broken-candidate: a confirmed internal 404/5xx, or a network failure
    (timeout/unreachable/tls) worth one confirming retry. A policy refusal
    (blocked) or too_large is NOT broken."""
    if res.outcome == "ok":
        code = res.http_status or 0
        return code == 404 or code >= 500
    return res.outcome in ("timeout", "unreachable", "tls_error")


def _broken_reason(res) -> str:
    if res.outcome == "ok":
        return f"http {res.http_status}"
    return res.reason or res.outcome


_SOFT_404_PHRASES = (
    "page not found", "404 not found", "page doesn't exist",
    "page does not exist", "no longer exists", "page you requested",
)


def _soft_404(res, config: dict):
    """A 2xx page that is really a not-found page. Only a reliably CONFIGURED
    signal yields a confirmed soft-404; a weak phrase match is 'suspicious'.
    Off unless config['soft_404_detect'] is set, so the default is silent."""
    if not config.get("soft_404_detect"):
        return None
    try:
        text = res.body.decode("utf-8", "replace").lower()
    except Exception:  # noqa: BLE001
        return None
    signal = config.get("soft_404_signal")
    if signal and str(signal).lower() in text:
        return "confirmed"
    if any(phrase in text for phrase in _SOFT_404_PHRASES):
        return "suspicious"
    return None


def _page_obs(url: str, referrer: str, res, confirm_res, config: dict) -> tuple[tuple, bool]:
    """Build one ('page', status, evidence) observation. Returns (obs, is_html)."""
    evidence = {
        "url": url, "referrer": referrer, "outcome": res.outcome,
        "final_url": res.final_url, "http_status": res.http_status,
        "latency_ms": res.latency_ms,
    }
    is_html = "html" in (res.content_type or "").lower()

    if confirm_res is not None:
        # WEB-03: a broken page is only CONFIRMED when the retry also fails;
        # a transient 5xx that recovers raises no alarm.
        evidence["retried"] = True
        evidence["confirm_outcome"] = confirm_res.outcome
        evidence["confirm_status"] = confirm_res.http_status
        if _is_broken(confirm_res):
            evidence["confirmed"] = True
            evidence["reason"] = _broken_reason(res)
            return ("page", "fail", evidence), is_html
        evidence["transient"] = True
        return ("page", "ok", evidence), "html" in (confirm_res.content_type or "").lower()

    if res.outcome == "ok":
        code = res.http_status or 0
        if 200 <= code < 300:
            soft = _soft_404(res, config)
            if soft == "confirmed":
                evidence["reason"] = "soft_404_confirmed"
                return ("page", "fail", evidence), is_html
            if soft == "suspicious":
                evidence["reason"] = "soft_404_suspected"
                return ("page", "warn", evidence), is_html
            return ("page", "ok", evidence), is_html
        # A non-broken 4xx/3xx (401/403/410/…): flag, don't cry outage.
        evidence["reason"] = f"http {code}"
        return ("page", "warn", evidence), is_html

    # blocked / too_large / any other non-broken outcome.
    evidence["reason"] = res.reason or res.outcome
    return ("page", "warn", evidence), is_html


# ── Discovery helpers (IO through the injected `get`) ─────────────────────────

def _discover_robots(origin: str, get) -> tuple[list[str], list[str]]:
    """(disallow_rules, declared_sitemaps). A missing/erroring robots.txt yields
    no rules and no declarations — never an error."""
    try:
        res = get(urljoin(origin, "robots.txt"))
    except Exception:  # noqa: BLE001
        return [], []
    if res.outcome == "ok" and (res.http_status or 0) // 100 == 2 and res.body:
        try:
            parsed = parse_robots(res.body.decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            return [], []
        return parsed["disallow"], parsed["sitemaps"]
    return [], []


def _collect_from_sitemaps(seeds, hosts, get, *, max_sitemaps, max_urls):
    """Walk the sitemap(s) and any index children, returning (page_urls, partial).

    `seeds` is a list of (url, explicit) — explicit seeds (configured/declared)
    count toward 'partial' when they fail; a guessed /sitemap.xml that simply
    404s does not. Caps on documents fetched and URLs collected also set partial.
    """
    queue = list(seeds)
    seen: set[str] = set()
    pages: list[str] = []
    fetched = 0
    partial = False

    while queue:
        if fetched >= max_sitemaps:
            partial = True
            break
        sm_url, explicit = queue.pop(0)
        canon = _canonical(sm_url)
        if not canon or canon in seen:
            continue
        seen.add(canon)
        if not _same_host(canon, hosts):
            continue

        try:
            res = get(canon)
        except Exception:  # noqa: BLE001
            partial = partial or explicit
            continue
        fetched += 1
        if res.outcome != "ok" or (res.http_status or 0) // 100 != 2 or not res.body:
            partial = partial or explicit
            continue

        try:
            kind, locs = _parse(res.body, max_urls=max_urls, max_bytes=_SITEMAP_MAX_BYTES)
        except _SitemapError:
            partial = True        # a present-but-unsafe/malformed sitemap is notable
            continue

        if kind == "sitemapindex":
            for loc in locs:
                if _canonical(loc) not in seen:
                    queue.append((loc, True))   # children are real sitemaps
        else:  # urlset (or unknown): treat <loc> as page URLs
            for loc in locs:
                pages.append(loc)
                if len(pages) >= max_urls:
                    return pages, True
    return pages, partial


# ── Crawl core (IO through injected `do_fetch`/`clock`/`sleep`) ───────────────

def crawl_site(*, origin: str, hosts, do_fetch, config=None, now=None,
               clock=time.monotonic, sleep=time.sleep,
               max_urls: int = MAX_URLS, host_spacing: float = HOST_SPACING_S,
               crawl_budget_s: float = CRAWL_BUDGET_S, page_timeout: float = PAGE_TIMEOUT_S,
               max_redirects: int = MAX_REDIRECTS, max_sitemaps: int = MAX_SITEMAPS) -> list[tuple]:
    """Run the bounded crawl and return observation tuples (page… then one
    coverage). No DB: the caller persists what this returns."""
    config = config or {}
    hosts = {h.lower() for h in hosts}
    start = clock()
    last_hit: dict[str, float] = {}

    def _space(host: str):
        if host_spacing <= 0:
            return
        prev = last_hit.get(host)
        if prev is not None:
            wait = host_spacing - (clock() - prev)
            if wait > 0:
                sleep(wait)
        last_hit[host] = clock()

    def _get(url: str):
        _space((urlsplit(url).hostname or "").lower())
        return do_fetch(url, approved_hosts=hosts, read_timeout=page_timeout,
                        max_redirects=max_redirects, method="GET")

    # 1) robots.txt + sitemap discovery.
    disallow, declared = _discover_robots(origin, _get)
    seeds: list[tuple[str, bool]] = []
    cfg_sitemap = config.get("sitemap_url")
    if cfg_sitemap:
        seeds.append((cfg_sitemap, True))
    seeds += [(s, True) for s in declared]
    if not seeds:
        seeds.append((urljoin(origin, "sitemap.xml"), False))   # guessed fallback
    sitemap_pages, sitemap_partial = _collect_from_sitemaps(
        seeds, hosts, _get, max_sitemaps=max_sitemaps, max_urls=max_urls)

    # 2) seed the frontier (homepage first, then sitemap pages).
    frontier: list[tuple[str, str]] = []
    enqueued: set[str] = set()

    def _enqueue(url: str, referrer: str):
        canon = _canonical(url)
        if not canon or canon in enqueued:
            return
        if not _same_host(canon, hosts):
            return
        if _has_query(canon):                    # no query-trap URLs
            return
        if not _is_allowed(urlsplit(canon).path or "/", disallow):
            return
        enqueued.add(canon)
        frontier.append((canon, referrer))

    _enqueue(origin, "homepage")
    for page in sitemap_pages:
        _enqueue(page, "sitemap")

    # 3) crawl with caps.
    observations: list[tuple] = []
    checked = broken = suspicious = 0
    stopped = None
    index = 0
    while index < len(frontier):
        if checked >= max_urls:
            stopped = "url_cap"
            break
        if clock() - start > crawl_budget_s:
            stopped = "time_budget"
            break
        url, referrer = frontier[index]
        index += 1

        res = _get(url)
        checked += 1
        if _is_broken(res):
            confirm = _get(url)                  # retry then confirm (WEB-03)
            obs, is_html = _page_obs(url, referrer, res, confirm, config)
            body_src = confirm
        else:
            obs, is_html = _page_obs(url, referrer, res, None, config)
            body_src = res
        observations.append(obs)
        if obs[1] == "fail":
            broken += 1
        elif obs[1] == "warn" and str(obs[2].get("reason", "")).startswith("soft_404"):
            suspicious += 1

        if is_html and body_src.outcome == "ok" and body_src.body:
            base = body_src.final_url or url
            for link in extract_links(body_src.body, base)[:_MAX_LINKS_PER_PAGE]:
                _enqueue(link, url)

    coverage = "partial" if (stopped is not None or sitemap_partial) else "complete"
    observations.append(("coverage", "ok" if coverage == "complete" else "warn", {
        "coverage": coverage,
        "checked": checked,
        "broken": broken,
        "suspicious": suspicious,
        "discovered": len(enqueued),
        "stopped_reason": stopped,
        "sitemap_partial": sitemap_partial,
        "caps": {"max_urls": max_urls, "crawl_budget_s": crawl_budget_s},
    }))
    return observations


# ── IO entry point (reads read-only; writes only monitor_observations) ────────

def _load_target(db, project_id: int):
    """(origin, approved_hosts, config) for the project, read-only. None if no
    project. approved_hosts is tied to the project's own domain."""
    project = db.execute(
        "SELECT name, domain FROM projects WHERE id = ?", (project_id,)
    ).fetchone()
    if project is None:
        return None
    settings = db.execute(
        "SELECT website_url, config FROM monitor_settings WHERE project_id = ?",
        (project_id,),
    ).fetchone()
    website_url = settings["website_url"] if settings is not None else None
    config = (settings["config"] if settings is not None else None) or {}
    origin, hosts = website._origin_and_hosts(website_url, project["domain"])
    return origin, hosts, config


def crawl_website(db, *, run_id: int, project_id: int, now=None, fetch=None,
                  **caps) -> list[tuple]:
    """Crawl one project's site and persist page/coverage observations. Returns
    them. `fetch` is injectable for tests (defaults to fetch_core.fetch)."""
    now = now or datetime.now(timezone.utc)
    do_fetch = fetch or fetch_core.fetch

    target = _load_target(db, project_id)
    if target is None:
        return []
    origin, hosts, config = target
    if not origin:
        observations = [("coverage", "warn",
                         {"coverage": "unknown", "reason": "no website configured for project"})]
        website.record_observations(db, run_id=run_id, project_id=project_id,
                                    observations=observations)
        return observations

    observations = crawl_site(origin=origin, hosts=hosts, do_fetch=do_fetch,
                              config=config, now=now, **caps)
    website.record_observations(db, run_id=run_id, project_id=project_id,
                                observations=observations)
    return observations
