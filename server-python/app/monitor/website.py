"""Website health for ONE project, the first real consumer of fetch_core.

Scope for this step: the homepage only — HTTP status, latency, redirects and TLS
expiry. No sitemap or link discovery (a later step). The project's own domain is
the only thing that can ever be fetched: the approved-host allowlist handed to
fetch_core is built solely from monitor_settings.website_url (or projects.domain)
and its www/apex counterpart, never from a caller-supplied or response-supplied
host — so the SSRF-safe fetcher can never be pointed off the project's domain.

The pure classifier `classify(fetch_result, *, now, thresholds)` turns a
FetchResult into observation tuples with no DB and no network, so it is tested in
isolation. The IO (reading settings, calling fetch, inserting rows) is kept
separate. This module:

  * READS projects and monitor_settings read-only;
  * WRITES only monitor_observations;
  * does NOT create monitor_runs (the runner owns that later) — it writes
    observations against a run_id the caller passes.
"""

import json
import sqlite3
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

from . import fetch_core

#: Sane defaults, overridable per project via monitor_settings.config.
_DEFAULT_THRESHOLDS = {"slow_ms": 3000, "tls_warn_days": 30, "tls_crit_days": 7}

#: Homepage read timeout (seconds). Raised from the fetch_core default of 10 so a
#: known-slow-but-up client isn't mis-read as down; overridable per project via
#: monitor_settings.config.request_timeout_s (WEB-04). connect_timeout stays at
#: the fetch_core default (~5s).
_DEFAULT_REQUEST_TIMEOUT_S = 20

#: 4xx codes that mean "access blocked or rate-limited", NOT a confirmed outage
#: (WEB-06): bot protection / WAF (401, 403, 451), a too-many-requests throttle
#: (429), or a request-timeout the server itself returned (408). A real user with
#: a browser typically still reaches these sites, so they classify as 'warn' and
#: never open a website_down incident — unlike a genuine 404/410 or any 5xx.
_BLOCKED_OR_LIMITED_CODES = frozenset({401, 403, 408, 429, 451})

#: Retry-before-confirming-failure (WEB-05): a transient timeout/unreachable/5xx
#: is retried with a short backoff before the FINAL classification, so a blip that
#: clears on a later attempt never opens a critical incident. Two retries → three
#: attempts in all.
_RETRY_BACKOFFS = (1.0, 2.0)


def _thresholds(config) -> dict:
    """Merge a project's config over the defaults, ignoring junk values."""
    merged = dict(_DEFAULT_THRESHOLDS)
    if isinstance(config, dict):
        for key in merged:
            value = config.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                merged[key] = value
    return merged


def _request_timeout(config) -> int:
    """Per-project read timeout (seconds), 1..60, else the raised default."""
    if isinstance(config, dict):
        v = config.get("request_timeout_s")
        if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 60:
            return v
    return _DEFAULT_REQUEST_TIMEOUT_S


def _is_transient(fr) -> bool:
    """A failure that might clear on retry: a network timeout/unreachable, or a
    5xx (a server-side blip). A 4xx, TLS error, block or too-large is definitive
    and is NOT retried."""
    if fr.outcome in ("timeout", "unreachable"):
        return True
    return fr.outcome == "ok" and fr.http_status is not None and 500 <= fr.http_status < 600


def _origin_and_hosts(website_url, domain) -> tuple[str | None, set[str]]:
    """Return (https origin, approved_hosts) tied to the project's own domain.

    approved_hosts is exactly the configured host plus its www/apex counterpart —
    nothing else. A redirect between apex and www (very common) stays allowed; a
    redirect anywhere else is refused by fetch_core.
    """
    raw = (website_url or domain or "").strip()
    if not raw:
        return None, set()
    if "://" not in raw:
        raw = "https://" + raw
    host = (urlsplit(raw).hostname or "").lower()
    if not host:
        return None, set()

    # Always an https origin, regardless of how the domain was stored.
    origin = f"https://{host}/"
    if host.startswith("www."):
        apex = host[4:]
        hosts = {host, apex} if apex else {host}
    else:
        hosts = {host, "www." + host}
    return origin, hosts


# ── Pure classifier (no DB, no network) ──────────────────────────────────────

