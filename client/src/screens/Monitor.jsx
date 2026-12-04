import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  ChevronLeft,
  Globe,
  LoaderCircle,
  Play,
  Plus,
  RefreshCw,
  Search,
  Settings,
  ShieldAlert,
  Trash2,
  X,
} from "lucide-react";
import { api } from "../api";
import { useToast } from "../toast.jsx";
import {
  TopBar,
  Modal,
  ConfirmModal,
  ErrorNote,
  Toggle,
  INPUT_CLS,
  BTN_PRIMARY,
  BTN_GHOST,
  isAdmin,
} from "../ui";

// ── status → colour ────────────────────────────────────────────────────────
const GREEN = "bg-emerald-100 text-emerald-700";
const AMBER = "bg-amber-100 text-amber-700";
const RED = "bg-red-100 text-red-700";
const GRAY = "bg-stone-200 text-stone-600";

function statusTone(status) {
  const s = String(status || "").toLowerCase();
  if (["ok", "met", "on_time", "complete", "delivered", "resolved", "active"].includes(s)) return GREEN;
  if (["warn", "short", "pending"].includes(s)) return AMBER;
  if (["fail", "failed", "missed", "late", "critical", "bounced"].includes(s)) return RED;
  return GRAY; // unknown, not_configured, excluded, null, …
}

function prettify(s) {
  return String(s || "").replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase());
}

function StatusPill({ status, label }) {
  if (status == null || status === "") {
    return <span className={`inline-flex items-center text-xs font-medium px-2 py-0.5 rounded-full ${GRAY}`}>—</span>;
  }
  return (
    <span className={`inline-flex items-center text-xs font-medium px-2 py-0.5 rounded-full whitespace-nowrap ${statusTone(status)}`}>
      {label || prettify(status)}
    </span>
  );
}

function StatCard({ icon: Icon, label, value, sub, tone = "stone" }) {
  const tones = { stone: "text-stone-400", emerald: "text-emerald-500", red: "text-red-500", sky: "text-sky-500" };
  return (
    <div className="bg-white rounded-xl border border-stone-200 px-4 py-3.5">
      <div className="flex items-center gap-1.5 text-xs font-medium text-stone-400 uppercase tracking-wider">
        <Icon size={13} className={tones[tone]} />
        {label}
      </div>
      <p className="text-2xl font-bold text-stone-900 mt-1.5 font-display tabular-nums">{value}</p>
      <p className="text-xs text-stone-400 mt-0.5 min-h-[1rem]">{sub}</p>
    </div>
  );
}

const asDate = (s) => (s ? new Date(`${String(s).replace(" ", "T")}Z`) : null);

// ── month filter helpers (period key = 'YYYY-MM') ───────────────────────────
function currentPeriod() {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
}

function lastTwelveMonths() {
  const out = [];
  const d = new Date();
  d.setDate(1);
  for (let i = 0; i < 12; i++) {
    out.push(`${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`);
    d.setMonth(d.getMonth() - 1);
  }
  return out;
}

// Dedupe + sort desc; always keep the current month selectable.
function mergeMonths(...lists) {
  const set = new Set([currentPeriod()]);
  for (const list of lists) for (const m of list || []) if (m) set.add(m);
  return [...set].sort().reverse();
}

function monthLabel(period) {
  const [y, m] = String(period || "").split("-").map(Number);
  if (!y || !m) return period || "—";
  return new Date(y, m - 1, 1).toLocaleString(undefined, { month: "long", year: "numeric" });
}

