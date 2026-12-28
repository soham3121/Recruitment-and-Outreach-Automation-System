"""Unit tests for Phase 6 IMAP reply detection, terminal reporting, and AI auto-responder."""

from __future__ import annotations

import imaplib
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

import db_manager
import followup_sender
import imap_reply_detector
from ai_client import AIProviderError, AIResponse
from settings import AppSettings


def _make_settings(tmp_path: Path) -> AppSettings:
    return AppSettings(
        gmail_email="sender@gmail.com",
        gmail_app_password="wxyz qrst uvwx yzab",
        team_lead_email="lead@agency.com",
        admin_bcc_email="admin@agency.com",
        cc_candidate_on_outreach=True,
        gemini_api_key="test-gemini-key",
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
        replies_history_csv=tmp_path / "replies_history.csv",
    )


def _install_fake_imap(monkeypatch: pytest.MonkeyPatch, messages: dict[bytes, EmailMessage]) -> list[tuple[str, Any]]:
    imap_calls: list[tuple[str, Any]] = []

    class _FakeIMAP:
        def __init__(self, host: str, port: int, ssl_context: Any = None, timeout: float = 30.0) -> None:
            imap_calls.append(("connect", (host, port)))

        def login(self, user: str, pw: str) -> tuple[str, list[bytes]]:
            imap_calls.append(("login", user))
            return ("OK", [b"Logged in"])

        def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list[bytes]]:
            imap_calls.append(("select", (mailbox, readonly)))
            return ("OK", [b"1"])

        def search(self, charset: Any, *criteria: str) -> tuple[str, list[bytes]]:
            imap_calls.append(("search", criteria))
            ids = b" ".join(messages.keys())
            return ("OK", [ids] if ids else [b""])

        def fetch(self, msg_set: bytes, parts: str) -> tuple[str, list[Any]]:
            imap_calls.append(("fetch", (msg_set, parts)))
            requested = []
            for mid in msg_set.split(b","):
                if mid in messages:
                    requested.append((mid + b" (BODY[] {100})", bytes(messages[mid])))
            return ("OK", requested)

        def close(self) -> tuple[str, list[bytes]]:
            return ("OK", [])

        def logout(self) -> tuple[str, list[bytes]]:
            return ("BYE", [])

    monkeypatch.setattr(imaplib, "IMAP4_SSL", _FakeIMAP)
    return imap_calls


def test_zero_replies_sends_zero_followups_even_with_old_unreplied_outreach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_settings(tmp_path)
    db_manager.init_databases(cfg.recruiters_csv, cfg.email_history_csv, cfg.get_replies_history_csv())

    # Old outreach from 15 days ago — silent recruiter must NEVER receive a cold follow-up
    old_ts = (datetime.now() - timedelta(days=15)).strftime("%Y-%m-%d %H:%M:%S")
    db_manager.record_email_outreach(
        recruiter_name="Silent Bob",
        recruiter_email="bob@staffing.com",
        role="Java Developer",
        post_url="https://linkedin.com/posts/2",
        candidate="Jane Doe",
        email_sent_status="sent",
        subject="C2C Submission: Jane Doe - Java Developer",
        message_id="<orig-bob@gmail.com>",
        timestamp=old_ts,
        history_path=cfg.email_history_csv,
        original_body="Original outreach text",
    )

    unrelated = EmailMessage()
    unrelated["From"] = "newsletter@random.org"
    unrelated["Subject"] = "Weekly Digest"
    unrelated["Message-ID"] = "<news-1@random.org>"
    unrelated.set_content("Nothing to do with C2C.")

    imap_calls = _install_fake_imap(monkeypatch, {b"1": unrelated})
    sent_messages: list[Any] = []
    monkeypatch.setattr(
        followup_sender,
        "send_mime_message",
        lambda msg, env, settings: sent_messages.append(msg) or "<sent@gmail.com>",
    )

    console = Console(record=True, width=120)
    summary = followup_sender.process_recruiter_replies(cfg, dry_run=False, console=console)
    output = console.export_text()

    assert ("select", ("INBOX", True)) in imap_calls
    assert any(c[0] == "fetch" and "BODY.PEEK[]" in c[1][1] for c in imap_calls)
    assert summary.sent_count == 0
    assert len(sent_messages) == 0
    assert "Zero recruiter replies found. Zero follow-ups were sent." in output


