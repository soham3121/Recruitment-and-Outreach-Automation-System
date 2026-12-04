"""Unit tests for Phase 3 LinkedIn authentication, filtering, and scraping modules."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import db_manager
from linkedin_login import (
    _is_session_json_well_formed,
    is_authenticated_url,
    is_challenge_url,
    validate_session,
)
from linkedin_scraper import (
    JobOpportunityProvider,
    ScrapeSummary,
    build_search_query,
    build_search_url,
    clean_post_url,
    detect_job_domain_mismatch,
    extract_emails,
    is_bench_marketing_post,
    is_usa_job,
    matches_strict_filter,
    scrape_candidate_opportunities,
)


def test_url_and_session_validation(tmp_path: Path) -> None:
    assert is_authenticated_url("https://www.linkedin.com/feed/") is True
    assert is_authenticated_url("https://www.linkedin.com/login") is False
    assert is_authenticated_url("https://www.linkedin.com/checkpoint/challenge/123") is False
    assert is_challenge_url("https://www.linkedin.com/checkpoint/challenge/123") is True
    assert is_challenge_url("https://www.linkedin.com/feed/") is False

    missing = tmp_path / "missing_session.json"
    ok, _ = _is_session_json_well_formed(missing)
    assert ok is False
    status = validate_session(missing)
    assert status.valid is False
    assert status.requires_manual_login is True

    empty_cookies = tmp_path / "empty.json"
    empty_cookies.write_text(json.dumps({"cookies": []}), encoding="utf-8")
    ok, _ = _is_session_json_well_formed(empty_cookies)
    assert ok is False

    valid_json = tmp_path / "valid.json"
    valid_json.write_text(json.dumps({"cookies": [{"name": "li_at", "value": "redacted"}]}), encoding="utf-8")
    ok, _ = _is_session_json_well_formed(valid_json)
    assert ok is True


def test_search_query_and_url_builders() -> None:
    query = build_search_query("Java Developer")
    assert query == 'Java Developer + C2C -hotlist -fulltime -"available consultants" -Bench'

    url = build_search_url(query)
    assert "linkedin.com/search/results/content/" in url
    assert "103644278" in url
    assert "past-24h" in url
    assert "date_posted" in url

    cleaned = clean_post_url(
        "https://www.linkedin.com/posts/recruiter_c2c-activity-12345/?utm_source=share&rcm=abc"
    )
    assert cleaned == "https://www.linkedin.com/posts/recruiter_c2c-activity-12345/"


def test_email_extraction_mailto_and_regex() -> None:
    html = (
        '<div>Contact <a href="mailto:Recruiter.One@StaffingUS.com?subject=Java">email</a>'
        "<span>or</span><span>backup_hr@vendor-corp.io</span>"
        '<img src="avatar@2x.png"></div>'
    )
    emails = extract_emails("Fallback text backup_hr@vendor-corp.io", html_fragment=html)
    assert emails == ["recruiter.one@staffingus.com", "backup_hr@vendor-corp.io"]


def test_location_and_bench_filters() -> None:
    assert is_usa_job("Hiring Java Developer C2C in Dallas, TX. Send resume to hr@us.com") is True
    assert is_usa_job("Urgent React C2C requirement - Remote US only (EST)") is True
    # Ensure 'uk' does not falsely match inside 'outlook'
    assert is_usa_job("Send resume via Outlook for Austin, TX C2C role") is True
    assert is_usa_job("Hiring Java Developer in Pune, India - C2C") is False
    assert is_usa_job("Contract role in Toronto, Canada") is False
    assert is_usa_job("Generic Java Developer requirement") is False

    assert is_bench_marketing_post("I have 5 Java consultants on my bench available for C2C") is True
    assert is_bench_marketing_post("Urgent Direct Client C2C requirement for Java Developer") is False


def test_domain_mismatch_and_strict_filter() -> None:
    mismatch, _ = detect_job_domain_mismatch(
        "Role: QA Engineer (Selenium / Manual Testing)\nLocation: Chicago, IL\nC2C",
        target_roles=["React Developer", "Frontend Engineer"],
    )
    assert mismatch is True

    aligned, _ = detect_job_domain_mismatch(
        "Title: Senior React Developer\nLocation: Atlanta, GA\nC2C contract",
        target_roles=["React Developer", "Frontend Engineer"],
    )
    assert aligned is False

    decision_ok = matches_strict_filter(
        "Hiring React Developer | Dallas, TX | 6+ months C2C | Send resume to talent@usstaff.com",
        target_roles=["React Developer", "Frontend Engineer"],
    )
    assert decision_ok.accepted is True
    assert decision_ok.status == "pending"

    decision_bench = matches_strict_filter(
        "Marketing my consultant for React Developer C2C in Dallas, TX",
        target_roles=["React Developer"],
    )
    assert decision_bench.accepted is False

    decision_mismatch = matches_strict_filter(
        "Hiring Salesforce Admin / SFDC Developer | C2C | New York, NY",
        target_roles=["Java Developer"],
    )
    assert decision_mismatch.accepted is False
    assert decision_mismatch.status == "mismatched_role"


class _MockProvider(JobOpportunityProvider):
    def search_role(
        self,
        role: str,
        target_roles,
        exclusion_keywords=None,
        recruiters_path: Path | None = None,
    ) -> ScrapeSummary:
        inserted, skipped = db_manager.add_recruiter_records(
            [
                {
                    "recruiter_name": "Sam Recruiter",
                    "recruiter_email": "sam@usjobs.com",
                    "role": role,
                    "post_url": f"https://www.linkedin.com/posts/{role.lower().replace(' ', '-')}",
                    "job_description": f"Hiring {role} C2C in Austin, TX",
                    "email_sent_status": "pending",
                }
            ],
            recruiters_path=recruiters_path,
        )
        return ScrapeSummary(
            role=role,
            cards_scanned=3,
            emails_extracted=1,
            accepted_count=1,
            inserted_count=inserted,
            duplicates_skipped=skipped,
        )


def test_scrape_candidate_opportunities_provider_pipeline(tmp_path: Path) -> None:
    rec_csv = tmp_path / "recruiters.csv"
    db_manager.init_databases(rec_csv, tmp_path / "history.csv")

    provider = _MockProvider()
    summaries = scrape_candidate_opportunities(
        provider=provider,
        search_roles=["React Developer", "Frontend Engineer"],
        recruiters_path=rec_csv,
    )
    assert len(summaries) == 2
    assert sum(s.inserted_count for s in summaries) == 2

    # Second run deduplicates existing records
    summaries_dup = scrape_candidate_opportunities(
        provider=provider,
        search_roles=["React Developer", "Frontend Engineer"],
        recruiters_path=rec_csv,
    )
    assert sum(s.inserted_count for s in summaries_dup) == 0
    assert sum(s.duplicates_skipped for s in summaries_dup) == 2