def _classify_tls(expires_at: str, now: datetime, warn_days, crit_days):
    try:
        exp = datetime.strptime(expires_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return ("tls", "warn", {"tls_expires_at": expires_at,
                                "reason": "unparseable certificate expiry"})
    days_left = (exp - now).total_seconds() / 86400.0
    evidence = {"tls_expires_at": expires_at, "days_left": round(days_left, 2)}
    if days_left <= 0:
        evidence["reason"] = "certificate expired"
        return ("tls", "fail", evidence)
    if days_left <= crit_days:                       # 'critical'-equivalent
        return ("tls", "fail", evidence)
    if days_left <= warn_days:
        return ("tls", "warn", evidence)
    return ("tls", "ok", evidence)


def classify(fetch_result, *, now: datetime, thresholds: dict) -> list[tuple]:
    """FetchResult -> list of (check_type, status, evidence) observation tuples.

    Pure: no DB, no network, no clock read (now is passed in).
    """
    fr = fetch_result
    slow = thresholds["slow_ms"]
    warn_days = thresholds["tls_warn_days"]
    crit_days = thresholds["tls_crit_days"]

    base = {"outcome": fr.outcome, "final_url": fr.final_url}
    if fr.redirect_chain:
        base["redirect_chain"] = list(fr.redirect_chain)

    out: list[tuple] = []

    # ── http_status ──
    if fr.outcome == "ok":
        code = fr.http_status
        evidence = dict(base, http_status=code, latency_ms=fr.latency_ms)
        if code is not None and 200 <= code < 300:
            if fr.latency_ms is not None and fr.latency_ms > slow:
                evidence["slow_ms"] = slow
                out.append(("http_status", "warn", evidence))
            else:
                out.append(("http_status", "ok", evidence))
        elif code is not None and code in _BLOCKED_OR_LIMITED_CODES:
            # Bot protection / WAF / rate limit (WEB-06): the fetcher was blocked
            # or throttled, which is NOT a confirmed outage — real users with a
            # browser usually still reach the site. 'warn', so no website_down
            # incident opens.
            evidence["blocked_or_limited"] = True
            evidence["reason"] = (
                f"access blocked/limited (HTTP {code}) — likely bot protection, "
                "WAF or rate limit; not a confirmed outage")
            out.append(("http_status", "warn", evidence))
        elif code is not None and code >= 400:
            # A genuine client/server error (404, 410, any 5xx): a real fail.
            out.append(("http_status", "fail", evidence))
        else:
            # A 1xx/3xx that ended the chain without a usable redirect: unexpected.
            out.append(("http_status", "warn", evidence))
    elif fr.outcome in ("timeout", "unreachable"):
        out.append(("http_status", "fail", dict(base, reason=fr.reason)))
    elif fr.outcome == "blocked":
        # A policy/SSRF/redirect-limit refusal is a misconfiguration to flag, not
        # a confirmed outage.
        out.append(("http_status", "warn", dict(base, reason=fr.reason)))
    elif fr.outcome == "too_large":
        out.append(("http_status", "warn",
                    dict(base, reason=fr.reason, http_status=fr.http_status)))
    elif fr.outcome == "tls_error":
        out.append(("http_status", "fail", dict(base, reason=fr.reason)))
    else:
        out.append(("http_status", "warn", dict(base, reason=fr.reason)))

    # ── tls ──
    if fr.outcome == "tls_error":
        out.append(("tls", "fail", {"final_url": fr.final_url, "reason": fr.reason}))
    elif fr.tls_expires_at:
        out.append(_classify_tls(fr.tls_expires_at, now, warn_days, crit_days))

    return out


# ── IO (reads read-only; writes monitor_observations only) ───────────────────

def load_target(db: sqlite3.Connection, project_id: int) -> dict | None:
    """Read the project + its monitor settings (read-only). None if no project."""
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
    origin, hosts = _origin_and_hosts(website_url, project["domain"])
    return {"origin": origin, "hosts": hosts, "thresholds": _thresholds(config),
            "config": config}


def record_observations(db: sqlite3.Connection, *, run_id: int, project_id: int,
                        observations: list[tuple]) -> None:
    """Insert observation tuples into monitor_observations. The only write path."""
    for check_type, status, evidence in observations:
        db.execute(
            "INSERT INTO monitor_observations (run_id, project_id, check_type, status, evidence)"
            " VALUES (?, ?, ?, ?, ?::jsonb)",
            (run_id, project_id, check_type, status, json.dumps(evidence, default=str)),
        )


def check_website(db: sqlite3.Connection, *, run_id: int, project_id: int,
                  now: datetime | None = None, fetch=None, sleep=None) -> list[tuple]:
    """Check one project's site health and persist observations. Returns them.

    `fetch` is injectable for tests; it defaults to fetch_core.fetch, resolved at
    call time so monkeypatching the module attribute also works. `sleep` is
    injectable too so the retry backoff doesn't block tests.

    Only a PERSISTENT failure is classified: a transient timeout/unreachable/5xx
    is retried (with backoff) and a later success supersedes it, so a slow or
    briefly-flaky but up site never opens a critical incident (WEB-04/05).
    """
    now = now or datetime.now(timezone.utc)
    do_fetch = fetch or fetch_core.fetch
    do_sleep = sleep or time.sleep

    target = load_target(db, project_id)
    if target is None:
        return []
    if not target["origin"]:
        observations = [("http_status", "warn",
                         {"reason": "no website configured for project"})]
        record_observations(db, run_id=run_id, project_id=project_id,
                            observations=observations)
        return observations

    timeout_s = _request_timeout(target["config"])
    result = do_fetch(target["origin"], approved_hosts=target["hosts"], read_timeout=timeout_s)
    for backoff in _RETRY_BACKOFFS:
        if not _is_transient(result):
            break                                    # success or a definitive verdict: done
        do_sleep(backoff)
        result = do_fetch(target["origin"], approved_hosts=target["hosts"], read_timeout=timeout_s)

    observations = classify(result, now=now, thresholds=target["thresholds"])
    record_observations(db, run_id=run_id, project_id=project_id, observations=observations)

    # Optional bounded same-host crawl (handover section 04), off unless the
    # project opts in via monitor_settings.config.crawl_enabled. Imported lazily
    # to avoid a module import cycle (website_crawl imports website).
    if (target.get("config") or {}).get("crawl_enabled"):
        from . import website_crawl
        observations = observations + website_crawl.crawl_website(
            db, run_id=run_id, project_id=project_id, now=now, fetch=do_fetch)

    return observations
