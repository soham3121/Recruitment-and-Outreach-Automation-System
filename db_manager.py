"""CSV flat-database management with schema validation, migration, and deduplication."""

from __future__ import annotations

import os
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

import pandas as pd

from logger_util import get_logger

logger = get_logger("db_manager")

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_RECRUITERS_CSV = BASE_DIR / "recruiters.csv"
DEFAULT_HISTORY_CSV = BASE_DIR / "email_sent_history.csv"
DEFAULT_REPLIES_CSV = BASE_DIR / "replies_history.csv"

RECRUITERS_COLUMNS: list[str] = [
    "recruiter_name",
    "recruiter_email",
    "role",
    "post_url",
    "job_description",
    "email_sent_status",
    "timestamp",
]

EMAIL_HISTORY_COLUMNS: list[str] = [
    "recruiter_name",
    "recruiter_email",
    "role",
    "post_url",
    "candidate",
    "email_sent_status",
    "timestamp",
    "subject",
    "message_id",
    "followup_count",
    "last_followup_at",
    "replied",
    "original_body",
]

REPLIES_COLUMNS: list[str] = [
    "reply_message_id",
    "original_message_id",
    "in_reply_to",
    "references",
    "recruiter_name",
    "recruiter_email",
    "candidate",
    "role",
    "original_subject",
    "reply_subject",
    "reply_timestamp",
    "raw_reply_text",
    "cleaned_reply_text",
    "is_auto_responder",
    "auto_responder_reason",
    "auto_reply_status",
    "ai_reply_text",
    "ai_provider",
    "ai_model",
    "sent_message_id",
    "sent_timestamp",
    "error_message",
]

RECRUITER_DEFAULTS: dict[str, str] = {col: "" for col in RECRUITERS_COLUMNS}
RECRUITER_DEFAULTS["email_sent_status"] = "pending"

HISTORY_DEFAULTS: dict[str, str] = {col: "" for col in EMAIL_HISTORY_COLUMNS}
HISTORY_DEFAULTS["followup_count"] = "0"
HISTORY_DEFAULTS["replied"] = "0"

REPLIES_DEFAULTS: dict[str, str] = {col: "" for col in REPLIES_COLUMNS}
REPLIES_DEFAULTS["is_auto_responder"] = "0"
REPLIES_DEFAULTS["auto_reply_status"] = "PENDING"

VALID_RECRUITER_STATUSES = {"pending", "sent", "failed", "mismatched_role"}
VALID_HISTORY_STATUSES = {"sent", "failed"}
VALID_AUTO_REPLY_STATUSES = {"PENDING", "SENT", "SKIPPED_AUTO_REPLY", "FAILED"}

_CSV_LOCK = threading.Lock()


class DatabaseError(RuntimeError):
    """Raised when reading, migrating, or writing CSV databases fails."""


def current_timestamp() -> str:
    """Return current local timestamp formatted as YYYY-MM-DD HH:MM:SS."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def normalize_email(email: str | None) -> str:
    """Normalize an email address for case-insensitive comparison."""
    return (email or "").strip().lower()


def _atomic_write_dataframe(df: pd.DataFrame, target_path: Path, columns: list[str]) -> None:
    """Write a DataFrame to CSV atomically using a temporary file in the same folder."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    ordered_df = df.reindex(columns=columns, fill_value="")
    tmp_path = target_path.with_name(f".{target_path.name}.{os.getpid()}.tmp")
    try:
        ordered_df.to_csv(tmp_path, index=False, encoding="utf-8")
        os.replace(tmp_path, target_path)
    except OSError as exc:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise DatabaseError(f"Failed writing CSV database {target_path}: {exc}") from exc


