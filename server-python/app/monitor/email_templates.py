"""Director email content and rendering for the internal SEO Monitor."""

from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from html import escape, unescape
from pathlib import Path
from string import Template

_HTML_TEMPLATE = Path(__file__).resolve().parents[1] / "assets" / "email" / "seo-monitor-email.html"
_INCIDENT_TITLES = {
    "website_down": "Website down",
    "blog_shortfall": "Blog shortfall",
    "report_late": "Report delivery late",
}
_LABELS = {
    "http_status": "Homepage",
    "tls": "SSL certificate",
    "ok": "Operational",
    "warn": "Warning",
    "fail": "Failed",
    "met": "Target met",
    "missed": "Missed",
    "short": "Below target",
    "not_configured": "Not configured",
    "unknown": "Unable to verify",
}


@dataclass(frozen=True)
class MonitorEmail:
    subject: str
    body: str
    html_body: str


@lru_cache(maxsize=1)
def _layout() -> Template:
    return Template(_HTML_TEMPLATE.read_text(encoding="utf-8"))


def _label(value) -> str:
    if value is None:
        return "No result"
    return _LABELS.get(value, str(value).replace("_", " ").capitalize())


def _month(period: str) -> str:
    try:
        return datetime.strptime(period, "%Y-%m").strftime("%B %Y")
    except (TypeError, ValueError):
        return period or "Unspecified month"


def _project_name(project) -> str:
    return project.get("project_name") or f"Project {project['project_id']}"


def _render(subject, title, subtitle, intro, sections) -> MonitorEmail:
    """Render the same labelled sections in HTML and plain text."""
    text = [title, subtitle, "", intro]
    content = [f'<p style="margin:0 0 16px;">{escape(intro)}</p>']
    for heading, fields in sections:
        text.extend(("", heading))
        content.append(
            '<h2 style="margin:20px 0 8px;padding-top:12px;border-top:1px solid #d9e8f3;'
            f'font-size:18px;line-height:1.3;">{escape(heading)}</h2>'
        )
        for label, value in fields:
            text.append(f"{label} — {value}")
            content.append(
                f'<p style="margin:0 0 4px;"><strong>{escape(label)}</strong> — {escape(str(value))}</p>'
            )
    text.extend(("", "SEO Monitor · Internal notification"))
    return MonitorEmail(
        " ".join(subject.splitlines()), "\n".join(text),
        _layout().substitute(title=escape(title), subtitle=escape(subtitle), content="\n".join(content)),
    )


def compose_daily(summary) -> MonitorEmail:
    date = summary.get("date", "")
    current = _month(date[:7])
    closed = _month(summary.get("period"))
    projects = summary.get("per_project") or []
    errors = summary.get("errors", 0)
    intro = f"Monitored projects — {summary.get('projects', len(projects))} · Projects with check errors — {errors}"
    sections = []
    for project in projects:
        if project.get("error"):
            sections.append((_project_name(project), [
                ("Checks", "Could not complete this run. See SEO Monitor for details."),
            ]))
            continue

        fields = [(_label(check), _label(status)) for check, status in project.get("website", [])]
        if not fields:
            fields.append(("Website", "No results"))
        if "blog_coverage" in project:
            fields.extend([
                (f"Blogs · {current}", _label(project.get("blog_status_current"))),
                (f"Blogs · {closed}", _label(project.get("blog_status"))),
                ("Blog discovery coverage", _label(project["blog_coverage"])),
            ])
            if project["blog_coverage"] != "unknown" and project.get("blog_discovered") is not None:
                fields.append(("Articles found in the scan", project["blog_discovered"]))
        if "report_status" in project or "report_status_current" in project:
            fields.extend([
                (f"Report delivery · {current}", _label(project.get("report_status_current"))),
                (f"Report delivery · {closed}", _label(project.get("report_status"))),
            ])
        incidents = project.get("incidents") or {}
        for key, label in (("opened", "New incidents"), ("resolved", "Resolved incidents")):
            kinds = incidents.get(key) or []
            if kinds:
                fields.append((label, ", ".join(_incident_title(kind) for kind in kinds)))
        sections.append((_project_name(project), fields))
    return _render(
        f"[Monitor] Daily summary — {date}", "Daily SEO Monitor summary", date, intro, sections,
    )


