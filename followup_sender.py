"""Threaded follow-up automation preserving Gmail In-Reply-To / References headers."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence

from ai_client import AIClient, AIProviderError
from client_config import CLIENTS, reload_candidates, resolve_resume_path
from db_manager import (
    get_followup_eligible_records,
    increment_followup_record,
    load_recruiters,
    normalize_email,
)
from gmail_sender import (
    GmailDispatchError,
    build_mime_email,
    build_recipient_routing,
    build_timestamped_attachment_name,
    extract_top_jd_keywords,
    send_mime_message,
)
from logger_util import get_logger
from resume_customizer import convert_docx_to_pdf
from settings import AppSettings

logger = get_logger("followup_sender")


@dataclass(frozen=True)
class FollowupPreview:
    """Prepared threaded follow-up message preview."""

    candidate_name: str
    recruiter_name: str
    recruiter_email: str
    role: str
    subject: str
    in_reply_to: str
    body: str
    attachment_filename: str
    original_timestamp: str


@dataclass
class FollowupRunSummary:
    """Outcome summary for a follow-up preview or dispatch run."""

    mode: str  # "TEST" or "LIVE"
    eligible_count: int = 0
    sent_count: int = 0
    failed_count: int = 0
    previews: list[FollowupPreview] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def build_followup_subject(original_subject: str) -> str:
    """Prepend 'Re: ' to original subject unless already present."""
    cleaned = " ".join((original_subject or "").split())
    if not cleaned:
        return "Re: Follow-up on C2C Opportunity"
    if cleaned.lower().startswith("re:"):
        return cleaned
    return f"Re: {cleaned}"


def _lookup_job_description(
    recruiter_email: str,
    role: str,
    post_url: str,
    recruiters_path: Path,
) -> str:
    """Fetch job_description text from recruiters.csv for contextual follow-up pitches."""
    df = load_recruiters(recruiters_path)
    if df.empty:
        return ""

    email_norm = normalize_email(recruiter_email)
    mask = df["recruiter_email"].str.strip().str.lower() == email_norm
    if post_url.strip():
        url_mask = mask & (df["post_url"].str.strip() == post_url.strip())
        if url_mask.any():
            return str(df.loc[url_mask].iloc[0]["job_description"])
    if role.strip():
        role_mask = mask & (df["role"].str.strip().str.lower() == role.strip().lower())
        if role_mask.any():
            return str(df.loc[role_mask].iloc[0]["job_description"])
    if mask.any():
        return str(df.loc[mask].iloc[0]["job_description"])
    return ""


def _resolve_candidate_profile(candidate_name: str) -> dict[str, Any]:
    """Find candidate profile by display name or key in client_config."""
    reload_candidates()
    target = candidate_name.strip().lower()
    for key, profile in CLIENTS.items():
        if key.lower() == target or str(profile.get("name", "")).strip().lower() == target:
            return profile
    return {"name": candidate_name, "email": "", "resume_candidates": []}


def generate_value_proposition(
    candidate_profile: dict[str, Any],
    role: str,
    job_description: str,
    settings: AppSettings,
    ai_client: AIClient | None = None,
    provider_order: Sequence[str] = ("openrouter", "gemini", "groq"),
) -> str:
    """Generate a concise 1-2 sentence value proposition linking candidate skills to the JD."""
    keywords = extract_top_jd_keywords(job_description, top_n=4)
    cand_name = str(candidate_profile.get("name", "The candidate")).strip()
    experience = str(candidate_profile.get("experience", "")).strip()

    if settings.configured_ai_providers():
        client = ai_client or AIClient(settings)
        system_prompt = (
            "You write brief, factual C2C follow-up pitches for IT staffing. "
            "Write ONLY 1 to 2 concise sentences connecting the candidate's existing role "
            "and technologies to the job description. Never invent skills or experience."
        )
        user_prompt = (
            f"Candidate: {cand_name}\n"
            f"Experience: {experience or 'Experienced'}\n"
            f"Target Role: {role}\n"
            f"Matched JD Keywords: {', '.join(keywords) or role}\n"
            f"Job Description Excerpt:\n{job_description[:1200]}"
        )
        try:
            resp = client.generate_text(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                provider_order=provider_order,
                temperature=0.3,
            )
            cleaned = " ".join(resp.raw_text.split())
            if cleaned:
                return cleaned
        except AIProviderError as exc:
            logger.warning("AI value proposition failed (%s); using deterministic pitch.", exc)

    kw_text = ", ".join(keywords[:3]) if keywords else role
    exp_phrase = f" with {experience} of experience" if experience else ""
    return (
        f"{cand_name}{exp_phrase} brings strong hands-on expertise in {kw_text}, "
        f"aligning closely with your {role} requirement and ready for immediate C2C onboarding."
    )


def build_followup_body(
    recruiter_name: str,
    candidate_profile: dict[str, Any],
    role: str,
    value_proposition: str,
) -> str:
    """Compose a polite, threaded follow-up email body."""
    clean_recruiter = " ".join((recruiter_name or "").split())
    first_name = clean_recruiter.split()[0] if clean_recruiter else ""
    greeting = f"Hi {first_name}," if first_name else "Hello,"
    cand_name = str(candidate_profile.get("name", "")).strip() or "our consultant"
    availability = str(candidate_profile.get("availability", "Immediate")).strip()
    work_auth = str(candidate_profile.get("work_auth", "")).strip()

    lines = [
        greeting,
        "",
        f"Following up on my previous note regarding your {role} C2C opening.",
        value_proposition,
        "",
        f"Availability: {availability}" + (f" | Work Authorization: {work_auth}" if work_auth else ""),
        "I have re-attached the resume for convenience. Please let me know if this profile fits your requirement.",
        "",
        "Best regards,",
        cand_name,
    ]
    return "\n".join(lines)


def _resolve_followup_pdf(
    candidate_profile: dict[str, Any],
    settings: AppSettings,
) -> Path | None:
    """Resolve candidate resume as PDF (converting DOCX via Word COM if needed)."""
    source = resolve_resume_path(candidate_profile)
    if source is None:
        return None
    if source.suffix.lower() == ".pdf":
        return source
    if source.suffix.lower() == ".docx":
        cand_name = str(candidate_profile.get("name", "Candidate"))
        out_pdf = settings.scratch_dir / build_timestamped_attachment_name(cand_name, ".pdf")
        return convert_docx_to_pdf(source, out_pdf)
    return None


def preview_followups(
    settings: AppSettings,
    followup_days: int | None = None,
    max_followups: int | None = None,
    ai_client: AIClient | None = None,
    now: datetime | None = None,
) -> FollowupRunSummary:
    """Preview eligible threaded follow-ups without sending emails or mutating history."""
    days = settings.followup_days if followup_days is None else followup_days
    max_cnt = settings.followup_max_count if max_followups is None else max_followups

    eligible_df = get_followup_eligible_records(
        followup_days=days,
        max_followups=max_cnt,
        history_path=settings.email_history_csv,
        now=now,
    )
    summary = FollowupRunSummary(mode="TEST", eligible_count=len(eligible_df))
    if eligible_df.empty:
        return summary

    for _, row in eligible_df.iterrows():
        cand_name = str(row["candidate"])
        profile = _resolve_candidate_profile(cand_name)
        role = str(row["role"])
        recruiter_email = normalize_email(str(row["recruiter_email"]))
        jd = _lookup_job_description(
            recruiter_email,
            role,
            str(row["post_url"]),
            settings.recruiters_csv,
        )
        pitch = generate_value_proposition(profile, role, jd, settings, ai_client=ai_client)
        subject = build_followup_subject(str(row["subject"]))
        body = build_followup_body(str(row["recruiter_name"]), profile, role, pitch)
        summary.previews.append(
            FollowupPreview(
                candidate_name=cand_name,
                recruiter_name=str(row["recruiter_name"]),
                recruiter_email=recruiter_email,
                role=role,
                subject=subject,
                in_reply_to=str(row["message_id"]).strip(),
                body=body,
                attachment_filename=build_timestamped_attachment_name(cand_name, ".pdf"),
                original_timestamp=str(row["timestamp"]),
            )
        )
    return summary


def send_followups(
    settings: AppSettings,
    operator_approved: bool,
    followup_days: int | None = None,
    max_followups: int | None = None,
    ai_client: AIClient | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    now: datetime | None = None,
) -> FollowupRunSummary:
    """Send threaded follow-up emails for eligible unanswered outreach records."""
    if not operator_approved:
        raise GmailDispatchError("Follow-up dispatch aborted: explicit operator approval is required.")

    config_errors = settings.validate_gmail()
    if config_errors:
        raise GmailDispatchError(" ".join(config_errors))

    days = settings.followup_days if followup_days is None else followup_days
    max_cnt = settings.followup_max_count if max_followups is None else max_followups

    eligible_df = get_followup_eligible_records(
        followup_days=days,
        max_followups=max_cnt,
        history_path=settings.email_history_csv,
        now=now,
    )
    summary = FollowupRunSummary(mode="LIVE", eligible_count=len(eligible_df))
    if eligible_df.empty:
        return summary

    for idx, (_, row) in enumerate(eligible_df.iterrows()):
        cand_name = str(row["candidate"])
        profile = _resolve_candidate_profile(cand_name)
        recruiter_name = str(row["recruiter_name"])
        recruiter_email = normalize_email(str(row["recruiter_email"]))
        role = str(row["role"])
        original_msg_id = str(row["message_id"]).strip()
        subject = build_followup_subject(str(row["subject"]))

        try:
            jd = _lookup_job_description(
                recruiter_email,
                role,
                str(row["post_url"]),
                settings.recruiters_csv,
            )
            pitch = generate_value_proposition(profile, role, jd, settings, ai_client=ai_client)
            body = build_followup_body(recruiter_name, profile, role, pitch)

            pdf_path = _resolve_followup_pdf(profile, settings)
            if pdf_path is None:
                raise GmailDispatchError(
                    f"No resume file found on disk to re-attach for '{cand_name}'."
                )

            to_addr, cc_list, bcc_list, _ = build_recipient_routing(
                recruiter_email, profile, settings
            )
            attachment_name = build_timestamped_attachment_name(cand_name, ".pdf")
            msg, envelope, _ = build_mime_email(
                sender_email=settings.gmail_email,
                to_addr=to_addr,
                cc_addrs=cc_list,
                bcc_addrs=bcc_list,
                subject=subject,
                body=body,
                attachment_path=pdf_path,
                attachment_filename=attachment_name,
                in_reply_to=original_msg_id,
                references=original_msg_id,
            )
            send_mime_message(msg, envelope, settings)

            increment_followup_record(
                recruiter_email=recruiter_email,
                candidate=cand_name,
                message_id=original_msg_id,
                history_path=settings.email_history_csv,
            )
            summary.sent_count += 1
            summary.previews.append(
                FollowupPreview(
                    candidate_name=cand_name,
                    recruiter_name=recruiter_name,
                    recruiter_email=recruiter_email,
                    role=role,
                    subject=subject,
                    in_reply_to=original_msg_id,
                    body=body,
                    attachment_filename=attachment_name,
                    original_timestamp=str(row["timestamp"]),
                )
            )
        except Exception as exc:
            logger.error("Follow-up failed for %s (%s): %s", recruiter_email, cand_name, exc)
            summary.failed_count += 1
            summary.errors.append(f"{recruiter_email} ({cand_name}): {exc}")

        if idx < len(eligible_df) - 1 and settings.email_send_delay_seconds > 0:
            sleep_fn(settings.email_send_delay_seconds)

    return summary
