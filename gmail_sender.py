"""Gmail SMTP outreach sender with dynamic JD hooks, TEST/LIVE modes, and STARTTLS/SSL fallback."""

from __future__ import annotations

import smtplib
import ssl
import time
from html import escape
from dataclasses import dataclass, field
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import make_msgid
from pathlib import Path
from typing import Any, Callable

from ai_client import AIClient, translate_to_english_if_needed
from client_config import CANDIDATE_ROLES, get_candidate_skills, resolve_resume_path
from db_manager import (
    count_emails_sent_today,
    get_pending_recruiters_for_candidate,
    has_contacted_recruiter,
    normalize_email,
    record_email_outreach,
    update_recruiter_job_description,
    update_recruiter_status,
)
from logger_util import get_logger
from job_text import normalize_job_spacing
from resume_customizer import (
    convert_docx_to_pdf,
    customize_resume,
    extract_jd_keywords,
    sanitize_ascii_filename,
)
from settings import AppSettings

logger = get_logger("gmail_sender")

GMAIL_SMTP_HOST = "smtp.gmail.com"
GMAIL_STARTTLS_PORT = 587
GMAIL_SSL_PORT = 465
MIN_LIVE_SEND_DELAY_SECONDS = 5.0


class GmailDispatchError(RuntimeError):
    """Raised when Gmail configuration or SMTP transport fails."""


@dataclass(frozen=True)
class EmailPreview:
    """Prepared outreach message preview before (or instead of) SMTP sending."""

    candidate_key: str
    candidate_name: str
    recruiter_name: str
    recruiter_email: str
    role: str
    post_url: str
    subject: str
    body: str
    matched_keywords: list[str]
    attachment_filename: str
    to_addr: str
    cc_addrs: list[str]
    bcc_addrs: list[str]


@dataclass
class OutreachRunSummary:
    """Aggregated outcome of a TEST preview or LIVE outreach run."""

    mode: str  # "TEST" or "LIVE"
    candidate_name: str
    eligible_count: int = 0
    sent_count: int = 0
    failed_count: int = 0
    skipped_limit_count: int = 0
    previews: list[EmailPreview] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _sanitize_header_text(value: str) -> str:
    """Strip CR/LF characters from email headers to prevent header injection."""
    return " ".join((value or "").replace("\r", " ").replace("\n", " ").split())


def extract_top_jd_keywords(job_description: str, top_n: int = 3) -> list[str]:
    """Select the top N matching technology keywords from JD_KEYWORDS."""
    return extract_jd_keywords(job_description, max_keywords=top_n)


def build_dynamic_hook(keywords: list[str], role: str) -> str:
    """Build a personalized contextual hook sentence referencing JD technologies."""
    if len(keywords) >= 3:
        tech_phrase = f"{keywords[0]}, {keywords[1]}, and {keywords[2]}"
    elif len(keywords) == 2:
        tech_phrase = f"{keywords[0]} and {keywords[1]}"
    elif len(keywords) == 1:
        tech_phrase = keywords[0]
    else:
        tech_phrase = role.strip() or "this technology stack"

    return (
        f"My hands-on experience with {tech_phrase} maps directly to what you are "
        f"looking for in this {role.strip() or 'C2C'} role."
    )


def build_outreach_subject(
    candidate_profile: dict[str, Any],
    role: str,
    keywords: list[str],
) -> str:
    """Generate a dynamic, concise C2C submission subject line."""
    candidate_name = str(candidate_profile.get("name", "Consultant")).strip()
    work_auth = str(candidate_profile.get("work_auth", "")).strip()
    kw_tag = f" ({', '.join(keywords[:2])})" if keywords else ""
    auth_tag = f" | {work_auth}" if work_auth else ""
    return _sanitize_header_text(f"C2C Submission: {candidate_name} - {role}{kw_tag}{auth_tag}")