def test_imap_connection_error_raises_sync_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_settings(tmp_path)
    db_manager.init_databases(cfg.recruiters_csv, cfg.email_history_csv, cfg.get_replies_history_csv())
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


def test_reply_mapping_ai_auto_reply_and_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_settings(tmp_path)
    db_manager.init_databases(cfg.recruiters_csv, cfg.email_history_csv, cfg.get_replies_history_csv())
    db_manager.add_recruiter_records(
        [
            {
                "recruiter_name": "Alice",
                "recruiter_email": "alice@staffing.com",
                "role": "React Developer",
                "post_url": "https://linkedin.com/posts/1",
                "job_description": "Need React, TypeScript, AWS C2C developer in Dallas, TX.",
            }
        ],
        recruiters_path=cfg.recruiters_csv,
    )

    # Same recruiter contacted for TWO different candidates — In-Reply-To must disambiguate
    db_manager.record_email_outreach(
        recruiter_name="Alice",
        recruiter_email="alice@staffing.com",
        role="Java Developer",
        post_url="https://linkedin.com/posts/0",
        candidate="John Smith",
        email_sent_status="sent",
        subject="C2C Submission: John Smith - Java Developer",
        message_id="<orig-john@gmail.com>",
        history_path=cfg.email_history_csv,
        original_body="Submitting John Smith for Java.",
    )
    db_manager.record_email_outreach(
        recruiter_name="Alice",
        recruiter_email="alice@staffing.com",
        role="React Developer",
        post_url="https://linkedin.com/posts/1",
        candidate="Jane Doe",
        email_sent_status="sent",
        subject="C2C Submission: Jane Doe - React Developer",
        message_id="<orig-jane@gmail.com>",
        history_path=cfg.email_history_csv,
        original_body="Submitting Jane Doe for React.",
    )

    monkeypatch.setattr(
        followup_sender,
        "_resolve_candidate_profile",
        lambda name: {
            "name": name,
            "email": "jane@example.com",
            "phone": "555-019-2834",
            "location": "Dallas, TX",
            "relocation": "Yes",
            "work_auth": "H1B",
            "availability": "Immediate",
            "experience": "5+ Years",
        },
    )

    reply_msg = EmailMessage()
    reply_msg["From"] = "Alice <alice@staffing.com>"
    reply_msg["Subject"] = "Re: C2C Submission: Jane Doe - React Developer"
    reply_msg["Message-ID"] = "<reply-1@staffing.com>"
    reply_msg["In-Reply-To"] = "<orig-jane@gmail.com>"
    reply_msg["References"] = "<orig-jane@gmail.com>"
    reply_msg["Date"] = "Mon, 28 Dec 2026 10:15:00 -0500"
    reply_msg.set_content(
        "Hi, can Jane interview tomorrow at 2 PM EST?\n\n"
        "On Mon, Dec 28, 2026 at 9:00 AM sender@gmail.com wrote:\n"
        "> Submitting Jane Doe for React."
    )

    _install_fake_imap(monkeypatch, {b"1": reply_msg})

    ai_calls: list[dict[str, Any]] = []

    class _FakeAI:
        def generate_recruiter_reply(self, **kwargs: Any) -> AIResponse:
            ai_calls.append(kwargs)
            return AIResponse(
                provider="gemini",
                model="gemini-2.0-flash",
                raw_text="Hi Alice,\n\nThank you for reaching out. Jane is very interested in the interview and I will share exact availability slots shortly.\n\nBest regards,\nJane Doe",
            )

    sent_messages: list[Any] = []
    monkeypatch.setattr(
        followup_sender,
        "send_mime_message",
        lambda msg, env, settings: sent_messages.append(msg) or "<auto-reply-1@gmail.com>",
    )

    console = Console(record=True, width=120)
    summary = followup_sender.process_recruiter_replies(
        cfg, dry_run=False, ai_client=_FakeAI(), console=console  # type: ignore[arg-type]
    )
    report_text = console.export_text()

    assert summary.sent_count == 1
    assert len(ai_calls) == 1
    assert ai_calls[0]["candidate_profile"]["name"] == "Jane Doe"
    assert ai_calls[0]["recruiter_reply_text"] == "Hi, can Jane interview tomorrow at 2 PM EST?"
    assert ai_calls[0]["original_body"] == "Submitting Jane Doe for React."

    assert len(sent_messages) == 1
    sent = sent_messages[0]
    assert sent["In-Reply-To"] == "<reply-1@staffing.com>"
    assert "<orig-jane@gmail.com>" in sent["References"]
    assert "<reply-1@staffing.com>" in sent["References"]
    assert sent["Subject"] == "Re: C2C Submission: Jane Doe - React Developer"

    assert "alice@staffing.com" in report_text
    assert "Jane Doe" in report_text
    assert "can Jane interview tomorrow at 2 PM EST?" in report_text
    assert "SENT" in report_text

    # Re-running with the same Message-ID must NOT send a duplicate auto-reply
    console2 = Console(record=True, width=120)
    second = followup_sender.process_recruiter_replies(
        cfg, dry_run=False, ai_client=_FakeAI(), console=console2  # type: ignore[arg-type]
    )
    assert second.sent_count == 0
    assert second.already_replied_count == 1
    assert len(sent_messages) == 1
    assert "ALREADY_REPLIED" in console2.export_text()

    # A new follow-up reply in the same thread (new Message-ID) MUST be processed
    reply_msg2 = EmailMessage()
    reply_msg2["From"] = "Alice <alice@staffing.com>"
    reply_msg2["Subject"] = "Re: C2C Submission: Jane Doe - React Developer"
    reply_msg2["Message-ID"] = "<reply-2@staffing.com>"
    reply_msg2["In-Reply-To"] = "<auto-reply-1@gmail.com>"
    reply_msg2["References"] = "<orig-jane@gmail.com> <reply-1@staffing.com> <auto-reply-1@gmail.com>"
    reply_msg2.set_content("Great, what is her C2C hourly rate?")
    _install_fake_imap(monkeypatch, {b"1": reply_msg, b"2": reply_msg2})

    third = followup_sender.process_recruiter_replies(
        cfg, dry_run=False, ai_client=_FakeAI(), console=Console(record=True)  # type: ignore[arg-type]
    )
    assert third.sent_count == 1
    assert third.already_replied_count == 1
    assert len(sent_messages) == 2