function formatWhen(s) {
  const d = asDate(s);
  if (!d || Number.isNaN(d.getTime())) return "—";
  return d.toLocaleString(undefined, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}

// "01:29 PM / Dec 3" — time over date, always in IST (Asia/Kolkata).
function formatWhenIST(s) {
  const d = asDate(s);
  if (!d || Number.isNaN(d.getTime())) return null;
  const time = d.toLocaleTimeString("en-US", { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hour12: true });
  const day = d.toLocaleDateString("en-US", { timeZone: "Asia/Kolkata", month: "short", day: "numeric" });
  return { time, day };
}

// ── overview status → plain-English table cell {label, tone, icon} ───────────
// tone drives the text colour; icon is optional. "none" = the em-dash placeholder.
const DASH = { label: "—", tone: "none" };
const CELL_TONE = {
  green: "text-emerald-700",
  amber: "text-amber-700",
  red: "text-red-700",
  grey: "text-stone-400",
  none: "text-stone-300",
};

function websiteCell(status) {
  switch (status) {
    case "ok": return { label: "Operational", tone: "green", icon: CheckCircle2 };
    case "warn": return { label: "Warning", tone: "amber", icon: AlertTriangle };
    case "fail": return { label: "Down", tone: "red", icon: AlertTriangle };
    default: return DASH;
  }
}

function blogCell(status, coverage) {
  if (coverage === "unknown" || status === "unknown") return { label: "Unable to verify", tone: "grey" };
  switch (status) {
    case "met":
    case "on_target": return { label: "On target", tone: "green", icon: CheckCircle2 };
    case "short": return { label: "Below target", tone: "amber", icon: AlertTriangle };
    case "missed": return { label: "Missed", tone: "red", icon: AlertTriangle };
    default: return DASH; // not_configured / null
  }
}

function reportCell(status) {
  switch (status) {
    case "on_time": return { label: "On time", tone: "green", icon: CheckCircle2 };
    case "pending": return { label: "Pending", tone: "amber" };
    case "late":
    case "missed": return { label: "Late", tone: "red", icon: AlertTriangle };
    default: return { label: "Not configured", tone: "grey" }; // not_configured / null
  }
}

function StatusCell({ cell }) {
  const Icon = cell.icon;
  return (
    <span className={`inline-flex items-center gap-1.5 whitespace-nowrap ${CELL_TONE[cell.tone] || "text-stone-500"}`}>
      {Icon && <Icon size={14} className="shrink-0" />}
      {cell.label}
    </span>
  );
}

// A project is "fully healthy" unless the site is warn/fail, an incident is open,
// the report is late/missed, or a blog commitment was missed.
function needsAttention(p) {
  return (
    p.website_status === "warn" || p.website_status === "fail" ||
    (p.open_incidents || 0) > 0 ||
    p.report_status === "late" || p.report_status === "missed" ||
    p.blog_status === "missed"
  );
}

// A report's due date as "5 Dec 2026"; falls back to the due month's label.
function formatDueDate(dueAt, dueMonth) {
  const d = asDate(dueAt);
  if (d && !Number.isNaN(d.getTime()))
    return d.toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
  return monthLabel(dueMonth);
}

function looksLikeUrl(v) {
  const s = String(v || "").trim();
  if (!s || /\s/.test(s)) return false;
  try {
    const u = new URL(s.includes("://") ? s : `https://${s}`);
    return (u.protocol === "http:" || u.protocol === "https:") && u.hostname.includes(".");
  } catch {
    return false;
  }
}

// ── "turned off" / shared panels ────────────────────────────────────────────
function Centered({ children }) {
  return <div className="bg-white rounded-xl border border-stone-200 py-16 px-6 text-center mt-4">{children}</div>;
}

// Monthly blog commitment banner: how many to post, how many posted, how many left.
function BlogSummaryBanner({ summary, inline }) {
  if (!summary) return null;
  const { target, published, remaining } = summary;
  if (target == null) {
    return inline
      ? <p className="text-sm text-stone-500">No monthly blog target set.</p>
      : <div className="rounded-lg border border-stone-200 bg-stone-50 px-4 py-2.5 text-sm text-stone-500">No monthly blog target set.</div>;
  }
  const met = published >= target;
  const text = met
    ? `Target met: ${published} of ${target} blogs posted this month.`
    : `Target: ${target} blogs this month · ${published} published · ${remaining} to go`;
  if (inline) {
    return <p className={`text-sm font-medium ${met ? "text-emerald-700" : "text-amber-700"}`}>{text}</p>;
  }
  return (
    <div className={`rounded-lg border px-4 py-2.5 text-sm ${met
      ? "border-emerald-200 bg-emerald-50 text-emerald-800"
      : "border-amber-200 bg-amber-50 text-amber-800"}`}>
      {text}
    </div>
  );
}

// ── settings form (Super Admin) ─────────────────────────────────────────────
function SettingsForm({ projectId, settings, onSaved }) {
  const toast = useToast();
  const [form, setForm] = useState(null);
  const [errors, setErrors] = useState({});
  const [saveError, setSaveError] = useState(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setForm({
      enabled: !!settings.enabled,
      website_enabled: settings.website_enabled !== false,
      blog_enabled: !!settings.blog_enabled,
      report_enabled: !!settings.report_enabled,
      website_url: settings.website_url || "",
      wp_api_base: settings.wp_api_base || "",
      blog_method: settings.blog_method || "wordpress",
      feed_url: settings.feed_url || "",
      monthly_blog_target: settings.monthly_blog_target == null ? "" : String(settings.monthly_blog_target),
      report_due_day: settings.report_due_day == null ? "5" : String(settings.report_due_day),
      report_due_time: settings.report_due_time || "18:00",
      request_timeout_s: settings.request_timeout_s == null ? "20" : String(settings.request_timeout_s),
    });
    setErrors({});
    setSaveError(null);
  }, [settings]);

  if (!form) return null;
  const set = (k, v) => setForm((f) => ({ ...f, [k]: v }));

  function validate() {
    const e = {};
    if (form.website_url.trim() && !looksLikeUrl(form.website_url)) e.website_url = "Enter a valid http(s) URL.";
    if (form.wp_api_base.trim() && !looksLikeUrl(form.wp_api_base)) e.wp_api_base = "Enter a valid http(s) URL.";
    if (form.feed_url.trim() && !looksLikeUrl(form.feed_url)) e.feed_url = "Enter a valid http(s) URL.";
    if (form.monthly_blog_target !== "") {
      const n = Number(form.monthly_blog_target);
      if (!Number.isInteger(n) || n < 0) e.monthly_blog_target = "A whole number of 0 or more.";
    }
    const day = Number(form.report_due_day);
    if (!Number.isInteger(day) || day < 1 || day > 31) e.report_due_day = "A day between 1 and 31.";
    if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(form.report_due_time)) e.report_due_time = "Use HH:MM (24-hour).";
    const timeout = Number(form.request_timeout_s);
    if (!Number.isInteger(timeout) || timeout < 1 || timeout > 60) e.request_timeout_s = "Seconds between 1 and 60.";
    return e;
  }

  async function save() {
    const e = validate();
    setErrors(e);
    setSaveError(null);
    if (Object.keys(e).length) return;
    setSaving(true);
    try {
      await api(`/monitor/projects/${projectId}/settings`, {
        method: "PATCH",
        body: {
          enabled: form.enabled,
          website_enabled: form.website_enabled,
          blog_enabled: form.blog_enabled,
          report_enabled: form.report_enabled,
          website_url: form.website_url.trim() || null,
          wp_api_base: form.wp_api_base.trim() || null,
          blog_method: form.blog_method,
          feed_url: form.feed_url.trim() || null,
          monthly_blog_target: form.monthly_blog_target === "" ? null : Number(form.monthly_blog_target),
          report_due_day: Number(form.report_due_day),
          report_due_time: form.report_due_time,
          request_timeout_s: Number(form.request_timeout_s),
        },
      });
      toast.success("Monitor settings saved.", { title: "Saved" });
      onSaved?.();
    } catch (err) {
      // api() can't surface the server's per-field 422 shape, so client-side
      // validation above owns inline field errors; this covers anything else.
      setSaveError(
        err.status === 422 ? "The server rejected one or more values." : err.message
      );
    } finally {
      setSaving(false);
    }
  }

  const FieldErr = ({ name }) => (errors[name] ? <p className="text-xs text-red-600 mt-1">{errors[name]}</p> : null);
  const Lbl = ({ children }) => (
    <label className="block text-xs font-semibold uppercase tracking-wider text-stone-400 mb-1.5">{children}</label>
  );

  return (
    <div className="space-y-5">
      <div className="bg-white rounded-xl border border-stone-200 divide-y divide-stone-100">
        {[
          ["enabled", "Monitoring enabled", "Master switch for this project."],
          ["website_enabled", "Website health", "Homepage status, latency and TLS."],
          ["blog_enabled", "Blog discovery", "WordPress posts vs. the monthly target."],
          ["report_enabled", "Report delivery", "Monthly report sent before the deadline."],
        ].map(([k, title, desc]) => (
          <div key={k} className="px-4 py-3 flex items-center justify-between gap-4">
            <div className="min-w-0">
              <p className="text-sm font-medium text-stone-800">{title}</p>
              <p className="text-xs text-stone-400">{desc}</p>
            </div>
            <Toggle on={form[k]} onClick={() => set(k, !form[k])} />
          </div>
        ))}
      </div>

      <div className="grid sm:grid-cols-2 gap-4">
        <div>
          <Lbl>Website URL</Lbl>
          <input className={INPUT_CLS} value={form.website_url} onChange={(e) => set("website_url", e.target.value)} placeholder="example.com" />
          <FieldErr name="website_url" />
        </div>
        <div>
          <Lbl>Blog platform</Lbl>
          <select className={INPUT_CLS} value={form.blog_method} onChange={(e) => set("blog_method", e.target.value)}>
            <option value="auto">Auto (WordPress, else feed)</option>
            <option value="wordpress">WordPress</option>
            <option value="rss">RSS or Atom feed</option>
          </select>
        </div>
        {form.blog_method !== "rss" && (
          <div>
            <Lbl>WordPress API base</Lbl>
            <input className={INPUT_CLS} value={form.wp_api_base} onChange={(e) => set("wp_api_base", e.target.value)} placeholder="blog.example.com" />
            <FieldErr name="wp_api_base" />
          </div>
        )}
        {form.blog_method !== "wordpress" && (
          <div>
            <Lbl>Blog feed URL</Lbl>
            <input className={INPUT_CLS} value={form.feed_url} onChange={(e) => set("feed_url", e.target.value)} placeholder="https://site.com/blog?format=rss" />
            <FieldErr name="feed_url" />
          </div>
        )}
        <p className="sm:col-span-2 -mt-1 text-xs text-stone-400">
          Squarespace/Wix/custom sites: choose RSS and paste the feed URL (often &lt;blog-url&gt;?format=rss).
        </p>
        <div>
          <Lbl>Monthly blog target</Lbl>
          <input className={INPUT_CLS} inputMode="numeric" value={form.monthly_blog_target} onChange={(e) => set("monthly_blog_target", e.target.value)} placeholder="e.g. 4 (blank = none)" />
          <FieldErr name="monthly_blog_target" />
        </div>
        <div>
          <Lbl>Report due day</Lbl>
          <input className={INPUT_CLS} inputMode="numeric" value={form.report_due_day} onChange={(e) => set("report_due_day", e.target.value)} placeholder="5" />
          <FieldErr name="report_due_day" />
        </div>
        <div>
          <Lbl>Report due time</Lbl>
          <input className={INPUT_CLS} value={form.report_due_time} onChange={(e) => set("report_due_time", e.target.value)} placeholder="18:00" />
          <FieldErr name="report_due_time" />
        </div>
        <div>
          <Lbl>Request timeout (seconds)</Lbl>
          <input className={INPUT_CLS} inputMode="numeric" value={form.request_timeout_s} onChange={(e) => set("request_timeout_s", e.target.value)} placeholder="20" />
          <FieldErr name="request_timeout_s" />
          <p className="text-xs text-stone-400 mt-1">Raise for known-slow sites (1–60). A slow but reachable site is flagged “slow”, not “down”.</p>
        </div>
        <div>
          <Lbl>Report timezone</Lbl>
          <p className="text-sm text-stone-500 py-2">Deadlines are evaluated in IST (Asia/Kolkata).</p>
        </div>
      </div>

      <ErrorNote>{saveError}</ErrorNote>

      <div className="flex justify-end">
        <button onClick={save} disabled={saving} className={`${BTN_PRIMARY} px-4 py-2`}>
          {saving ? <LoaderCircle size={15} className="animate-spin" /> : "Save settings"}
        </button>
      </div>
      <p className="text-xs text-stone-400">
        A project appears on the Overview once <strong>Monitoring is enabled</strong> for it. The
        optional <code className="mx-1 px-1 rounded bg-stone-100">MONITOR_PILOT_PROJECT_IDS</code>
        server allowlist, when set, further restricts monitoring to just those ids.
      </p>
    </div>
  );
}