def build_outreach_body(
    recruiter_name: str,
    candidate_profile: dict[str, Any],
    role: str,
    hook_sentence: str,
    post_url: str = "",
    job_description: str = "",
    matched_keywords: list[str] | None = None,
) -> str:
    """Compose the formatted candidate submission email as HTML."""
    clean_recruiter = " ".join((recruiter_name or "").split())
    first_name = clean_recruiter.split()[0] if clean_recruiter else ""
    greeting = f"Hi {first_name}," if first_name else "Hello,"

    name = str(candidate_profile.get("name", "")).strip()
    location = str(candidate_profile.get("location", "")).strip()
    relocation = str(candidate_profile.get("relocation", "")).strip()
    work_auth = str(candidate_profile.get("work_auth", "")).strip()
    availability = str(candidate_profile.get("availability", "")).strip()
    experience = str(candidate_profile.get("experience", "")).strip()
    phone = str(candidate_profile.get("phone", "")).strip()
    email = str(candidate_profile.get("email", "")).strip()
    linkedin = str(candidate_profile.get("linkedin", "")).strip()

    ref_line = (
        f"regarding your LinkedIn post ({post_url})"
        if post_url.strip()
        else "regarding your recent LinkedIn requirement"
    )
    safe = lambda value: escape(str(value or ""))
    keywords = matched_keywords or []
    hook_html = safe(hook_sentence)
    for keyword in sorted(keywords, key=len, reverse=True):
        if keyword:
            import re
            hook_html = re.sub(re.escape(escape(keyword)), lambda m: f"<b>{m.group(0)}</b>", hook_html, flags=re.IGNORECASE)
    jd_html = safe(normalize_job_spacing(job_description))
    fields = [("Name", name), ("Email", email), ("Phone", phone)]
    if linkedin:
        fields.append(("LinkedIn", linkedin))
    fields.extend([("Current Location", location), ("Open to Relocate", relocation),
                   ("Work Authorization", work_auth), ("Availability", availability),
                   ("Total Experience", experience)])
    field_html = "<ul>" + "".join(
        f"<li><b>{label}:</b> {safe(value)}</li>" for label, value in fields if value
    ) + "</ul>"
    return (
        f"<p>{safe(greeting)}</p><p>I came across your opening for {safe(role)} and wanted to share a candidate profile for your consideration. Please find the job details and candidate information below.</p>"
        f"<p>{hook_html} Please find the resume attached for your review.</p>"
        f"<h3>Complete Job Description</h3><hr><p>{jd_html}</p>"
        f"<h3>Role Reference</h3><hr><div><b>Job Title</b> &nbsp;&nbsp;&nbsp; {safe(role)}</div>"
        f"<h3>Original LinkedIn Job Post URL</h3><hr><div><b>LinkedIn Post URL</b> &nbsp;&nbsp;&nbsp; {safe(post_url)}</div>"
        f"<h3>Candidate Details</h3><hr>{field_html}"
        f"<p>The candidate is available for an interview. Please reach out if you require additional information.</p>"
        f"<p>Best regards,<br>{safe(name or 'Recruitment Team')}<br>{safe(phone)}<br>{safe(email)}<br>Submitted via JP IT Staffing</p>"
    )


def build_timestamped_attachment_name(candidate_name: str, suffix: str = ".pdf") -> str:
    """Build an ASCII-safe timestamped resume attachment filename to avoid Gmail 'noname' issues."""
    safe_base = sanitize_ascii_filename(candidate_name, fallback="Candidate")
    ext = suffix if suffix.startswith(".") else f".{suffix}"
    return f"{safe_base}_Resume_{int(time.time())}{ext}"