def test_different_intents_produce_distinct_ai_prompts_and_dry_run_skips_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_settings(tmp_path)
    db_manager.init_databases(cfg.recruiters_csv, cfg.email_history_csv, cfg.get_replies_history_csv())

    db_manager.record_email_outreach(
        recruiter_name="Rec1",
        recruiter_email="rec1@staffing.com",
        role="React Developer",
        post_url="",
        candidate="Jane Doe",
        email_sent_status="sent",
        subject="C2C Submission: Jane Doe - React",
        message_id="<orig-1@gmail.com>",
        history_path=cfg.email_history_csv,
    )
    db_manager.record_email_outreach(
        recruiter_name="Rec2",
        recruiter_email="rec2@staffing.com",
        role="Java Developer",
        post_url="",
        candidate="Jane Doe",
        email_sent_status="sent",
        subject="C2C Submission: Jane Doe - Java",
        message_id="<orig-2@gmail.com>",
        history_path=cfg.email_history_csv,
    )

    m_interview = EmailMessage()
    m_interview["From"] = "rec1@staffing.com"
    m_interview["Subject"] = "Re: C2C Submission: Jane Doe - React"
    m_interview["Message-ID"] = "<r-int@staffing.com>"
    m_interview["In-Reply-To"] = "<orig-1@gmail.com>"
    m_interview.set_content("Client wants to schedule a Zoom call tomorrow.")

    m_reject = EmailMessage()
    m_reject["From"] = "rec2@staffing.com"
    m_reject["Subject"] = "Re: C2C Submission: Jane Doe - Java"
    m_reject["Message-ID"] = "<r-rej@staffing.com>"
    m_reject["In-Reply-To"] = "<orig-2@gmail.com>"
    m_reject.set_content("Thanks, this position has been filled.")

    _install_fake_imap(monkeypatch, {b"1": m_interview, b"2": m_reject})

    class _IntentAI:
        def generate_recruiter_reply(self, **kwargs: Any) -> AIResponse:
            txt = kwargs["recruiter_reply_text"].lower()
            if "zoom" in txt:
                return AIResponse("gemini", "gemini-2.0-flash", "Glad to hear! We will share Zoom availability shortly.")
            return AIResponse("gemini", "gemini-2.0-flash", "Thank you for the update! Please keep Jane in mind for future C2C roles.")

    sent_messages: list[Any] = []
    monkeypatch.setattr(
        followup_sender,
        "send_mime_message",
        lambda msg, env, settings: sent_messages.append(msg) or "<never@gmail.com>",
    )

    console = Console(record=True, width=120)
    res = followup_sender.process_recruiter_replies(
        cfg, dry_run=True, ai_client=_IntentAI(), console=console  # type: ignore[arg-type]
    )
    assert res.mode == "DRY_RUN"
    assert res.sent_count == 0
    assert len(sent_messages) == 0
    assert len(res.entries) == 2
    assert res.entries[0].ai_reply_text != res.entries[1].ai_reply_text
    assert "DRY_RUN" in console.export_text()


