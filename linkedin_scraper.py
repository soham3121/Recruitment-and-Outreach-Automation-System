"""LinkedIn opportunity search, strict US/C2C/domain filtering, and email extraction."""

from __future__ import annotations

import base64
import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote_plus, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from playwright.sync_api import (
    Browser,
    BrowserContext,
    Error as PlaywrightError,
    Page,
    Response,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

from client_config import (
    BENCH_EXCLUSION_PHRASES,
    DEFAULT_EXCLUSION_KEYWORDS,
    DOMAIN_MISMATCH_KEYWORDS,
    NON_USA_INDICATORS,
    US_LOCATION_TERMS,
    US_STATE_CODES,
    extract_skills_from_text,
)
from db_manager import add_recruiter_records, current_timestamp
from job_text import normalize_job_spacing
from linkedin_login import is_authenticated_url, is_challenge_url
from logger_util import get_logger

logger = get_logger("linkedin_scraper")

US_GEO_URN = "103644278"
DEFAULT_POST_MAX_AGE_HOURS = 48
EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")

_DESKTOP_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_CHROMIUM_STEALTH_ARGS: list[str] = [
    "--disable-blink-features=AutomationControlled",
    "--no-sandbox",
]

_STEALTH_INIT_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
(() => {
    window.__c2cCopiedText = '';
    const origClipboard = navigator.clipboard;
    if (origClipboard && typeof origClipboard.writeText === 'function') {
        const origWriteText = origClipboard.writeText.bind(origClipboard);
        origClipboard.writeText = async (text) => {
            window.__c2cCopiedText = String(text || '');
            try {
                return await origWriteText(text);
            } catch (e) {
                return undefined;
            }
        };
    }
    const origExecCommand = document.execCommand ? document.execCommand.bind(document) : null;
    if (origExecCommand) {
        document.execCommand = function(commandId, showUI, value) {
            if (String(commandId || '').toLowerCase() === 'copy') {
                try {
                    const active = document.activeElement;
                    if (active && (active.tagName === 'TEXTAREA' || active.tagName === 'INPUT') && active.value) {
                        window.__c2cCopiedText = String(active.value);
                    } else {
                        const sel = window.getSelection ? String(window.getSelection()) : '';
                        if (sel) window.__c2cCopiedText = sel;
                    }
                } catch (e) {}
            }
            return origExecCommand(commandId, showUI, value);
        };
    }
    document.addEventListener('copy', (ev) => {
        try {
            const data = ev.clipboardData && ev.clipboardData.getData('text/plain');
            if (data) window.__c2cCopiedText = data;
        } catch (e) {}
    }, true);
})();
"""

# Ordered from modern LinkedIn SDUI containers to legacy feed containers
POST_CARD_SELECTORS: tuple[str, ...] = (
    'div[data-urn^="urn:li:activity:"]',
    'div[data-urn^="urn:li:aggregate:"]',
    'div[data-view-name="feed-full-update"]',
    'div[data-view-name*="search-entity-result"]',
    'main div[role="listitem"]',
    "div[data-chameleon-result-urn]",
    "div.feed-shared-update-v2",
    "li.reusable-search__result-container",
)

# Extensions that occasionally match email-like asset strings in HTML
_NON_EMAIL_TLDS = {"png", "jpg", "jpeg", "gif", "svg", "webp", "css", "js"}

_STATE_CODE_PATTERN = re.compile(
    r"(?:,\s*|\b)(" + "|".join(US_STATE_CODES) + r")\b"
)

_NON_USA_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(rf"\b{re.escape(term)}\b", re.IGNORECASE) for term in NON_USA_INDICATORS
)

_US_TERM_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(rf"\b{re.escape(term)}\b", re.IGNORECASE) for term in US_LOCATION_TERMS
)

_C2C_RELEVANCE_TERMS: tuple[str, ...] = (
    "c2c",
    "corp to corp",
    "corp-to-corp",
    "w2",
    "1099",
    "contract",
    "hiring",
    "urgent requirement",
    "direct client",
    "share resume",
    "send resume",
)

_PAYLOAD_URN_RE = re.compile(
    r"(?:urn(?::|%3A)li(?::|%3A)(activity|ugcPost|share)(?::|%3A)|(?:activity|ugcPost|share)[\"':=]+)(\d{18,20})",
    re.IGNORECASE,
)

# Matches ASCII byte arrays starting with "urn:li:" -> 117,114,110,58,108,105,58
_BYTE_ARRAY_URN_RE = re.compile(
    r"117\s*,\s*114\s*,\s*110\s*,\s*58\s*,\s*108\s*,\s*105\s*,\s*58\s*([0-9,\s]{20,160})"
)

_UNICODE_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})")


@dataclass(frozen=True)
class FilterDecision:
    """Outcome of strict post filtering."""

    accepted: bool
    status: str  # "pending", "mismatched_role", or "rejected"
    reason: str


@dataclass(frozen=True)
class ScrapedOpportunity:
    """Normalized recruiter post record ready for database persistence."""

    recruiter_name: str
    recruiter_email: str
    role: str
    post_url: str
    job_description: str
    email_sent_status: str
    timestamp: str


@dataclass
class ScrapeSummary:
    """Aggregated statistics for a scraping run."""

    role: str
    cards_scanned: int = 0
    emails_extracted: int = 0
    accepted_count: int = 0
    inserted_count: int = 0
    duplicates_skipped: int = 0
    filtered_non_usa: int = 0
    filtered_bench: int = 0
    filtered_domain_mismatch: int = 0
    filtered_irrelevant: int = 0
    filtered_too_old: int = 0
    filtered_experience_mismatch: int = 0
    filtered_skill_mismatch: int = 0
    warnings: list[str] = field(default_factory=list)
    blocked_reason: str = ""


class ScraperAccessError(RuntimeError):
    """Raised when LinkedIn session is invalid, challenged, or access is blocked."""


class JobOpportunityProvider(ABC):
    """Provider interface for searching & extracting C2C job opportunities."""

    def close(self) -> None:
        """Release any held browser or network resources."""

    def __enter__(self) -> "JobOpportunityProvider":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    @abstractmethod
    def search_role(
        self,
        role: str,
        target_roles: Iterable[str],
        exclusion_keywords: Iterable[str] | None = None,
        recruiters_path: Path | None = None,
    ) -> ScrapeSummary:
        """Search and extract opportunities for a single role."""


def build_search_query(
    role: str,
    exclusion_keywords: Iterable[str] | None = None,
) -> str:
    """Build a clean LinkedIn C2C search query (exclusions are enforced locally)."""
    _ = exclusion_keywords or DEFAULT_EXCLUSION_KEYWORDS
    return f"{role.strip()} C2C"


def build_search_url(
    query: str,
    include_geo_urn: bool = False,
    date_posted: str = '"past-week"',
) -> str:
    """Build LinkedIn content search URL sorted by date (past-week for local 48h filtering)."""
    query_params: dict[str, str] = {
        "keywords": query,
        "datePosted": date_posted,
        "sortBy": '"date_posted"',
    }
    if include_geo_urn:
        query_params["geoUrn"] = f'["{US_GEO_URN}"]'

    params = urlencode(query_params, quote_via=quote_plus)
    return f"https://www.linkedin.com/search/results/content/?{params}"


def clean_post_url(raw_url: str) -> str:
    """Strip tracking query parameters and fragments from a LinkedIn post URL."""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    if not parsed.scheme or not parsed.netloc:
        return cleaned
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def is_linkedin_post_url(url: str) -> bool:
    """Return True if the URL points to a LinkedIn post or feed update."""
    lowered = (url or "").strip().lower()
    if "linkedin.com/" not in lowered:
        return False
    return "/feed/update/" in lowered or "/posts/" in lowered or "urn:li:" in lowered


_UNIT_TO_HOURS: dict[str, tuple[float, bool]] = {
    "s": (1.0 / 3600.0, False),
    "sec": (1.0 / 3600.0, False),
    "second": (1.0 / 3600.0, False),
    "seconds": (1.0 / 3600.0, False),
    "m": (1.0 / 60.0, False),
    "min": (1.0 / 60.0, False),
    "minute": (1.0 / 60.0, False),
    "minutes": (1.0 / 60.0, False),
    "h": (1.0, False),
    "hr": (1.0, False),
    "hrs": (1.0, False),
    "hour": (1.0, False),
    "hours": (1.0, False),
    "d": (24.0, True),
    "day": (24.0, True),
    "days": (24.0, True),
    "w": (24.0 * 7.0, True),
    "wk": (24.0 * 7.0, True),
    "week": (24.0 * 7.0, True),
    "weeks": (24.0 * 7.0, True),
    "mo": (24.0 * 30.0, True),
    "month": (24.0 * 30.0, True),
    "months": (24.0 * 30.0, True),
    "y": (24.0 * 365.0, True),
    "yr": (24.0 * 365.0, True),
    "year": (24.0 * 365.0, True),
    "years": (24.0 * 365.0, True),
}

_LONG_AGE_RE = re.compile(
    r"\b(\d+)\s*(seconds?|minutes?|hours?|days?|weeks?|months?|years?|secs?|mins?|hrs?|wks?)\s+ago\b",
    re.IGNORECASE,
)
_COMPACT_HEADER_AGE_RE = re.compile(
    r"(?:^|[\s•·])(\d+)\s*(s|m|h|d|w|mo|yr|y)\s*(?=[•·])",
    re.IGNORECASE,
)
_EXACT_COMPACT_TOKEN_RE = re.compile(
    r"^\s*(\d+)\s*(s|m|h|d|w|mo|yr|y)\s*(?:[•·].*)?$",
    re.IGNORECASE,
)


def _convert_age_to_hours(value: int, unit: str) -> tuple[float, bool] | None:
    entry = _UNIT_TO_HOURS.get(unit.lower())
    if entry is None:
        return None
    multiplier, is_day_or_larger = entry
    return value * multiplier, is_day_or_larger


def _parse_post_age(
    card_text: str,
    card_html: str | None = None,
) -> tuple[float, bool] | None:
    """Parse LinkedIn post relative age as (age_in_hours, is_day_or_larger)."""
    if card_html:
        soup = BeautifulSoup(card_html, "html.parser")
        for el in soup.find_all(["time", "span", "div", "a"]):
            classes = " ".join(el.get("class") or []).lower()
            is_time_or_hidden = (
                el.name == "time"
                or "visually-hidden" in classes
                or "sub-description" in classes
            )
            candidates: list[str] = []
            aria = str(el.get("aria-label") or "").strip()
            if aria:
                candidates.append(aria)
            if is_time_or_hidden:
                text_val = " ".join(el.get_text(" ", strip=True).split())
                if text_val:
                    candidates.append(text_val)

            for cand in candidates:
                if len(cand) > 80:
                    continue
                if re.fullmatch(r"(?:just\s+now|now)\s*(?:[•·].*)?", cand, re.IGNORECASE):
                    return 0.0, False
                long_m = _LONG_AGE_RE.search(cand)
                if long_m:
                    parsed = _convert_age_to_hours(int(long_m.group(1)), long_m.group(2))
                    if parsed is not None:
                        return parsed
                if is_time_or_hidden:
                    exact_m = _EXACT_COMPACT_TOKEN_RE.match(cand)
                    if exact_m:
                        parsed = _convert_age_to_hours(int(exact_m.group(1)), exact_m.group(2))
                        if parsed is not None:
                            return parsed

    header = " ".join((card_text or "").split())[:450]
    if not header:
        return None

    if re.search(r"(?:^|\s)(?:just\s+now|now)\s*[•·]", header, re.IGNORECASE):
        return 0.0, False

    long_m = _LONG_AGE_RE.search(header)
    if long_m:
        parsed = _convert_age_to_hours(int(long_m.group(1)), long_m.group(2))
        if parsed is not None:
            return parsed

    action_match = re.search(
        r"(?:^|\s)(\d+)\s*(s|m|h|d|w|mo|yr|y)\s*[•·]\s*(?:Edited\s*[•·]\s*)?(?:Follow|Join|Connect)\b",
        header,
        re.IGNORECASE,
    )
    if action_match:
        return _convert_age_to_hours(int(action_match.group(1)), action_match.group(2))

    compact_m = _COMPACT_HEADER_AGE_RE.search(header)
    if compact_m:
        return _convert_age_to_hours(int(compact_m.group(1)), compact_m.group(2))

    return None


def extract_post_age_hours(card_text: str, card_html: str | None = None) -> float | None:
    """Return the parsed post age in hours, or None if unavailable."""
    parsed = _parse_post_age(card_text, card_html)
    return parsed[0] if parsed is not None else None


def is_within_post_age(
    card_text: str,
    max_age_hours: int = DEFAULT_POST_MAX_AGE_HOURS,
    card_html: str | None = None,
) -> bool:
    """Return True if the post is within max_age_hours (or age cannot be parsed)."""
    parsed = _parse_post_age(card_text, card_html)
    if parsed is None:
        return True
    age_hours, is_day_or_larger = parsed
    if is_day_or_larger:
        return age_hours < max_age_hours
    return age_hours <= max_age_hours


def extract_emails(raw_text: str, html_fragment: str | None = None) -> list[str]:
    """Extract unique email addresses, checking mailto: links first then text nodes."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(candidate: str) -> None:
        normalized = candidate.strip().rstrip(".,;:)>]}'\"").lower()
        if not normalized or normalized in seen:
            return
        if not EMAIL_REGEX.fullmatch(normalized):
            return
        tld = normalized.rsplit(".", 1)[-1]
        if tld in _NON_EMAIL_TLDS:
            return
        seen.add(normalized)
        found.append(normalized)

    if html_fragment:
        soup = BeautifulSoup(html_fragment, "html.parser")
        for anchor in soup.find_all("a", href=True):
            href = str(anchor["href"]).strip()
            if href.lower().startswith("mailto:"):
                addr_part = href[7:].split("?", 1)[0]
                for match in EMAIL_REGEX.findall(addr_part):
                    _add(match)

        separated_text = soup.get_text(separator=" ", strip=True)
        for match in EMAIL_REGEX.findall(separated_text):
            _add(match)

    if raw_text:
        for match in EMAIL_REGEX.findall(raw_text):
            _add(match)

    return found


def is_usa_job(text: str) -> bool:
    """Return True if the post targets a US location and does not match NON_USA_INDICATORS."""
    if not text or not text.strip():
        return False

    for pattern in _NON_USA_PATTERNS:
        if pattern.search(text):
            return False

    if any(pattern.search(text) for pattern in _US_TERM_PATTERNS):
        return True

    if _STATE_CODE_PATTERN.search(text):
        return True

    return False


def is_bench_marketing_post(
    text: str,
    exclusion_keywords: Iterable[str] | None = None,
) -> bool:
    """Return True if the post appears to market bench consultants rather than hire."""
    lowered = (text or "").lower()
    if any(phrase in lowered for phrase in BENCH_EXCLUSION_PHRASES):
        return True
    for kw in exclusion_keywords or ():
        cleaned = kw.strip().lower()
        if cleaned in {"hotlist", "available consultants", "bench"} and cleaned in lowered:
            return True
    return False


def _extract_declared_title_lines(text: str) -> str:
    """Extract likely job-title header lines from the top of a post."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    header_candidates: list[str] = []
    for line in lines[:5]:
        lowered = line.lower()
        if any(
            marker in lowered
            for marker in ("role:", "title:", "position:", "job title:", "hiring", "looking for", "need ")
        ):
            header_candidates.append(line)
    if header_candidates:
        return " ".join(header_candidates)
    return " ".join(lines[:3])


def _infer_domains(text: str) -> set[str]:
    lowered = f" {(text or '').lower()} "
    matched_domains: set[str] = set()
    for domain, keywords in DOMAIN_MISMATCH_KEYWORDS.items():
        if any(kw in lowered for kw in keywords):
            matched_domains.add(domain)
    return matched_domains


def detect_job_domain_mismatch(
    post_text: str,
    target_roles: Iterable[str],
) -> tuple[bool, str]:
    """Detect whether the post's declared job title targets an incompatible domain."""
    target_blob = " ".join(r.strip() for r in target_roles if r.strip())
    if not target_blob:
        return False, ""

    target_domains = _infer_domains(target_blob)
    if not target_domains:
        return False, ""

    title_section = _extract_declared_title_lines(post_text)
    post_domains = _infer_domains(title_section)
    if not post_domains:
        return False, ""

    if target_domains.isdisjoint(post_domains):
        return True, f"Post domain {sorted(post_domains)} mismatches target {sorted(target_domains)}"
    return False, ""


_EXP_RANGE_RE = re.compile(
    r"\b(\d{1,2})\s*(?:-|–|to)\s*(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b",
    re.IGNORECASE,
)
_EXP_SINGLE_RE = re.compile(
    r"\b(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b",
    re.IGNORECASE,
)
_EXP_LABEL_RE = re.compile(
    r"\b(?:exp(?:erience)?)\s*[:\-–]\s*(\d{1,2})\s*\+",
    re.IGNORECASE,
)


def parse_candidate_experience_years(experience_value: str | float | int | None) -> float | None:
    """Parse candidate experience (e.g. '4+ Years', '8 years', '5-7 yrs') into numeric years."""
    if experience_value is None:
        return None
    if isinstance(experience_value, (int, float)):
        return float(experience_value) if experience_value >= 0 else None

    text = str(experience_value).strip()
    if not text:
        return None
    range_m = re.search(r"(\d{1,2}(?:\.\d+)?)\s*(?:-|–|to)\s*(\d{1,2}(?:\.\d+)?)", text, re.I)
    if range_m:
        return float(range_m.group(2))
    num_m = re.search(r"(\d{1,2}(?:\.\d+)?)", text)
    return float(num_m.group(1)) if num_m else None


def extract_required_experience_years(post_text: str) -> int | None:
    """Extract the highest minimum years-of-experience requirement stated in a post."""
    if not post_text or not post_text.strip():
        return None

    mins: list[int] = []
    for m in _EXP_RANGE_RE.finditer(post_text):
        lo = int(m.group(1))
        if 1 <= lo <= 25:
            mins.append(lo)

    for m in _EXP_SINGLE_RE.finditer(post_text):
        val = int(m.group(1))
        if not (1 <= val <= 25):
            continue
        prefix = post_text[max(0, m.start() - 20) : m.start()].lower()
        if re.search(r"\b(?:next|past|last|every|within)\s+$", prefix):
            continue
        mins.append(val)

    for m in _EXP_LABEL_RE.finditer(post_text):
        val = int(m.group(1))
        if 1 <= val <= 25:
            mins.append(val)

    return max(mins) if mins else None


def matches_experience_requirement(
    post_text: str,
    candidate_experience: str | float | int | None,
) -> tuple[bool, str]:
    """Return (True, '') if candidate meets the post's minimum years requirement."""
    cand_years = parse_candidate_experience_years(candidate_experience)
    if cand_years is None:
        return True, ""

    req_years = extract_required_experience_years(post_text)
    if req_years is None:
        return True, ""

    if cand_years < req_years:
        return (
            False,
            f"Experience mismatch: requires {req_years}+ yrs, candidate has {cand_years:g} yrs.",
        )
    return True, ""


def matches_skill_requirements(
    post_text: str,
    candidate_skills: Iterable[str] | None,
    min_overlap_ratio: float = 0.50,
) -> tuple[bool, str]:
    """Strictly verify that skills mentioned in the post overlap with the candidate's skill set."""
    if candidate_skills is None:
        return True, ""

    cand_norm = {s.strip().lower() for s in candidate_skills if str(s).strip()}
    if not cand_norm:
        return True, ""

    post_skills = extract_skills_from_text(post_text)
    if not post_skills:
        return True, ""

    post_norm = {s.lower(): s for s in post_skills}
    matched = [orig for low, orig in post_norm.items() if low in cand_norm]
    min_required = 2 if len(post_skills) >= 3 else 1
    ratio = len(matched) / len(post_skills)

    if len(matched) < min_required or ratio < min_overlap_ratio:
        missing = [orig for low, orig in post_norm.items() if low not in cand_norm]
        return (
            False,
            f"Skill mismatch: matched {len(matched)}/{len(post_skills)} "
            f"(missing: {', '.join(sorted(missing)[:5])}).",
        )
    return True, ""


def matches_strict_filter(
    post_text: str,
    target_roles: Iterable[str],
    exclusion_keywords: Iterable[str] | None = None,
    candidate_experience: str | float | int | None = None,
    candidate_skills: Iterable[str] | None = None,
) -> FilterDecision:
    """Apply C2C relevance, bench exclusion, US location, domain, experience, and skill checks."""
    text = (post_text or "").strip()
    if not text:
        return FilterDecision(accepted=False, status="rejected", reason="Empty post content.")

    lowered = text.lower()
    if not any(term in lowered for term in _C2C_RELEVANCE_TERMS):
        return FilterDecision(
            accepted=False,
            status="rejected",
            reason="Post lacks C2C/contract hiring relevance indicators.",
        )

    if is_bench_marketing_post(text, exclusion_keywords):
        return FilterDecision(
            accepted=False,
            status="rejected",
            reason="Excluded bench-marketing / hotlist post.",
        )

    if not is_usa_job(text):
        return FilterDecision(
            accepted=False,
            status="rejected",
            reason="Excluded non-USA or unverified non-US location.",
        )

    mismatched, mismatch_reason = detect_job_domain_mismatch(text, target_roles)
    if mismatched:
        return FilterDecision(
            accepted=False,
            status="mismatched_role",
            reason=mismatch_reason,
        )

    exp_ok, exp_reason = matches_experience_requirement(text, candidate_experience)
    if not exp_ok:
        return FilterDecision(
            accepted=False,
            status="rejected",
            reason=exp_reason,
        )

    skills_ok, skills_reason = matches_skill_requirements(text, candidate_skills)
    if not skills_ok:
        return FilterDecision(
            accepted=False,
            status="rejected",
            reason=skills_reason,
        )

    return FilterDecision(accepted=True, status="pending", reason="Matches all US C2C criteria.")


def extract_job_description(card_text: str) -> str:
    """Keep job content while removing feed controls and application details."""
    text = (card_text or "").strip().replace("\\\n", "\n")
    # LinkedIn may render emoji as linked images in copied post text.
    text = re.sub(r"!?(\[[^\]\n]+\])\(https?://fonts\.gstatic\.com/[^)]+\)",
                  lambda m: m.group(1)[1:-1], text, flags=re.I)
    # LinkedIn also exposes emoji images through alt text in copied HTML.
    text = re.sub(r'<img\b[^>]*\balt=["\']([^"\']+)["\'][^>]*>',
                  lambda m: m.group(1), text, flags=re.I)
    text = re.sub(r"\[([^\]\n]+)\]\(mailto:[^)]+\)", r"\1", text, flags=re.I)
    text = re.sub(r"^(?:Feed post|Feedbijdrage|Publication du fil|Beitrag im Feed)\b\s*", "", text, flags=re.I)
    # LinkedIn places the author, connection and time before the post body.
    header = re.search(r"(?:\b(?:Follow|Volgen|Lid worden|S'abonner)\b)\s+", text[:700], re.I)
    if header and ("•" in text[:header.start()] or re.search(r"\b\d+\s*[mhdw]\b", text[:header.start()], re.I)):
        text = text[header.end():].lstrip()
    elif "•" in text[:250]:
        # Some feed cards omit the Follow control. Look for the first job heading.
        heading_start = re.search(
            r"(?:\n|\s)(?:[\U0001F300-\U0001FAFF]\s*)?"
            r"(?:Immediate Hiring\b|Now Hiring\b|Hiring\s*[:|]|"
            r"(?:Job Title|Position|Role)\s*:)", text[:700], re.I
        )
        if heading_start:
            text = text[heading_start.start():].lstrip()
    # Remove contact requests and their addresses without discarding later job content.
    email = r"[\w.+%-]+@[\w.-]+\.[A-Za-z]{2,}"
    prompt = (r"(?:Interested candidates?[^\n]{0,70}?|To apply[^\n]{0,50}?|"
              r"Reach me\s*@\s*|Contact (?:me|us)\s*(?:at|@)\s*|"
              r"(?:Please\s+)?(?:send|share)\s+(?:your|an? updated)\s+(?:resume|CV)"
              r"\s+(?:to|at)\s*|Email (?:me|us)\s*(?:at|@)?\s*)")
    text = re.sub(r"(?:📩\s*)?" + prompt + r"[\s:]*" + email, "", text, flags=re.I)
    text = re.sub(r"(?:📩\s*)?(?:Reach me\s*@|Contact (?:me|us)\s*(?:at|@)|"
                  r"Apply now\b|To apply\b)[ \t]*", "", text, flags=re.I)
    text = re.sub(email, "", text, flags=re.I)
    text = re.sub(r"(?<!\w)#[\w]+", "", text)
    text = re.sub(r"(?:…|\.\.\.)\s*(?:more|meer)\b|\b(?:Vertaling weergeven|Show translation)\b",
                  "", text, flags=re.I)
    text = re.sub(r"\s+(?:Like|Comment|Repost|Send)(?:\s+(?:Like|Comment|Repost|Send))+\s*$",
                  "", text, flags=re.I)
    text = re.sub(r"\s+\d+\s+(?:reactions?|comments?|reposts?)\s*$", "", text, flags=re.I)
    lines = []
    for line in text.splitlines():
        if re.fullmatch(
            r"\s*(?:Feed post|Feedbijdrage|Show translation|Vertaling weergeven|"
            r"Like|Comment|Repost|Send|Follow|Volgen|Lid worden|… more|… meer)\s*",
            line, re.I,
        ):
            continue
        if re.match(r"\s*(?:📩\s*)?(?:Interested candidates?\b|To apply\b|"
                    r"Apply now\b|Email (?:me|us)\b|Send (?:your|an? updated) (?:resume|CV)\b)",
                    line, re.I):
            continue
        lines.append(line.rstrip())
    text = "\n".join(lines)
    # Restore the title, location and engagement lines when the feed flattens them.
    heading = re.match(
        r"^([^\n]{3,100}?)\s+(Remote|Hybrid|Onsite|On-site)(\s*\([^\n)]{1,60}\))?"
        r"\s+(C2C|C2H|W2|W-2|Contract|Full-time)\b[ \t]*\s*", text, re.I
    )
    if heading:
        text = (f"{heading.group(1).strip()}\n{heading.group(2)}{heading.group(3) or ''}\n"
                f"{heading.group(4)}\n\n{text[heading.end():].lstrip()}")
    text = re.sub(r"\n[ \t]*\n(?:[ \t]*\n)+", "\n\n", text)
    return normalize_job_spacing(text)


def _extract_recruiter_name_from_card_html(html_fragment: str) -> str:
    """Extract a full recruiter name from LinkedIn profile links in a post card."""
    soup = BeautifulSoup(html_fragment, "html.parser")
    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"])
        if "/in/" not in href:
            continue
        text = " ".join(anchor.get_text(" ", strip=True).split())
        if not text:
            continue
        cleaned = re.split(r"\s*[•·|]\s*(?:1st|2nd|3rd\+?|Following)\b", text, maxsplit=1)[0].strip()
        if cleaned and not cleaned.lower().startswith("view "):
            name_parts = re.findall(r"[A-Za-z][A-Za-z'.’-]*", cleaned)
            if len(name_parts) >= 2:
                return " ".join(name_parts)[:80]
    return ""


def _extract_profile_slug_from_card_html(html_fragment: str) -> str:
    """Extract the recruiter's /in/<slug> path token for payload matching."""
    m = re.search(r"/in/([a-zA-Z0-9_-]{3,80})", html_fragment)
    return m.group(1) if m else ""


def _decode_tracking_scope_urn(raw_tracking: str) -> str:
    """Decode LinkedIn SDUI data-view-tracking-scope JSON byte arrays or Base64 strings into a feed URN URL."""
    if not raw_tracking:
        return ""
    urn_re = re.compile(r"urn:li:(?:activity|ugcPost|share):(\d+)")
    bare_re = re.compile(r"(?:activity|ugcPost|share)[:=](\d{18,20})")
    snowflake_re = re.compile(r"\b(7\d{18})\b")

    direct = urn_re.search(raw_tracking)
    if direct:
        return f"https://www.linkedin.com/feed/update/{direct.group(0)}/"

    try:
        parsed = json.loads(raw_tracking)
        items = parsed if isinstance(parsed, list) else [parsed]
        for item in items:
            if not isinstance(item, dict):
                continue
            payload = item.get("breadcrumb", {}).get("content", {}).get("data")
            decoded = ""
            if isinstance(payload, list) and 0 < len(payload) < 65536:
                decoded = bytes(int(b) & 0xFF for b in payload).decode("utf-8", errors="ignore")
            elif isinstance(payload, str) and payload:
                try:
                    decoded = base64.b64decode(payload + "==").decode("utf-8", errors="ignore")
                except Exception:
                    decoded = payload
            if decoded:
                m = urn_re.search(decoded)
                if m:
                    return f"https://www.linkedin.com/feed/update/{m.group(0)}/"
                bm = bare_re.search(decoded)
                if bm:
                    kind = "ugcPost" if "ugcPost" in bm.group(0) else "activity"
                    return f"https://www.linkedin.com/feed/update/urn:li:{kind}:{bm.group(1)}/"
                sm = snowflake_re.search(decoded)
                if sm:
                    return f"https://www.linkedin.com/feed/update/urn:li:activity:{sm.group(1)}/"
    except Exception:
        pass
    return ""


def _decode_byte_array_urns(blob: str) -> str:
    """Replace ASCII byte-array sequences like 117,114,110,58,108,105,58... with decoded urn:li:... strings."""
    if "117,114,110,58,108,105,58" not in blob and "117, 114, 110, 58, 108, 105, 58" not in blob:
        return blob

    def _repl(match: re.Match[str]) -> str:
        tail = match.group(1)
        nums: list[int] = []
        for tok in tail.split(","):
            tok = tok.strip()
            if not tok.isdigit():
                break
            val = int(tok)
            if val < 32 or val > 126:
                break
            nums.append(val)
        decoded = "urn:li:" + bytes(nums).decode("ascii", errors="ignore")
        return f"{match.group(0)} {decoded}"

    return _BYTE_ARRAY_URN_RE.sub(_repl, blob)


def _normalize_rsc_payload(raw_blob: str) -> str:
    """Unescape JSON quotes, slashes, Unicode escapes (\\u0040), and ASCII byte-array URNs."""
    text = (raw_blob or "").replace('\\"', '"').replace("\\/", "/")
    if "\\u" in text:
        text = _UNICODE_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), text)
    return _decode_byte_array_urns(text)