// ── project detail drawer ────────────────────────────────────────────────────
function DrawerField({ label, children }) {
  return (
    <div className="px-4 py-2.5 flex gap-4 text-sm">
      <span className="w-32 shrink-0 text-stone-400">{label}</span>
      <span className="text-stone-800 min-w-0 break-words">{children}</span>
    </div>
  );
}

function ProjectDrawer({ projectId, projectName, month, user, onClose, onChanged }) {
  const toast = useToast();
  const isSuper = isAdmin(user);
  const [detail, setDetail] = useState(null);
  const [error, setError] = useState(null);
  const [tab, setTab] = useState("status");
  const [rechecking, setRechecking] = useState(false);
  const panelRef = useRef(null);

  const load = useCallback(async () => {
    setError(null);
    try {
      const d = await api(`/monitor/projects/${projectId}?month=${month}`);
      setDetail(d);
    } catch (err) {
      setError(err.status === 404 ? "SEO Monitor is turned off, or this project no longer exists." : err.message);
    }
  }, [projectId, month]);

  useEffect(() => {
    setDetail(null);
    load();
  }, [load]);

  useEffect(() => {
    const prev = document.activeElement;
    panelRef.current?.focus();
    const onKey = (e) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      if (prev instanceof HTMLElement) prev.focus();
    };
  }, [onClose]);

  async function recheck() {
    setRechecking(true);
    try {
      const r = await api(`/monitor/projects/${projectId}/recheck`, { method: "POST" });
      toast.info(r.status === "already_running" ? "A recheck is already running for this slot." : "Recheck started.");
      // The tick writes rows as it goes; give it a moment, then refetch.
      setTimeout(() => { load(); onChanged?.(); setRechecking(false); }, 1500);
    } catch (err) {
      toast.error(err.message, { title: "Recheck failed" });
      setRechecking(false);
    }
  }

  const tabs = [
    ["status", "Status"],
    ["observations", "Observations"],
    ["articles", "Blogs"],
    ["incidents", "Incidents"],
    ...(isSuper ? [["settings", "Settings"]] : []),
  ];

  const s = detail?.settings;

  return (
    <div className="fixed inset-0 z-50 flex justify-end">
      <div className="absolute inset-0" style={{ backgroundColor: "rgba(15, 23, 42, 0.35)" }} onClick={onClose} />
      <aside
        ref={panelRef}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        className="relative w-full max-w-2xl bg-stone-50 h-full max-h-screen overflow-y-auto shadow-2xl focus:outline-none"
      >
        <header className="sticky top-0 bg-white/95 backdrop-blur border-b border-stone-200 px-6 py-4 flex items-start justify-between gap-4 z-10">
          <div className="min-w-0">
            <p className="text-xs text-stone-400 uppercase tracking-wider font-medium">Project</p>
            <h2 className="text-base font-bold text-stone-900 font-display truncate">{projectName || `Project ${projectId}`}</h2>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            {isSuper && (
              <button onClick={recheck} disabled={rechecking} className={`${BTN_GHOST} px-3 py-1.5 text-xs`}>
                {rechecking ? <LoaderCircle size={13} className="animate-spin" /> : <Play size={13} />} Recheck now
              </button>
            )}
            <button onClick={onClose} aria-label="Close" className="p-1.5 rounded-md text-stone-400 hover:text-stone-700 hover:bg-stone-100 transition-colors">
              <X size={18} />
            </button>
          </div>
        </header>

        {!detail && !error && (
          <div className="py-24 flex justify-center"><LoaderCircle size={20} className="text-orange-600 animate-spin" /></div>
        )}
        {error && <div className="px-6 py-16 text-center"><p className="text-sm text-red-600">{error}</p></div>}

        {detail && (
          <div className="px-6 py-5 space-y-5">
            <div className="flex gap-1 flex-wrap">
              {tabs.map(([t, label]) => (
                <button
                  key={t}
                  onClick={() => setTab(t)}
                  className={`text-sm font-medium px-3 py-1.5 rounded-lg transition-colors ${
                    tab === t ? "bg-stone-900 text-white" : "text-stone-500 hover:text-stone-800 hover:bg-stone-200"
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>

            {tab !== "settings" && (
              <p className="text-xs text-stone-400">
                Showing <span className="font-medium text-stone-600">{monthLabel(detail.month || month)}</span>
              </p>
            )}

            {tab === "status" && (
              <div className="bg-white rounded-xl border border-stone-200 divide-y divide-stone-100">
                {detail.blog_summary && (
                  <div className="px-4 py-3">
                    <BlogSummaryBanner summary={detail.blog_summary} inline />
                  </div>
                )}
                {detail.period_results.length === 0 ? (
                  <div className="px-4 py-8 text-center text-sm text-stone-400">
                    No compliance verdict yet — this month is still in progress.
                  </div>
                ) : (
                  detail.period_results.map((r, i) => (
                    <div key={i} className="px-4 py-3">
                      <div className="flex items-center justify-between gap-2">
                        {r.dimension === "reports" ? (
                          <span className="text-sm font-semibold text-stone-800">
                            Report · due {formatDueDate(r.detail?.due_at, r.due_month)}
                          </span>
                        ) : (
                          <span className="text-sm font-semibold text-stone-800 capitalize">{r.dimension} · {r.period_key}</span>
                        )}
                        <StatusPill status={r.status} />
                      </div>
                      {r.dimension === "reports" && (
                        <p className="text-xs text-stone-400 mt-0.5">covers {monthLabel(r.reporting_month)}</p>
                      )}
                      <p className="text-xs text-stone-500 mt-1">
                        expected {r.expected ?? "—"} · actual {r.actual ?? "—"}
                      </p>
                      {r.detail && Object.keys(r.detail).length > 0 && (
                        <pre className="text-xs text-stone-500 bg-stone-50 rounded-lg p-2 mt-2 overflow-x-auto">{JSON.stringify(r.detail, null, 2)}</pre>
                      )}
                    </div>
                  ))
                )}
              </div>
            )}

            {tab === "observations" && (
              detail.observations.length === 0 ? (
                <Centered><p className="text-sm text-stone-500">No observations recorded yet.</p></Centered>
              ) : (
                <div className="bg-white rounded-xl border border-stone-200 divide-y divide-stone-100">
                  {detail.observations.map((o, i) => (
                    <div key={i} className="px-4 py-3">
                      <div className="flex items-center justify-between gap-2">
                        <span className="text-sm font-medium text-stone-800 capitalize">{prettify(o.check_type)}</span>
                        <StatusPill status={o.status} />
                      </div>
                      <p className="text-xs text-stone-400 mt-0.5">{formatWhen(o.observed_at)}</p>
                      {o.evidence && Object.keys(o.evidence).length > 0 && (
                        <p className="text-xs text-stone-500 mt-1 break-words">
                          {[
                            o.evidence.http_status != null && `HTTP ${o.evidence.http_status}`,
                            o.evidence.latency_ms != null && `${o.evidence.latency_ms} ms`,
                            o.evidence.tls_expires_at && `TLS to ${o.evidence.tls_expires_at}`,
                            o.evidence.reason,
                          ].filter(Boolean).join(" · ")}
                        </p>
                      )}
                    </div>
                  ))}
                </div>
              )
            )}

            {tab === "articles" && (
              <div className="space-y-3">
                <BlogSummaryBanner summary={detail.blog_summary} />
                {detail.articles.length === 0 ? (
                  detail.blog_summary && detail.blog_summary.target != null ? (
                    <p className="text-sm text-stone-400 px-1">Nothing published yet this month.</p>
                  ) : (
                    <Centered><p className="text-sm text-stone-500">No articles discovered for {monthLabel(detail.month || month)}.</p></Centered>
                  )
                ) : (
                  <div className="bg-white rounded-xl border border-stone-200 divide-y divide-stone-100">
                    {detail.articles.map((a, i) => (
                      <div key={i} className="px-4 py-3">
                        <p className="text-sm font-medium text-stone-800 break-words">{a.title || a.url}</p>
                        <a href={a.url} target="_blank" rel="noreferrer" className="text-xs text-blue-600 hover:underline break-all">{a.url}</a>
                        <p className="text-xs text-stone-400 mt-0.5">{formatWhen(a.published_at)}</p>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}

            {tab === "incidents" && (
              detail.incidents.length === 0 ? (
                <Centered><p className="text-sm text-stone-500">No incidents for this project.</p></Centered>
              ) : (
                <div className="bg-white rounded-xl border border-stone-200 divide-y divide-stone-100">
                  {detail.incidents.map((inc) => (
                    <div key={inc.id} className="px-4 py-3">
                      <div className="flex items-center justify-between gap-2">
                        <span className="text-sm font-medium text-stone-800">{prettify(inc.kind)}</span>
                        <span className="flex items-center gap-1.5">
                          <StatusPill status={inc.severity} label={prettify(inc.severity)} />
                          <StatusPill status={inc.status === "open" ? "warn" : "resolved"} label={inc.status === "open" ? "Open" : "Resolved"} />
                        </span>
                      </div>
                      <p className="text-xs text-stone-400 mt-0.5">
                        opened {formatWhen(inc.opened_at)}{inc.resolved_at ? ` · resolved ${formatWhen(inc.resolved_at)}` : ""}
                      </p>
                    </div>
                  ))}
                </div>
              )
            )}

            {tab === "settings" && isSuper && s && (
              <SettingsForm projectId={projectId} settings={s} onSaved={() => { load(); onChanged?.(); }} />
            )}
          </div>
        )}
      </aside>
    </div>
  );
}

// ── project picker (Super Admin) ─────────────────────────────────────────────
function ProjectPicker({ onClose, onPick, configuredIds }) {
  const [projects, setProjects] = useState(null);
  const [error, setError] = useState(null);

  useEffect(() => {
    api("/projects").then((d) => setProjects(d.projects || [])).catch((err) => setError(err.message));
  }, []);

  const configured = configuredIds || new Set();
  // Not-yet-configured projects first, already-configured ones (tagged) at the
  // bottom — so the list reads as "what can I add" rather than a flat dump.
  const ordered = (projects || []).slice().sort((a, b) => {
    const ac = configured.has(a.id) ? 1 : 0;
    const bc = configured.has(b.id) ? 1 : 0;
    return ac - bc || String(a.name).localeCompare(String(b.name));
  });
  const newCount = ordered.filter((p) => !configured.has(p.id)).length;

  return (
    <Modal title="Configure a project" onClose={onClose} wide>
      <p className="text-sm text-stone-500 -mt-0.5 mb-4">
        Pick a project to open its Monitor settings. Projects already added to the Monitor are marked “Configured”; pick one to edit it.
      </p>
      <ErrorNote>{error}</ErrorNote>
      {!projects && !error && <div className="py-8 flex justify-center"><LoaderCircle size={18} className="text-orange-600 animate-spin" /></div>}
      {projects && (
        <div className="max-h-72 overflow-y-auto divide-y divide-stone-100 border border-stone-200 rounded-lg">
          {ordered.map((p) => {
            const isConfigured = configured.has(p.id);
            return (
              <button
                key={p.id}
                onClick={() => onPick(p)}
                className="w-full text-left px-3 py-2.5 hover:bg-stone-50 transition-colors flex items-center justify-between gap-3"
              >
                <span className={`text-sm ${isConfigured ? "text-stone-400" : "text-stone-800"}`}>{p.name}</span>
                {isConfigured
                  ? <span className="text-[11px] font-medium px-2 py-0.5 rounded-full bg-stone-100 text-stone-500 whitespace-nowrap">Configured</span>
                  : <Settings size={14} className="text-stone-400 flex-none" />}
              </button>
            );
          })}
          {projects.length === 0 && <p className="px-3 py-6 text-sm text-stone-400 text-center">No projects yet.</p>}
          {projects.length > 0 && newCount === 0 && (
            <p className="px-3 py-3 text-xs text-stone-400 text-center">All projects are already configured.</p>
          )}
        </div>
      )}
    </Modal>
  );
}

// ── main view ────────────────────────────────────────────────────────────────
export function MonitorView({ user, onBack, onLogout }) {
  const toast = useToast();
  const isSuper = isAdmin(user);
  const [summary, setSummary] = useState(null);
  const summaryRequest = useRef(0);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState(null);
  const [disabledOff, setDisabledOff] = useState(false);
  const [tab, setTab] = useState("overview");
  const [open, setOpen] = useState(null); // {id, name}
  const [picking, setPicking] = useState(false);
  const [removeProject, setRemoveProject] = useState(null);
  const [removing, setRemoving] = useState(false);
  const [removeError, setRemoveError] = useState(null);
  const [month, setMonth] = useState(currentPeriod);      // persists across project navigation
  const [months, setMonths] = useState(lastTwelveMonths); // fallback list; /months merged in

  const [incidents, setIncidents] = useState(null);
  const [incFilter, setIncFilter] = useState("open");
  const [runs, setRuns] = useState(null);

  const [ovFilter, setOvFilter] = useState("all"); // 'all' | 'attention'
  const [search, setSearch] = useState("");

  const loadSummary = useCallback(async () => {
    const request = ++summaryRequest.current;
    setRefreshing(true);
    try {
      const d = await api(`/monitor/summary?month=${month}`);
      if (request !== summaryRequest.current) return;
      setSummary(d);
      setDisabledOff(false);
      setError(null);
    } catch (err) {
      if (request !== summaryRequest.current) return;
      if (err.status === 404) setDisabledOff(true);
      else setError(err.message);
    } finally {
      if (request === summaryRequest.current) {
        setLoading(false);
        setRefreshing(false);
      }
    }
  }, [month]);

  useEffect(() => { loadSummary(); }, [loadSummary]);

  // Auto-refresh so the dashboard reflects the latest cron tick without a manual
  // reload. The tick runs every 15 min; polling every 60s surfaces new data
  // within a minute. Skips when the browser tab is hidden to avoid idle calls.
  useEffect(() => {
    const id = setInterval(() => {
      if (document.visibilityState === "visible") loadSummary();
    }, 60000);
    return () => clearInterval(id);
  }, [loadSummary]);

  // Offer only months that actually have data, falling back to the last 12.
  useEffect(() => {
    api("/monitor/months")
      .then((d) => setMonths((prev) => mergeMonths(prev, d?.months)))
      .catch(() => {}); // keep the client-side fallback list on any failure
  }, []);

  useEffect(() => {
    if (tab !== "incidents") return;
    setIncidents(null);
    const q = incFilter === "open" ? "?status=open" : "";
    api(`/monitor/incidents${q}`).then((d) => setIncidents(d.incidents || [])).catch((err) => setError(err.message));
  }, [tab, incFilter]);

  useEffect(() => {
    if (tab !== "runs") return;
    setRuns(null);
    api("/monitor/runs").then((d) => setRuns(d.runs || [])).catch((err) => setError(err.message));
  }, [tab]);

  async function confirmRemoval() {
    const { project_id, name } = removeProject;
    setRemoving(true);
    setRemoveError(null);
    try {
      await api(`/monitor/projects/${project_id}/settings`, {
        method: "PATCH",
        body: { enabled: false },
      });
      setSummary((current) => current && {
        ...current,
        projects: current.projects.filter((p) => p.project_id !== project_id),
      });
      setRemoveProject(null);
      toast.success(`“${name}” was removed from SEO Monitor.`);
      loadSummary();
    } catch (err) {
      setRemoveError(err.message);
    } finally {
      setRemoving(false);
    }
  }

  const activeProjects = useMemo(
    () => (summary?.projects || []).filter((p) => p.state === "active"),
    [summary]
  );
  const healthyWebsites = useMemo(
    () => activeProjects.filter((p) => p.website_status === "ok").length,
    [activeProjects]
  );
  const attentionProjects = useMemo(() => activeProjects.filter(needsAttention), [activeProjects]);

  // Rows for the overview table: apply the All / Needs-attention tab, then the search.
  const overviewRows = useMemo(() => {
    const base = ovFilter === "attention" ? attentionProjects : activeProjects;
    const q = search.trim().toLowerCase();
    return q ? base.filter((p) => String(p.name || "").toLowerCase().includes(q)) : base;
  }, [ovFilter, attentionProjects, activeProjects, search]);

  return (
    <div className="min-h-screen bg-stone-100">
      <TopBar user={user} onLogout={onLogout} onHome={onBack} />

      <main className="max-w-6xl mx-auto px-4 sm:px-6 py-8 sm:py-10">
        <button onClick={onBack} className="flex items-center gap-1 text-xs text-stone-500 hover:text-stone-800 mb-4 transition-colors">
          <ChevronLeft size={14} /> Back to projects
        </button>

        <div className="flex flex-wrap items-end justify-between gap-4 mb-6">
          <div>
            <h1 className="text-2xl font-bold text-stone-900 tracking-tight font-display">SEO Monitor</h1>
            <p className="text-sm text-stone-500 mt-0.5">Website health, blog commitments and report delivery for pilot projects.</p>
          </div>
          <div className="flex items-center gap-2">
            {!disabledOff && (
              <input
                type="month"
                value={month}
                max={currentPeriod()}
                onChange={(e) => e.target.value && setMonth(e.target.value)}
                aria-label="Month"
                className={`${INPUT_CLS} w-auto py-2`}
              />
            )}
            {isSuper && !disabledOff && (
              <button onClick={() => setPicking(true)} className={`${BTN_GHOST} px-3 py-2 inline-flex items-center gap-1.5 whitespace-nowrap`}>
                <Plus size={14} /> Configure a project
              </button>
            )}
            {!disabledOff && (
              <button onClick={loadSummary} disabled={refreshing} className={`${BTN_GHOST} px-3 py-2 inline-flex items-center gap-1.5 whitespace-nowrap`}>
                <RefreshCw size={14} className={refreshing ? "animate-spin" : ""} /> Refresh
              </button>
            )}
          </div>
        </div>

        {disabledOff ? (
          <Centered>
            <ShieldAlert size={26} className="mx-auto text-stone-300" />
            <p className="text-sm text-stone-700 font-medium mt-3">SEO Monitor is turned off.</p>
            <p className="text-xs text-stone-500 mt-1">
              Set <code className="px-1 rounded bg-stone-100">MONITOR_ENABLED=1</code> on the server to use it.
            </p>
          </Centered>
        ) : loading ? (
          <div className="py-24 flex justify-center"><LoaderCircle size={22} className="text-orange-600 animate-spin" /></div>
        ) : (
          <>
            <ErrorNote>{error}</ErrorNote>

            <div className="flex gap-1 mb-5">
              {[["overview", "Overview"], ["incidents", "Incidents"], ["runs", "Runs"]].map(([t, label]) => (
                <button
                  key={t}
                  onClick={() => setTab(t)}
                  className={`text-sm font-medium px-3 py-1.5 rounded-lg transition-colors ${
                    tab === t ? "bg-stone-900 text-white" : "text-stone-500 hover:text-stone-800 hover:bg-stone-200"
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>

            {tab === "overview" && (
              <>
                <p className="text-xs text-stone-400 mb-3">
                  Showing <span className="font-medium text-stone-600">{monthLabel(summary?.month || month)}</span>
                  {summary?.last_run && <> · last checked {formatWhen(summary.last_run.at)}</>}
                  {summary?.stale && <span className="text-red-600"> · ⚠ stale, no recent run</span>}
                </p>

                <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                  <StatCard icon={Globe} label="Monitored projects" value={activeProjects.length} sub="Monitoring enabled" tone="sky" />
                  <StatCard icon={CheckCircle2} label="Healthy websites" value={healthyWebsites} sub="Operating normally" tone="emerald" />
                  <StatCard icon={AlertTriangle} label="Needs attention" value={attentionProjects.length} sub="Website warnings & issues" tone="red" />
                </div>

                {activeProjects.length === 0 ? (
                  <Centered>
                    <Activity size={26} className="mx-auto text-stone-300" />
                    <p className="text-sm text-stone-500 mt-3">No projects are being monitored.</p>
                    {isSuper && (
                      <button onClick={() => setPicking(true)} className={`${BTN_PRIMARY} px-4 py-2 mt-5 inline-flex items-center gap-1.5 whitespace-nowrap`}>
                        <Plus size={14} /> Configure a project
                      </button>
                    )}
                  </Centered>
                ) : (
                  <>
                    <div className="flex flex-wrap items-center justify-between gap-3 mt-5 mb-3">
                      <div className="flex rounded-lg border border-stone-300 bg-white overflow-hidden w-fit">
                        {[["all", "All projects"], ["attention", "Needs attention"]].map(([v, label]) => (
                          <button
                            key={v}
                            onClick={() => setOvFilter(v)}
                            className={`px-3 py-1.5 text-sm font-medium transition-colors ${ovFilter === v ? "bg-orange-600 text-white" : "text-stone-600 hover:bg-stone-100"}`}
                          >
                            {label}
                            {v === "attention" && attentionProjects.length > 0 ? ` (${attentionProjects.length})` : ""}
                          </button>
                        ))}
                      </div>
                      <div className="relative w-full sm:w-64">
                        <Search size={14} className="absolute left-2.5 top-1/2 -translate-y-1/2 text-stone-400 pointer-events-none" />
                        <input
                          value={search}
                          onChange={(e) => setSearch(e.target.value)}
                          placeholder="Search projects…"
                          aria-label="Search projects"
                          className={`${INPUT_CLS} pl-8 py-1.5`}
                        />
                      </div>
                    </div>

                    <div className="bg-white rounded-xl border border-stone-200 overflow-x-auto">
                      <table className="w-full min-w-[720px] text-sm">
                        <thead>
                          <tr className="border-b border-stone-200 text-left text-xs font-semibold uppercase tracking-wider text-stone-400">
                            <th className="px-5 py-3 font-semibold">Project</th>
                            <th className="px-4 py-3 font-semibold">Website health</th>
                            <th className="px-4 py-3 font-semibold">Blog target</th>
                            <th className="px-4 py-3 font-semibold">Monthly report</th>
                            <th className="px-4 py-3 font-semibold">Incidents</th>
                            <th className="px-5 py-3 font-semibold">Last checked</th>
                            {isSuper && <th className="px-4 py-3 text-right font-semibold">Actions</th>}
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-stone-100">
                          {overviewRows.length === 0 ? (
                            <tr>
                              <td colSpan={isSuper ? 7 : 6} className="px-5 py-10 text-center text-sm text-stone-400">
                                {search.trim()
                                  ? "No projects match your search."
                                  : ovFilter === "attention"
                                    ? "Nothing needs attention — every monitored project is healthy."
                                    : "No projects to show."}
                              </td>
                            </tr>
                          ) : (
                            overviewRows.map((p) => {
                              const when = formatWhenIST(p.last_observed_at);
                              return (
                                <tr
                                  key={p.project_id}
                                  onClick={() => setOpen({ id: p.project_id, name: p.name })}
                                  className="cursor-pointer hover:bg-stone-50 focus-within:bg-stone-50 transition-colors"
                                >
                                  <td className="px-5 py-3.5">
                                    <button type="button" className="rounded-sm text-left font-semibold text-stone-800">{p.name}</button>
                                  </td>
                                  <td className="px-4 py-3.5"><StatusCell cell={websiteCell(p.website_status)} /></td>
                                  <td className="px-4 py-3.5"><StatusCell cell={blogCell(p.blog_status, p.blog_coverage)} /></td>
                                  <td className="px-4 py-3.5"><StatusCell cell={reportCell(p.report_status)} /></td>
                                  <td className="px-4 py-3.5">
                                    {p.open_incidents > 0
                                      ? <span className="font-semibold text-red-700 tabular-nums">{p.open_incidents}</span>
                                      : <span className="text-stone-300">—</span>}
                                  </td>
                                  <td className="px-5 py-3.5 whitespace-nowrap">
                                    {when ? (
                                      <span className="leading-tight">
                                        <span className="block text-stone-700 tabular-nums">{when.time}</span>
                                        <span className="block text-xs text-stone-400">{when.day}</span>
                                      </span>
                                    ) : (
                                      <span className="text-stone-300">—</span>
                                    )}
                                  </td>
                                  {isSuper && (
                                    <td className="px-4 py-2 text-right">
                                      <button
                                        type="button"
                                        aria-label={`Remove ${p.name} from SEO Monitor`}
                                        title="Remove from SEO Monitor"
                                        disabled={removing}
                                        onClick={(e) => {
                                          e.stopPropagation();
                                          setRemoveError(null);
                                          setRemoveProject(p);
                                        }}
                                        className="inline-flex items-center justify-center rounded-lg p-2 text-stone-500 hover:bg-red-50 hover:text-red-700 focus-visible:text-red-700 disabled:opacity-50"
                                      >
                                        <Trash2 size={16} aria-hidden="true" />
                                      </button>
                                    </td>
                                  )}
                                </tr>
                              );
                            })
                          )}
                        </tbody>
                      </table>
                    </div>
                  </>
                )}
              </>
            )}

            {tab === "incidents" && (
              <>
                <div className="flex rounded-lg border border-stone-300 bg-white overflow-hidden w-fit mb-4">
                  {[["open", "Open"], ["all", "All"]].map(([v, label]) => (
                    <button
                      key={v}
                      onClick={() => setIncFilter(v)}
                      className={`px-3 py-1.5 text-sm font-medium transition-colors ${incFilter === v ? "bg-orange-600 text-white" : "text-stone-600 hover:bg-stone-100"}`}
                    >
                      {label}
                    </button>
                  ))}
                </div>
                {!incidents ? (
                  <div className="py-16 flex justify-center"><LoaderCircle size={20} className="text-orange-600 animate-spin" /></div>
                ) : incidents.length === 0 ? (
                  <Centered><p className="text-sm text-stone-500">No {incFilter === "open" ? "open " : ""}incidents.</p></Centered>
                ) : (
                  <div className="bg-white rounded-xl border border-stone-200 divide-y divide-stone-100">
                    {incidents.map((inc) => (
                      <div key={inc.id} className="px-5 py-3.5 flex flex-wrap items-center gap-x-4 gap-y-1">
                        <span className="font-medium text-stone-800 min-w-[9rem]">{prettify(inc.kind)}</span>
                        <StatusPill status={inc.severity} label={prettify(inc.severity)} />
                        <StatusPill status={inc.status === "open" ? "warn" : "resolved"} label={inc.status === "open" ? "Open" : "Resolved"} />
                        <span className="text-xs text-stone-400">project #{inc.project_id}</span>
                        <span className="ml-auto text-xs text-stone-400">opened {formatWhen(inc.opened_at)}</span>
                      </div>
                    ))}
                  </div>
                )}
              </>
            )}

            {tab === "runs" && (
              !runs ? (
                <div className="py-16 flex justify-center"><LoaderCircle size={20} className="text-orange-600 animate-spin" /></div>
              ) : runs.length === 0 ? (
                <Centered><p className="text-sm text-stone-500">No runs yet.</p></Centered>
              ) : (
                <div className="bg-white rounded-xl border border-stone-200 divide-y divide-stone-100">
                  {runs.map((r) => (
                    <div key={r.id} className="px-5 py-3.5 flex flex-wrap items-center gap-x-4 gap-y-1">
                      <span className="font-data text-xs text-stone-500 min-w-[12rem]">{r.run_key}</span>
                      <StatusPill status={r.status} />
                      <span className="text-xs text-stone-400">{prettify(r.kind)}</span>
                      {r.summary?.projects != null && <span className="text-xs text-stone-400">{r.summary.projects} project(s)</span>}
                      {r.summary?.errors > 0 && <span className="text-xs text-red-600">{r.summary.errors} error(s)</span>}
                      <span className="ml-auto text-xs text-stone-400">{formatWhen(r.finished_at || r.started_at)}</span>
                    </div>
                  ))}
                </div>
              )
            )}
          </>
        )}
      </main>

      {open && (
        <ProjectDrawer
          projectId={open.id}
          projectName={open.name}
          month={month}
          user={user}
          onClose={() => setOpen(null)}
          onChanged={loadSummary}
        />
      )}
      {picking && (
        <ProjectPicker
          configuredIds={new Set((summary?.projects || []).map((p) => p.project_id))}
          onClose={() => setPicking(false)}
          onPick={(p) => { setPicking(false); setOpen({ id: p.id, name: p.name }); }}
        />
      )}
      {removeProject && (
        <ConfirmModal
          title={`Remove “${removeProject.name}” from SEO Monitor?`}
          confirmLabel="Remove from Monitor"
          busy={removing}
          onCancel={() => { if (!removing) setRemoveProject(null); }}
          onConfirm={confirmRemoval}
        >
          <p>This stops monitoring for the project. You can turn it back on through Configure a project.</p>
          <ErrorNote>{removeError}</ErrorNote>
        </ConfirmModal>
      )}
    </div>
  );
}
