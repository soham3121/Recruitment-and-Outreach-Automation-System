"""Read-only Gmail IMAP reply detector that syncs recruiter replies to email_sent_history.csv."""

from __future__ import annotations

import imaplib
import ssl
from dataclasses import dataclass, field
from datetime import datetime
from email import message_from_bytes
from email.utils import parseaddr

from db_manager import (
    get_oldest_unreplied_timestamp,
    load_email_history,
    mark_replies_detected,
    normalize_email,
)
from logger_util import get_logger
from settings import AppSettings

logger = get_logger("imap_reply_detector")

GMAIL_IMAP_HOST = "imap.gmail.com"
GMAIL_IMAP_PORT = 993
_IMAP_MONTHS = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)


class ImapSyncError(RuntimeError):
    """Raised when connecting to or reading from Gmail IMAP fails."""


@dataclass
class ReplySyncSummary:
    """Summary of an IMAP inbox reply detection scan."""

    since_date: str
    messages_scanned: int = 0
    unique_senders_found: int = 0
    matched_emails: list[str] = field(default_factory=list)
    records_updated: int = 0


def format_imap_since_date(dt: datetime) -> str:
    """Format a datetime as IMAP SINCE DD-Mon-YYYY using locale-independent English months."""
    month_abbr = _IMAP_MONTHS[dt.month - 1]
    return f"{dt.day:02d}-{month_abbr}-{dt.year}"


def _extract_sender_email(header_bytes: bytes) -> str:
    """Parse raw email header bytes and return normalized sender address."""
    msg = message_from_bytes(header_bytes)
    _, addr = parseaddr(msg.get("From", ""))
    return normalize_email(addr)


def check_replies(
    settings: AppSettings,
    batch_size: int = 100,
    timeout_seconds: float = 30.0,
) -> ReplySyncSummary:
    """Scan Gmail INBOX in read-only mode since oldest unreplied outreach email."""
    config_errors = settings.validate_gmail()
    if config_errors:
        raise ImapSyncError(" ".join(config_errors))

    oldest_dt = get_oldest_unreplied_timestamp(
        default_lookback_days=settings.imap_default_lookback_days,
        history_path=settings.email_history_csv,
    )
    since_str = format_imap_since_date(oldest_dt)
    summary = ReplySyncSummary(since_date=since_str)

    hist_df = load_email_history(settings.email_history_csv)
    if hist_df.empty:
        return summary

    unreplied_mask = (hist_df["email_sent_status"].str.strip().str.lower() == "sent") & (
        hist_df["replied"].str.strip() != "1"
    )
    tracked_recruiters = {
        normalize_email(addr)
        for addr in hist_df.loc[unreplied_mask, "recruiter_email"].tolist()
        if normalize_email(addr)
    }
    if not tracked_recruiters:
        return summary

    own_email = normalize_email(settings.gmail_email)
    discovered_senders: set[str] = set()
    ssl_context = ssl.create_default_context()
    imap_conn: imaplib.IMAP4_SSL | None = None

    try:
        imap_conn = imaplib.IMAP4_SSL(
            GMAIL_IMAP_HOST,
            GMAIL_IMAP_PORT,
            ssl_context=ssl_context,
            timeout=timeout_seconds,
        )
        imap_conn.login(settings.gmail_email, settings.gmail_app_password)

        status, _ = imap_conn.select("INBOX", readonly=True)
        if status != "OK":
            raise ImapSyncError("Failed to select INBOX in read-only mode.")

        search_status, search_data = imap_conn.search(None, "SINCE", since_str)
        if search_status != "OK":
            raise ImapSyncError(f"IMAP SEARCH failed for SINCE {since_str}.")

        raw_ids = search_data[0].split() if search_data and search_data[0] else []
        if not raw_ids:
            return summary

        step = max(batch_size, 1)
        for start in range(0, len(raw_ids), step):
            chunk = raw_ids[start : start + step]
            id_set = b",".join(chunk)
            fetch_status, msg_parts = imap_conn.fetch(id_set, "(BODY.PEEK[HEADER])")
            if fetch_status != "OK" or not msg_parts:
                continue

            for item in msg_parts:
                if not isinstance(item, tuple) or len(item) < 2:
                    continue
                header_bytes = item[1]
                if not isinstance(header_bytes, (bytes, bytearray)):
                    continue
                summary.messages_scanned += 1
                sender = _extract_sender_email(bytes(header_bytes))
                if sender and sender != own_email:
                    discovered_senders.add(sender)

        summary.unique_senders_found = len(discovered_senders)
        matched = sorted(discovered_senders & tracked_recruiters)
        summary.matched_emails = matched

        if matched:
            summary.records_updated = mark_replies_detected(
                matched,
                history_path=settings.email_history_csv,
            )
            logger.info(
                "IMAP reply sync matched %d recruiter(s); updated %d record(s).",
                len(matched),
                summary.records_updated,
            )

        return summary
    except ImapSyncError:
        raise
    except (OSError, imaplib.IMAP4.error, TimeoutError) as exc:
        logger.error("IMAP reply detection failed: %s", exc)
        raise ImapSyncError(f"Gmail IMAP connection/sync error: {exc}") from exc
    finally:
        if imap_conn is not None:
            try:
                imap_conn.close()
            except Exception:
                pass
            try:
                imap_conn.logout()
            except Exception:
                pass