def _read_and_migrate_csv(
    path: Path,
    expected_columns: list[str],
    defaults: dict[str, str],
) -> pd.DataFrame:
    """Ensure CSV exists, validate headers, migrate schema if needed, and return DataFrame."""
    path.parent.mkdir(parents=True, exist_ok=True)

    if not path.exists() or path.stat().st_size == 0:
        empty_df = pd.DataFrame(columns=expected_columns, dtype=str)
        _atomic_write_dataframe(empty_df, path, expected_columns)
        return empty_df

    try:
        df = pd.read_csv(path, dtype=str, keep_default_na=False)
    except Exception as exc:
        raise DatabaseError(f"Failed to parse CSV database {path}: {exc}") from exc

    existing_cols = list(df.columns)
    needs_migration = existing_cols != expected_columns

    for col in expected_columns:
        if col not in df.columns:
            df[col] = defaults.get(col, "")
            needs_migration = True

    df = df[expected_columns].copy()
    for col in expected_columns:
        df[col] = df[col].fillna(defaults.get(col, "")).astype(str)

    # Ensure integer-like string columns are valid digits
    for int_col in ("followup_count", "replied"):
        if int_col in df.columns:
            cleaned = df[int_col].apply(lambda v: v.strip() if v.strip().isdigit() else "0")
            if not cleaned.equals(df[int_col]):
                df[int_col] = cleaned
                needs_migration = True

    if needs_migration:
        logger.info("Migrating CSV schema for %s to %s", path.name, expected_columns)
        _atomic_write_dataframe(df, path, expected_columns)

    return df


def init_databases(
    recruiters_path: Path | None = None,
    history_path: Path | None = None,
    replies_path: Path | None = None,
) -> tuple[Path, Path]:
    """Ensure CSV databases exist with valid, up-to-date headers."""
    rec_path = recruiters_path or DEFAULT_RECRUITERS_CSV
    hist_path = history_path or DEFAULT_HISTORY_CSV
    rep_path = replies_path or hist_path.with_name("replies_history.csv")
    with _CSV_LOCK:
        _read_and_migrate_csv(rec_path, RECRUITERS_COLUMNS, RECRUITER_DEFAULTS)
        _read_and_migrate_csv(hist_path, EMAIL_HISTORY_COLUMNS, HISTORY_DEFAULTS)
        _read_and_migrate_csv(rep_path, REPLIES_COLUMNS, REPLIES_DEFAULTS)
    return rec_path, hist_path


def load_recruiters(recruiters_path: Path | None = None) -> pd.DataFrame:
    """Load and validate recruiters.csv."""
    path = recruiters_path or DEFAULT_RECRUITERS_CSV
    with _CSV_LOCK:
        return _read_and_migrate_csv(path, RECRUITERS_COLUMNS, RECRUITER_DEFAULTS)


def load_email_history(history_path: Path | None = None) -> pd.DataFrame:
    """Load and validate email_sent_history.csv."""
    path = history_path or DEFAULT_HISTORY_CSV
    with _CSV_LOCK:
        return _read_and_migrate_csv(path, EMAIL_HISTORY_COLUMNS, HISTORY_DEFAULTS)


def load_replies_history(replies_path: Path | None = None) -> pd.DataFrame:
    """Load and validate replies_history.csv."""
    path = replies_path or DEFAULT_REPLIES_CSV
    with _CSV_LOCK:
        return _read_and_migrate_csv(path, REPLIES_COLUMNS, REPLIES_DEFAULTS)


