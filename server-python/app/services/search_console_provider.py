import logging
import time
from datetime import date, datetime, timedelta, timezone

from ..config import GOOGLE_SERVICE_ACCOUNT_JSON
from .response_cache import cached

_SCOPES = ["https://www.googleapis.com/auth/webmasters.readonly"]

#: Rows fetched per dimension for the summary panels. Was 25, which silently
#: truncated the queries and pages lists well below what the GSC UI shows.
_ROW_LIMIT = 1000

#: Hard cap the Search Analytics API allows in one request.
_API_MAX_ROWS = 25000

#: Search Console reports in Pacific time regardless of the property or the
#: viewer, and its data lags. Using the server's or the browser's "today" as the
#: end date asks for days that do not exist yet, so those days come back empty
#: and every total reads low.
#:
#: The fixed -8 offset is PST. Pacific is -7 under daylight saving for about
#: eight months of the year, which put `gsc_today()` a day out for one hour a
#: day. zoneinfo gets it right when tzdata is available (it is on the Linux
#: host); the constant stays as the fallback so a missing tzdata degrades to the
#: old behaviour instead of failing.
_GSC_TZ_OFFSET_HOURS = -8
_GSC_TZ_NAME = "America/Los_Angeles"

#: Fallback only. Google usually has data within 24-48h, so assuming three days
#: systematically discarded the one or two most recent — and highest-traffic —
#: days of every window, which is why totals read low against the GSC UI. The
#: real end date now comes from `latest_available_date()`, which asks Google;
#: this is used only when that probe cannot run or returns nothing.
_GSC_LAG_DAYS = 3

#: How far back `latest_available_date` looks for the newest day with data, and
#: how long that answer is reused. The answer only changes once a day, and every
#: panel on the Search Console screen needs it, so caching it keeps one extra
#: round trip from becoming four.
_LATEST_PROBE_DAYS = 10
_LATEST_TTL_SECONDS = 3600

#: "all" includes the most recent, still-incomplete days — which is what the GSC
#: UI's Performance report shows. The API default is "final", so omitting this
#: silently dropped the last two to three days from every figure.
_DATA_STATE = "all"

import threading

logger = logging.getLogger(__name__)

#: See the note in analytics_provider — Search Console errors quote the same
#: service-account detail back at whoever triggered them.
_SC_FAILED = "Couldn't reach Search Console — try again shortly."
_SC_CREDS = "Search Console isn't configured correctly on the server."


_local = threading.local()


def gsc_today() -> date:
    """Today in Search Console's reporting timezone (Pacific)."""
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo(_GSC_TZ_NAME)).date()
    except Exception:
        # No tzdata on this host — fall back to fixed PST. Off by an hour during
        # daylight saving, which can only ever matter within an hour of midnight.
        return (datetime.now(timezone.utc) + timedelta(hours=_GSC_TZ_OFFSET_HOURS)).date()


def gsc_last_available_date() -> date:
    """Heuristic fallback: the most recent date GSC is *likely* to have data for.

    Only used when `latest_available_date` can't answer. Prefer that one — it
    asks Google instead of guessing.
    """
    return gsc_today() - timedelta(days=_GSC_LAG_DAYS)


_latest_cache: dict[str, tuple[float, date]] = {}
_latest_lock = threading.Lock()


def latest_available_date(site_url: str | None) -> date | None:
    """The newest date Search Console actually has data for, or None.

    Asks for the trailing `_LATEST_PROBE_DAYS` by date and takes the maximum.
    That is what the GSC UI's "Last 28 days" anchors to, so matching it is the
    difference between agreeing with Google and quietly reading low.

    Cached for an hour per property: the answer changes once a day, and the
    Search Console screen fires several queries that all need it.

    Never raises. A failure here must degrade to the heuristic, not break the
    page — the caller only wants an end date.
    """
    if not site_url:
        return None

    now = time.time()
    with _latest_lock:
        hit = _latest_cache.get(site_url)
        if hit and now - hit[0] < _LATEST_TTL_SECONDS:
            return hit[1]

    try:
        service, err = _build_service()
        if err or service is None:
            return None
        probe_end = gsc_today()
        probe_start = probe_end - timedelta(days=_LATEST_PROBE_DAYS)
        rows = _query(service, site_url, {
            "startDate": probe_start.isoformat(),
            "endDate": probe_end.isoformat(),
            "dimensions": ["date"],
            "rowLimit": _LATEST_PROBE_DAYS + 2,
        })
        days = [(r.get("keys") or [""])[0] for r in rows]
        newest = max((d for d in days if d), default=None)
        if not newest:
            return None
        resolved = date.fromisoformat(newest)
    except Exception:
        logger.warning("Could not determine Search Console's latest available date; "
                       "falling back to the %d-day heuristic.", _GSC_LAG_DAYS,
                       exc_info=True)
        return None

    with _latest_lock:
        _latest_cache[site_url] = (now, resolved)
    return resolved


