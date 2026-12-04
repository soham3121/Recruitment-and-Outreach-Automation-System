"""Unit tests for Phase 5 Gmail outreach sender, MIME builder, and SMTP fallback."""

from __future__ import annotations

import smtplib
from email import message_from_bytes
from pathlib import Path
from typing import Any

import pytest

import db_manager
import gmail_sender
from settings import AppSettings


def _make_settings(tmp_path: Path, daily_limit: int = 10) -> AppSettings:
    return AppSettings(
        gmail_email="sender@gmail.com",
        gmail_app_password="wxyz qrst uvwx yzab",
        team_lead_email="lead@agency.com",
        admin_bcc_email="admin@agency.com",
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


def _candidate_profile(resume_path: Path, name: str = "Jane Doe", email: str = "jane@example.com") -> dict[str, Any]:
    return {
        "name": name,
        "email": email,
        "phone": "555-019-2834",
        "linkedin": "https://www.linkedin.com/in/janedoe",
        "location": "Dallas, TX",
        "relocation": "Yes",
        "work_auth": "H1B",
        "availability": "Immediate",
        "experience": "5+ Years",
        "resume_candidates": [str(resume_path)],
    }


def test_hook_subject_and_mime_composition(tmp_path: Path) -> None:
    pdf_file = tmp_path / "sample.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 sample payload")

    kws = gmail_sender.extract_top_jd_keywords(
        "Hiring Java Developer with Spring Boot, PostgreSQL, and Docker.", top_n=3
    )
    assert kws == ["Java", "Spring Boot", "Docker"]
    hook = gmail_sender.build_dynamic_hook(kws, "Java Developer")
    assert "Java, Spring Boot, and Docker" in hook

    profile = _candidate_profile(pdf_file, name="José Álvarez")
    subj = gmail_sender.build_outreach_subject(profile, "Java Developer", kws)
    assert "Java Developer" in subj

    attach_name = gmail_sender.build_timestamped_attachment_name("José Álvarez")
    assert attach_name.isascii()
    assert attach_name.endswith(".pdf")

    msg, envelope, msg_id = gmail_sender.build_mime_email(
        sender_email="sender@gmail.com",
        to_addr="recruiter@client.com",
        cc_addrs=["jane@example.com", "lead@agency.com"],
        bcc_addrs=["admin@agency.com"],
        subject=subj,
        body="Hello recruiter",
        attachment_path=pdf_file,
        attachment_filename=attach_name,
    )
    assert msg_id.startswith("<") and msg_id.endswith(">")
    assert envelope == [
        "recruiter@client.com",
        "jane@example.com",
        "lead@agency.com",
        "admin@agency.com",
    ]
    assert "Bcc" not in msg

    parsed = message_from_bytes(msg.as_bytes())
    filenames = [part.get_filename() for part in parsed.walk() if part.get_filename()]
    assert filenames == [attach_name]


