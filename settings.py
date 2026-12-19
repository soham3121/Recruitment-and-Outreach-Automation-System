"""Environment-variable configuration loader and validator."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from logger_util import register_sensitive_values

BASE_DIR = Path(__file__).resolve().parent


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _parse_int(value: str | None, default: int, minimum: int = 0) -> int:
    if value is None or not value.strip():
        return default
    try:
        parsed = int(value.strip())
        return max(parsed, minimum)
    except ValueError:
        return default


def _parse_float(value: str | None, default: float, minimum: float = 0.0) -> float:
    if value is None or not value.strip():
        return default
    try:
        parsed = float(value.strip())
        return max(parsed, minimum)
    except ValueError:
        return default


@dataclass(frozen=True)
class AppSettings:
    """Immutable application settings loaded from environment variables."""

    gmail_email: str
    gmail_app_password: str
    team_lead_email: str
    admin_bcc_email: str
    cc_candidate_on_outreach: bool

    gemini_api_key: str
    gemini_model: str
    groq_api_key: str
    groq_model: str
    openrouter_api_key: str
    openrouter_model: str

    daily_email_limit: int
    email_send_delay_seconds: float
    followup_days: int
    followup_max_count: int
    imap_default_lookback_days: int
    log_level: str

    session_file: Path
    recruiters_csv: Path
    email_history_csv: Path
    clients_dir: Path
    scratch_dir: Path
    analytics_report_html: Path

    linkedin_max_posts_per_run: int = 20
    linkedin_min_delay_seconds: float = 1.2
    linkedin_max_delay_seconds: float = 3.2
    linkedin_role_cooldown_seconds: float = 6.0

    @classmethod
    def from_env(cls, env_path: Path | None = None) -> "AppSettings":
        """Load configuration from .env (if present) and process environment."""
        dotenv_target = env_path or (BASE_DIR / ".env")
        if dotenv_target.exists():
            load_dotenv(dotenv_path=dotenv_target, override=False)

        gmail_email = os.getenv("GMAIL_EMAIL", "").strip()
        gmail_app_password = os.getenv("GMAIL_APP_PASSWORD", "").strip()
        gemini_api_key = os.getenv("GEMINI_API_KEY", "").strip()
        groq_api_key = os.getenv("GROQ_API_KEY", "").strip()
        openrouter_api_key = os.getenv("OPENROUTER_API_KEY", "").strip()

        register_sensitive_values(
            gmail_app_password,
            gemini_api_key,
            groq_api_key,
            openrouter_api_key,
        )

        return cls(
            gmail_email=gmail_email,
            gmail_app_password=gmail_app_password,
            team_lead_email=os.getenv("TEAM_LEAD_EMAIL", "").strip(),
            admin_bcc_email=os.getenv("ADMIN_BCC_EMAIL", "").strip(),
            cc_candidate_on_outreach=_parse_bool(
                os.getenv("CC_CANDIDATE_ON_OUTREACH"), default=True
            ),
            gemini_api_key=gemini_api_key,
            gemini_model=os.getenv("GEMINI_MODEL", "gemini-2.0-flash").strip()
            or "gemini-2.0-flash",
            groq_api_key=groq_api_key,
            groq_model=os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile").strip()
            or "llama-3.3-70b-versatile",
            openrouter_api_key=openrouter_api_key,
            openrouter_model=os.getenv(
                "OPENROUTER_MODEL", "meta-llama/llama-3.3-70b-instruct:free"
            ).strip()
            or "meta-llama/llama-3.3-70b-instruct:free",
            daily_email_limit=_parse_int(os.getenv("DAILY_EMAIL_LIMIT"), default=25, minimum=1),
            email_send_delay_seconds=_parse_float(
                os.getenv("EMAIL_SEND_DELAY_SECONDS"), default=3.0, minimum=0.0
            ),
            followup_days=_parse_int(os.getenv("FOLLOWUP_DAYS"), default=7, minimum=1),
            followup_max_count=_parse_int(os.getenv("FOLLOWUP_MAX_COUNT"), default=1, minimum=1),
            imap_default_lookback_days=_parse_int(
                os.getenv("IMAP_DEFAULT_LOOKBACK_DAYS"), default=30, minimum=1
            ),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
            session_file=BASE_DIR / "session.json",
            recruiters_csv=BASE_DIR / "recruiters.csv",
            email_history_csv=BASE_DIR / "email_sent_history.csv",
            clients_dir=BASE_DIR / "clients",
            scratch_dir=BASE_DIR / "scratch",
            analytics_report_html=BASE_DIR / "analytics_report.html",
            linkedin_max_posts_per_run=_parse_int(
                os.getenv("LINKEDIN_MAX_POSTS_PER_RUN"), default=20, minimum=1
            ),
            linkedin_min_delay_seconds=(
                min_delay := _parse_float(
                    os.getenv("LINKEDIN_MIN_DELAY_SECONDS"), default=1.2, minimum=0.0
                )
            ),
            linkedin_max_delay_seconds=max(
                _parse_float(os.getenv("LINKEDIN_MAX_DELAY_SECONDS"), default=3.2, minimum=0.0),
                min_delay,
            ),
            linkedin_role_cooldown_seconds=_parse_float(
                os.getenv("LINKEDIN_ROLE_COOLDOWN_SECONDS"), default=6.0, minimum=0.0
            ),
        )

    def validate_gmail(self) -> list[str]:
        """Return missing Gmail configuration error messages, if any."""
        errors: list[str] = []
        if not self.gmail_email or "your_gmail_address" in self.gmail_email:
            errors.append("GMAIL_EMAIL is not configured in .env.")
        if not self.gmail_app_password or "abcd efgh" in self.gmail_app_password:
            errors.append("GMAIL_APP_PASSWORD is not configured in .env.")
        return errors

    def configured_ai_providers(self) -> list[str]:
        """Return the ordered list of configured AI provider names."""
        providers: list[str] = []
        if self.gemini_api_key and "YourGeminiApiKeyHere" not in self.gemini_api_key:
            providers.append("gemini")
        if self.groq_api_key and "yourGroqApiKeyHere" not in self.groq_api_key:
            providers.append("groq")
        if self.openrouter_api_key and "yourOpenRouterApiKeyHere" not in self.openrouter_api_key:
            providers.append("openrouter")
        return providers