def default_range(days: int = 28, site_url: str | None = None) -> tuple[str, str]:
    """A `days`-long window ending at the last date GSC has data for.

    Mirrors how the GSC UI builds "Last 28 days" — it ends at the newest date
    *with data*, not at today. Pass `site_url` so that date can be read from
    Google; without it this falls back to the fixed-lag guess.
    """
    end = latest_available_date(site_url) or gsc_last_available_date()
    start = end - timedelta(days=days - 1)
    return start.isoformat(), end.isoformat()


def _build_service():
    cached = getattr(_local, "service", None)
    if cached is not None:
        return cached, None

    if not GOOGLE_SERVICE_ACCOUNT_JSON:
        return None, "Search Console is not configured on the server (no service-account key set)."

    try:
        from google.oauth2.service_account import Credentials
        from googleapiclient.discovery import build
    except ImportError:
        return None, "The google-api-python-client package is not installed on the server."

    service, err = _construct_service(Credentials, build)
    if err:
        return None, err
    _local.service = service
    return service, None


def _construct_service(Credentials, build):
    try:
        raw = GOOGLE_SERVICE_ACCOUNT_JSON
        if raw.lstrip().startswith("{"):
            import json
            credentials = Credentials.from_service_account_info(
                json.loads(raw), scopes=_SCOPES
            )
        else:
            credentials = Credentials.from_service_account_file(
                raw, scopes=_SCOPES
            )
    except Exception as exc:
        logger.exception("GSC credentials could not be loaded")
        return None, _SC_CREDS

    try:
        service = build("searchconsole", "v1", credentials=credentials)
    except Exception:
        try:
            service = build("webmasters", "v3", credentials=credentials)
        except Exception:
            logger.exception("Search Console service could not be built")
            return None, _SC_CREDS

    return service, None


def list_sites() -> tuple[list[str], str | None]:
    """Every property the service account can read, or (["…"], error).

    Used to validate gsc_site_url when a project is saved. Google is strict about
    the exact string — `https://example.com/` and `https://www.example.com/` are
    separate properties, and a URL-prefix property always carries its trailing
    slash — so a value that merely looks right fails at query time with a 403 or
    400 that reads like a permissions problem.
    """
    service, err = _build_service()
    if err:
        return [], err
    try:
        entries = service.sites().list().execute().get("siteEntry", []) or []
    except Exception as exc:
        logger.exception("GSC property list failed")
        return [], _SC_FAILED
    return sorted(e.get("siteUrl", "") for e in entries if e.get("siteUrl")), None


def _query(service, site_url: str, body: dict) -> list[dict]:
    """Run one Search Analytics query, following startRow pagination.

    Every body gets dataState so the freshest days are included. Without
    pagination a request stopped at rowLimit and the table could never show as
    much as the GSC UI's export.
    """
    body = {"dataState": _DATA_STATE, **body}
    wanted = int(body.get("rowLimit") or _ROW_LIMIT)
    # Never ask Google for more rows than the caller can use. This was
    # _API_MAX_ROWS (25,000) unconditionally, so a table wanting 1,000 rows pulled
    # 25,000 across the wire — three or four times per request, since a page of
    # the UI fires several of these.
    #
    # The comment that used to sit here claimed min(wanted, _API_MAX_ROWS) "broke
    # pagination" because the first full page tripped the short-page break. It
    # doesn't: when page_size == wanted and the page comes back full, the second
    # half of the break condition (len(rows) >= wanted) is already true, so the
    # loop is finished on purpose — there is nothing more the caller asked for.
    # Pagination still does its job whenever `wanted` exceeds _API_MAX_ROWS,
    # which is the only case that needs more than one round trip.
    page_size = min(max(int(wanted), 1), _API_MAX_ROWS)

    rows: list[dict] = []
    start_row = 0
    while True:
        page_body = {**body, "rowLimit": page_size, "startRow": start_row}
        response = service.searchanalytics().query(siteUrl=site_url, body=page_body).execute()
        page = response.get("rows", []) or []
        rows.extend(page)
        # A short page means there is nothing more to fetch.
        if len(page) < page_size or len(rows) >= wanted:
            break
        start_row += len(page)
    return rows[:wanted]


