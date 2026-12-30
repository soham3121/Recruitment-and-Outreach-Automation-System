"""Unit tests for Phase 7 analytics dashboard and full batch pipeline."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import analytics
import client_config
import db_manager
import gmail_sender
import pipeline
from linkedin_scraper import JobOpportunityProvider, ScrapeSummary
from settings import AppSettings


def _make_settings(tmp_path: Path, daily_limit: int = 5) -> AppSettings:
    return AppSettings(
        gmail_email="sender@gmail.com",
        gmail_app_password="wxyz qrst uvwx yzab",
        team_lead_email="",
        admin_bcc_email="",
        cc_candidate_on_outreach=True,
        gemini_api_key="",
        gemini_model="gemini-2.0-flash",
        groq_api_key="",
        groq_model="llama-3.3-70b-versatile",
        openrouter_api_key="",
        openrouter_model="meta-llama/llama-3.3-70b-instruct:free",
        daily_email_limit=daily_limit,
        email_send_delay_seconds=0.0,
        followup_days=7,
        followup_max_count=1,
        imap_default_lookback_days=30,
        log_level="INFO",
        session_file=tmp_path / "session.json",
        recruiters_csv=tmp_path / "recruiters.csv",
        email_history_csv=tmp_path / "email_sent_history.csv",
        clients_dir=tmp_path / "clients",
        scratch_dir=tmp_path / "scratch",
        analytics_report_html=tmp_path / "analytics_report.html",
    )


def test_analytics_metrics_and_html_export(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path)
    db_manager.init_databases(cfg.recruiters_csv, cfg.email_history_csv)

    db_manager.add_recruiter_records(
        [
            {
                "recruiter_name": "Alice",
                "recruiter_email": "alice@us.com",
                "role": "React Developer",
                "post_url": "https://linkedin.com/posts/1",
                "job_description": "React C2C",
                "email_sent_status": "sent",
            },
            {
                "recruiter_name": "Bob",
                "recruiter_email": "bob@us.com",
                "role": "Java Developer",
                "post_url": "https://linkedin.com/posts/2",
                "job_description": "Java C2C",
                "email_sent_status": "pending",
            },
            {
                "recruiter_name": "Skip",
                "recruiter_email": "skip@us.com",
                "role": "QA Engineer",
                "post_url": "https://linkedin.com/posts/3",
                "job_description": "QA",
                "email_sent_status": "mismatched_role",
            },
        ],
        recruiters_path=cfg.recruiters_csv,
    )

    db_manager.record_email_outreach(
        recruiter_name="Alice",
        recruiter_email="alice@us.com",
        role="React Developer",
        post_url="https://linkedin.com/posts/1",
        candidate="Jane <Script>",
        email_sent_status="sent",
        subject="Subj",
        message_id="<m1@gmail.com>",
        history_path=cfg.email_history_csv,
    )
    db_manager.increment_followup_record(
        "alice@us.com", "Jane <Script>", "<m1@gmail.com>", history_path=cfg.email_history_csv
    )
    db_manager.mark_replies_detected(["alice@us.com"], history_path=cfg.email_history_csv)

    metrics, out_html = analytics.generate_analytics_report(cfg)
    assert out_html.exists()
    assert metrics.total_recruiters_discovered == 3
    assert metrics.total_relevant_posts == 2
    assert metrics.total_emails_sent == 1
    assert metrics.pending_emails == 1
    assert metrics.recruiter_replies == 1
    assert metrics.total_followups_sent == 1
    assert metrics.reply_rate_pct == 100.0
    assert len(metrics.candidate_stats) == 1

    html_content = out_html.read_text(encoding="utf-8")
    assert "C2C Recruitment &amp; Outreach Analytics" in html_content
    assert "Jane &lt;Script&gt;" in html_content
    assert "<script>" not in html_content.replace("<script>\n    (function ()", "")


class _StubScraperProvider(JobOpportunityProvider):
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
                    "recruiter_name": "Sam",
                    "recruiter_email": f"sam.{role.split()[0].lower()}@us.com",
                    "role": role,
                    "post_url": f"https://linkedin.com/posts/{role.lower().replace(' ', '-')}",
                    "job_description": f"Hiring {role} with React and AWS in Dallas, TX",
                }
            ],
            recruiters_path=recruiters_path,
        )
        return ScrapeSummary(role=role, cards_scanned=1, emails_extracted=1, accepted_count=1, inserted_count=inserted, duplicates_skipped=skipped)


def test_full_pipeline_test_and_live_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_settings(tmp_path, daily_limit=1)
    db_manager.init_databases(cfg.recruiters_csv, cfg.email_history_csv)

    resume_pdf = tmp_path / "cand.pdf"
    resume_pdf.write_bytes(b"%PDF-1.4 mock")

    cand_json = tmp_path / "candidates.json"
    client_config.CANDIDATES_JSON_PATH = cand_json
    client_config.CANDIDATE_ROLES.clear()
    client_config.CLIENTS.clear()
    client_config.upsert_candidate(
        "cand_one",
        {
            "name": "Cand One",
            "email": "one@example.com",
            "phone": "555-1111",
            "linkedin": "https://linkedin.com/in/one",
            "location": "Dallas, TX",
            "relocation": "Yes",
            "work_auth": "USC",
            "availability": "Immediate",
            "experience": "5 Years",
            "resume_candidates": [str(resume_pdf)],
        },
        {"primary_role": "React Developer", "search_roles": ["React Developer"], "skills": ["React", "AWS"]},
        config_path=cand_json,
    )
    client_config.upsert_candidate(
        "cand_two",
        {
            "name": "Cand Two",
            "email": "two@example.com",
            "phone": "555-2222",
            "linkedin": "https://linkedin.com/in/two",
            "location": "Austin, TX",
            "relocation": "Yes",
            "work_auth": "H1B",
            "availability": "Immediate",
            "experience": "6 Years",
            "resume_candidates": [str(resume_pdf)],
        },
        {"primary_role": "Java Developer", "search_roles": ["Java Developer"], "skills": ["Java", "React", "AWS"]},
        config_path=cand_json,
    )

    monkeypatch.setattr(
        gmail_sender,
        "send_mime_message",
        lambda msg, env, settings: str(msg["Message-ID"]),
    )

    # TEST MODE
    test_res = pipeline.run_full_pipeline(
        settings=cfg,
        mode="TEST",
        global_daily_limit=5,
        run_scraper=True,
        scraper_provider=_StubScraperProvider(),
        skip_session_validation=True,
    )
    assert len(test_res.candidate_results) == 2
    assert sum(c.emails_previewed for c in test_res.candidate_results) == 2
    assert db_manager.load_email_history(cfg.email_history_csv).empty

    # LIVE MODE with global_daily_limit=1 -> first candidate sends 1, second hits global limit
    live_res = pipeline.run_full_pipeline(
        settings=cfg,
        mode="LIVE",
        global_daily_limit=1,
        run_scraper=False,
        customize_with_ai=False,
        operator_approved=True,
    )
    assert live_res.candidate_results[0].emails_sent == 1
    assert "Global daily limit (1) reached." in live_res.candidate_results[1].skipped_reason


def test_strict_experience_and_skill_matching() -> None:
    from linkedin_scraper import matches_strict_filter

    # Rejects when post requires 10+ years and candidate has 4+ Years
    high_exp_post = (
        "Urgent C2C Hiring: Senior Data Scientist in Dallas, TX. "
        "Experience: 10+ years. Skills: Python, SQL, PyTorch, AWS."
    )
    decision_exp = matches_strict_filter(
        high_exp_post,
        target_roles=["Data Scientist"],
        candidate_experience="4+ Years",
        candidate_skills={"Python", "SQL", "PyTorch", "AWS"},
    )
    assert not decision_exp.accepted
    assert "Experience mismatch" in decision_exp.reason

    # Rejects when post skills don't match candidate's skill set
    wrong_skills_post = (
        "Urgent C2C Hiring: Data Engineer in Dallas, TX. "
        "4+ years experience. Must have Oracle, PL/SQL, Workday, Informatica, Snowflake."
    )
    decision_skill = matches_strict_filter(
        wrong_skills_post,
        target_roles=["Data Scientist"],
        candidate_experience="4+ Years",
        candidate_skills={"Python", "SQL", "PyTorch", "Scikit-learn", "AWS"},
    )
    assert not decision_skill.accepted
    assert "Skill mismatch" in decision_skill.reason

    # Accepts when both years of experience and skill set strictly match
    matching_post = (
        "Urgent C2C Hiring: Data Scientist in Dallas, TX. "
        "3-5 years experience required. Skills: Python, SQL, PyTorch, Scikit-learn, AWS."
    )
    decision_ok = matches_strict_filter(
        matching_post,
        target_roles=["Data Scientist"],
        candidate_experience="4+ Years",
        candidate_skills={"Python", "SQL", "PyTorch", "Scikit-learn", "AWS"},
    )
    assert decision_ok.accepted


def test_non_english_jd_translation_for_draft_and_scraped_posts(tmp_path: Path) -> None:
    from ai_client import is_likely_english, translate_to_english_if_needed

    assert is_likely_english("Hiring Senior React Developer in Dallas, TX with 5+ years experience.")
    assert not is_likely_english(
        "Buscamos Desarrollador React para contrato remoto en Estados Unidos con 4 años de experiencia."
    )

    cfg = _make_settings(tmp_path)
    db_manager.init_databases(cfg.recruiters_csv, cfg.email_history_csv)
    db_manager.add_recruiter_records(
        [
            {
                "recruiter_name": "Carlos",
                "recruiter_email": "carlos@us.com",
                "role": "React Developer",
                "post_url": "https://linkedin.com/posts/es-1",
                "job_description": "Buscamos Desarrollador React para contrato C2C en Dallas, TX con 4 años de experiencia y TypeScript.",
                "email_sent_status": "pending",
            }
        ],
        recruiters_path=cfg.recruiters_csv,
    )

    class _FakeTranslatorAI:
        def __init__(self, settings: AppSettings) -> None:
            self.settings = settings

        def translate_to_english(self, text: str) -> str:
            return (
                "Looking for React Developer for C2C contract in Dallas, TX "
                "with 4 years of experience and TypeScript."
            )

    # Ensure translation helper works directly
    translated, did_translate = translate_to_english_if_needed(
        "Buscamos Desarrollador React con 4 años de experiencia.",
        ai_client=_FakeTranslatorAI(cfg),  # type: ignore[arg-type]
    )
    assert did_translate is True
    assert "4 years of experience" in translated

    # Fake settings with AI key active for _FakeTranslatorAI
    cfg_with_ai = AppSettings(
        **{**cfg.__dict__, "gemini_api_key": "test-key"}
    )
    preview = gmail_sender.preview_outreach(
        candidate_key="cand_one",
        candidate_profile={
            "name": "Cand One",
            "email": "one@example.com",
            "phone": "555-1111",
            "location": "Dallas, TX",
            "relocation": "Yes",
            "work_auth": "USC",
            "availability": "Immediate",
            "experience": "5 Years",
        },
        target_roles=["React Developer"],
        settings=cfg_with_ai,
        ai_client=_FakeTranslatorAI(cfg_with_ai),  # type: ignore[arg-type]
    )
    assert preview.eligible_count == 1
    assert "TypeScript" in preview.previews[0].matched_keywords

    # Persisted job_description in recruiters.csv is now updated to English
    rec_df = db_manager.load_recruiters(cfg.recruiters_csv)
    assert "4 years of experience" in rec_df.iloc[0]["job_description"]