def add_recruiter_records(
    records: Iterable[dict[str, Any]],
    recruiters_path: Path | None = None,
) -> tuple[int, int]:
    """Insert new recruiter records into recruiters.csv with duplicate prevention.

    Returns (inserted_count, skipped_duplicate_count).
    """
    path = recruiters_path or DEFAULT_RECRUITERS_CSV
    with _CSV_LOCK:
        df = _read_and_migrate_csv(path, RECRUITERS_COLUMNS, RECRUITER_DEFAULTS)

        seen_email_url: set[tuple[str, str]] = set()
        seen_email_role: set[tuple[str, str]] = set()
        for _, row in df.iterrows():
            email = normalize_email(row["recruiter_email"])
            url = str(row["post_url"]).strip()
            role = str(row["role"]).strip().lower()
            if email and url:
                seen_email_url.add((email, url))
            if email and role:
                seen_email_role.add((email, role))

        new_rows: list[dict[str, str]] = []
        skipped = 0

        for item in records:
            email = normalize_email(str(item.get("recruiter_email", "")))
            if not email:
                skipped += 1
                continue

            url = str(item.get("post_url", "")).strip()
            role = str(item.get("role", "")).strip()
            role_key = role.lower()

            if (url and (email, url) in seen_email_url) or (
                role_key and (email, role_key) in seen_email_role
            ):
                skipped += 1
                continue

            status = str(item.get("email_sent_status", "pending")).strip() or "pending"
            if status not in VALID_RECRUITER_STATUSES:
                status = "pending"

            new_rows.append(
                {
                    "recruiter_name": str(item.get("recruiter_name", "")).strip(),
                    "recruiter_email": email,
                    "role": role,
                    "post_url": url,
                    "job_description": str(item.get("job_description", "")).strip(),
                    "email_sent_status": status,
                    "timestamp": str(item.get("timestamp", "")).strip() or current_timestamp(),
                }
            )
            if url:
                seen_email_url.add((email, url))
            if role_key:
                seen_email_role.add((email, role_key))

        if new_rows:
            added_df = pd.DataFrame(new_rows, columns=RECRUITERS_COLUMNS, dtype=str)
            combined = pd.concat([df, added_df], ignore_index=True)
            _atomic_write_dataframe(combined, path, RECRUITERS_COLUMNS)

        return len(new_rows), skipped


def update_recruiter_status(
    recruiter_email: str,
    new_status: str,
    role: str | None = None,
    post_url: str | None = None,
    recruiters_path: Path | None = None,
) -> int:
    """Update email_sent_status in recruiters.csv for matching records. Returns updated count."""
    if new_status not in VALID_RECRUITER_STATUSES:
        raise ValueError(f"Invalid recruiter status: {new_status}")

    path = recruiters_path or DEFAULT_RECRUITERS_CSV
    target_email = normalize_email(recruiter_email)
    with _CSV_LOCK:
        df = _read_and_migrate_csv(path, RECRUITERS_COLUMNS, RECRUITER_DEFAULTS)
        if df.empty:
            return 0

        mask = df["recruiter_email"].str.strip().str.lower() == target_email
        if role is not None:
            mask = mask & (df["role"].str.strip().str.lower() == role.strip().lower())
        if post_url is not None and post_url.strip():
            mask = mask & (df["post_url"].str.strip() == post_url.strip())

        updated = int(mask.sum())
        if updated > 0:
            df.loc[mask, "email_sent_status"] = new_status
            _atomic_write_dataframe(df, path, RECRUITERS_COLUMNS)
        return updated


def get_contacted_emails_for_candidate(
    candidate_name: str,
    history_path: Path | None = None,
) -> set[str]:
    """Return normalized recruiter emails already contacted (sent) for this candidate."""
    df = load_email_history(history_path)
    if df.empty:
        return set()
    target = candidate_name.strip().lower()
    mask = (
        (df["candidate"].str.strip().str.lower() == target)
        & (df["email_sent_status"].str.strip().str.lower() == "sent")
    )
    return {normalize_email(e) for e in df.loc[mask, "recruiter_email"].tolist() if e}


def has_contacted_recruiter(
    recruiter_email: str,
    candidate_name: str,
    history_path: Path | None = None,
) -> bool:
    """Check whether a recruiter email has already been sent an email for this candidate."""
    return normalize_email(recruiter_email) in get_contacted_emails_for_candidate(
        candidate_name, history_path
    )


def get_pending_recruiters_for_candidate(
    candidate_name: str,
    target_roles: Iterable[str] | None = None,
    recruiters_path: Path | None = None,
    history_path: Path | None = None,
) -> pd.DataFrame:
    """Return pending recruiter rows not yet contacted on behalf of candidate_name."""
    rec_df = load_recruiters(recruiters_path)
    if rec_df.empty:
        return rec_df

    mask = rec_df["email_sent_status"].str.strip().str.lower() == "pending"
    if target_roles is not None:
        normalized_roles = {r.strip().lower() for r in target_roles if r.strip()}
        if normalized_roles:
            mask = mask & rec_df["role"].str.strip().str.lower().isin(normalized_roles)

    pending_df = rec_df.loc[mask].copy()
    if pending_df.empty:
        return pending_df

    contacted = get_contacted_emails_for_candidate(candidate_name, history_path)
    if contacted:
        pending_df = pending_df[
            ~pending_df["recruiter_email"].str.strip().str.lower().isin(contacted)
        ].copy()

    return pending_df.reset_index(drop=True)


