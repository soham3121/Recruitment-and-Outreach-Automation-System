"""Unit tests for Phase 6 IMAP reply detection and threaded follow-up automation."""

from __future__ import annotations

import imaplib
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest

import db_manager
import followup_sender
import gmail_sender
import imap_reply_detector
from settings import AppSettings


def _make_settings(tmp_path: Path) -> AppSettings:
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
        daily_email_limit=25,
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


def test_imap_reply_detection_readonly_and_batch_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_settings(tmp_path)
    db_manager.init_databases(cfg.recruiters_csv, cfg.email_history_csv)

    old_ts = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
    db_manager.record_email_outreach(
        recruiter_name="Alice",
        recruiter_email="alice@staffing.com",
        role="Java Developer",
        post_url="https://linkedin.com/posts/1",
        candidate="Jane Doe",
        email_sent_status="sent",
        subject="C2C Submission",
        message_id="<orig-1@gmail.com>",
        timestamp=old_ts,
        history_path=cfg.email_history_csv,
    )
    db_manager.record_email_outreach(
        recruiter_name="Bob",
        recruiter_email="bob@staffing.com",
        role="Java Developer",
        post_url="https://linkedin.com/posts/2",
        candidate="Jane Doe",
        email_sent_status="sent",
        subject="C2C Submission",
        message_id="<orig-2@gmail.com>",
        timestamp=old_ts,
        history_path=cfg.email_history_csv,
    )

    imap_calls: list[tuple[str, Any]] = []

    class _FakeIMAP:
        def __init__(self, host: str, port: int, ssl_context: Any = None, timeout: float = 30.0) -> None:
            imap_calls.append(("connect", (host, port)))

        def login(self, user: str, pw: str) -> tuple[str, list[bytes]]:
            imap_calls.append(("login", user))
            return ("OK", [b"Logged in"])

        def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list[bytes]]:
            imap_calls.append(("select", (mailbox, readonly)))
            return ("OK", [b"3"])

        def search(self, charset: Any, *criteria: str) -> tuple[str, list[bytes]]:
            imap_calls.append(("search", criteria))
            return ("OK", [b"1 2 3"])

        def fetch(self, msg_set: bytes, parts: str) -> tuple[str, list[Any]]:
            imap_calls.append(("fetch", (msg_set, parts)))
            m1 = EmailMessage()
            m1["From"] = "Alice Recruiter <ALICE@Staffing.com>"
            m2 = EmailMessage()
            m2["From"] = "sender@gmail.com"  # Own email must be ignored
            m3 = EmailMessage()
            m3["From"] = "newsletter@random.org"
            by_id = {
                b"1": (b"1 (BODY[HEADER] {100})", bytes(m1)),
                b"2": (b"2 (BODY[HEADER] {100})", bytes(m2)),
                b"3": (b"3 (BODY[HEADER] {100})", bytes(m3)),
            }
            requested = [by_id[mid] for mid in msg_set.split(b",") if mid in by_id]
            return ("OK", requested)

        def close(self) -> tuple[str, list[bytes]]:
            return ("OK", [])

        def logout(self) -> tuple[str, list[bytes]]:
            return ("BYE", [])

    monkeypatch.setattr(imaplib, "IMAP4_SSL", _FakeIMAP)

    summary = imap_reply_detector.check_replies(cfg, batch_size=2)
    assert ("select", ("INBOX", True)) in imap_calls
    assert any(call[0] == "fetch" and "BODY.PEEK[HEADER]" in call[1][1] for call in imap_calls)
    assert summary.messages_scanned == 3
    assert summary.matched_emails == ["alice@staffing.com"]
    assert summary.records_updated == 1

    hist = db_manager.load_email_history(cfg.email_history_csv)
    alice_row = hist[hist["recruiter_email"] == "alice@staffing.com"].iloc[0]
    bob_row = hist[hist["recruiter_email"] == "bob@staffing.com"].iloc[0]
    assert alice_row["replied"] == "1"
    assert bob_row["replied"] == "0"


