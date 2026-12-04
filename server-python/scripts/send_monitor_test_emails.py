"""Send sample SEO Monitor emails to the configured Director.

From server-python, run: .venv/bin/python -m scripts.send_monitor_test_emails

Requires MONITOR_SEND_ENABLED=1 and MONITOR_DIRECTOR_EMAIL. Messages use sample
data and appear in the Monitor email log with [TEST] in the subject.
"""

import argparse
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone

from app.monitor import config, email_templates
from app.services import email_service


def sample_messages(now: datetime) -> list[email_templates.MonitorEmail]:
    date = now.date()
    month = date.strftime("%Y-%m")
    previous_month = (date.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    year, week, _ = date.isocalendar()
    checked_at = now.strftime("%Y-%m-%d %H:%M:%S")
    missed_deadline = (now - timedelta(days=1)).isoformat(timespec="minutes")
    project = "Example Retail"
    healthy_project = "Example Studio"

    daily = email_templates.compose_daily({
        "date": date.isoformat(),
        "period": previous_month,
        "per_project": [
            {
                "project_name": project,
                "website": [["http_status", "fail"], ["tls", "ok"]],
                "blog_coverage": "complete",
                "blog_discovered": 9,
                "blog_status": "missed",
                "blog_status_current": "short",
                "report_status": "late",
                "report_status_current": "pending",
                "incidents": {"opened": ["website_down", "blog_shortfall", "report_late"]},
            },
            {
                "project_name": healthy_project,
                "website": [["http_status", "ok"], ["tls", "ok"]],
                "blog_coverage": "complete",
                "blog_status_current": "met",
                "blog_status": "met",
                "report_status_current": "on_time",
                "report_status": "on_time",
            },
        ],
    })

    website_issue = {
        "kind": "website_down", "severity": "critical", "opened_at": checked_at,
    }
    blog_results = {
        "status": "short", "target": 4, "verified": 2, "team": 3,
        "unverified_team": ["https://example.com/blog/sample-post"],
    }
    report_results = {"status": "pending", "reason": "awaiting_delivery"}
    weekly = email_templates.compose_weekly({
        "week": f"{year}-W{week:02d}", "period": month,
        "projects": [{
            "project_name": project, "blogs": blog_results, "reports": report_results,
            "incidents": [website_issue],
        }],
    })
    monthly = email_templates.compose_monthly({
        "month": previous_month,
        "projects": [{
            "project_name": project,
            "blogs": {**blog_results, "status": "missed"},
            "reports": {"status": "late", "due_at": missed_deadline},
        }],
    })

    return [
        daily,
        weekly,
        monthly,
        email_templates.compose_alert({
            **website_issue, "project_name": project,
            "detail": {"evidence": {"http_status": 503, "final_url": "https://example.com/"}},
        }),
        email_templates.compose_alert({
            "kind": "blog_shortfall", "project_name": project, "severity": "warn",
            "opened_at": checked_at,
            "detail": {"period_key": previous_month, "result": {
                **blog_results, "verified_count": blog_results["verified"], "team_count": blog_results["team"],
            }},
        }),
        email_templates.compose_alert({
            "kind": "report_late", "project_name": project, "severity": "warn",
            "opened_at": checked_at,
            "detail": {"period_key": previous_month, "status": "late",
                       "result": {"due_at": missed_deadline}},
        }),
        email_templates.compose_recovery({
            "kind": "website_down", "project_name": project, "resolved_at": checked_at,
        }),
        email_templates.compose_watchdog("Sample heartbeat check found no recent successful run.", now),
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.parse_args()
    director = config.MONITOR_DIRECTOR_EMAIL
    if not config.MONITOR_SEND_ENABLED:
        print("Set MONITOR_SEND_ENABLED=1 to send Monitor test emails.", file=sys.stderr)
        return 1
    if not email_service._valid_email(director):
        print("Set MONITOR_DIRECTOR_EMAIL to the Director's email address.", file=sys.stderr)
        return 1
    if not (email_service.SMTP_HOST or email_service.BREVO_API_KEY):
        print("Configure SMTP or Brevo before sending test emails.", file=sys.stderr)
        return 1

    from app.db import get_connection

    messages = sample_messages(datetime.now(timezone.utc))
    accepted = 0
    with closing(get_connection()) as conn:
        for message in messages:
            subject = f"[TEST] {message.subject}"
            try:
                result = email_service._deliver(
                    conn, email=director, subject=subject, body=message.body,
                    html=message.html_body, category="monitor",
                )
            except Exception as exc:
                print(f"Failed · {subject} · {exc}", file=sys.stderr)
                continue
            if result["delivery"] == "sent":
                accepted += 1
                print(f"Accepted · {subject} · Email log #{result['id']}")
            else:
                reason = result.get("error") or result["delivery"]
                print(f"Failed · {subject} · {reason}", file=sys.stderr)

    print(f"Mail provider accepted {accepted} of {len(messages)} test emails.")
    return 0 if accepted == len(messages) else 1


if __name__ == "__main__":
    raise SystemExit(main())