def build_recipient_routing(
    recruiter_email: str,
    candidate_profile: dict[str, Any],
    settings: AppSettings,
) -> tuple[str, list[str], list[str], list[str]]:
    """Compute (to_addr, cc_list, bcc_list, envelope_recipients) cleanly deduplicated."""
    to_addr = normalize_email(recruiter_email)
    seen = {to_addr}

    cc_list: list[str] = []
    if settings.cc_candidate_on_outreach:
        cand_email = normalize_email(str(candidate_profile.get("email", "")))
        if cand_email and cand_email not in seen:
            cc_list.append(cand_email)
            seen.add(cand_email)

    lead_email = normalize_email(settings.team_lead_email)
    if lead_email and lead_email not in seen:
        cc_list.append(lead_email)
        seen.add(lead_email)

    bcc_list: list[str] = []
    fixed_cc = normalize_email("joyal@jpitstaffing.com")
    fixed_bcc = normalize_email("kim@jpitstaffing.com")
    if fixed_cc and fixed_cc not in seen:
        cc_list.append(fixed_cc)
        seen.add(fixed_cc)
    if fixed_bcc and fixed_bcc not in seen:
        bcc_list.append(fixed_bcc)
        seen.add(fixed_bcc)
    # Both staffing contacts must receive every message in both recipient fields.
    for addr in (fixed_cc, fixed_bcc):
        if addr and addr != to_addr:
            if addr == fixed_bcc and addr not in cc_list:
                cc_list.append(addr)
            if addr not in bcc_list:
                bcc_list.append(addr)
    admin_email = normalize_email(settings.admin_bcc_email)
    if admin_email and admin_email not in seen:
        bcc_list.append(admin_email)
        seen.add(admin_email)

    envelope = [to_addr, *cc_list, *bcc_list]
    return to_addr, cc_list, bcc_list, envelope


def build_mime_email(
    sender_email: str,
    to_addr: str,
    cc_addrs: list[str],
    bcc_addrs: list[str],
    subject: str,
    body: str,
    attachment_path: Path | None = None,
    attachment_filename: str | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
) -> tuple[MIMEMultipart, list[str], str]:
    """Build a standards-compliant MIME message with Message-ID, optional threading, and ASCII attachment."""
    msg = MIMEMultipart()
    sender_clean = _sanitize_header_text(sender_email)
    domain = sender_clean.split("@", 1)[1] if "@" in sender_clean else "gmail.com"
    message_id = make_msgid(domain=domain)

    msg["From"] = sender_clean
    msg["To"] = _sanitize_header_text(to_addr)
    if cc_addrs:
        msg["Cc"] = ", ".join(_sanitize_header_text(addr) for addr in cc_addrs)
    msg["Subject"] = _sanitize_header_text(subject)
    msg["Message-ID"] = message_id

    if in_reply_to and in_reply_to.strip():
        msg["In-Reply-To"] = _sanitize_header_text(in_reply_to)
    if references and references.strip():
        msg["References"] = _sanitize_header_text(references)

    subtype = "html" if body.lstrip().startswith("<") else "plain"
    msg.attach(MIMEText(body, subtype, "utf-8"))

    if attachment_path is not None:
        if not attachment_path.exists() or not attachment_path.is_file():
            raise GmailDispatchError(f"Attachment file not found: {attachment_path}")
        raw_name = attachment_filename or attachment_path.name
        ascii_name = raw_name.encode("ascii", "ignore").decode("ascii").strip() or "Resume.pdf"

        part = MIMEBase("application", "pdf")
        part.set_payload(attachment_path.read_bytes())
        encoders.encode_base64(part)
        part.add_header("Content-Disposition", "attachment", filename=ascii_name)
        part.add_header("Content-Type", "application/pdf", name=ascii_name)
        msg.attach(part)

    envelope = [to_addr, *cc_addrs, *bcc_addrs]
    return msg, envelope, message_id


def _close_smtp_quietly(server: smtplib.SMTP | None) -> None:
    """Safely quit/close an SMTP client without raising on an already-disconnected socket."""
    if server is None:
        return
    try:
        server.quit()
    except Exception:
        try:
            server.close()
        except Exception:
            pass