def _metrics(row: dict) -> dict:
    return {
        "clicks": int(row.get("clicks", 0) or 0),
        "impressions": int(row.get("impressions", 0) or 0),
        "ctr": float(row.get("ctr", 0) or 0),
        "position": round(float(row.get("position", 0) or 0), 1),
    }


@cached("get_search_console")
def get_search_console(
    site_url: str | None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict:
    if not site_url or not str(site_url).strip():
        return {"error": "No Search Console property configured for this project"}

    site_url = str(site_url).strip()

    if not start_date or not end_date:
        # Was date.today() in the SERVER's timezone, with end = today — a date
        # Search Console never has data for. site_url is passed so the window
        # ends at the last date Google actually has data for (the same resolution
        # the /performance endpoint uses); without it this falls back to the
        # fixed-lag guess, which reads low by a day or two.
        default_start, default_end = default_range(28, site_url=site_url)
        end_date = end_date or default_end
        start_date = start_date or default_start

    service, err = _build_service()
    if err:
        return {"error": err}

    try:
        date_body = {"startDate": start_date, "endDate": end_date}

        totals_rows = _query(service, site_url, {**date_body})
        totals = _metrics(totals_rows[0]) if totals_rows else {
            "clicks": 0, "impressions": 0, "ctr": 0, "position": 0,
        }

        query_rows = _query(
            service, site_url,
            {**date_body, "dimensions": ["query"], "rowLimit": _ROW_LIMIT},
        )
        queries = [
            {"query": (r.get("keys") or [""])[0], **_metrics(r)} for r in query_rows
        ]

        page_rows = _query(
            service, site_url,
            {**date_body, "dimensions": ["page"], "rowLimit": _ROW_LIMIT},
        )
        pages = [
            {"page": (r.get("keys") or [""])[0], **_metrics(r)} for r in page_rows
        ]

        trend_rows = _query(
            service, site_url,
            {**date_body, "dimensions": ["date"]},
        )
        trend = sorted(
            ({"date": (r.get("keys") or [""])[0], **_metrics(r)} for r in trend_rows),
            key=lambda d: d["date"],
        )
    except Exception as exc:
        logger.exception("GSC query failed")
        return {"error": _SC_FAILED}

    return {"totals": totals, "queries": queries, "pages": pages, "trend": trend}


@cached("query_performance")
def query_performance(
    site_url: str | None,
    start: str,
    end: str,
    search_type: str = "web",
    dimensions: list[str] | None = None,
    filters: list[dict] | None = None,
    row_limit: int = 1000,
) -> list[dict] | dict:
    if not site_url or not str(site_url).strip():
        return {"error": "No Search Console property configured for this project"}

    service, err = _build_service()
    if err:
        return {"error": err}

    dimensions = dimensions or []
    filters = filters or []

    body: dict = {
        "startDate": start,
        "endDate": end,
        "type": search_type,
        "rowLimit": row_limit,
    }
    if dimensions:
        body["dimensions"] = dimensions
    if filters:
        body["dimensionFilterGroups"] = [
            {
                "groupType": "and",
                "filters": [
                    {
                        "dimension": f["dimension"],
                        "operator": f["operator"],
                        "expression": f.get("expression", ""),
                    }
                    for f in filters
                ],
            }
        ]

    try:
        raw_rows = _query(service, str(site_url).strip(), body)
    except Exception:
        logger.exception("GSC performance query failed")
        return {"error": _SC_FAILED}

    return [{"keys": r.get("keys") or [], **_metrics(r)} for r in raw_rows]
