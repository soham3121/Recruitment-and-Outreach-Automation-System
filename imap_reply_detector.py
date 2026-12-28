"""Read-only Gmail IMAP reply detector with thread matching, body cleaning, and auto-responder filtering."""

from __future__ import annotations

import hashlib
import imaplib
import re
import ssl
from dataclasses import dataclass, field
from datetime import datetime
from email import message_from_bytes
from email.header import decode_header, make_header
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime
from typing import Any

from bs4 import BeautifulSoup

from db_manager import (
    current_timestamp,
    get_oldest_unreplied_timestamp,
    load_email_history,
    load_replies_history,
    mark_replies_detected,
    normalize_email,
    upsert_detected_reply,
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

_MSG_ID_RE = re.compile(r"<[^<>\s]+@[^<>\s]+>")
_SUBJECT_PREFIX_RE = re.compile(r"^(?:\s*(?:re|fwd|fw)\s*:\s*)+", re.IGNORECASE)

_AUTO_SENDER_TOKENS: tuple[str, ...] = (
    "mailer-daemon",
    "postmaster@",
    "noreply",
    "no-reply",
    "do-not-reply",
    "donotreply",
    "auto-reply",
    "autoreply",
    "bounce",
)

_AUTO_PHRASES: tuple[str, ...] = (
    "out of office",
    "automatic reply",
    "auto-reply",
    "autoreply",
    "away from my desk",
    "on vacation",
    "on annual leave",
    "on parental leave",
    "delivery status notification",
    "undeliverable",
    "mail delivery failed",
    "message not delivered",
    "address not found",
    "mailbox full",
    "vacation responder",
)


class ImapSyncError(RuntimeError):
    """Raised when connecting to or reading from Gmail IMAP fails."""


@dataclass(frozen=True)
class DetectedReply:
    """Normalized recruiter reply matched to an original outreach email."""

    reply_message_id: str
    original_message_id: str
    in_reply_to: str
    references: str
    recruiter_name: str
    recruiter_email: str
    candidate: str
    role: str
    original_subject: str
    reply_subject: str
    reply_timestamp: str
    raw_reply_text: str
    cleaned_reply_text: str
    is_auto_responder: bool
    auto_responder_reason: str
    is_new: bool = True


@dataclass
class ReplySyncSummary:
    """Summary of an IMAP inbox reply detection scan."""

    since_date: str
    messages_scanned: int = 0
    unique_senders_found: int = 0
    matched_emails: list[str] = field(default_factory=list)
    records_updated: int = 0
    new_replies_persisted: int = 0
    detected_replies: list[DetectedReply] = field(default_factory=list)


def format_imap_since_date(dt: datetime) -> str:
    """Format a datetime as IMAP SINCE DD-Mon-YYYY using locale-independent English months."""
    month_abbr = _IMAP_MONTHS[dt.month - 1]
    return f"{dt.day:02d}-{month_abbr}-{dt.year}"


def _decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value))).strip()
    except Exception:
        return str(value).strip()


def _normalize_subject(subject: str) -> str:
    cleaned = _SUBJECT_PREFIX_RE.sub("", (subject or "").strip())
    return " ".join(cleaned.lower().split())


def _extract_msg_ids(header_value: str | None) -> list[str]:
    if not header_value:
        return []
    found = _MSG_ID_RE.findall(header_value)
    if found:
        return [m.strip() for m in found]
    cleaned = header_value.strip()
    return [cleaned] if "@" in cleaned else []


def _format_reply_timestamp(date_header: str | None) -> str:
    if date_header:
        try:
            dt = parsedate_to_datetime(date_header)
            if dt.tzinfo is not None:
                dt = dt.astimezone().replace(tzinfo=None)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            pass
    return current_timestamp()


