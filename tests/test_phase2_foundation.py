"""Unit tests for Phase 2 project foundation modules."""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

import client_config
import db_manager
from lock_util import LockTimeoutError, word_com_lock
from logger_util import SecretRedactingFilter, redact_sensitive, register_sensitive_values, setup_logging
from settings import AppSettings


def test_secret_redaction_and_filter(tmp_path: Path) -> None:
    register_sensitive_values("my-super-secret-app-pw")
    sample = (
        "gemini=AIzaSyDummyKey1234567890abcd "
        "groq=gsk_1234567890abcdef12345 "
        "or=sk-or-v1-1234567890abcdef12345 "
        "pw=my-super-secret-app-pw"
    )
    redacted = redact_sensitive(sample, extra_secrets=("my-super-secret-app-pw",))
    assert "AIzaSyDummyKey1234567890abcd" not in redacted
    assert "gsk_1234567890abcdef12345" not in redacted
    assert "sk-or-v1-1234567890abcdef12345" not in redacted
    assert "my-super-secret-app-pw" not in redacted

    log_path = tmp_path / "test.log"
    logger = setup_logging(level="INFO", log_file=log_path)
    logger.info("Connecting with password=abcd_efgh_ijkl_mnop and key=AIzaSyDummyKey1234567890abcd")
    for h in logger.handlers:
        h.flush()
    contents = log_path.read_text(encoding="utf-8")
    assert "abcd_efgh_ijkl_mnop" not in contents
    assert "AIzaSyDummyKey1234567890abcd" not in contents
    assert "[REDACTED]" in contents

    flt = SecretRedactingFilter(("custom_secret_token",))
    rec = logging.LogRecord("x", logging.INFO, "", 0, "token=%s", ("custom_secret_token",), None)
    assert flt.filter(rec)
    assert "custom_secret_token" not in str(rec.args)


def test_settings_from_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "GMAIL_EMAIL",
        "GMAIL_APP_PASSWORD",
        "GEMINI_API_KEY",
        "GROQ_API_KEY",
        "OPENROUTER_API_KEY",
        "DAILY_EMAIL_LIMIT",
        "FOLLOWUP_DAYS",
    ):
        monkeypatch.delenv(var, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "GMAIL_EMAIL=ops@example.com\n"
        "GMAIL_APP_PASSWORD=secretpass\n"
        "GEMINI_API_KEY=AIzaSyRealLookingTestKey99999999\n"
        "DAILY_EMAIL_LIMIT=15\n"
        "FOLLOWUP_DAYS=5\n",
        encoding="utf-8",
    )
    cfg = AppSettings.from_env(env_file)
    assert cfg.gmail_email == "ops@example.com"
    assert cfg.validate_gmail() == []
    assert cfg.configured_ai_providers() == ["gemini"]
    assert cfg.daily_email_limit == 15
    assert cfg.followup_days == 5


def test_word_com_lock_mutual_exclusion(tmp_path: Path) -> None:
    lock_file = tmp_path / "test.lock"
    events: list[str] = []

    def worker(label: str, hold: float) -> None:
        with word_com_lock(lock_path=lock_file, timeout_seconds=5.0):
            events.append(f"enter-{label}")
            time.sleep(hold)
            events.append(f"exit-{label}")

    t1 = threading.Thread(target=worker, args=("A", 0.15))
    t2 = threading.Thread(target=worker, args=("B", 0.05))
    t1.start()
    time.sleep(0.03)
    t2.start()
    t1.join()
    t2.join()

    # Must not interleave enter-A, enter-B
    assert events in (
        ["enter-A", "exit-A", "enter-B", "exit-B"],
        ["enter-B", "exit-B", "enter-A", "exit-A"],
    )

    with word_com_lock(lock_path=lock_file, timeout_seconds=2.0):
        with pytest.raises(LockTimeoutError):
            with word_com_lock(lock_path=lock_file, timeout_seconds=0.1, poll_interval_seconds=0.02):
                pass


