# SEO Monitor — cPanel cron setup

The Monitor runs as **cron jobs**, not systemd units and **not** inside the
uvicorn web workers. Keeping it out of the web process is deliberate: the API's
PDF renderer is serialised on one thread per worker and the psycopg pool is
capped, so the Monitor's outbound HTTP checks must run in their own process (the
same reasoning as `scripts/poll_brevo_events.py`).

This matches the existing host layout (`/home/infyappseodashbo/rankboard`).

## Crontab lines

```cron
# SEO Monitor tick — every 15 minutes. One run per minute-slot is enforced in
# code (monitor_runs.run_key), so an overlapping fire is a clean no-op.
*/15 * * * * cd /home/infyappseodashbo/rankboard/server-python && .venv/bin/python -m scripts.monitor_tick --quiet >> ~/logs/monitor-tick.log 2>&1

# Independent watchdog — hourly, offset off the quarter-hour so it never races a
# tick. Alerts the Director if no successful run has happened recently.
17 * * * * cd /home/infyappseodashbo/rankboard/server-python && .venv/bin/python -m scripts.monitor_tick --watchdog --quiet >> ~/logs/monitor-watchdog.log 2>&1
```

Both exit non-zero on failure, so cron will email the account on a real error
while staying silent on a normal, quiet run.

## Environment

The Monitor reads the same `server-python/.env` the app does (via
`app/config.py`). Set these there (or in the cron environment):

| Variable | Rollout value | Purpose |
|---|---|---|
| `MONITOR_ENABLED` | `1` | Master switch. With it off, the tick script exits immediately. |
| `MONITOR_SEND_ENABLED` | `0` **(keep off for the first rollout)** | Second gate on outbound mail. Off = dry run: incidents and the outbox fill, but nothing is sent — you can inspect `monitor_outbox` to see exactly what *would* go to the Director. |
| `MONITOR_PILOT_PROJECT_IDS` | empty, or e.g. `12,15` | **Optional** comma-separated allowlist. Empty/unset = every project with `monitor_settings.enabled = 1` is checked. When set, it further restricts monitoring to just those ids (and still only those enabled). |
| `MONITOR_DIRECTOR_EMAIL` | the Director's address | The only recipient the Monitor ever mails. Unset → nothing is sent and the outbox stays pending. |
| `MONITOR_DATABASE_URL` | scoped Supabase role URL | Optional. The Monitor's own, more narrowly-scoped DB role; falls back to `DATABASE_URL` when unset. |
| `MONITOR_DEFAULT_TZ` | `Asia/Kolkata` (default) | Fallback timezone for report deadlines when a project has none set. |

## First rollout

1. Deploy the code (the `monitor_*` tables are created additively at boot).
2. Configure a pilot project: insert a `monitor_settings` row with
   `enabled = 1` and its `website_url` (and `monthly_blog_target` /
   `report_due_day` if you want those checks). Enabling it is enough for it to
   be monitored; to limit the first rollout to only that project, optionally add
   its id to `MONITOR_PILOT_PROJECT_IDS`.
3. Set `MONITOR_ENABLED=1` and **leave `MONITOR_SEND_ENABLED=0`.**
4. Add the two crontab lines above.
5. After a few ticks, inspect `monitor_runs`, `monitor_observations`,
   `monitor_incidents`, and `monitor_outbox` to confirm the Monitor sees what you
   expect and that the queued Director messages read correctly.
6. Only once that looks right, flip `MONITOR_SEND_ENABLED=1` to start delivery.