def _decode_part_payload(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        raw = part.get_payload()
        return raw if isinstance(raw, str) else ""
    charset = part.get_content_charset() or "utf-8"
    for enc in (charset, "utf-8", "latin-1"):
        try:
            return payload.decode(enc, errors="replace")
        except LookupError:
            continue
    return payload.decode("utf-8", errors="replace")


def _html_to_text(html_body: str) -> str:
    soup = BeautifulSoup(html_body, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for block in soup.find_all(["p", "div", "li", "tr", "blockquote"]):
        block.append("\n")
    text = soup.get_text()
    lines = [ln.rstrip() for ln in text.splitlines()]
    return "\n".join(lines).strip()


def extract_reply_body(msg: Message) -> tuple[str, str]:
    """Extract (raw_text, cleaned_reply_text) from a MIME email, stripping quoted history."""
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            disposition = str(part.get("Content-Disposition") or "").lower()
            if "attachment" in disposition:
                continue
            ctype = (part.get_content_type() or "").lower()
            if ctype == "text/plain":
                txt = _decode_part_payload(part).strip()
                if txt:
                    plain_parts.append(txt)
            elif ctype == "text/html":
                txt = _decode_part_payload(part).strip()
                if txt:
                    html_parts.append(txt)
    else:
        ctype = (msg.get_content_type() or "").lower()
        txt = _decode_part_payload(msg).strip()
        if ctype == "text/html":
            html_parts.append(txt)
        elif txt:
            plain_parts.append(txt)

    if plain_parts:
        raw_text = "\n\n".join(plain_parts).strip()
    elif html_parts:
        raw_text = _html_to_text("\n".join(html_parts))
    else:
        raw_text = ""

    cleaned = strip_quoted_thread(raw_text)
    if not cleaned and raw_text:
        cleaned = raw_text.strip()
    return raw_text, cleaned


def strip_quoted_thread(text: str) -> str:
    """Strip quoted reply chains (On ... wrote:, > lines, Outlook headers) without losing new text."""
    if not text:
        return ""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    kept: list[str] = []

    for idx, line in enumerate(lines):
        stripped = line.strip()

        # Standard quote prefix
        if stripped.startswith(">"):
            break

        # Gmail / Apple Mail quote intro: "On Mon, Dec 28, 2026 at 10:00 AM X wrote:"
        if re.match(r"^On\s+.+\bwrote:\s*$", stripped, re.IGNORECASE):
            break

        # Wrapped "On ... \n ... wrote:" across two lines
        if re.match(r"^On\s+.{10,}$", stripped, re.IGNORECASE) and idx + 1 < len(lines):
            next_stripped = lines[idx + 1].strip()
            if re.match(r".*\bwrote:\s*$", next_stripped, re.IGNORECASE):
                break

        # Outlook / Exchange quote dividers
        if re.match(r"^-{2,}\s*Original Message\s*-{2,}$", stripped, re.IGNORECASE):
            break
        if re.match(r"^_{5,}$", stripped):
            break
        if re.match(r"^Begin forwarded message:\s*$", stripped, re.IGNORECASE):
            break
        if re.match(r"^From:\s+.+$", stripped, re.IGNORECASE) and idx + 1 < len(lines):
            next_line = lines[idx + 1].strip()
            if re.match(r"^(?:Sent|Date|To|Subject):\s+", next_line, re.IGNORECASE):
                break

        kept.append(line)

    # Trim trailing blank lines
    while kept and not kept[-1].strip():
        kept.pop()
    return "\n".join(kept).strip()


def detect_auto_responder(
    msg: Message,
    cleaned_body: str,
    subject: str,
    sender_email: str,
) -> tuple[bool, str]:
    """Return (True, reason) if the message is an OOO, bounce, or automated responder."""
    lowered_sender = (sender_email or "").lower()
    for token in _AUTO_SENDER_TOKENS:
        if token in lowered_sender:
            return True, f"Automated sender address ({token})"

    auto_sub = str(msg.get("Auto-Submitted") or "").strip().lower()
    if auto_sub and auto_sub != "no":
        return True, f"Auto-Submitted: {auto_sub}"

    if msg.get("X-Auto-Response-Suppress"):
        return True, "X-Auto-Response-Suppress header present"

    precedence = str(msg.get("Precedence") or "").strip().lower()
    if precedence in {"bulk", "junk", "auto_reply", "list"}:
        return True, f"Precedence: {precedence}"

    if msg.get("X-Autoreply") or msg.get("X-Autorespond"):
        return True, "X-Autoreply/X-Autorespond header present"

    ctype = (msg.get_content_type() or "").lower()
    if "report" in ctype or "delivery-status" in ctype:
        return True, f"Automated report content-type ({ctype})"

    return_path = str(msg.get("Return-Path") or "").strip()
    if return_path == "<>":
        return True, "Null Return-Path (<>) bounce indicator"

    blob = f"{subject}\n{cleaned_body}".lower()
    for phrase in _AUTO_PHRASES:
        if phrase in blob:
            return True, f"Automated phrase detected: '{phrase}'"

    return False, ""


def _match_outreach_record(
    sender_email: str,
    reply_subject: str,
    in_reply_to: str,
    references: str,
    sent_rows: list[dict[str, str]],
    sent_reply_to_orig: dict[str, str],
) -> dict[str, str] | None:
    """Match an incoming reply to the exact original outreach row in email_sent_history.csv."""
    if not sent_rows:
        return None

    by_msg_id: dict[str, dict[str, str]] = {
        row["message_id"].strip(): row
        for row in sent_rows
        if row.get("message_id", "").strip()
    }

    # 1. Exact In-Reply-To match (directly to original outreach or our previous auto-reply)
    for mid in _extract_msg_ids(in_reply_to):
        if mid in by_msg_id:
            return by_msg_id[mid]
        orig_mid = sent_reply_to_orig.get(mid)
        if orig_mid and orig_mid in by_msg_id:
            return by_msg_id[orig_mid]

    # 2. References chain match (newest / rightmost first)
    for mid in reversed(_extract_msg_ids(references)):
        if mid in by_msg_id:
            return by_msg_id[mid]
        orig_mid = sent_reply_to_orig.get(mid)
        if orig_mid and orig_mid in by_msg_id:
            return by_msg_id[orig_mid]

    # 3. Sender + normalized subject match (newest first)
    norm_subj = _normalize_subject(reply_subject)
    sender_matches = [
        row for row in sent_rows if normalize_email(row.get("recruiter_email")) == sender_email
    ]
    if sender_matches and norm_subj:
        for row in reversed(sender_matches):
            if _normalize_subject(row.get("subject", "")) == norm_subj:
                return row

    # 4. Sender-only fallback (most recent outreach to that recruiter)
    if sender_matches:
        return sender_matches[-1]

    return None


def _build_reply_message_id(
    msg: Message,
    sender_email: str,
    subject: str,
    date_header: str,
    raw_text: str,
) -> str:
    explicit = str(msg.get("Message-ID") or "").strip()
    if explicit:
        return explicit
    digest = hashlib.sha256(
        f"{sender_email}|{subject}|{date_header}|{raw_text[:200]}".encode("utf-8", errors="ignore")
    ).hexdigest()[:24]
    return f"<no-msgid-{digest}@local>"


def check_replies(
    settings: AppSettings,
    batch_size: int = 100,
    timeout_seconds: float = 30.0,
) -> ReplySyncSummary:
    """Scan Gmail INBOX in read-only mode, match replies to candidates, and persist reply records."""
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

    sent_mask = hist_df["email_sent_status"].str.strip().str.lower() == "sent"
    sent_df = hist_df.loc[sent_mask]
    if sent_df.empty:
        return summary

    sent_rows: list[dict[str, str]] = sent_df.to_dict(orient="records")
    replies_path = settings.get_replies_history_csv()
    replies_df = load_replies_history(replies_path)
    sent_reply_to_orig: dict[str, str] = {}
    if not replies_df.empty:
        for _, r_row in replies_df.iterrows():
            s_mid = str(r_row.get("sent_message_id") or "").strip()
            o_mid = str(r_row.get("original_message_id") or "").strip()
            if s_mid and o_mid:
                sent_reply_to_orig[s_mid] = o_mid

    own_email = normalize_email(settings.gmail_email)
    discovered_senders: set[str] = set()
    matched_senders: set[str] = set()
    matched_orig_ids: set[str] = set()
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
            fetch_status, msg_parts = imap_conn.fetch(id_set, "(BODY.PEEK[])")
            if fetch_status != "OK" or not msg_parts:
                continue

            for item in msg_parts:
                if not isinstance(item, tuple) or len(item) < 2:
                    continue
                raw_bytes = item[1]
                if not isinstance(raw_bytes, (bytes, bytearray)):
                    continue

                summary.messages_scanned += 1
                msg = message_from_bytes(bytes(raw_bytes))
                from_name_raw, from_addr_raw = parseaddr(_decode_mime_header(msg.get("From", "")))
                sender = normalize_email(from_addr_raw)
                if not sender or sender == own_email:
                    continue
                discovered_senders.add(sender)

                reply_subject = _decode_mime_header(msg.get("Subject", ""))
                in_reply_to = str(msg.get("In-Reply-To") or "").strip()
                references = str(msg.get("References") or "").strip()

                matched_row = _match_outreach_record(
                    sender_email=sender,
                    reply_subject=reply_subject,
                    in_reply_to=in_reply_to,
                    references=references,
                    sent_rows=sent_rows,
                    sent_reply_to_orig=sent_reply_to_orig,
                )
                if matched_row is None:
                    continue

                raw_body, cleaned_body = extract_reply_body(msg)
                date_header = str(msg.get("Date") or "").strip()
                reply_ts = _format_reply_timestamp(date_header)
                reply_msg_id = _build_reply_message_id(
                    msg, sender, reply_subject, date_header, raw_body
                )
                is_auto, auto_reason = detect_auto_responder(
                    msg, cleaned_body, reply_subject, sender
                )

                recruiter_name = (
                    from_name_raw.strip()
                    or str(matched_row.get("recruiter_name") or "").strip()
                )
                orig_mid = str(matched_row.get("message_id") or "").strip()

                is_new, _ = upsert_detected_reply(
                    {
                        "reply_message_id": reply_msg_id,
                        "original_message_id": orig_mid,
                        "in_reply_to": in_reply_to,
                        "references": references,
                        "recruiter_name": recruiter_name,
                        "recruiter_email": sender,
                        "candidate": str(matched_row.get("candidate") or "").strip(),
                        "role": str(matched_row.get("role") or "").strip(),
                        "original_subject": str(matched_row.get("subject") or "").strip(),
                        "reply_subject": reply_subject,
                        "reply_timestamp": reply_ts,
                        "raw_reply_text": raw_body,
                        "cleaned_reply_text": cleaned_body,
                        "is_auto_responder": "1" if is_auto else "0",
                        "auto_responder_reason": auto_reason,
                    },
                    replies_path=replies_path,
                )
                if is_new:
                    summary.new_replies_persisted += 1

                summary.detected_replies.append(
                    DetectedReply(
                        reply_message_id=reply_msg_id,
                        original_message_id=orig_mid,
                        in_reply_to=in_reply_to,
                        references=references,
                        recruiter_name=recruiter_name,
                        recruiter_email=sender,
                        candidate=str(matched_row.get("candidate") or "").strip(),
                        role=str(matched_row.get("role") or "").strip(),
                        original_subject=str(matched_row.get("subject") or "").strip(),
                        reply_subject=reply_subject,
                        reply_timestamp=reply_ts,
                        raw_reply_text=raw_body,
                        cleaned_reply_text=cleaned_body,
                        is_auto_responder=is_auto,
                        auto_responder_reason=auto_reason,
                        is_new=is_new,
                    )
                )

                if not is_auto:
                    matched_senders.add(sender)
                    if orig_mid:
                        matched_orig_ids.add(orig_mid)

        summary.unique_senders_found = len(discovered_senders)
        summary.matched_emails = sorted(matched_senders)

        if matched_senders or matched_orig_ids:
            summary.records_updated = mark_replies_detected(
                matched_senders,
                history_path=settings.email_history_csv,
                original_message_ids=matched_orig_ids,
            )
            logger.info(
                "IMAP reply sync matched %d human recruiter(s); updated %d outreach record(s).",
                len(summary.matched_emails),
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