def test_client_config_crud_and_validation(tmp_path: Path) -> None:
    cfg_json = tmp_path / "candidates.json"
    resume_file = tmp_path / "john.docx"
    resume_file.write_bytes(b"placeholder")

    client_config.reload_candidates(cfg_json)
    assert "jane_doe" in client_config.CLIENTS

    bad_errors, _ = client_config.upsert_candidate(
        "john_smith",
        {"name": "John", "email": "not-an-email", "resume_candidates": []},
        {"primary_role": "", "search_roles": []},
        config_path=cfg_json,
    )
    assert len(bad_errors) >= 3

    errors, warnings = client_config.upsert_candidate(
        "John Smith",
        {
            "name": "John Smith",
            "email": "john@example.com",
            "phone": "555-111-2222",
            "linkedin": "https://www.linkedin.com/in/johnsmith",
            "location": "Austin, TX",
            "relocation": "Yes",
            "work_auth": "USC",
            "availability": "Immediate",
            "experience": "7 Years",
            "resume_candidates": [str(resume_file)],
        },
        {
            "primary_role": "Java Developer",
            "search_roles": ["Java Developer", "Backend Engineer"],
        },
        config_path=cfg_json,
    )
    assert errors == []
    assert warnings == []
    assert "john_smith" in client_config.CLIENTS

    client_config.reload_candidates(cfg_json)
    found = client_config.get_candidate("john_smith")
    assert found is not None
    assert found[0]["name"] == "John Smith"
    assert client_config.resolve_resume_path(found[0]) == resume_file

    assert client_config.delete_candidate("john_smith", config_path=cfg_json) is True
    assert client_config.get_candidate("john_smith") is None


def test_db_manager_creation_migration_and_dedup(tmp_path: Path) -> None:
    rec_csv = tmp_path / "recruiters.csv"
    hist_csv = tmp_path / "email_sent_history.csv"

    db_manager.init_databases(rec_csv, hist_csv)
    assert list(pd.read_csv(rec_csv).columns) == db_manager.RECRUITERS_COLUMNS
    assert list(pd.read_csv(hist_csv).columns) == db_manager.EMAIL_HISTORY_COLUMNS

    # Test schema migration when columns are missing/reordered
    legacy_df = pd.DataFrame(
        [{"recruiter_email": "legacy@corp.com", "recruiter_name": "Legacy Recruiter"}]
    )
    legacy_df.to_csv(rec_csv, index=False)
    migrated = db_manager.load_recruiters(rec_csv)
    assert list(migrated.columns) == db_manager.RECRUITERS_COLUMNS
    assert migrated.loc[0, "email_sent_status"] == "pending"

    # Insert records + verify duplicate rejection
    inserted, skipped = db_manager.add_recruiter_records(
        [
            {
                "recruiter_name": "Alice",
                "recruiter_email": "ALICE@Agency.com",
                "role": "Java Developer",
                "post_url": "https://linkedin.com/posts/1",
                "job_description": "Java Spring Boot C2C",
            },
            {
                "recruiter_name": "Alice Dup",
                "recruiter_email": "alice@agency.com",
                "role": "Java Developer",
                "post_url": "https://linkedin.com/posts/1",
                "job_description": "Duplicate",
            },
        ],
        recruiters_path=rec_csv,
    )
    assert (inserted, skipped) == (1, 1)

    # Candidate-specific outreach history deduplication
    old_ts = (datetime.now() - timedelta(days=8)).strftime("%Y-%m-%d %H:%M:%S")
    db_manager.record_email_outreach(
        recruiter_name="Alice",
        recruiter_email="alice@agency.com",
        role="Java Developer",
        post_url="https://linkedin.com/posts/1",
        candidate="Jane Doe",
        email_sent_status="sent",
        subject="React/Java C2C",
        message_id="<msg-1@gmail.com>",
        timestamp=old_ts,
        history_path=hist_csv,
    )

    assert db_manager.has_contacted_recruiter("alice@agency.com", "Jane Doe", hist_csv) is True
    assert db_manager.has_contacted_recruiter("alice@agency.com", "John Smith", hist_csv) is False

    pending_jane = db_manager.get_pending_recruiters_for_candidate(
        "Jane Doe", target_roles=["Java Developer"], recruiters_path=rec_csv, history_path=hist_csv
    )
    pending_john = db_manager.get_pending_recruiters_for_candidate(
        "John Smith", target_roles=["Java Developer"], recruiters_path=rec_csv, history_path=hist_csv
    )
    assert len(pending_jane) == 0
    assert len(pending_john) == 1

    # Follow-up eligibility & reply marking
    eligible = db_manager.get_followup_eligible_records(followup_days=7, history_path=hist_csv)
    assert len(eligible) == 1

    assert db_manager.increment_followup_record("alice@agency.com", "Jane Doe", "<msg-1@gmail.com>", history_path=hist_csv) == 1
    assert len(db_manager.get_followup_eligible_records(followup_days=7, history_path=hist_csv)) == 0

    assert db_manager.mark_replies_detected(["ALICE@agency.com"], history_path=hist_csv) == 1
    hist_df = db_manager.load_email_history(hist_csv)
    assert hist_df.loc[0, "replied"] == "1"
