"""Outreach analytics aggregation and dark-themed HTML dashboard exporter."""

from __future__ import annotations

import html
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from db_manager import load_email_history, load_recruiters
from logger_util import get_logger
from settings import AppSettings

logger = get_logger("analytics")


@dataclass
class CandidateStats:
    """Aggregated outreach metrics for a single candidate."""

    candidate: str
    sent: int = 0
    failed: int = 0
    replies: int = 0
    followups_sent: int = 0

    @property
    def reply_rate(self) -> float:
        return (self.replies / self.sent * 100.0) if self.sent > 0 else 0.0


@dataclass
class RoleStats:
    """Aggregated discovery and outreach metrics for a job role."""

    role: str
    discovered: int = 0
    pending: int = 0
    sent: int = 0
    failed: int = 0
    replies: int = 0


@dataclass
class AnalyticsMetrics:
    """Complete pipeline metrics snapshot."""

    generated_at: str
    total_recruiters_discovered: int = 0
    total_relevant_posts: int = 0
    total_emails_sent: int = 0
    pending_emails: int = 0
    failed_emails: int = 0
    successful_outreach: int = 0
    recruiter_replies: int = 0
    total_followups_sent: int = 0
    records_with_followups: int = 0
    reply_rate_pct: float = 0.0
    success_rate_pct: float = 0.0
    candidate_stats: list[CandidateStats] = field(default_factory=list)
    role_stats: list[RoleStats] = field(default_factory=list)
    recent_outreach: list[dict[str, str]] = field(default_factory=list)