def record_email_outreach(
    recruiter_name: str,
    recruiter_email: str,
    role: str,
    post_url: str,
    candidate: str,
    email_sent_status: str,
    subject: str,
    message_id: str = "",
    timestamp: str | None = None,
    history_path: Path | None = None,
    original_body: str = "",
) -> None:
    """Append an outreach dispatch event to email_sent_history.csv."""
    if email_sent_status not in VALID_HISTORY_STATUSES:
        raise ValueError(f"Invalid history email status: {email_sent_status}")

    path = history_path or DEFAULT_HISTORY_CSV
    with _CSV_LOCK:
        df = _read_and_migrate_csv(path, EMAIL_HISTORY_COLUMNS, HISTORY_DEFAULTS)
        new_row = pd.DataFrame(
            [
                {
                    "recruiter_name": recruiter_name.strip(),
                    "recruiter_email": normalize_email(recruiter_email),
                    "role": role.strip(),
                    "post_url": post_url.strip(),
                    "candidate": candidate.strip(),
                    "email_sent_status": email_sent_status,
                    "timestamp": (timestamp or current_timestamp()).strip(),
                    "subject": subject.strip(),
                    "message_id": message_id.strip(),
                    "followup_count": "0",
                    "last_followup_at": "",
                    "replied": "0",
                    "original_body": (original_body or "").strip(),
                }
            ],
            columns=EMAIL_HISTORY_COLUMNS,
            dtype=str,
        )
        combined = pd.concat([df, new_row], ignore_index=True)
        _atomic_write_dataframe(combined, path, EMAIL_HISTORY_COLUMNS)


def get_followup_eligible_records(
    followup_days: int = 7,
    max_followups: int = 1,
    history_path: Path | None = None,
    now: datetime | None = None,
) -> pd.DataFrame:
    """Return sent, unreplied outreach rows eligible for follow-up (>= followup_days old)."""
    df = load_email_history(history_path)
    if df.empty:
        return df

    ref_now = now or datetime.now()
    cutoff = ref_now - timedelta(days=followup_days)

    eligible_indices: list[int] = []
    for idx, row in df.iterrows():
        if row["email_sent_status"].strip().lower() != "sent":
            continue
        if int(row["replied"] or "0") != 0:
            continue
        if int(row["followup_count"] or "0") >= max_followups:
            continue
        if not row["message_id"].strip():
            continue

        ts_str = row["timestamp"].strip()
        try:
            sent_dt = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue

        if sent_dt <= cutoff:
            eligible_indices.append(int(idx))

    return df.loc[eligible_indices].copy().reset_index(drop=True)


def increment_followup_record(
    recruiter_email: str,
    candidate: str,
    message_id: str,
    followup_timestamp: str | None = None,
    history_path: Path | None = None,
) -> int:
    """Increment followup_count and set last_followup_at for a specific outreach record."""
    path = history_path or DEFAULT_HISTORY_CSV
    target_email = normalize_email(recruiter_email)
    target_candidate = candidate.strip().lower()
    target_msg_id = message_id.strip()

    with _CSV_LOCK:
        df = _read_and_migrate_csv(path, EMAIL_HISTORY_COLUMNS, HISTORY_DEFAULTS)
        if df.empty:
            return 0

        mask = (
            (df["recruiter_email"].str.strip().str.lower() == target_email)
            & (df["candidate"].str.strip().str.lower() == target_candidate)
            & (df["message_id"].str.strip() == target_msg_id)
        )
        updated = int(mask.sum())
        if updated > 0:
            stamp = followup_timestamp or current_timestamp()
            for idx in df.index[mask]:
                current_count = int(df.at[idx, "followup_count"] or "0")
                df.at[idx, "followup_count"] = str(current_count + 1)
                df.at[idx, "last_followup_at"] = stamp
            _atomic_write_dataframe(df, path, EMAIL_HISTORY_COLUMNS)
        return updated