def _send_via_starttls(
    sender_email: str,
    app_password: str,
    envelope_recipients: list[str],
    raw_bytes: bytes,
    ssl_context: ssl.SSLContext,
    timeout_seconds: float,
) -> None:
    server: smtplib.SMTP | None = None
    try:
        server = smtplib.SMTP(
            GMAIL_SMTP_HOST,
            GMAIL_STARTTLS_PORT,
            local_hostname="localhost",
            timeout=timeout_seconds,
        )
        server.ehlo()
        server.starttls(context=ssl_context)
        server.ehlo()
        server.login(sender_email, app_password)
        server.sendmail(sender_email, envelope_recipients, raw_bytes)
    finally:
        _close_smtp_quietly(server)


def _send_via_ssl(
    sender_email: str,
    app_password: str,
    envelope_recipients: list[str],
    raw_bytes: bytes,
    ssl_context: ssl.SSLContext,
    timeout_seconds: float,
) -> None:
    ssl_server: smtplib.SMTP_SSL | None = None
    try:
        ssl_server = smtplib.SMTP_SSL(
            GMAIL_SMTP_HOST,
            GMAIL_SSL_PORT,
            local_hostname="localhost",
            timeout=timeout_seconds,
            context=ssl_context,
        )
        ssl_server.ehlo()
        ssl_server.login(sender_email, app_password)
        ssl_server.sendmail(sender_email, envelope_recipients, raw_bytes)
    finally:
        _close_smtp_quietly(ssl_server)


def send_mime_message(
    msg: MIMEMultipart,
    envelope_recipients: list[str],
    settings: AppSettings,
    timeout_seconds: float = 30.0,
) -> str:
    """Send a MIME message via Gmail SMTP (587 STARTTLS primary, 465 SSL fallback + retry)."""
    config_errors = settings.validate_gmail()
    if config_errors:
        raise GmailDispatchError(" ".join(config_errors))

    ssl_context = ssl.create_default_context()
    raw_bytes = msg.as_bytes()
    message_id = str(msg.get("Message-ID", "")).strip()
    last_ssl_exc: Exception | None = None

    for attempt in range(1, 3):
        try:
            _send_via_starttls(
                settings.gmail_email,
                settings.gmail_app_password,
                envelope_recipients,
                raw_bytes,
                ssl_context,
                timeout_seconds,
            )
            logger.info("Sent email via STARTTLS (port 587) to %s", msg["To"])
            return message_id
        except smtplib.SMTPAuthenticationError as auth_exc:
            raise GmailDispatchError(f"Gmail SMTP authentication failed: {auth_exc}") from auth_exc
        except (OSError, smtplib.SMTPException, TimeoutError) as starttls_exc:
            logger.warning(
                "STARTTLS on port 587 failed (attempt %d/2: %s); falling back to SMTP_SSL on port 465.",
                attempt,
                starttls_exc,
            )

        try:
            _send_via_ssl(
                settings.gmail_email,
                settings.gmail_app_password,
                envelope_recipients,
                raw_bytes,
                ssl_context,
                timeout_seconds,
            )
            logger.info("Sent email via SMTP_SSL (port 465) to %s", msg["To"])
            return message_id
        except smtplib.SMTPAuthenticationError as auth_exc:
            raise GmailDispatchError(f"Gmail SMTP authentication failed: {auth_exc}") from auth_exc
        except (OSError, smtplib.SMTPException, TimeoutError) as ssl_exc:
            last_ssl_exc = ssl_exc
            if attempt < 2:
                logger.warning(
                    "SMTP_SSL attempt %d/2 disconnected (%s); waiting 8s before retry...",
                    attempt,
                    ssl_exc,
                )
                time.sleep(8.0)

    raise GmailDispatchError(
        f"Gmail SMTP dispatch failed on both port 587 and port 465: {last_ssl_exc}"
    ) from last_ssl_exc