def _blog_fields(blogs):
    fields = [("Blog commitment", _label(blogs.get("status")))]
    for key, label in (("target", "Target"), ("verified", "Verified live"), ("team", "Logged by team")):
        if blogs.get(key) is not None:
            fields.append((label, blogs[key]))
    for key, label in (
        ("unverified_team", "Logged by team, unverified live"),
        ("missing_from_dashboard", "Published live, missing from dashboard"),
    ):
        fields.extend((label, url) for url in blogs.get(key) or [])
    return fields


def _report_fields(report):
    fields = [("Report delivery", _label(report.get("status")))]
    if report.get("due_at"):
        fields.append(("Report deadline", report["due_at"]))
    if report.get("reason"):
        fields.append(("Delivery detail", _label(report["reason"])))
    for key, label in (("missing", "Delivery unconfirmed"), ("failed", "Delivery failed")):
        if report.get(key):
            fields.append((label, ", ".join(report[key])))
    return fields


def _compliance_sections(projects):
    sections = []
    for project in projects:
        fields = []
        if project.get("blogs"):
            fields.extend(_blog_fields(project["blogs"]))
        if project.get("reports"):
            fields.extend(_report_fields(project["reports"]))
        for incident in project.get("incidents") or []:
            fields.append((
                "Open incident",
                f"{_incident_title(incident['kind'])} · {_label(incident['severity'])} · Opened {incident['opened_at']} UTC",
            ))
        sections.append((_project_name(project), fields or [("Compliance", "No results for this period")]))
    return sections


def compose_weekly(summary) -> MonitorEmail:
    week = summary.get("week")
    sections = _compliance_sections(summary.get("projects") or [])
    return _render(
        f"[Monitor] Weekly compliance — {week}", "Weekly SEO compliance", f"Week {week}",
        f"Month-to-date results for {_month(summary.get('period'))}." if sections else "No eligible projects.",
        sections,
    )


def compose_monthly(summary) -> MonitorEmail:
    month = summary.get("month")
    sections = _compliance_sections(summary.get("projects") or [])
    return _render(
        f"[Monitor] Monthly compliance — {month}", "Monthly SEO compliance", _month(month),
        "Blog commitments and report delivery for the closed month." if sections else "No eligible projects.",
        sections,
    )


def _incident_title(kind) -> str:
    return _INCIDENT_TITLES.get(kind, _label(kind))


def compose_alert(incident) -> MonitorEmail:
    kind = incident["kind"]
    title = _incident_title(kind)
    project = _project_name(incident)
    detail = incident.get("detail") or {}
    fields = [("Severity", _label(incident.get("severity"))), ("Opened", f"{incident['opened_at']} UTC")]
    if detail.get("period_key"):
        fields.append(("Reporting month", _month(detail["period_key"])))
    if kind == "website_down":
        evidence = detail.get("evidence") or {}
        for key, label in (("http_status", "HTTP response"), ("reason", "Check detail"), ("final_url", "Checked URL")):
            if evidence.get(key):
                fields.append((label, evidence[key]))
    elif kind == "blog_shortfall":
        result = detail.get("result") or {}
        fields.extend(_blog_fields({
            **result, "status": "missed", "verified": result.get("verified_count"), "team": result.get("team_count"),
        }))
    elif kind == "report_late":
        fields.extend(_report_fields({**(detail.get("result") or {}), "status": detail.get("status")}))
    return _render(
        f"[Monitor] {title}: {project}", title, project, "A new incident needs attention.",
        [("Incident details", fields)],
    )


def compose_recovery(incident) -> MonitorEmail:
    title = _incident_title(incident["kind"])
    project = _project_name(incident)
    return _render(
        f"[Monitor] Resolved — {title}: {project}", "SEO Monitor incident resolved", project,
        f"{title} has been marked resolved.",
        [("Resolution", [("Resolved", f"{incident['resolved_at']} UTC")])],
    )


def compose_watchdog(reason, now) -> MonitorEmail:
    return _render(
        "[Monitor] Watchdog alert", "SEO Monitor watchdog alert", "Scheduled monitoring",
        "The watchdog found a problem with scheduled monitoring.",
        [("Heartbeat check", [("Issue", reason), ("Checked", now.strftime("%Y-%m-%d %H:%M UTC"))])],
    )


def legacy_html(subject: str, body: str) -> str:
    """Give previously queued plain-text mail the Monitor layout."""
    title = subject.removeprefix("[Monitor] ")
    content = escape(unescape(body)).replace("\n", "<br>\n").replace("  ", "&nbsp; ")
    return _layout().substitute(title=escape(title), subtitle="Internal notification", content=content)