def test_auto_responder_and_ai_failure_never_send_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_settings(tmp_path)
    db_manager.init_databases(cfg.recruiters_csv, cfg.email_history_csv, cfg.get_replies_history_csv())

    db_manager.record_email_outreach(
        recruiter_name="OOO Rec",
        recruiter_email="ooo@staffing.com",
        role="React Developer",
        post_url="",
        candidate="Jane Doe",
        email_sent_status="sent",
        subject="C2C Submission: Jane Doe",
        message_id="<orig-ooo@gmail.com>",
        history_path=cfg.email_history_csv,
    )
    db_manager.record_email_outreach(
        recruiter_name="Human Rec",
        recruiter_email="human@staffing.com",
        role="React Developer",
        post_url="",
        candidate="Jane Doe",
        email_sent_status="sent",
        subject="C2C Submission: Jane Doe",
        message_id="<orig-hum@gmail.com>",
        history_path=cfg.email_history_csv,
    )

    ooo_msg = EmailMessage()
    ooo_msg["From"] = "ooo@staffing.com"
    ooo_msg["Subject"] = "Automatic reply: Out of Office"
    ooo_msg["Message-ID"] = "<ooo-1@staffing.com>"
    ooo_msg["In-Reply-To"] = "<orig-ooo@gmail.com>"
    ooo_msg["Auto-Submitted"] = "auto-replied"
    ooo_msg.set_content("I am out of office until Monday.")

    human_msg = EmailMessage()
    human_msg["From"] = "human@staffing.com"
    human_msg["Subject"] = "Re: C2C Submission: Jane Doe"
    human_msg["Message-ID"] = "<hum-1@staffing.com>"
    human_msg["In-Reply-To"] = "<orig-hum@gmail.com>"
    human_msg.set_content("Please confirm her visa validity.")

    _install_fake_imap(monkeypatch, {b"1": ooo_msg, b"2": human_msg})

    class _FailingAI:
        def generate_recruiter_reply(self, **kwargs: Any) -> AIResponse:
            raise AIProviderError("Gemini timeout")

    sent_messages: list[Any] = []
    monkeypatch.setattr(
        followup_sender,
        "send_mime_message",
        lambda msg, env, settings: sent_messages.append(msg) or "<never@gmail.com>",
    )

    console = Console(record=True, width=120)
    res = followup_sender.process_recruiter_replies(
        cfg, dry_run=False, ai_client=_FailingAI(), console=console  # type: ignore[arg-type]
    )
    out = console.export_text()

    assert res.skipped_auto_reply_count == 1
    assert res.failed_count == 1
    assert res.sent_count == 0
    assert len(sent_messages) == 0
    assert "SKIPPED_AUTO_REPLY" in out
    assert "FAILED" in out
    assert "Gemini timeout" in out