def _prepare_attachment_pdf(
    source_resume: Path,
    job_description: str,
    candidate_profile: dict[str, Any],
    role: str,
    settings: AppSettings,
    customize_with_ai: bool,
    ai_client: AIClient | None = None,
) -> Path:
    """Produce a PDF resume ready for attachment (AI-tailored or converted from source)."""
    candidate_name = str(candidate_profile.get("name", "Candidate"))
    if customize_with_ai and settings.configured_ai_providers():
        result = customize_resume(
            source_resume_path=source_resume,
            job_description=job_description,
            candidate_profile=candidate_profile,
            settings=settings,
            candidate_role=role,
            ai_client=ai_client,
            convert_pdf=True,
        )
        if result.customized_pdf_path is not None:
            return result.customized_pdf_path

    if source_resume.suffix.lower() == ".pdf":
        return source_resume

    if source_resume.suffix.lower() == ".docx":
        out_pdf = settings.scratch_dir / build_timestamped_attachment_name(candidate_name, ".pdf")
        return convert_docx_to_pdf(source_resume, out_pdf)

    raise GmailDispatchError(f"Unsupported resume attachment format: {source_resume.name}")


def _remaining_daily_quota(settings: AppSettings, requested_limit: int | None) -> int:
    sent_today = count_emails_sent_today(settings.email_history_csv)
    daily_remaining = max(settings.daily_email_limit - sent_today, 0)
    if requested_limit is None:
        return daily_remaining
    return min(daily_remaining, max(requested_limit, 0))


def _ensure_english_pending_jds(
    pending_df: Any,
    settings: AppSettings,
    ai_client: AIClient | None = None,
) -> Any:
    """Translate any non-English job descriptions in pending/draft rows to English and persist."""
    if pending_df.empty:
        return pending_df

    df = pending_df.copy()
    for idx, row in df.iterrows():
        jd = str(row["job_description"])
        translated_jd, was_translated = translate_to_english_if_needed(
            jd, settings=settings, ai_client=ai_client
        )
        if was_translated:
            cleaned = " ".join(translated_jd.split())
            df.at[idx, "job_description"] = cleaned
            update_recruiter_job_description(
                recruiter_email=str(row["recruiter_email"]),
                new_job_description=cleaned,
                role=str(row["role"]),
                post_url=str(row["post_url"]) or None,
                recruiters_path=settings.recruiters_csv,
            )
    return df


def _filter_pending_for_candidate_fit(
    pending_df: Any,
    candidate_key: str,
    candidate_profile: dict[str, Any],
    target_roles: list[str],
) -> Any:
    """Strictly filter pending recruiter rows by candidate experience years and skill sets."""
    if pending_df.empty:
        return pending_df

    from linkedin_scraper import matches_experience_requirement, matches_skill_requirements

    role_cfg = dict(CANDIDATE_ROLES.get(candidate_key, {}))
    if target_roles and not role_cfg.get("search_roles"):
        role_cfg["search_roles"] = target_roles
    cand_exp = candidate_profile.get("experience", "")
    cand_skills = get_candidate_skills(candidate_profile, role_cfg)

    keep_indices = []
    for idx, row in pending_df.iterrows():
        jd = str(row["job_description"])
        exp_ok, _ = matches_experience_requirement(jd, cand_exp)
        if not exp_ok:
            continue
        skills_ok, _ = matches_skill_requirements(jd, cand_skills)
        if not skills_ok:
            continue
        keep_indices.append(idx)

    return pending_df.loc[keep_indices].reset_index(drop=True)


