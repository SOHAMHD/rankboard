"""Run one SEO Monitor tick (or the watchdog) from cron.

Mirrors scripts/poll_brevo_events.py: it uses db.get_connection() (an unpooled,
dedicated connection) and is meant to run as a cPanel cron job — NEVER inside the
uvicorn web workers, whose single PDF-render thread and capped pool must not
compete with the Monitor's outbound fetches.

Usage
-----
    cd server-python
    python -m scripts.monitor_tick                 # one tick
    python -m scripts.monitor_tick --dry-run       # force send OFF for this run
    python -m scripts.monitor_tick --watchdog      # heartbeat check instead
    python -m scripts.monitor_tick --quiet         # for cron

Sending is gated by MONITOR_SEND_ENABLED and only ever goes to the Director; this
script never changes that gate except that --dry-run forces it OFF.

Exits non-zero on an unhandled error or an 'error' run, so cron will surface it.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db  # noqa: E402
from app.monitor import config as mcfg  # noqa: E402
from app.monitor import runner, watchdog  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--dry-run", action="store_true",
                    help="Force MONITOR_SEND_ENABLED off for this run (inspect only).")
    ap.add_argument("--watchdog", action="store_true",
                    help="Run the heartbeat watchdog instead of a tick.")
    ap.add_argument("--max-age-minutes", type=int, default=60,
                    help="Watchdog staleness window (default 60).")
    ap.add_argument("--quiet", action="store_true",
                    help="Print only when something happened or broke. For cron.")
    args = ap.parse_args()

    if args.dry_run:
        # Belt-and-braces: outbox.flush reads this flag, so forcing it off here
        # guarantees no mail leaves regardless of the configured value.
        mcfg.MONITOR_SEND_ENABLED = False

    def say(message: str) -> None:
        if not args.quiet:
            print(message)

    if not mcfg.MONITOR_ENABLED:
        say("MONITOR_ENABLED is off — nothing to do.")
        return 0

    conn = db.get_connection()
    try:
        if args.watchdog:
            result = watchdog.check_heartbeat(conn, max_age_minutes=args.max_age_minutes)
        else:
            result = runner.run_tick(conn)
    except Exception as exc:  # noqa: BLE001 — a cron job must exit non-zero, not traceback-silently
        print(f"Monitor tick failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()

    status = result.get("status")
    # Under --quiet, speak up only when there is news.
    newsworthy = status not in ("ok", "skipped")
    if not args.quiet or newsworthy:
        print(f"monitor {'watchdog' if args.watchdog else 'tick'}: {result}")

    return 1 if status == "error" else 0


if __name__ == "__main__":
    raise SystemExit(main())
