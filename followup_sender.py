"""Reply-triggered, AI-powered threaded auto-responder and terminal reply reporter."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from ai_client import AIClient
from client_config import CLIENTS, reload_candidates
from db_manager import (
    current_timestamp,
    increment_followup_record,
    load_email_history,
    load_recruiters,
    load_replies_history,
    normalize_email,
    update_reply_dispatch_status,
)
from gmail_sender import (
    GmailDispatchError,
    build_mime_email,
    build_recipient_routing,
    send_mime_message,
)
from imap_reply_detector import check_replies
from lock_util import word_com_lock
from logger_util import get_logger
from settings import AppSettings

logger = get_logger("followup_sender")


@dataclass(frozen=True)
class ReplyReportEntry:
    """Single recruiter reply record and its auto-reply outcome for terminal reporting."""

    recruiter_name: str
    recruiter_email: str
    candidate_name: str
    role: str
    original_subject: str
    reply_subject: str
    reply_timestamp: str
    reply_message_id: str
    cleaned_reply_text: str
    auto_reply_status: str  # SENT, ALREADY_REPLIED, SKIPPED_AUTO_REPLY, FAILED, DRY_RUN
    ai_reply_text: str = ""
    ai_provider: str = ""
    ai_model: str = ""
    error_message: str = ""
    is_new_in_run: bool = False


@dataclass
class ReplyAutoRespondSummary:
    """Aggregated outcome of reply detection, terminal reporting, and AI auto-responding."""

    mode: str  # "LIVE" or "DRY_RUN"
    since_date: str = ""
    messages_scanned: int = 0
    new_replies_detected: int = 0
    total_replies_in_history: int = 0
    sent_count: int = 0
    already_replied_count: int = 0
    skipped_auto_reply_count: int = 0
    failed_count: int = 0
    entries: list[ReplyReportEntry] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def build_followup_subject(original_subject: str) -> str:
    """Prepend 'Re: ' to original subject unless already present."""
    cleaned = " ".join((original_subject or "").split())
    if not cleaned:
        return "Re: Follow-up on C2C Opportunity"
    if cleaned.lower().startswith("re:"):
        return cleaned
    return f"Re: {cleaned}"


def _build_references_header(
    original_message_id: str,
    existing_references: str,
    reply_message_id: str,
) -> str:
    """Build a clean, deduplicated RFC 5322 References header chain."""
    parts: list[str] = []
    seen: set[str] = set()
    for token in (
        *(existing_references.split() if existing_references else ()),
        original_message_id.strip(),
        reply_message_id.strip(),
    ):
        cleaned = token.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            parts.append(cleaned)
    return " ".join(parts)


def _lookup_job_description(
    recruiter_email: str,
    role: str,
    recruiters_path: Path,
) -> str:
    """Fetch job_description text from recruiters.csv for AI reply context."""
    df = load_recruiters(recruiters_path)
    if df.empty:
        return ""

    email_norm = normalize_email(recruiter_email)
    mask = df["recruiter_email"].str.strip().str.lower() == email_norm
    if role.strip():
        role_mask = mask & (df["role"].str.strip().str.lower() == role.strip().lower())
        if role_mask.any():
            return str(df.loc[role_mask].iloc[0]["job_description"])
    if mask.any():
        return str(df.loc[mask].iloc[0]["job_description"])
    return ""


def _lookup_original_outreach_body(
    original_message_id: str,
    history_path: Path,
) -> str:
    """Fetch stored original outreach body from email_sent_history.csv if available."""
    if not original_message_id.strip():
        return ""
    df = load_email_history(history_path)
    if df.empty or "original_body" not in df.columns:
        return ""
    mask = df["message_id"].str.strip() == original_message_id.strip()
    if mask.any():
        return str(df.loc[mask].iloc[0]["original_body"]).strip()
    return ""


def _resolve_candidate_profile(candidate_name: str) -> dict[str, Any]:
    """Find candidate profile by display name or key in client_config."""
    reload_candidates()
    target = candidate_name.strip().lower()
    for key, profile in CLIENTS.items():
        if key.lower() == target or str(profile.get("name", "")).strip().lower() == target:
            return profile
    return {"name": candidate_name, "email": "", "resume_candidates": []}


def render_reply_report(
    summary: ReplyAutoRespondSummary,
    console: Console | None = None,
) -> None:
    """Print a structured terminal report of all recruiter replies and AI auto-reply status."""
    out = console or Console()

    if not summary.entries:
        out.print(
            Panel(
                "[yellow]Zero recruiter replies found. Zero follow-ups were sent.[/yellow]\n"
                f"[dim]Mode:[/dim] {summary.mode}   "
                f"[dim]IMAP Window:[/dim] SINCE {summary.since_date or 'N/A'}   "
                f"[dim]Messages Scanned:[/dim] {summary.messages_scanned}",
                title="Recruiter Reply Report",
                border_style="yellow",
            )
        )
        return

    overview = Table(
        title=f"Recruiter Reply & AI Auto-Responder Report ({summary.mode})",
        header_style="bold cyan",
    )
    overview.add_column("Recruiter", max_width=24)
    overview.add_column("Email", style="cyan", max_width=28)
    overview.add_column("Candidate", max_width=20)
    overview.add_column("Reply Timestamp", max_width=19)
    overview.add_column("Subject", max_width=32)
    overview.add_column("Status")

    status_colors = {
        "SENT": "green",
        "DRY_RUN": "blue",
        "ALREADY_REPLIED": "dim",
        "SKIPPED_AUTO_REPLY": "yellow",
        "FAILED": "red",
    }

    for entry in summary.entries:
        color = status_colors.get(entry.auto_reply_status, "white")
        overview.add_row(
            entry.recruiter_name or "-",
            entry.recruiter_email,
            entry.candidate_name or "-",
            entry.reply_timestamp,
            entry.reply_subject or entry.original_subject or "-",
            f"[{color}]{entry.auto_reply_status}[/{color}]",
        )
    out.print(overview)

    for idx, entry in enumerate(summary.entries, start=1):
        color = status_colors.get(entry.auto_reply_status, "white")
        lines = [
            f"[bold]Recruiter:[/bold] {entry.recruiter_name or '-'} <{entry.recruiter_email}>",
            f"[bold]Candidate:[/bold] {entry.candidate_name or '-'}   [bold]Role:[/bold] {entry.role or '-'}",
            f"[bold]Subject:[/bold] {entry.reply_subject or entry.original_subject or '-'}   "
            f"[bold]Timestamp:[/bold] {entry.reply_timestamp}",
            f"[bold]Status:[/bold] [{color}]{entry.auto_reply_status}[/{color}]",
            "",
            "[bold]Recruiter Reply Message:[/bold]",
            entry.cleaned_reply_text or "(empty body)",
        ]
        if entry.ai_reply_text:
            provider_tag = (
                f" ({entry.ai_provider} / {entry.ai_model})"
                if entry.ai_provider
                else ""
            )
            lines.extend(
                [
                    "",
                    f"[bold]AI Reply{provider_tag}:[/bold]",
                    entry.ai_reply_text,
                ]
            )
        if entry.error_message:
            lines.extend(["", f"[bold red]Reason / Error:[/bold red] {entry.error_message}"])

        out.print(
            Panel(
                "\n".join(lines),
                title=f"Reply #{idx} — {entry.recruiter_email}",
                border_style=color if color != "dim" else "white",
            )
        )


def process_recruiter_replies(
    settings: AppSettings,
    dry_run: bool = False,
    ai_client: AIClient | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    console: Console | None = None,
    print_report: bool = True,
) -> ReplyAutoRespondSummary:
    """Detect recruiter replies via IMAP, print full report, and send unique AI replies."""
    mode = "DRY_RUN" if dry_run else "LIVE"
    summary = ReplyAutoRespondSummary(mode=mode)

    if not dry_run:
        gmail_errors = settings.validate_gmail()
        if gmail_errors:
            raise GmailDispatchError(" ".join(gmail_errors))

    sync_res = check_replies(settings)
    summary.since_date = sync_res.since_date
    summary.messages_scanned = sync_res.messages_scanned
    summary.new_replies_detected = sync_res.new_replies_persisted
    new_ids = {r.reply_message_id for r in sync_res.detected_replies if r.is_new}

    replies_path = settings.get_replies_history_csv()
    replies_df = load_replies_history(replies_path)
    summary.total_replies_in_history = len(replies_df)

    if replies_df.empty:
        if print_report:
            render_reply_report(summary, console=console)
        return summary

    client = ai_client or AIClient(settings)
    lock_path = settings.scratch_dir / "reply_dispatch.lock"

    with word_com_lock(lock_path=lock_path, timeout_seconds=120.0):
        pending_indices: list[int] = []
        for idx, row in replies_df.iterrows():
            status = str(row["auto_reply_status"]).strip().upper()
            is_auto = str(row["is_auto_responder"]).strip() == "1"
            if is_auto or status == "SKIPPED_AUTO_REPLY":
                summary.skipped_auto_reply_count += 1
                summary.entries.append(
                    ReplyReportEntry(
                        recruiter_name=str(row["recruiter_name"]),
                        recruiter_email=str(row["recruiter_email"]),
                        candidate_name=str(row["candidate"]),
                        role=str(row["role"]),
                        original_subject=str(row["original_subject"]),
                        reply_subject=str(row["reply_subject"]),
                        reply_timestamp=str(row["reply_timestamp"]),
                        reply_message_id=str(row["reply_message_id"]),
                        cleaned_reply_text=str(row["cleaned_reply_text"]),
                        auto_reply_status="SKIPPED_AUTO_REPLY",
                        error_message=str(row["auto_responder_reason"]),
                        is_new_in_run=str(row["reply_message_id"]) in new_ids,
                    )
                )
            elif status == "SENT":
                summary.already_replied_count += 1
                summary.entries.append(
                    ReplyReportEntry(
                        recruiter_name=str(row["recruiter_name"]),
                        recruiter_email=str(row["recruiter_email"]),
                        candidate_name=str(row["candidate"]),
                        role=str(row["role"]),
                        original_subject=str(row["original_subject"]),
                        reply_subject=str(row["reply_subject"]),
                        reply_timestamp=str(row["reply_timestamp"]),
                        reply_message_id=str(row["reply_message_id"]),
                        cleaned_reply_text=str(row["cleaned_reply_text"]),
                        auto_reply_status="ALREADY_REPLIED",
                        ai_reply_text=str(row["ai_reply_text"]),
                        ai_provider=str(row["ai_provider"]),
                        ai_model=str(row["ai_model"]),
                        is_new_in_run=str(row["reply_message_id"]) in new_ids,
                    )
                )
            else:
                pending_indices.append(int(idx))

        for pos, idx in enumerate(pending_indices):
            row = replies_df.loc[idx]
            reply_msg_id = str(row["reply_message_id"]).strip()
            orig_msg_id = str(row["original_message_id"]).strip()
            recruiter_name = str(row["recruiter_name"]).strip()
            recruiter_email = normalize_email(str(row["recruiter_email"]))
            cand_name = str(row["candidate"]).strip()
            role = str(row["role"]).strip()
            orig_subj = str(row["original_subject"]).strip()
            reply_subj = str(row["reply_subject"]).strip()
            reply_ts = str(row["reply_timestamp"]).strip()
            cleaned_reply = str(row["cleaned_reply_text"]).strip() or str(row["raw_reply_text"]).strip()
            existing_refs = str(row["references"]).strip()

            profile = _resolve_candidate_profile(cand_name)
            jd = _lookup_job_description(recruiter_email, role, settings.recruiters_csv)
            orig_body = _lookup_original_outreach_body(orig_msg_id, settings.email_history_csv)

            try:
                ai_resp = client.generate_recruiter_reply(
                    recruiter_name=recruiter_name,
                    recruiter_email=recruiter_email,
                    recruiter_reply_text=cleaned_reply,
                    reply_subject=reply_subj,
                    original_subject=orig_subj,
                    original_body=orig_body,
                    job_description=jd,
                    candidate_profile=profile,
                    role=role,
                )
                reply_body = ai_resp.raw_text.strip()
            except Exception as exc:
                err_msg = f"AI reply generation failed: {exc}"
                logger.error("Failed generating AI reply for %s (%s): %s", recruiter_email, cand_name, exc)
                if not dry_run:
                    update_reply_dispatch_status(
                        reply_message_id=reply_msg_id,
                        auto_reply_status="FAILED",
                        error_message=err_msg,
                        replies_path=replies_path,
                    )
                summary.failed_count += 1
                summary.errors.append(f"{recruiter_email} ({cand_name}): {err_msg}")
                summary.entries.append(
                    ReplyReportEntry(
                        recruiter_name=recruiter_name,
                        recruiter_email=recruiter_email,
                        candidate_name=cand_name,
                        role=role,
                        original_subject=orig_subj,
                        reply_subject=reply_subj,
                        reply_timestamp=reply_ts,
                        reply_message_id=reply_msg_id,
                        cleaned_reply_text=cleaned_reply,
                        auto_reply_status="FAILED",
                        error_message=err_msg,
                        is_new_in_run=reply_msg_id in new_ids,
                    )
                )
                continue

            if dry_run:
                summary.entries.append(
                    ReplyReportEntry(
                        recruiter_name=recruiter_name,
                        recruiter_email=recruiter_email,
                        candidate_name=cand_name,
                        role=role,
                        original_subject=orig_subj,
                        reply_subject=reply_subj,
                        reply_timestamp=reply_ts,
                        reply_message_id=reply_msg_id,
                        cleaned_reply_text=cleaned_reply,
                        auto_reply_status="DRY_RUN",
                        ai_reply_text=reply_body,
                        ai_provider=ai_resp.provider,
                        ai_model=ai_resp.model,
                        is_new_in_run=reply_msg_id in new_ids,
                    )
                )
                continue

            try:
                subject = build_followup_subject(reply_subj or orig_subj)
                references = _build_references_header(orig_msg_id, existing_refs, reply_msg_id)
                to_addr, cc_list, bcc_list, _ = build_recipient_routing(
                    recruiter_email, profile, settings
                )
                msg, envelope, _ = build_mime_email(
                    sender_email=settings.gmail_email,
                    to_addr=to_addr,
                    cc_addrs=cc_list,
                    bcc_addrs=bcc_list,
                    subject=subject,
                    body=reply_body,
                    attachment_path=None,
                    in_reply_to=reply_msg_id,
                    references=references,
                )
                sent_msg_id = send_mime_message(msg, envelope, settings)
                sent_stamp = current_timestamp()

                update_reply_dispatch_status(
                    reply_message_id=reply_msg_id,
                    auto_reply_status="SENT",
                    ai_reply_text=reply_body,
                    ai_provider=ai_resp.provider,
                    ai_model=ai_resp.model,
                    sent_message_id=sent_msg_id,
                    sent_timestamp=sent_stamp,
                    replies_path=replies_path,
                )
                if orig_msg_id:
                    increment_followup_record(
                        recruiter_email=recruiter_email,
                        candidate=cand_name,
                        message_id=orig_msg_id,
                        followup_timestamp=sent_stamp,
                        history_path=settings.email_history_csv,
                    )

                summary.sent_count += 1
                summary.entries.append(
                    ReplyReportEntry(
                        recruiter_name=recruiter_name,
                        recruiter_email=recruiter_email,
                        candidate_name=cand_name,
                        role=role,
                        original_subject=orig_subj,
                        reply_subject=reply_subj,
                        reply_timestamp=reply_ts,
                        reply_message_id=reply_msg_id,
                        cleaned_reply_text=cleaned_reply,
                        auto_reply_status="SENT",
                        ai_reply_text=reply_body,
                        ai_provider=ai_resp.provider,
                        ai_model=ai_resp.model,
                        is_new_in_run=reply_msg_id in new_ids,
                    )
                )
            except Exception as exc:
                err_msg = f"SMTP dispatch failed: {exc}"
                logger.error("Reply dispatch failed for %s (%s): %s", recruiter_email, cand_name, exc)
                update_reply_dispatch_status(
                    reply_message_id=reply_msg_id,
                    auto_reply_status="FAILED",
                    ai_reply_text=reply_body,
                    ai_provider=ai_resp.provider,
                    ai_model=ai_resp.model,
                    error_message=err_msg,
                    replies_path=replies_path,
                )
                summary.failed_count += 1
                summary.errors.append(f"{recruiter_email} ({cand_name}): {err_msg}")
                summary.entries.append(
                    ReplyReportEntry(
                        recruiter_name=recruiter_name,
                        recruiter_email=recruiter_email,
                        candidate_name=cand_name,
                        role=role,
                        original_subject=orig_subj,
                        reply_subject=reply_subj,
                        reply_timestamp=reply_ts,
                        reply_message_id=reply_msg_id,
                        cleaned_reply_text=cleaned_reply,
                        auto_reply_status="FAILED",
                        ai_reply_text=reply_body,
                        ai_provider=ai_resp.provider,
                        ai_model=ai_resp.model,
                        error_message=err_msg,
                        is_new_in_run=reply_msg_id in new_ids,
                    )
                )

            if pos < len(pending_indices) - 1 and settings.email_send_delay_seconds > 0:
                sleep_fn(settings.email_send_delay_seconds)

    if print_report:
        render_reply_report(summary, console=console)
    return summary