def preview_outreach(
    candidate_key: str,
    candidate_profile: dict[str, Any],
    target_roles: list[str],
    settings: AppSettings,
    limit: int | None = None,
    ai_client: AIClient | None = None,
) -> OutreachRunSummary:
    """TEST MODE: Build outreach email previews without sending or mutating databases."""
    candidate_name = str(candidate_profile.get("name", candidate_key)).strip()
    summary = OutreachRunSummary(mode="TEST", candidate_name=candidate_name)

    pending_df = get_pending_recruiters_for_candidate(
        candidate_name=candidate_name,
        target_roles=target_roles,
        recruiters_path=settings.recruiters_csv,
        history_path=settings.email_history_csv,
    )
    pending_df = _ensure_english_pending_jds(pending_df, settings, ai_client=ai_client)
    pending_df = _filter_pending_for_candidate_fit(
        pending_df, candidate_key, candidate_profile, target_roles
    )
    summary.eligible_count = len(pending_df)
    if pending_df.empty:
        return summary

    cap = _remaining_daily_quota(settings, limit)
    if cap == 0:
        summary.skipped_limit_count = len(pending_df)
        return summary

    to_process = pending_df.head(cap)
    summary.skipped_limit_count = max(len(pending_df) - len(to_process), 0)

    for _, row in to_process.iterrows():
        jd = str(row["job_description"])
        role = str(row["role"])
        keywords = extract_top_jd_keywords(jd, top_n=3)
        hook = build_dynamic_hook(keywords, role)
        subject = build_outreach_subject(candidate_profile, role, keywords)
        body = build_outreach_body(
            recruiter_name=str(row["recruiter_name"]),
            candidate_profile=candidate_profile,
            role=role,
            hook_sentence=hook,
            post_url=str(row["post_url"]),
            job_description=jd,
            matched_keywords=keywords,
        )
        to_addr, cc_list, bcc_list, _ = build_recipient_routing(
            str(row["recruiter_email"]), candidate_profile, settings
        )
        summary.previews.append(
            EmailPreview(
                candidate_key=candidate_key,
                candidate_name=candidate_name,
                recruiter_name=str(row["recruiter_name"]),
                recruiter_email=to_addr,
                role=role,
                post_url=str(row["post_url"]),
                subject=subject,
                body=body,
                matched_keywords=keywords,
                attachment_filename=build_timestamped_attachment_name(candidate_name, ".pdf"),
                to_addr=to_addr,
                cc_addrs=cc_list,
                bcc_addrs=bcc_list,
            )
        )

    return summary


