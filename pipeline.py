"""Automated multi-candidate batch pipeline orchestrator (Option 8)."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import Any

from client_config import (
    CANDIDATE_ROLES,
    CLIENTS,
    DEFAULT_EXCLUSION_KEYWORDS,
    reload_candidates,
    resolve_resume_path,
    validate_candidate_profile,
)
from db_manager import count_emails_sent_today
from gmail_sender import preview_outreach, send_approved_outreach
from linkedin_login import validate_session
from linkedin_scraper import (
    JobOpportunityProvider,
    PlaywrightLinkedInProvider,
    scrape_candidate_opportunities,
)
from logger_util import get_logger
from settings import AppSettings

logger = get_logger("pipeline")


@dataclass
class CandidatePipelineResult:
    """Execution summary for one candidate in the batch pipeline."""

    candidate_key: str
    candidate_name: str
    scraped_inserted: int = 0
    eligible_pending: int = 0
    emails_sent: int = 0
    emails_previewed: int = 0
    emails_failed: int = 0
    skipped_reason: str = ""
    errors: list[str] = field(default_factory=list)


@dataclass
class FullPipelineResult:
    """Aggregated outcome across all candidates in Option 8."""

    mode: str
    global_daily_limit: int
    candidate_results: list[CandidatePipelineResult] = field(default_factory=list)
    session_error: str = ""


def run_full_pipeline(
    settings: AppSettings,
    mode: str = "TEST",
    global_daily_limit: int | None = None,
    run_scraper: bool = True,
    customize_with_ai: bool = True,
    operator_approved: bool = False,
    scraper_provider: JobOpportunityProvider | None = None,
    skip_session_validation: bool = False,
) -> FullPipelineResult:
    """Run the end-to-end C2C pipeline across all registered candidates."""
    normalized_mode = mode.strip().upper()
    if normalized_mode not in {"TEST", "LIVE"}:
        raise ValueError(f"Unsupported pipeline mode: {mode}")

    if normalized_mode == "LIVE" and not operator_approved:
        raise RuntimeError("LIVE batch pipeline requires explicit operator approval.")

    limit = settings.daily_email_limit if global_daily_limit is None else max(global_daily_limit, 0)
    pipeline_result = FullPipelineResult(mode=normalized_mode, global_daily_limit=limit)

    reload_candidates()
    if not CLIENTS:
        return pipeline_result

    provider = scraper_provider
    if run_scraper and provider is None:
        if not skip_session_validation:
            session_status = validate_session(settings.session_file, headless=True)
            if not session_status.valid:
                pipeline_result.session_error = session_status.reason
                return pipeline_result
        provider = PlaywrightLinkedInProvider(
            session_path=settings.session_file,
            headless=True,
            max_posts_per_session=settings.linkedin_max_posts_per_run,
            min_delay_seconds=settings.linkedin_min_delay_seconds,
            max_delay_seconds=settings.linkedin_max_delay_seconds,
            role_cooldown_seconds=settings.linkedin_role_cooldown_seconds,
        )

    remaining_session_roles = sum(
        len([r for r in CANDIDATE_ROLES.get(k, {}).get("search_roles", []) if str(r).strip()])
        for k in CLIENTS
    )

    with ExitStack() as stack:
        if provider is not None:
            stack.enter_context(provider)

        for key, profile in CLIENTS.items():
            cand_name = str(profile.get("name", key)).strip()
            role_cfg = CANDIDATE_ROLES.get(key, {})
            cand_res = CandidatePipelineResult(candidate_key=key, candidate_name=cand_name)

            errors, _ = validate_candidate_profile(key, profile, role_cfg)
            if errors:
                cand_res.skipped_reason = "; ".join(errors)
                pipeline_result.candidate_results.append(cand_res)
                remaining_session_roles = max(
                    remaining_session_roles - len(role_cfg.get("search_roles", [])), 0
                )
                continue

            if normalized_mode == "LIVE" and resolve_resume_path(profile) is None:
                cand_res.skipped_reason = "Resume file not found on disk."
                pipeline_result.candidate_results.append(cand_res)
                remaining_session_roles = max(
                    remaining_session_roles - len(role_cfg.get("search_roles", [])), 0
                )
                continue

            search_roles = role_cfg.get("search_roles", [])
            exclusions = role_cfg.get("exclusion_keywords", DEFAULT_EXCLUSION_KEYWORDS)

            if run_scraper and provider is not None and search_roles:
                try:
                    scrape_summaries = scrape_candidate_opportunities(
                        provider=provider,
                        search_roles=search_roles,
                        exclusion_keywords=exclusions,
                        recruiters_path=settings.recruiters_csv,
                        remaining_session_roles=remaining_session_roles,
                    )
                    cand_res.scraped_inserted = sum(s.inserted_count for s in scrape_summaries)
                except Exception as exc:
                    logger.error("Scraper step failed for %s: %s", cand_name, exc)
                    cand_res.errors.append(f"Scrape failed: {exc}")
            remaining_session_roles = max(remaining_session_roles - len(search_roles), 0)

            if normalized_mode == "TEST":
                outreach_res = preview_outreach(
                    candidate_key=key,
                    candidate_profile=profile,
                    target_roles=search_roles,
                    settings=settings,
                    limit=limit,
                )
                cand_res.eligible_pending = outreach_res.eligible_count
                cand_res.emails_previewed = len(outreach_res.previews)
            else:
                sent_today = count_emails_sent_today(settings.email_history_csv)
                remaining = max(limit - sent_today, 0)
                if remaining == 0:
                    cand_res.skipped_reason = f"Global daily limit ({limit}) reached."
                    pipeline_result.candidate_results.append(cand_res)
                    continue

                outreach_res = send_approved_outreach(
                    candidate_key=key,
                    candidate_profile=profile,
                    target_roles=search_roles,
                    settings=settings,
                    operator_approved=True,
                    limit=remaining,
                    customize_with_ai=customize_with_ai,
                )
                cand_res.eligible_pending = outreach_res.eligible_count
                cand_res.emails_sent = outreach_res.sent_count
                cand_res.emails_failed = outreach_res.failed_count
                cand_res.errors.extend(outreach_res.errors)

            pipeline_result.candidate_results.append(cand_res)

    return pipeline_result