def test_imap_connection_error_raises_sync_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_settings(tmp_path)
    db_manager.init_databases(cfg.recruiters_csv, cfg.email_history_csv)
    db_manager.record_email_outreach(
        recruiter_name="Alice",
        recruiter_email="alice@staffing.com",
        role="React Developer",
        post_url="",
        candidate="Jane Doe",
        email_sent_status="sent",
        subject="Hello",
        message_id="<m1@gmail.com>",
        history_path=cfg.email_history_csv,
    )

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise imaplib.IMAP4.error("Invalid credentials")

    monkeypatch.setattr(imaplib, "IMAP4_SSL", _boom)
    with pytest.raises(imap_reply_detector.ImapSyncError):
        imap_reply_detector.check_replies(cfg)


def test_threaded_followup_eligibility_headers_and_counter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_settings(tmp_path)
    db_manager.init_databases(cfg.recruiters_csv, cfg.email_history_csv)
    db_manager.add_recruiter_records(
        [
            {
                "recruiter_name": "Bob",
                "recruiter_email": "bob@staffing.com",
                "role": "React Developer",
                "post_url": "https://linkedin.com/posts/2",
                "job_description": "Need React, TypeScript, AWS C2C developer.",
            }
        ],
        recruiters_path=cfg.recruiters_csv,
    )

    resume_pdf = tmp_path / "jane.pdf"
    resume_pdf.write_bytes(b"%PDF-1.4 resume")
    monkeypatch.setattr(
        followup_sender,
        "_resolve_candidate_profile",
        lambda name: {
            "name": "Jane Doe",
            "email": "jane@example.com",
            "work_auth": "H1B",
            "availability": "Immediate",
            "experience": "5+ Years",
            "resume_candidates": [str(resume_pdf)],
        },
    )

    now = datetime(2026, 12, 10, 12, 0, 0)
    eligible_ts = (now - timedelta(days=7, hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    recent_ts = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    # Eligible (7+ days, unreplied, followup_count=0)
    db_manager.record_email_outreach(
        recruiter_name="Bob",
        recruiter_email="bob@staffing.com",
        role="React Developer",
        post_url="https://linkedin.com/posts/2",
        candidate="Jane Doe",
        email_sent_status="sent",
        subject="C2C Submission: Jane Doe - React Developer",
        message_id="<orig-bob@gmail.com>",
        timestamp=eligible_ts,
        history_path=cfg.email_history_csv,
    )
    # Ineligible (only 3 days old)
    db_manager.record_email_outreach(
        recruiter_name="Carol",
        recruiter_email="carol@staffing.com",
        role="React Developer",
        post_url="https://linkedin.com/posts/3",
        candidate="Jane Doe",
        email_sent_status="sent",
        subject="C2C Submission: Jane Doe - React Developer",
        message_id="<orig-carol@gmail.com>",
        timestamp=recent_ts,
        history_path=cfg.email_history_csv,
    )

    sent_messages: list[Any] = []
    monkeypatch.setattr(
        followup_sender,
        "send_mime_message",
        lambda msg, env, settings: sent_messages.append(msg) or str(msg["Message-ID"]),
    )

    preview = followup_sender.preview_followups(cfg, now=now)
    assert preview.eligible_count == 1
    assert preview.previews[0].recruiter_email == "bob@staffing.com"
    assert preview.previews[0].subject.startswith("Re: ")

    live = followup_sender.send_followups(cfg, operator_approved=True, now=now)
    assert live.sent_count == 1
    assert len(sent_messages) == 1
    sent_msg = sent_messages[0]
    assert sent_msg["In-Reply-To"] == "<orig-bob@gmail.com>"
    assert sent_msg["References"] == "<orig-bob@gmail.com>"
    assert sent_msg["Subject"] == "Re: C2C Submission: Jane Doe - React Developer"

    # Followup count updated -> second run finds 0 eligible (prevents duplicate follow-ups)
    hist = db_manager.load_email_history(cfg.email_history_csv)
    bob_row = hist[hist["recruiter_email"] == "bob@staffing.com"].iloc[0]
    assert bob_row["followup_count"] == "1"
    assert bob_row["last_followup_at"] != ""

    second_preview = followup_sender.preview_followups(cfg, now=now)
    assert second_preview.eligible_count == 0
    assert followup_sender.build_followup_subject("Re: Existing") == "Re: Existing"