def send_approved_outreach(
    candidate_key: str,
    candidate_profile: dict[str, Any],
    target_roles: list[str],
    settings: AppSettings,
    operator_approved: bool,
    limit: int | None = None,
    customize_with_ai: bool = True,
    ai_client: AIClient | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> OutreachRunSummary:
    """LIVE MODE: Dispatch approved outreach emails with duplicate checks and throttling."""
    if not operator_approved:
        raise GmailDispatchError("Live email dispatch aborted: explicit operator approval is required.")

    config_errors = settings.validate_gmail()
    if config_errors:
        raise GmailDispatchError(" ".join(config_errors))

    candidate_name = str(candidate_profile.get("name", candidate_key)).strip()
    source_resume = resolve_resume_path(candidate_profile)
    if source_resume is None:
        raise GmailDispatchError(
            f"No resume file found on disk for candidate '{candidate_name}'."
        )

    summary = OutreachRunSummary(mode="LIVE", candidate_name=candidate_name)
    pending_df = get_pending_recruiters_for_candidate(
        candidate_name=candidate_name,
        target_roles=target_roles,
        recruiters_path=settings.recruiters_csv,
        history_path=settings.email_history_csv,
    )
    pending_df = _ensure_english_pending_jds(pending_df, settings, ai_client=ai_client)
    pending_df = _filter_pending_for_candidate_fit(
        pending_df, candidate_key, candidate_profile, target_roles
    )
    summary.eligible_count = len(pending_df)
    if pending_df.empty:
        return summary

    cap = _remaining_daily_quota(settings, limit)
    if cap == 0:
        summary.skipped_limit_count = len(pending_df)
        return summary

    to_process = pending_df.head(cap)
    summary.skipped_limit_count = max(len(pending_df) - len(to_process), 0)
    send_delay = max(float(settings.email_send_delay_seconds or 0.0), MIN_LIVE_SEND_DELAY_SECONDS)

    for idx, (_, row) in enumerate(to_process.iterrows()):
        recruiter_email = normalize_email(str(row["recruiter_email"]))
        recruiter_name = str(row["recruiter_name"]).strip()
        role = str(row["role"]).strip()
        post_url = str(row["post_url"]).strip()
        jd = str(row["job_description"]).strip()

        if has_contacted_recruiter(recruiter_email, candidate_name, settings.email_history_csv):
            continue

        keywords = extract_top_jd_keywords(jd, top_n=3)
        hook = build_dynamic_hook(keywords, role)
        subject = build_outreach_subject(candidate_profile, role, keywords)
        body = build_outreach_body(
            recruiter_name=recruiter_name,
            candidate_profile=candidate_profile,
            role=role,
            hook_sentence=hook,
            post_url=post_url,
            job_description=jd,
            matched_keywords=keywords,
        )
        to_addr, cc_list, bcc_list, _ = build_recipient_routing(
            recruiter_email, candidate_profile, settings
        )
        attachment_name = build_timestamped_attachment_name(candidate_name, ".pdf")

        try:
            pdf_path = _prepare_attachment_pdf(
                source_resume=source_resume,
                job_description=jd,
                candidate_profile=candidate_profile,
                role=role,
                settings=settings,
                customize_with_ai=customize_with_ai,
                ai_client=ai_client,
            )
            msg, envelope, message_id = build_mime_email(
                sender_email=settings.gmail_email,
                to_addr=to_addr,
                cc_addrs=cc_list,
                bcc_addrs=bcc_list,
                subject=subject,
                body=body,
                attachment_path=pdf_path,
                attachment_filename=attachment_name,
            )
            send_mime_message(msg, envelope, settings)

            record_email_outreach(
                recruiter_name=recruiter_name,
                recruiter_email=recruiter_email,
                role=role,
                post_url=post_url,
                candidate=candidate_name,
                email_sent_status="sent",
                subject=subject,
                message_id=message_id,
                history_path=settings.email_history_csv,
            )
            update_recruiter_status(
                recruiter_email=recruiter_email,
                new_status="sent",
                role=role,
                post_url=post_url or None,
                recruiters_path=settings.recruiters_csv,
            )
            summary.sent_count += 1
            summary.previews.append(
                EmailPreview(
                    candidate_key=candidate_key,
                    candidate_name=candidate_name,
                    recruiter_name=recruiter_name,
                    recruiter_email=to_addr,
                    role=role,
                    post_url=post_url,
                    subject=subject,
                    body=body,
                    matched_keywords=keywords,
                    attachment_filename=attachment_name,
                    to_addr=to_addr,
                    cc_addrs=cc_list,
                    bcc_addrs=bcc_list,
                )
            )
        except Exception as exc:
            logger.error("Failed sending outreach to %s for %s: %s", recruiter_email, candidate_name, exc)
            record_email_outreach(
                recruiter_name=recruiter_name,
                recruiter_email=recruiter_email,
                role=role,
                post_url=post_url,
                candidate=candidate_name,
                email_sent_status="failed",
                subject=subject,
                message_id="",
                history_path=settings.email_history_csv,
            )
            update_recruiter_status(
                recruiter_email=recruiter_email,
                new_status="failed",
                role=role,
                post_url=post_url or None,
                recruiters_path=settings.recruiters_csv,
            )
            summary.failed_count += 1
            summary.errors.append(f"{recruiter_email}: {exc}")

        if idx < len(to_process) - 1 and send_delay > 0:
            sleep_fn(send_delay)

    return summary
