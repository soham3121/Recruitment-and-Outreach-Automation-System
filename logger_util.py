"""Centralized logging configuration with automatic secret redaction."""

from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Iterable

LOG_DIR = Path(__file__).resolve().parent / "scratch"
DEFAULT_LOG_FILE = LOG_DIR / "app.log"

_SENSITIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Gemini, Groq, OpenRouter API keys and generic Bearer tokens
    re.compile(r"(AIza[0-9A-Za-z\-_]{16,})"),
    re.compile(r"(gsk_[0-9A-Za-z]{16,})"),
    re.compile(r"(sk-or-v1-[0-9A-Za-z]{16,})"),
    re.compile(r"(sk-[0-9A-Za-z\-_]{16,})"),
    re.compile(r"(Bearer\s+[0-9A-Za-z\-_.=]{10,})", re.IGNORECASE),
    # Key=value or header style secrets
    re.compile(
        r"((?:password|app_password|api_key|token|cookie|sessionid|li_at|secret)"
        r"\s*[:=]\s*['\"]?)([^\s'\",;}{]+)",
        re.IGNORECASE,
    ),
)


def redact_sensitive(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Redact known API keys, passwords, cookies, and explicit secret values from text."""
    if not text:
        return text

    sanitized = text
    for secret in extra_secrets:
        if secret and len(secret) >= 4:
            sanitized = sanitized.replace(secret, "[REDACTED]")

    for idx, pattern in enumerate(_SENSITIVE_PATTERNS):
        if idx == len(_SENSITIVE_PATTERNS) - 1:
            sanitized = pattern.sub(r"\1[REDACTED]", sanitized)
        else:
            sanitized = pattern.sub("[REDACTED]", sanitized)
    return sanitized


class SecretRedactingFilter(logging.Filter):
    """Logging filter that scrubs credentials and API keys from log records."""

    def __init__(self, extra_secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._extra_secrets = tuple(s for s in extra_secrets if s and len(s) >= 4)

    def update_secrets(self, extra_secrets: Iterable[str]) -> None:
        """Update literal secret values to redact from log output."""
        self._extra_secrets = tuple(s for s in extra_secrets if s and len(s) >= 4)

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_sensitive(record.msg, self._extra_secrets)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: redact_sensitive(str(v), self._extra_secrets) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    redact_sensitive(v, self._extra_secrets) if isinstance(v, str) else v
                    for v in record.args
                )
        return True


_REDACT_FILTER = SecretRedactingFilter()


def register_sensitive_values(*values: str | None) -> None:
    """Register literal runtime secrets (e.g., from .env) so logs never leak them."""
    cleaned = [v.strip() for v in values if v and v.strip()]
    existing = set(_REDACT_FILTER._extra_secrets)
    existing.update(cleaned)
    _REDACT_FILTER.update_secrets(existing)


def setup_logging(
    level: str = "INFO",
    log_file: Path | None = None,
    enable_console: bool = False,
) -> logging.Logger:
    """Configure application logging with file rotation and secret redaction."""
    target_file = log_file or DEFAULT_LOG_FILE
    target_file.parent.mkdir(parents=True, exist_ok=True)

    root_logger = logging.getLogger("c2c_automation")
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    root_logger.setLevel(numeric_level)

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Reset handlers only for our namespace logger to avoid duplicate entries.
    root_logger.handlers.clear()
    root_logger.propagate = False

    file_handler = RotatingFileHandler(
        target_file,
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setLevel(numeric_level)
    file_handler.setFormatter(formatter)
    file_handler.addFilter(_REDACT_FILTER)
    root_logger.addHandler(file_handler)

    if enable_console:
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(numeric_level)
        stream_handler.setFormatter(formatter)
        stream_handler.addFilter(_REDACT_FILTER)
        root_logger.addHandler(stream_handler)

    return root_logger


def get_logger(name: str) -> logging.Logger:
    """Return a child logger under the c2c_automation namespace."""
    base = logging.getLogger("c2c_automation")
    if not base.handlers:
        setup_logging()
    return base.getChild(name)