def mark_replies_detected(
    sender_emails: Iterable[str],
    history_path: Path | None = None,
    original_message_ids: Iterable[str] | None = None,
) -> int:
    """Set replied=1 for matching outreach rows in email_sent_history.csv."""
    normalized_senders = {normalize_email(e) for e in sender_emails if normalize_email(e)}
    normalized_msg_ids = {m.strip() for m in (original_message_ids or ()) if m and m.strip()}
    if not normalized_senders and not normalized_msg_ids:
        return 0

    path = history_path or DEFAULT_HISTORY_CSV
    with _CSV_LOCK:
        df = _read_and_migrate_csv(path, EMAIL_HISTORY_COLUMNS, HISTORY_DEFAULTS)
        if df.empty:
            return 0

        sent_mask = df["email_sent_status"].str.strip().str.lower() == "sent"
        unreplied_mask = df["replied"].str.strip() != "1"

        if normalized_msg_ids:
            match_mask = df["message_id"].str.strip().isin(normalized_msg_ids)
            if normalized_senders:
                match_mask = match_mask | df["recruiter_email"].str.strip().str.lower().isin(
                    normalized_senders
                )
        else:
            match_mask = df["recruiter_email"].str.strip().str.lower().isin(normalized_senders)

        mask = sent_mask & unreplied_mask & match_mask
        updated = int(mask.sum())
        if updated > 0:
            df.loc[mask, "replied"] = "1"
            _atomic_write_dataframe(df, path, EMAIL_HISTORY_COLUMNS)
        return updated


def upsert_detected_reply(
    record: dict[str, Any],
    replies_path: Path | None = None,
) -> tuple[bool, dict[str, str]]:
    """Insert a detected recruiter reply if its reply_message_id is not already recorded.

    Returns (is_new, row_dict).
    """
    path = replies_path or DEFAULT_REPLIES_CSV
    reply_msg_id = str(record.get("reply_message_id", "")).strip()
    if not reply_msg_id:
        raise ValueError("reply_message_id is required to persist a detected reply.")

    is_auto = "1" if str(record.get("is_auto_responder", "0")).strip() == "1" else "0"
    default_status = "SKIPPED_AUTO_REPLY" if is_auto == "1" else "PENDING"
    status = str(record.get("auto_reply_status", default_status)).strip() or default_status
    if status not in VALID_AUTO_REPLY_STATUSES:
        status = default_status

    with _CSV_LOCK:
        df = _read_and_migrate_csv(path, REPLIES_COLUMNS, REPLIES_DEFAULTS)
        if not df.empty:
            existing_mask = df["reply_message_id"].str.strip() == reply_msg_id
            if existing_mask.any():
                existing_row = {
                    col: str(df.loc[existing_mask].iloc[0][col]) for col in REPLIES_COLUMNS
                }
                return False, existing_row

        row_data = {
            "reply_message_id": reply_msg_id,
            "original_message_id": str(record.get("original_message_id", "")).strip(),
            "in_reply_to": str(record.get("in_reply_to", "")).strip(),
            "references": str(record.get("references", "")).strip(),
            "recruiter_name": str(record.get("recruiter_name", "")).strip(),
            "recruiter_email": normalize_email(str(record.get("recruiter_email", ""))),
            "candidate": str(record.get("candidate", "")).strip(),
            "role": str(record.get("role", "")).strip(),
            "original_subject": str(record.get("original_subject", "")).strip(),
            "reply_subject": str(record.get("reply_subject", "")).strip(),
            "reply_timestamp": str(record.get("reply_timestamp", "")).strip() or current_timestamp(),
            "raw_reply_text": str(record.get("raw_reply_text", "")).strip(),
            "cleaned_reply_text": str(record.get("cleaned_reply_text", "")).strip(),
            "is_auto_responder": is_auto,
            "auto_responder_reason": str(record.get("auto_responder_reason", "")).strip(),
            "auto_reply_status": status,
            "ai_reply_text": str(record.get("ai_reply_text", "")).strip(),
            "ai_provider": str(record.get("ai_provider", "")).strip(),
            "ai_model": str(record.get("ai_model", "")).strip(),
            "sent_message_id": str(record.get("sent_message_id", "")).strip(),
            "sent_timestamp": str(record.get("sent_timestamp", "")).strip(),
            "error_message": str(record.get("error_message", "")).strip(),
        }
        new_df = pd.DataFrame([row_data], columns=REPLIES_COLUMNS, dtype=str)
        combined = pd.concat([df, new_df], ignore_index=True)
        _atomic_write_dataframe(combined, path, REPLIES_COLUMNS)
        return True, row_data