def _extract_post_url_from_payloads(
    payload_chunks: list[str],
    card_html: str,
    card_text: str,
    emails: list[str],
    used_urls: set[str] | None = None,
) -> str:
    """Correlate a card's unique email/body snippet/profile slug with its nearest URN in RSC/XHR payloads."""
    if not payload_chunks:
        return ""

    needles: list[str] = []
    for email in emails:
        if email.strip():
            needles.append(email.strip().lower())

    lines = [
        " ".join(ln.split())
        for ln in (card_text or "").splitlines()
        if len(ln.strip()) >= 28
    ]
    for ln in lines[2:6]:
        if any(skip in ln.lower() for skip in ("like", "comment", "repost", "send", "follow")):
            continue
        needles.append(ln[:45].lower())
        break

    slug = _extract_profile_slug_from_card_html(card_html)
    if slug:
        needles.append(f"/in/{slug.lower()}")

    for needle in needles:
        if len(needle) < 6:
            continue
        for chunk in payload_chunks:
            lower_chunk = chunk.lower()
            pos = lower_chunk.find(needle)
            if pos == -1:
                continue
            win_start = max(0, pos - 30000)
            win_end = min(len(chunk), pos + 30000)
            window = chunk[win_start:win_end]
            rel_pos = pos - win_start

            candidates: list[tuple[int, int, str]] = []
            for m in _PAYLOAD_URN_RE.finditer(window):
                raw_kind = (m.group(1) or "activity").lower()
                kind = "ugcPost" if raw_kind == "ugcpost" else raw_kind
                urn_id = m.group(2)
                candidate_url = f"https://www.linkedin.com/feed/update/urn:li:{kind}:{urn_id}/"
                dist = abs(m.start() - rel_pos)
                already_used = 1 if (used_urls and candidate_url in used_urls) else 0
                candidates.append((already_used, dist, candidate_url))
            if candidates:
                candidates.sort(key=lambda item: (item[0], item[1]))
                return candidates[0][2]
    return ""