def test_smtp_starttls_and_ssl_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _make_settings(tmp_path)
    pdf_file = tmp_path / "resume.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 test")
    msg, envelope, msg_id = gmail_sender.build_mime_email(
        sender_email=cfg.gmail_email,
        to_addr="hr@corp.com",
        cc_addrs=[],
        bcc_addrs=[],
        subject="Test",
        body="Body",
        attachment_path=pdf_file,
    )

    events: list[str] = []

    class _FailingSMTP:
        def __init__(self, host: str, port: int, timeout: float = 30.0) -> None:
            events.append(f"starttls-connect:{port}")
            raise TimeoutError("Port 587 blocked")

    class _WorkingSSL:
        def __init__(self, host: str, port: int, timeout: float = 30.0, context: Any = None) -> None:
            events.append(f"ssl-connect:{port}")

        def __enter__(self) -> "_WorkingSSL":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def ehlo(self) -> None:
            events.append("ssl-ehlo")

        def login(self, user: str, pw: str) -> None:
            events.append(f"ssl-login:{user}")

        def sendmail(self, from_addr: str, to_addrs: list[str], raw: bytes) -> None:
            events.append(f"ssl-send:{len(to_addrs)}")

    monkeypatch.setattr(smtplib, "SMTP", _FailingSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", _WorkingSSL)

    returned_id = gmail_sender.send_mime_message(msg, envelope, cfg)
    assert returned_id == msg_id
    assert events == [
        "starttls-connect:587",
        "ssl-connect:465",
        "ssl-ehlo",
        "ssl-login:sender@gmail.com",
        "ssl-send:1",
    ]


def test_test_mode_and_live_mode_with_candidate_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_settings(tmp_path, daily_limit=5)
    db_manager.init_databases(cfg.recruiters_csv, cfg.email_history_csv)
    db_manager.add_recruiter_records(
        [
            {
                "recruiter_name": "Alice Smith",
                "recruiter_email": "alice@staffing.com",
                "role": "React Developer",
                "post_url": "https://linkedin.com/posts/1",
                "job_description": "Hiring React, TypeScript, AWS C2C developer in Dallas, TX.",
            },
            {
                "recruiter_name": "Bob Jones",
                "recruiter_email": "bob@staffing.com",
                "role": "React Developer",
                "post_url": "https://linkedin.com/posts/2",
                "job_description": "Need React and Docker developer C2C.",
            },
        ],
        recruiters_path=cfg.recruiters_csv,
    )

    pdf_file = tmp_path / "jane.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 content")
    jane = _candidate_profile(pdf_file, name="Jane Doe", email="jane@example.com")
    john = _candidate_profile(pdf_file, name="John Smith", email="john@example.com")

    # TEST MODE: zero SMTP calls, history stays empty
    called_smtp: list[str] = []
    monkeypatch.setattr(
        gmail_sender,
        "send_mime_message",
        lambda msg, env, settings: called_smtp.append(str(msg["To"])) or str(msg["Message-ID"]),
    )
    preview_res = gmail_sender.preview_outreach(
        candidate_key="jane_doe",
        candidate_profile=jane,
        target_roles=["React Developer"],
        settings=cfg,
        limit=1,
    )
    assert preview_res.mode == "TEST"
    assert preview_res.eligible_count == 2
    assert len(preview_res.previews) == 1
    assert preview_res.skipped_limit_count == 1
    assert called_smtp == []
    assert db_manager.load_email_history(cfg.email_history_csv).empty

    # LIVE MODE without approval must fail
    with pytest.raises(gmail_sender.GmailDispatchError):
        gmail_sender.send_approved_outreach(
            candidate_key="jane_doe",
            candidate_profile=jane,
            target_roles=["React Developer"],
            settings=cfg,
            operator_approved=False,
        )

    # LIVE MODE with approval sends 1 due to limit=1
    live_res = gmail_sender.send_approved_outreach(
        candidate_key="jane_doe",
        candidate_profile=jane,
        target_roles=["React Developer"],
        settings=cfg,
        operator_approved=True,
        limit=1,
        customize_with_ai=False,
    )
    assert live_res.sent_count == 1
    assert called_smtp == ["alice@staffing.com"]

    hist = db_manager.load_email_history(cfg.email_history_csv)
    assert len(hist) == 1
    assert hist.loc[0, "candidate"] == "Jane Doe"
    assert hist.loc[0, "email_sent_status"] == "sent"

    # Candidate-specific dedup: Jane skips alice@staffing.com, gets bob@staffing.com;
    # meanwhile John still sees bob@staffing.com (and if alice were pending, John could reach her too).
    jane_next = gmail_sender.preview_outreach(
        candidate_key="jane_doe",
        candidate_profile=jane,
        target_roles=["React Developer"],
        settings=cfg,
    )
    assert [p.to_addr for p in jane_next.previews] == ["bob@staffing.com"]

    # Reset alice to pending to verify John can still reach alice even after Jane contacted her
    db_manager.update_recruiter_status("alice@staffing.com", "pending", recruiters_path=cfg.recruiters_csv)
    john_preview = gmail_sender.preview_outreach(
        candidate_key="john_smith",
        candidate_profile=john,
        target_roles=["React Developer"],
        settings=cfg,
    )
    assert [p.to_addr for p in john_preview.previews] == ["alice@staffing.com", "bob@staffing.com"]