def update_reply_dispatch_status(
    reply_message_id: str,
    auto_reply_status: str,
    ai_reply_text: str = "",
    ai_provider: str = "",
    ai_model: str = "",
    sent_message_id: str = "",
    sent_timestamp: str | None = None,
    error_message: str = "",
    replies_path: Path | None = None,
) -> int:
    """Update auto-reply dispatch state for a specific reply_message_id."""
    if auto_reply_status not in VALID_AUTO_REPLY_STATUSES:
        raise ValueError(f"Invalid auto_reply_status: {auto_reply_status}")

    path = replies_path or DEFAULT_REPLIES_CSV
    target_id = reply_message_id.strip()
    with _CSV_LOCK:
        df = _read_and_migrate_csv(path, REPLIES_COLUMNS, REPLIES_DEFAULTS)
        if df.empty:
            return 0

        mask = df["reply_message_id"].str.strip() == target_id
        updated = int(mask.sum())
        if updated > 0:
            df.loc[mask, "auto_reply_status"] = auto_reply_status
            if ai_reply_text:
                df.loc[mask, "ai_reply_text"] = ai_reply_text.strip()
            if ai_provider:
                df.loc[mask, "ai_provider"] = ai_provider.strip()
            if ai_model:
                df.loc[mask, "ai_model"] = ai_model.strip()
            if sent_message_id:
                df.loc[mask, "sent_message_id"] = sent_message_id.strip()
            if auto_reply_status == "SENT":
                df.loc[mask, "sent_timestamp"] = (sent_timestamp or current_timestamp()).strip()
                df.loc[mask, "error_message"] = ""
            elif error_message:
                df.loc[mask, "error_message"] = error_message.strip()
            _atomic_write_dataframe(df, path, REPLIES_COLUMNS)
        return updated


def get_unanswered_human_replies(replies_path: Path | None = None) -> pd.DataFrame:
    """Return human recruiter replies that still need an AI auto-reply (PENDING or FAILED)."""
    df = load_replies_history(replies_path)
    if df.empty:
        return df
    mask = (df["is_auto_responder"].str.strip() != "1") & (
        df["auto_reply_status"].str.strip().isin(["PENDING", "FAILED"])
    )
    return df.loc[mask].copy().reset_index(drop=True)


def get_oldest_unreplied_timestamp(
    default_lookback_days: int = 30,
    history_path: Path | None = None,
    now: datetime | None = None,
) -> datetime:
    """Return the oldest timestamp among unreplied sent emails, or now - default_lookback_days."""
    ref_now = now or datetime.now()
    fallback = ref_now - timedelta(days=default_lookback_days)
    df = load_email_history(history_path)
    if df.empty:
        return fallback

    mask = (df["email_sent_status"].str.strip().str.lower() == "sent") & (
        df["replied"].str.strip() != "1"
    )
    timestamps: list[datetime] = []
    for ts_str in df.loc[mask, "timestamp"].tolist():
        try:
            timestamps.append(datetime.strptime(ts_str.strip(), "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            continue
    return min(timestamps) if timestamps else fallback


def count_emails_sent_today(
    history_path: Path | None = None,
    now: datetime | None = None,
) -> int:
    """Count total emails with status 'sent' dispatched on today's local date."""
    df = load_email_history(history_path)
    if df.empty:
        return 0
    today_prefix = (now or datetime.now()).strftime("%Y-%m-%d")
    mask = (df["email_sent_status"].str.strip().str.lower() == "sent") & (
        df["timestamp"].str.strip().str.startswith(today_prefix)
    )
    return int(mask.sum())