class PlaywrightLinkedInProvider(JobOpportunityProvider):
    """Authorized Playwright Chromium provider using saved session.json state."""

    def __init__(
        self,
        session_path: Path,
        headless: bool = True,
        scroll_iterations: int = 10,
        page_timeout_ms: int = 25000,
        max_post_age_hours: int = DEFAULT_POST_MAX_AGE_HOURS,
        ai_client: Any | None = None,
    ) -> None:
        self.session_path = session_path
        self.headless = headless
        self.scroll_iterations = max(scroll_iterations, 1)
        self.page_timeout_ms = page_timeout_ms
        self.max_post_age_hours = max(max_post_age_hours, 1)
        self.ai_client = ai_client

        self._playwright_cm: Any | None = None
        self._playwright: Any | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._network_payloads: list[str] = []
        self._context_depth: int = 0
        self._candidate_experience: str | float | int | None = None
        self._candidate_skills: set[str] | None = None

    def set_candidate_criteria(
        self,
        candidate_experience: str | float | int | None = None,
        candidate_skills: Iterable[str] | None = None,
    ) -> None:
        """Configure candidate experience and skill set for strict post filtering."""
        self._candidate_experience = candidate_experience
        self._candidate_skills = (
            {str(s).strip() for s in candidate_skills if str(s).strip()}
            if candidate_skills is not None
            else None
        )

    def __enter__(self) -> "PlaywrightLinkedInProvider":
        self._context_depth += 1
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._context_depth = max(self._context_depth - 1, 0)
        if self._context_depth == 0:
            self.close()

    def close(self) -> None:
        """Close the shared Playwright browser context cleanly."""
        if self._context is not None:
            try:
                self._context.close()
            except PlaywrightError:
                pass
            self._context = None
        if self._browser is not None:
            try:
                self._browser.close()
            except PlaywrightError:
                pass
            self._browser = None
        if self._playwright_cm is not None:
            try:
                self._playwright_cm.__exit__(None, None, None)
            except Exception:
                pass
            self._playwright_cm = None
            self._playwright = None
        self._page = None
        self._network_payloads.clear()

    def _capture_network_response(self, resp: Response) -> None:
        if len(self._network_payloads) >= 120:
            return
        url = resp.url.lower()
        if "linkedin.com" not in url:
            return
        try:
            if resp.status == 200:
                ct = (resp.headers.get("content-type") or "").lower()
                if any(k in ct for k in ("json", "text", "javascript", "component", "octet")):
                    body = resp.text()
                    if body and ("activity" in body or "ugcpost" in body or "117,114,110" in body):
                        self._network_payloads.append(body)
        except Exception:
            pass

    def _ensure_session(self) -> Page:
        """Start or reuse a single Chromium session."""
        if self._page is not None and not self._page.is_closed():
            return self._page

        self._playwright_cm = sync_playwright()
        self._playwright = self._playwright_cm.__enter__()
        self._browser = self._playwright.chromium.launch(
            headless=self.headless,
            args=_CHROMIUM_STEALTH_ARGS,
        )
        self._context = self._browser.new_context(
            storage_state=str(self.session_path),
            permissions=["clipboard-read", "clipboard-write"],
            viewport={"width": 1366, "height": 768},
            user_agent=_DESKTOP_USER_AGENT,
        )
        self._context.add_init_script(_STEALTH_INIT_SCRIPT)
        self._page = self._context.new_page()
        self._page.on("response", self._capture_network_response)
        return self._page

    def _collect_page_payload_chunks(self, page: Page, network_payloads: list[str]) -> list[str]:
        """Combine captured XHR/RSC responses with normalized inline <script> and <code> flight chunks."""
        chunks: list[str] = [_normalize_rsc_payload(p) for p in network_payloads]
        try:
            inline_chunks: list[str] = page.evaluate(
                """() => {
                    const out = [];
                    for (const el of document.querySelectorAll('script, code')) {
                        const txt = el.textContent || '';
                        if (txt.length >= 80 && txt.length <= 2500000) {
                            out.push(txt);
                        }
                    }
                    return out;
                }"""
            )
            normalized_inline = [_normalize_rsc_payload(txt) for txt in (inline_chunks or [])]
            chunks.extend(normalized_inline)
            if normalized_inline:
                chunks.append("\n".join(normalized_inline))
        except PlaywrightError:
            pass
        return chunks

    def _extract_urn_post_url(self, card_locator: Any) -> str:
        """Build canonical LinkedIn feed URL from live card DOM, ancestors, siblings, tracking, and React fiber."""
        try:
            raw_url = card_locator.evaluate(
                """(el) => {
                    const urnRe = /urn:li:(?:activity|ugcPost|share):(\\d+)/;
                    const encUrnRe = /urn%3Ali%3A(activity|ugcPost|share)%3A(\\d+)/i;
                    const bareUrnRe = /(?:activity|ugcPost|share)[:=](\\d{18,20})/;
                    const snowflakeRe = /\\b(7\\d{18})\\b/;
                    const attrs = [
                        'data-urn',
                        'data-chameleon-result-urn',
                        'data-entity-urn',
                        'data-activity-urn',
                        'data-id',
                        'id',
                        'componentkey',
                        'data-sdui-component'
                    ];

                    const toUrlFromText = (txt, allowBareSnowflake = false) => {
                        if (!txt) return '';
                        const m = txt.match(urnRe);
                        if (m) return `https://www.linkedin.com/feed/update/${m[0]}/`;
                        const em = txt.match(encUrnRe);
                        if (em) {
                            const rk = em[1].toLowerCase();
                            const kind = rk === 'ugcpost' ? 'ugcPost' : rk;
                            return `https://www.linkedin.com/feed/update/urn:li:${kind}:${em[2]}/`;
                        }
                        const bm = txt.match(bareUrnRe);
                        if (bm) {
                            const kind = bm[0].includes('ugcPost') ? 'ugcPost' : 'activity';
                            return `https://www.linkedin.com/feed/update/urn:li:${kind}:${bm[1]}/`;
                        }
                        if (allowBareSnowflake) {
                            const sm = txt.match(snowflakeRe);
                            if (sm) return `https://www.linkedin.com/feed/update/urn:li:activity:${sm[1]}/`;
                        }
                        return '';
                    };

                    const decodeTracking = (tracking) => {
                        if (!tracking) return '';
                        const direct = toUrlFromText(tracking, true);
                        if (direct) return direct;
                        try {
                            const parsed = JSON.parse(tracking);
                            const items = Array.isArray(parsed) ? parsed : [parsed];
                            for (const item of items) {
                                const payload = item?.breadcrumb?.content?.data;
                                let decoded = '';
                                if (Array.isArray(payload) && payload.length > 0 && payload.length < 65536) {
                                    decoded = new TextDecoder().decode(new Uint8Array(payload));
                                } else if (typeof payload === 'string' && payload) {
                                    try { decoded = atob(payload); } catch (e) { decoded = payload; }
                                }
                                const found = toUrlFromText(decoded, true);
                                if (found) return found;
                            }
                        } catch (e) {}
                        return '';
                    };

                    const checkNode = (node) => {
                        if (!node || !node.getAttribute) return '';
                        for (const attr of attrs) {
                            const allowSnowflake = attr === 'componentkey' || attr === 'data-sdui-component';
                            const found = toUrlFromText(node.getAttribute(attr) || '', allowSnowflake);
                            if (found) return found;
                        }
                        const tracked = decodeTracking(node.getAttribute('data-view-tracking-scope') || '');
                        if (tracked) return tracked;
                        return '';
                    };

                    let cur = el;
                    for (let depth = 0; depth < 12 && cur; depth++) {
                        const ancestorMatch = checkNode(cur);
                        if (ancestorMatch) return ancestorMatch;
                        for (const sib of [cur.previousElementSibling, cur.nextElementSibling]) {
                            if (sib && !sib.querySelector('[data-c2c-card-idx]')) {
                                const sibMatch = checkNode(sib);
                                if (sibMatch) return sibMatch;
                            }
                        }
                        cur = cur.parentElement;
                    }

                    for (const child of el.querySelectorAll('*')) {
                        const attrMatch = checkNode(child);
                        if (attrMatch) return attrMatch;

                        if (child.tagName === 'A') {
                            const href = (child.getAttribute('href') || '').trim();
                            if (href.includes('/feed/update/') || href.includes('/posts/')) {
                                return href.startsWith('/') ? `https://www.linkedin.com${href}` : href;
                            }
                            const hrefMatch = toUrlFromText(href, false);
                            if (hrefMatch) return hrefMatch;
                        }
                    }

                    const scanObjectForUrn = (rootObj) => {
                        const seen = new Set();
                        const stack = [{ obj: rootObj, depth: 0, keyHint: '' }];
                        while (stack.length > 0) {
                            const { obj, depth, keyHint } = stack.pop();
                            if (!obj || typeof obj !== 'object' || seen.has(obj) || depth > 5) continue;
                            seen.add(obj);
                            if (seen.size > 500) break;
                            for (const key of Object.keys(obj)) {
                                if (key === 'children' || key === '_owner' || key === 'stateNode') continue;
                                let val;
                                try { val = obj[key]; } catch (e) { continue; }
                                const hint = `${keyHint}.${key}`.toLowerCase();
                                const isUrnKey = hint.includes('urn') || hint.includes('activity') || hint.includes('update') || hint.includes('key');
                                if (typeof val === 'string') {
                                    const found = toUrlFromText(val, isUrnKey);
                                    if (found) return found;
                                } else if (typeof val === 'number' && isUrnKey && val > 7000000000000000000) {
                                    return `https://www.linkedin.com/feed/update/urn:li:activity:${String(val)}/`;
                                } else if (val && typeof val === 'object') {
                                    stack.push({ obj: val, depth: depth + 1, keyHint: key });
                                }
                            }
                        }
                        return '';
                    };

                    cur = el;
                    for (let depth = 0; depth < 8 && cur; depth++) {
                        for (const k of Object.keys(cur)) {
                            if (k.startsWith('__reactProps$') || k.startsWith('__reactFiber$')) {
                                const found = scanObjectForUrn(cur[k]);
                                if (found) return found;
                            }
                        }
                        cur = cur.parentElement;
                    }
                    return '';
                }"""
            )
            cleaned = clean_post_url(str(raw_url or ""))
            if cleaned and is_linkedin_post_url(cleaned):
                return cleaned
        except PlaywrightError:
            pass
        return ""

    def _tag_header_overflow_button(self, card_locator: Any) -> bool:
        """Tag the top-right header three-dots ('...') button on a card with data-c2c-menu-btn='1'."""
        try:
            return bool(
                card_locator.evaluate(
                    """(el) => {
                        for (const old of document.querySelectorAll('[data-c2c-menu-btn]')) {
                            old.removeAttribute('data-c2c-menu-btn');
                        }
                        const cardRect = el.getBoundingClientRect();
                        const roots = [
                            el,
                            el.parentElement,
                            el.parentElement?.parentElement,
                            el.parentElement?.parentElement?.parentElement,
                            el.parentElement?.parentElement?.parentElement?.parentElement
                        ].filter(Boolean);
                        const seen = new Set();
                        const candidates = [];

                        for (const root of roots) {
                            for (const btn of root.querySelectorAll('button, [role="button"], [tabindex="0"]')) {
                                if (seen.has(btn)) continue;
                                seen.add(btn);
                                const r = btn.getBoundingClientRect();
                                if (r.width === 0 || r.height === 0) continue;
                                if (r.top < cardRect.top - 110 || r.top > cardRect.top + 150) continue;
                                if (r.left < cardRect.left + cardRect.width * 0.50) continue;

                                const txt = (btn.innerText || '').trim().toLowerCase();
                                if (txt.includes('follow') || txt.includes('connect') || txt.includes('more')) continue;

                                const aria = (btn.getAttribute('aria-label') || '').toLowerCase();
                                const hasSvg = !!btn.querySelector('svg');
                                const score =
                                    (aria.includes('control') || aria.includes('option') || aria.includes('action') || aria === 'more' ? 10 : 0) +
                                    (btn.getAttribute('aria-haspopup') === 'menu' ? 5 : 0) +
                                    (hasSvg && txt === '' ? 4 : 0) +
                                    (r.left / 1000);
                                if (hasSvg || aria) {
                                    candidates.push({ btn, score });
                                }
                            }
                        }
                        candidates.sort((a, b) => b.score - a.score);
                        if (candidates.length > 0) {
                            candidates[0].btn.setAttribute('data-c2c-menu-btn', '1');
                            return true;
                        }
                        return false;
                    }"""
                )
            )
        except PlaywrightError:
            return False

    def _copy_card_post_url(self, page: Page, card_locator: Any) -> str:
        """Open the card's top-right '...' menu, click any visible 'Copy link' leaf node, and read URL."""
        menu_opened = False
        try:
            try:
                card_locator.evaluate(
                    "el => el.scrollIntoView({block: 'center', inline: 'nearest'})"
                )
                page.wait_for_timeout(150)
            except PlaywrightError:
                pass

            if not self._tag_header_overflow_button(card_locator):
                return ""

            menu_btn = page.locator('[data-c2c-menu-btn="1"]').first
            if menu_btn.count() == 0:
                return ""

            box = menu_btn.bounding_box()
            if box and box["y"] < 145:
                page.evaluate("window.scrollBy(0, -220)")
                page.wait_for_timeout(150)

            page.evaluate(
                "async () => { window.__c2cCopiedText = ''; "
                "try { await navigator.clipboard.writeText(''); } catch (e) {} }"
            )
            menu_btn.click(timeout=2500)
            menu_opened = True
            page.wait_for_timeout(150)

            copy_candidates = page.get_by_text(
                re.compile(r"^\s*Copy link(?: to post)?\s*$", re.IGNORECASE)
            )
            clicked_copy = False
            for idx in range(min(copy_candidates.count(), 6)):
                cand = copy_candidates.nth(idx)
                try:
                    if cand.is_visible():
                        cand.click(timeout=2500, force=True)
                        clicked_copy = True
                        menu_opened = False
                        break
                except PlaywrightError:
                    continue

            if not clicked_copy:
                return ""

            for _ in range(6):
                page.wait_for_timeout(180)
                copied = page.evaluate(
                    """async () => {
                        if (window.__c2cCopiedText) return window.__c2cCopiedText;
                        try {
                            const clip = await navigator.clipboard.readText();
                            if (clip) return clip;
                        } catch (e) {}
                        const toastLinks = document.querySelectorAll(
                            'a[href*="/feed/update/"], a[href*="/posts/"]'
                        );
                        for (const a of toastLinks) {
                            if (a.closest('[data-c2c-card-idx]')) continue;
                            const href = a.getAttribute('href') || '';
                            if (href) {
                                return href.startsWith('/') ? `https://www.linkedin.com${href}` : href;
                            }
                        }
                        return '';
                    }"""
                )
                cleaned = clean_post_url(str(copied or ""))
                if cleaned and is_linkedin_post_url(cleaned):
                    return cleaned
            return ""
        except PlaywrightError as exc:
            logger.debug("Clipboard post-URL extraction skipped for card: %s", exc)
            return ""
        finally:
            if menu_opened:
                try:
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(100)
                except PlaywrightError:
                    pass

    def _fallback_post_url_from_html(self, html_fragment: str) -> str:
        """Fallback to direct feed/update href, tracking scope, or activity URN inside card markup."""
        soup = BeautifulSoup(html_fragment, "html.parser")
        for anchor in soup.find_all("a", href=True):
            href = str(anchor["href"]).strip()
            if "/feed/update/" in href or "/posts/" in href:
                if href.startswith("/"):
                    href = f"https://www.linkedin.com{href}"
                cleaned = clean_post_url(href)
                if is_linkedin_post_url(cleaned):
                    return cleaned

        for node in soup.find_all(attrs={"data-view-tracking-scope": True}):
            decoded_url = _decode_tracking_scope_urn(str(node.get("data-view-tracking-scope") or ""))
            if decoded_url:
                return decoded_url

        urn_match = re.search(r"urn:li:(?:activity|ugcPost|share):\d+", html_fragment)
        if urn_match:
            return f"https://www.linkedin.com/feed/update/{urn_match.group(0)}/"

        encoded_match = re.search(
            r"urn%3Ali%3A(activity|ugcPost|share)%3A(\d+)", html_fragment, re.IGNORECASE
        )
        if encoded_match:
            raw_kind = encoded_match.group(1).lower()
            kind = "ugcPost" if raw_kind == "ugcpost" else raw_kind
            return f"https://www.linkedin.com/feed/update/urn:li:{kind}:{encoded_match.group(2)}/"
        return ""

    def _expand_see_more_buttons(self, page: Page) -> None:
        """Click all visible 'See more' / '...more' buttons on loaded post cards at once."""
        try:
            page.evaluate(
                """() => {
                    const btns = document.querySelectorAll(
                        'button, [role="button"], [data-view-name="feed-see-more-button"]'
                    );
                    for (const btn of btns) {
                        const txt = (btn.innerText || '').trim().toLowerCase();
                        if (
                            txt === 'see more' ||
                            txt === '…more' ||
                            txt === '...more' ||
                            btn.getAttribute('data-view-name') === 'feed-see-more-button'
                        ) {
                            try { btn.click(); } catch (e) {}
                        }
                    }
                }"""
            )
        except PlaywrightError:
            pass

    def _iter_result_cards(self, page: Page) -> Iterable[tuple[str, str, Any]]:
        """Yield each newly loaded card while scrolling through the results."""
        seen: set[str] = set()
        last_position = None
        stagnant_steps = 0
        while stagnant_steps < 3:
            self._expand_see_more_buttons(page)
            new_count = 0
            for card_html, card_text, locator in self._collect_pinned_post_cards(page):
                fingerprint = " ".join(card_text.split())
                if fingerprint in seen:
                    continue
                seen.add(fingerprint)
                new_count += 1
                yield card_html, card_text, locator
            position = page.evaluate(
                "() => [window.scrollY, document.documentElement.scrollHeight, window.innerHeight]"
            )
            if not new_count and position == last_position:
                stagnant_steps += 1
            else:
                stagnant_steps = 0
            last_position = position
            page.mouse.wheel(0, 1800)
            page.wait_for_timeout(1000)

    def _collect_pinned_post_cards(self, page: Page) -> list[tuple[str, str, Any]]:
        """Pin innermost post cards with data-c2c-card-idx and return (html, text, locator) tuples."""
        combined = ", ".join(POST_CARD_SELECTORS)
        try:
            page.wait_for_selector(combined, timeout=min(self.page_timeout_ms, 10000))
        except PlaywrightTimeoutError:
            pass

        selectors_js = json.dumps(list(POST_CARD_SELECTORS))
        raw_cards: list[dict[str, Any]] = page.evaluate(
            f"""() => {{
                for (const old of document.querySelectorAll('[data-c2c-card-idx]')) {{
                    old.removeAttribute('data-c2c-card-idx');
                }}
                const selectors = {selectors_js};
                let chosen = [];
                for (const sel of selectors) {{
                    const found = Array.from(document.querySelectorAll(sel));
                    if (found.length > 0) {{
                        chosen = found;
                        break;
                    }}
                }}

                if (chosen.length === 0) {{
                    const root = document.querySelector('main') || document.body;
                    if (root) {{
                        const all = Array.from(root.querySelectorAll('div, li, article')).filter((el) => {{
                            if (!el.querySelector('a[href*="/in/"]')) return false;
                            const len = (el.innerText || '').trim().length;
                            return len >= 80 && len <= 5000;
                        }});
                        const allSet = new Set(all);
                        chosen = all.filter((el) => {{
                            for (const desc of el.querySelectorAll('div, li, article')) {{
                                if (allSet.has(desc)) return false;
                            }}
                            return true;
                        }});
                    }}
                }}

                const results = [];
                const seen = new Set();
                chosen.forEach((el) => {{
                    const text = (el.innerText || '').trim();
                    if (!text) return;
                    const fp = text.replace(/\\s+/g, ' ').slice(0, 200);
                    if (seen.has(fp)) return;
                    seen.add(fp);

                    const idx = results.length;
                    el.setAttribute('data-c2c-card-idx', String(idx));
                    results.push({{ idx, html: el.outerHTML, text }});
                }});
                return results;
            }}"""
        )

        return [
            (item["html"], item["text"], page.locator(f'[data-c2c-card-idx="{item["idx"]}"]').first)
            for item in (raw_cards or [])
        ]

    def _save_debug_snapshot(self, page: Page) -> None:
        """Persist the latest search HTML under scratch/ when 0 cards are detected."""
        try:
            scratch_dir = self.session_path.parent / "scratch"
            scratch_dir.mkdir(parents=True, exist_ok=True)
            debug_file = scratch_dir / "debug_last_search.html"
            debug_file.write_text(page.content(), encoding="utf-8")
        except Exception:
            pass

    def search_role(
        self,
        role: str,
        target_roles: Iterable[str],
        exclusion_keywords: Iterable[str] | None = None,
        recruiters_path: Path | None = None,
    ) -> ScrapeSummary:
        """Execute fast search, extract all cards, filter strictly, and persist pending recruiters."""
        summary = ScrapeSummary(role=role)

        if not self.session_path.exists():
            raise ScraperAccessError(
                f"LinkedIn session not found at {self.session_path.name}. Run Option 2 first."
            )

        query = build_search_query(role, exclusion_keywords)
        search_url = build_search_url(query, include_geo_urn=False)
        logger.info(
            "Searching LinkedIn for role '%s' (US %dh filter).", role, self.max_post_age_hours,
        )

        records_to_save: list[dict[str, str]] = []

        try:
            page = self._ensure_session()
            self._network_payloads.clear()
            page.goto(search_url, wait_until="domcontentloaded", timeout=self.page_timeout_ms)
            page.wait_for_timeout(1500)

            current_url = page.url
            if is_challenge_url(current_url):
                raise ScraperAccessError(
                    "LinkedIn presented a security verification checkpoint. "
                    "Stopping without bypassing; please verify manually via Option 2."
                )
            if not is_authenticated_url(current_url):
                raise ScraperAccessError(
                    "LinkedIn session expired (redirected to login). Re-authenticate via Option 2."
                )

            card_items = self._iter_result_cards(page)

            payload_chunks = self._collect_page_payload_chunks(page, self._network_payloads)
            used_urls: set[str] = set()

            for card_html, card_text, card_locator in card_items:
                summary.cards_scanned += 1

                if not is_within_post_age(
                    card_text,
                    max_age_hours=self.max_post_age_hours,
                    card_html=card_html,
                ):
                    summary.filtered_too_old += 1
                    continue

                emails = extract_emails(card_text, card_html)
                if not emails:
                    continue
                summary.emails_extracted += len(emails)

                if self.ai_client is not None:
                    from ai_client import translate_to_english_if_needed

                    card_text, was_translated = translate_to_english_if_needed(
                        card_text, ai_client=self.ai_client
                    )
                    if was_translated:
                        logger.info("Translated non-English LinkedIn post to English for role '%s'.", role)

                decision = matches_strict_filter(
                    card_text,
                    target_roles=target_roles,
                    exclusion_keywords=exclusion_keywords,
                    candidate_experience=self._candidate_experience,
                    candidate_skills=self._candidate_skills,
                )
                if not decision.accepted:
                    lowered_reason = decision.reason.lower()
                    if "bench" in lowered_reason:
                        summary.filtered_bench += 1
                    elif "usa" in lowered_reason:
                        summary.filtered_non_usa += 1
                    elif "experience mismatch" in lowered_reason:
                        summary.filtered_experience_mismatch += 1
                    elif "skill mismatch" in lowered_reason:
                        summary.filtered_skill_mismatch += 1
                    elif decision.status == "mismatched_role":
                        summary.filtered_domain_mismatch += 1
                    else:
                        summary.filtered_irrelevant += 1
                    continue

                post_url = self._extract_urn_post_url(card_locator)
                if not post_url:
                    post_url = self._fallback_post_url_from_html(card_html)
                if not post_url:
                    payload_chunks = self._collect_page_payload_chunks(page, self._network_payloads)
                    post_url = _extract_post_url_from_payloads(
                        payload_chunks, card_html, card_text, emails, used_urls=used_urls
                    )
                if not post_url:
                    post_url = self._copy_card_post_url(page, card_locator)

                if post_url:
                    used_urls.add(post_url)

                recruiter_name = _extract_recruiter_name_from_card_html(card_html)
                stamp = current_timestamp()

                for email_addr in emails:
                    records_to_save.append(
                        {
                            "recruiter_name": recruiter_name,
                            "recruiter_email": email_addr,
                            "role": role,
                            "post_url": post_url,
                            "job_description": extract_job_description(card_text),
                            "email_sent_status": "pending",
                            "timestamp": stamp,
                        }
                    )
                summary.accepted_count += len(emails)

            if summary.cards_scanned == 0:
                self._save_debug_snapshot(page)
                summary.warnings.append(
                    f"No post cards matched on {page.url} (saved snapshot to scratch/debug_last_search.html)."
                )

        except ScraperAccessError:
            self.close()
            raise
        except PlaywrightError as exc:
            logger.error("Playwright scraping failure for role '%s': %s", role, exc)
            summary.blocked_reason = f"Playwright extraction error: {exc}"
        finally:
            if self._context_depth == 0:
                self.close()

        if records_to_save:
            inserted, skipped = add_recruiter_records(records_to_save, recruiters_path=recruiters_path)
            summary.inserted_count = inserted
            summary.duplicates_skipped = skipped

        return summary


def scrape_candidate_opportunities(
    provider: JobOpportunityProvider,
    search_roles: Iterable[str],
    exclusion_keywords: Iterable[str] | None = None,
    recruiters_path: Path | None = None,
    candidate_experience: str | float | int | None = None,
    candidate_skills: Iterable[str] | None = None,
) -> list[ScrapeSummary]:
    """Run opportunity search across all target roles for a candidate in one shared session."""
    roles = [r.strip() for r in search_roles if r.strip()]
    results: list[ScrapeSummary] = []
    if not roles:
        return results

    if hasattr(provider, "set_candidate_criteria"):
        provider.set_candidate_criteria(
            candidate_experience=candidate_experience,
            candidate_skills=candidate_skills,
        )

    with provider:
        for idx, role in enumerate(roles):
            summary = provider.search_role(
                role=role,
                target_roles=roles,
                exclusion_keywords=exclusion_keywords,
                recruiters_path=recruiters_path,
            )
            results.append(summary)
    return results
