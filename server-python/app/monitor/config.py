"""Feature flags and configuration for the internal SEO Monitor layer.

Everything defaults OFF. With MONITOR_ENABLED unset the Monitor router is not
even mounted (see app/main.py) and no Monitor code runs. These are read once at
import, the same as the rest of app/config.py.
"""

import os

# Imported for its side effect: app.config loads server-python/.env into the
# environment at import time, so these os.environ reads see .env values in local
# development. Real environment variables always win (config.py uses setdefault).
from .. import config  # noqa: F401


def _truthy(value: str) -> bool:
    """The same truthy idiom config.DEBUG uses."""
    return value.strip().lower() in {"1", "true", "yes", "on"}


#: Master switch. Off (the default): the Monitor router is not mounted, so
#: /api/monitor/* returns 404, and no tick does any work.
MONITOR_ENABLED = _truthy(os.environ.get("MONITOR_ENABLED", ""))

#: Second, independent gate for outbound mail. Off (the default): even with
#: MONITOR_ENABLED on, incidents and outbox rows are still written but nothing is
#: actually sent — so you can watch what *would* go out before any mail leaves.
MONITOR_SEND_ENABLED = _truthy(os.environ.get("MONITOR_SEND_ENABLED", ""))

#: OPTIONAL allowlist restricting which projects are monitored, as a list of
#: project ids. Empty/unset (the default) => every project with its per-project
#: "Monitoring enabled" toggle on is monitored; non-empty => restrict to these
#: ids (and still only those enabled). Comma-separated, parsed like
#: config.CORS_ORIGINS; non-numeric entries are skipped rather than crashing boot.
MONITOR_PILOT_PROJECT_IDS = [
    int(p.strip())
    for p in os.environ.get("MONITOR_PILOT_PROJECT_IDS", "").split(",")
    if p.strip().isdigit()
]

#: Internal recipient for Director emails and critical alerts. Empty until set.
MONITOR_DIRECTOR_EMAIL = os.environ.get("MONITOR_DIRECTOR_EMAIL", "").strip()

#: The SINGLE IANA timezone in which ALL report deadlines are evaluated (IST).
#: Per-project timezones are no longer honoured — this is the one source of truth.
#: Linux has a system zoneinfo database; the `tzdata` package supplies it elsewhere.
MONITOR_DEFAULT_TZ = os.environ.get("MONITOR_DEFAULT_TZ", "Asia/Kolkata").strip() or "Asia/Kolkata"

#: The Monitor worker may connect with its own, more narrowly-scoped Supabase
#: role. Falls back to the app's own DATABASE_URL when unset, so nothing has to
#: be configured for the two to share a connection string in development.
MONITOR_DATABASE_URL = (
    os.environ.get("MONITOR_DATABASE_URL", "").strip()
    or os.environ.get("DATABASE_URL", "").strip()
)