def compute_analytics(
    recruiters_path: Path,
    history_path: Path,
) -> AnalyticsMetrics:
    """Compute summary, candidate-wise, and role-wise metrics from CSV databases."""
    rec_df = load_recruiters(recruiters_path)
    hist_df = load_email_history(history_path)

    metrics = AnalyticsMetrics(generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    role_map: dict[str, RoleStats] = {}

    if not rec_df.empty:
        unique_emails = {
            str(e).strip().lower()
            for e in rec_df["recruiter_email"].tolist()
            if str(e).strip()
        }
        metrics.total_recruiters_discovered = len(unique_emails)
        statuses = rec_df["email_sent_status"].str.strip().str.lower()
        metrics.total_relevant_posts = int((statuses != "mismatched_role").sum())
        metrics.pending_emails = int((statuses == "pending").sum())

        for _, row in rec_df.iterrows():
            role_name = str(row["role"]).strip() or "Unspecified"
            st = str(row["email_sent_status"]).strip().lower()
            rs = role_map.setdefault(role_name, RoleStats(role=role_name))
            rs.discovered += 1
            if st == "pending":
                rs.pending += 1

    cand_map: dict[str, CandidateStats] = {}
    if not hist_df.empty:
        hist_statuses = hist_df["email_sent_status"].str.strip().str.lower()
        sent_count = int((hist_statuses == "sent").sum())
        failed_count = int((hist_statuses == "failed").sum())
        total_attempts = sent_count + failed_count

        metrics.total_emails_sent = sent_count
        metrics.successful_outreach = sent_count
        metrics.failed_emails = failed_count
        metrics.success_rate_pct = (sent_count / total_attempts * 100.0) if total_attempts > 0 else 0.0

        replies_series = hist_df["replied"].apply(lambda v: 1 if str(v).strip() == "1" else 0)
        followups_series = hist_df["followup_count"].apply(
            lambda v: int(v) if str(v).strip().isdigit() else 0
        )
        metrics.recruiter_replies = int(replies_series.sum())
        metrics.total_followups_sent = int(followups_series.sum())
        metrics.records_with_followups = int((followups_series > 0).sum())
        metrics.reply_rate_pct = (
            (metrics.recruiter_replies / sent_count * 100.0) if sent_count > 0 else 0.0
        )

        for idx, row in hist_df.iterrows():
            cand_name = str(row["candidate"]).strip() or "Unknown"
            role_name = str(row["role"]).strip() or "Unspecified"
            st = str(row["email_sent_status"]).strip().lower()
            replied_flag = int(replies_series.loc[idx])
            fup_cnt = int(followups_series.loc[idx])

            cs = cand_map.setdefault(cand_name, CandidateStats(candidate=cand_name))
            rs = role_map.setdefault(role_name, RoleStats(role=role_name))

            if st == "sent":
                cs.sent += 1
                rs.sent += 1
            elif st == "failed":
                cs.failed += 1
                rs.failed += 1
            cs.replies += replied_flag
            rs.replies += replied_flag
            cs.followups_sent += fup_cnt

        recent_df = hist_df.tail(25).iloc[::-1]
        for _, row in recent_df.iterrows():
            metrics.recent_outreach.append(
                {
                    "timestamp": str(row["timestamp"]),
                    "candidate": str(row["candidate"]),
                    "recruiter_email": str(row["recruiter_email"]),
                    "role": str(row["role"]),
                    "status": str(row["email_sent_status"]),
                    "followup_count": str(row["followup_count"] or "0"),
                    "replied": str(row["replied"] or "0"),
                }
            )

    metrics.candidate_stats = sorted(cand_map.values(), key=lambda c: c.sent, reverse=True)
    metrics.role_stats = sorted(role_map.values(), key=lambda r: (r.discovered, r.sent), reverse=True)
    return metrics


def _esc(val: Any) -> str:
    return html.escape(str(val or ""), quote=True)


def render_analytics_html(metrics: AnalyticsMetrics) -> str:
    """Render a self-contained, responsive dark-themed HTML analytics dashboard."""
    max_cand_sent = max((c.sent for c in metrics.candidate_stats), default=1) or 1
    max_role_total = max((r.discovered + r.sent for r in metrics.role_stats), default=1) or 1

    cand_rows_html = "\n".join(
        f"""
        <tr>
          <td>{_esc(c.candidate)}</td>
          <td>{c.sent}</td>
          <td>{c.failed}</td>
          <td>{c.replies}</td>
          <td>{c.reply_rate:.1f}%</td>
          <td>{c.followups_sent}</td>
          <td>
            <div class="bar-track">
              <div class="bar-fill" style="width: {min(100, int(c.sent / max_cand_sent * 100))}%"></div>
            </div>
          </td>
        </tr>
        """
        for c in metrics.candidate_stats
    ) or '<tr><td colspan="7" class="empty">No candidate outreach history recorded yet.</td></tr>'

    role_rows_html = "\n".join(
        f"""
        <tr>
          <td>{_esc(r.role)}</td>
          <td>{r.discovered}</td>
          <td>{r.pending}</td>
          <td>{r.sent}</td>
          <td>{r.failed}</td>
          <td>{r.replies}</td>
          <td>
            <div class="bar-track">
              <div class="bar-fill bar-accent" style="width: {min(100, int((r.discovered + r.sent) / max_role_total * 100))}%"></div>
            </div>
          </td>
        </tr>
        """
        for r in metrics.role_stats
    ) or '<tr><td colspan="7" class="empty">No job role data recorded yet.</td></tr>'

    recent_rows_html = "\n".join(
        f"""
        <tr data-status="{_esc(item['status'].lower())}">
          <td>{_esc(item['timestamp'])}</td>
          <td>{_esc(item['candidate'])}</td>
          <td>{_esc(item['recruiter_email'])}</td>
          <td>{_esc(item['role'])}</td>
          <td><span class="badge badge-{_esc(item['status'].lower())}">{_esc(item['status'].upper())}</span></td>
          <td>{_esc(item['followup_count'])}</td>
          <td>{"<span class='badge badge-replied'>REPLIED</span>" if item['replied'] == '1' else "<span class='badge badge-muted'>WAITING</span>"}</td>
        </tr>
        """
        for item in metrics.recent_outreach
    ) or '<tr><td colspan="7" class="empty">No outreach emails dispatched yet.</td></tr>'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>C2C Recruitment Outreach Analytics</title>
  <style>
    :root {{
      --bg: #0b1120;
      --surface: #111827;
      --surface-alt: #1e293b;
      --border: #334155;
      --text: #f1f5f9;
      --muted: #94a3b8;
      --primary: #38bdf8;
      --accent: #818cf8;
      --success: #22c55e;
      --warning: #f59e0b;
      --danger: #ef4444;
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
      padding: 2rem;
    }}
    .container {{ max-width: 1280px; margin: 0 auto; }}
    header {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 2rem;
      padding-bottom: 1rem;
      border-bottom: 1px solid var(--border);
    }}
    h1 {{ font-size: 1.65rem; font-weight: 700; letter-spacing: -0.02em; }}
    .subtitle {{ color: var(--muted); font-size: 0.9rem; }}
    .kpi-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
      gap: 1rem;
      margin-bottom: 2rem;
    }}
    .card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 1.15rem 1.25rem;
    }}
    .kpi-label {{ color: var(--muted); font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.05em; }}
    .kpi-value {{ font-size: 1.85rem; font-weight: 700; margin-top: 0.25rem; color: var(--primary); }}
    .kpi-sub {{ color: var(--muted); font-size: 0.8rem; margin-top: 0.2rem; }}
    .section {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 1.25rem;
      margin-bottom: 1.5rem;
      overflow-x: auto;
    }}
    .section-header {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 0.75rem;
      margin-bottom: 1rem;
    }}
    h2 {{ font-size: 1.1rem; font-weight: 600; }}
    .filter-input {{
      background: var(--surface-alt);
      border: 1px solid var(--border);
      color: var(--text);
      padding: 0.4rem 0.75rem;
      border-radius: 8px;
      font-size: 0.85rem;
    }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.9rem; }}
    th, td {{ text-align: left; padding: 0.65rem 0.75rem; border-bottom: 1px solid var(--border); }}
    th {{ color: var(--muted); font-weight: 600; font-size: 0.78rem; text-transform: uppercase; }}
    tr:hover {{ background: rgba(56, 189, 248, 0.05); }}
    .empty {{ text-align: center; color: var(--muted); padding: 1.5rem; }}
    .bar-track {{ width: 120px; height: 8px; background: var(--surface-alt); border-radius: 999px; overflow: hidden; }}
    .bar-fill {{ height: 100%; background: linear-gradient(90deg, var(--primary), var(--accent)); border-radius: 999px; }}
    .bar-accent {{ background: linear-gradient(90deg, var(--success), var(--primary)); }}
    .badge {{
      display: inline-block;
      padding: 0.15rem 0.55rem;
      border-radius: 999px;
      font-size: 0.72rem;
      font-weight: 600;
    }}
    .badge-sent {{ background: rgba(34, 197, 94, 0.16); color: #4ade80; }}
    .badge-failed {{ background: rgba(239, 68, 68, 0.16); color: #f87171; }}
    .badge-replied {{ background: rgba(56, 189, 248, 0.18); color: #38bdf8; }}
    .badge-muted {{ background: rgba(148, 163, 184, 0.15); color: var(--muted); }}
    @media (max-width: 640px) {{ body {{ padding: 1rem; }} }}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div>
        <h1>C2C Recruitment &amp; Outreach Analytics</h1>
        <p class="subtitle">Generated at {_esc(metrics.generated_at)}</p>
      </div>
    </header>

    <section class="kpi-grid">
      <div class="card">
        <div class="kpi-label">Recruiters Discovered</div>
        <div class="kpi-value">{metrics.total_recruiters_discovered}</div>
        <div class="kpi-sub">Relevant posts: {metrics.total_relevant_posts}</div>
      </div>
      <div class="card">
        <div class="kpi-label">Total Emails Sent</div>
        <div class="kpi-value">{metrics.total_emails_sent}</div>
        <div class="kpi-sub">Success rate: {metrics.success_rate_pct:.1f}%</div>
      </div>
      <div class="card">
        <div class="kpi-label">Pending Queue</div>
        <div class="kpi-value" style="color: var(--warning);">{metrics.pending_emails}</div>
        <div class="kpi-sub">Failed sends: {metrics.failed_emails}</div>
      </div>
      <div class="card">
        <div class="kpi-label">Recruiter Replies</div>
        <div class="kpi-value" style="color: var(--success);">{metrics.recruiter_replies}</div>
        <div class="kpi-sub">Reply rate: {metrics.reply_rate_pct:.1f}%</div>
      </div>
      <div class="card">
        <div class="kpi-label">Follow-Ups Sent</div>
        <div class="kpi-value" style="color: var(--accent);">{metrics.total_followups_sent}</div>
        <div class="kpi-sub">Threads followed up: {metrics.records_with_followups}</div>
      </div>
    </section>

    <section class="section">
      <div class="section-header"><h2>Candidate-Wise Performance</h2></div>
      <table>
        <thead>
          <tr>
            <th>Candidate</th><th>Sent</th><th>Failed</th><th>Replies</th>
            <th>Reply Rate</th><th>Follow-Ups</th><th>Volume</th>
          </tr>
        </thead>
        <tbody>{cand_rows_html}</tbody>
      </table>
    </section>

    <section class="section">
      <div class="section-header"><h2>Job-Role-Wise Statistics</h2></div>
      <table>
        <thead>
          <tr>
            <th>Role</th><th>Discovered</th><th>Pending</th><th>Sent</th>
            <th>Failed</th><th>Replies</th><th>Activity</th>
          </tr>
        </thead>
        <tbody>{role_rows_html}</tbody>
      </table>
    </section>

    <section class="section">
      <div class="section-header">
        <h2>Recent Outreach Log</h2>
        <input id="activityFilter" class="filter-input" type="text" placeholder="Filter by candidate, email, role..." />
      </div>
      <table id="activityTable">
        <thead>
          <tr>
            <th>Timestamp</th><th>Candidate</th><th>Recruiter Email</th>
            <th>Role</th><th>Status</th><th>Follow-Ups</th><th>Reply</th>
          </tr>
        </thead>
        <tbody>{recent_rows_html}</tbody>
      </table>
    </section>
  </div>
  <script>
    (function () {{
      var input = document.getElementById("activityFilter");
      var table = document.getElementById("activityTable");
      if (!input || !table) return;
      input.addEventListener("input", function () {{
        var q = input.value.toLowerCase().trim();
        var rows = table.querySelectorAll("tbody tr");
        rows.forEach(function (row) {{
          row.style.display = row.textContent.toLowerCase().indexOf(q) !== -1 ? "" : "none";
        }});
      }});
    }})();
  </script>
</body>
</html>
"""


def generate_analytics_report(settings: AppSettings) -> tuple[AnalyticsMetrics, Path]:
    """Compute metrics and export the dark-themed analytics_report.html dashboard."""
    metrics = compute_analytics(settings.recruiters_csv, settings.email_history_csv)
    html_doc = render_analytics_html(metrics)
    out_path = settings.analytics_report_html
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html_doc, encoding="utf-8")
    logger.info("Exported analytics dashboard to %s", out_path)
    return metrics, out_path
