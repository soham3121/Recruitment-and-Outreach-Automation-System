"""LinkedIn opportunity search, strict US/C2C/domain filtering, and email extraction."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote_plus, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup, Tag
from playwright.sync_api import (
    Browser,
    BrowserContext,
    Error as PlaywrightError,
    Page,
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
)
from db_manager import add_recruiter_records, current_timestamp
from linkedin_login import is_authenticated_url, is_challenge_url
from logger_util import get_logger

logger = get_logger("linkedin_scraper")

US_GEO_URN = "103644278"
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
    warnings: list[str] = field(default_factory=list)
    blocked_reason: str = ""


class ScraperAccessError(RuntimeError):
    """Raised when LinkedIn session is invalid, challenged, or access is blocked."""


class JobOpportunityProvider(ABC):
    """Provider interface for searching & extracting C2C job opportunities."""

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


def build_search_url(query: str, include_geo_urn: bool = False) -> str:
    """Build LinkedIn content search URL (last 24h, sorted by date)."""
    query_params: dict[str, str] = {
        "keywords": query,
        "datePosted": '"past-24h"',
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


def matches_strict_filter(
    post_text: str,
    target_roles: Iterable[str],
    exclusion_keywords: Iterable[str] | None = None,
) -> FilterDecision:
    """Apply C2C relevance, bench exclusion, US location, and domain mismatch checks."""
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

    return FilterDecision(accepted=True, status="pending", reason="Matches all US C2C criteria.")


def _extract_recruiter_name_from_card_html(html_fragment: str) -> str:
    """Extract recruiter name from LinkedIn profile (/in/) links inside a post card."""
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
            return cleaned[:80]
    return ""


def _extract_structural_cards_from_html(page_html: str) -> list[tuple[str, str]]:
    """DOM-agnostic fallback: isolate post cards inside <main> pairing /in/ links + post text."""
    soup = BeautifulSoup(page_html, "html.parser")
    root = soup.find("main") or soup

    def _is_candidate_card(tag: Tag) -> bool:
        if tag.name not in ("div", "li", "article"):
            return False
        has_profile_link = any("/in/" in str(a.get("href", "")) for a in tag.find_all("a", href=True))
        if not has_profile_link:
            return False
        text = " ".join(tag.get_text(" ", strip=True).split())
        return 80 <= len(text) <= 5000

    candidates = [tag for tag in root.find_all(["div", "li", "article"]) if _is_candidate_card(tag)]
    cards: list[tuple[str, str]] = []
    seen_texts: set[str] = set()

    for tag in candidates:
        # Skip outer wrapper elements that contain smaller valid card containers
        if any(_is_candidate_card(child) for child in tag.find_all(["div", "li", "article"])):
            continue
        card_text = tag.get_text("\n", strip=True)
        fingerprint = " ".join(card_text.split())[:200]
        if fingerprint in seen_texts:
            continue
        seen_texts.add(fingerprint)
        cards.append((str(tag), card_text))

    return cards


class PlaywrightLinkedInProvider(JobOpportunityProvider):
    """Authorized Playwright Chromium provider using saved session.json state."""

    def __init__(
        self,
        session_path: Path,
        headless: bool = True,
        scroll_iterations: int = 6,
        page_timeout_ms: int = 25000,
    ) -> None:
        self.session_path = session_path
        self.headless = headless
        self.scroll_iterations = max(scroll_iterations, 1)
        self.page_timeout_ms = page_timeout_ms

    def _extract_urn_post_url(self, card_locator: Any) -> str:
        """Build canonical LinkedIn feed URL directly from activity URN if present."""
        try:
            urn = (
                card_locator.get_attribute("data-urn")
                or card_locator.get_attribute("data-chameleon-result-urn")
                or ""
            )
            if not urn:
                inner = card_locator.locator(
                    '[data-urn^="urn:li:activity:"], [data-urn^="urn:li:ugcPost:"]'
                ).first
                if inner.count() > 0:
                    urn = inner.get_attribute("data-urn") or ""
            urn = urn.strip()
            if urn.startswith(("urn:li:activity:", "urn:li:ugcPost:")):
                return f"https://www.linkedin.com/feed/update/{urn}/"
        except PlaywrightError:
            pass
        return ""

    def _copy_card_post_url(self, page: Page, card_locator: Any) -> str:
        """Use the Three-Dots Clipboard Interceptor to extract the canonical post URL."""
        try:
            card_locator.scroll_into_view_if_needed(timeout=3000)
            menu_btn = card_locator.locator(
                "button[aria-label*='control menu'], button[aria-label*='More actions']"
            ).first
            if menu_btn.count() == 0:
                return ""
            menu_btn.click(timeout=3000)
            page.wait_for_timeout(400)

            copy_option = page.locator("text=Copy link to post, text=Copy link").first
            if copy_option.count() == 0:
                page.keyboard.press("Escape")
                return ""

            page.evaluate("async () => { try { await navigator.clipboard.writeText(''); } catch (e) {} }")
            copy_option.click(timeout=3000)
            page.wait_for_timeout(300)
            copied = page.evaluate(
                "async () => { try { return await navigator.clipboard.readText(); } catch (e) { return ''; } }"
            )
            return clean_post_url(str(copied or ""))
        except PlaywrightError as exc:
            logger.debug("Clipboard post-URL extraction skipped for card: %s", exc)
            return ""

    def _fallback_post_url_from_html(self, html_fragment: str) -> str:
        """Fallback to direct feed/update href or activity URN inside card markup."""
        soup = BeautifulSoup(html_fragment, "html.parser")
        for anchor in soup.find_all("a", href=True):
            href = str(anchor["href"]).strip()
            if "/feed/update/" in href or "/posts/" in href:
                if href.startswith("/"):
                    href = f"https://www.linkedin.com{href}"
                return clean_post_url(href)

        urn_match = re.search(r"urn:li:(?:activity|ugcPost):\d+", html_fragment)
        if urn_match:
            return f"https://www.linkedin.com/feed/update/{urn_match.group(0)}/"
        return ""

    def _expand_see_more_buttons(self, page: Page) -> None:
        """Click visible 'See more' / '...more' buttons on loaded post cards."""
        try:
            buttons = page.locator(
                "button:has-text('see more'), button:has-text('See more'), "
                "button:has-text('…more'), [data-view-name='feed-see-more-button']"
            )
            count = min(buttons.count(), 30)
            for idx in range(count):
                btn = buttons.nth(idx)
                try:
                    if btn.is_visible():
                        btn.click(timeout=1500)
                except PlaywrightError:
                    continue
        except PlaywrightError:
            pass

    def _locate_post_cards(self, page: Page) -> Any | None:
        """Wait for LinkedIn search cards to hydrate and return the active selector locator."""
        combined = ", ".join(POST_CARD_SELECTORS)
        try:
            page.wait_for_selector(combined, timeout=min(self.page_timeout_ms, 10000))
        except PlaywrightTimeoutError:
            return None

        for selector in POST_CARD_SELECTORS:
            locator = page.locator(selector)
            if locator.count() > 0:
                logger.info("Matched %d post cards using selector: %s", locator.count(), selector)
                return locator
        return None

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
        """Execute search, extract cards, filter strictly, and persist pending recruiters."""
        summary = ScrapeSummary(role=role)

        if not self.session_path.exists():
            raise ScraperAccessError(
                f"LinkedIn session not found at {self.session_path.name}. Run Option 2 first."
            )

        query = build_search_query(role, exclusion_keywords)
        search_url = build_search_url(query, include_geo_urn=False)
        logger.info("Searching LinkedIn for role '%s' using US 24h filter.", role)

        browser: Browser | None = None
        context: BrowserContext | None = None
        records_to_save: list[dict[str, str]] = []

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=self.headless, args=_CHROMIUM_STEALTH_ARGS)
                context = browser.new_context(
                    storage_state=str(self.session_path),
                    permissions=["clipboard-read", "clipboard-write"],
                    viewport={"width": 1366, "height": 768},
                    user_agent=_DESKTOP_USER_AGENT,
                )
                context.add_init_script(_STEALTH_INIT_SCRIPT)
                page = context.new_page()
                page.goto(search_url, wait_until="domcontentloaded", timeout=self.page_timeout_ms)
                page.wait_for_timeout(3000)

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

                for _ in range(self.scroll_iterations):
                    self._expand_see_more_buttons(page)
                    page.mouse.wheel(0, 2200)
                    page.wait_for_timeout(1500)

                self._expand_see_more_buttons(page)

                cards = self._locate_post_cards(page)
                card_items: list[tuple[str, str, Any | None]] = []

                if cards is not None and cards.count() > 0:
                    for idx in range(cards.count()):
                        card = cards.nth(idx)
                        try:
                            card_items.append((card.inner_html(timeout=3000), card.inner_text(timeout=3000), card))
                        except PlaywrightError:
                            continue
                else:
                    # Structural HTML fallback for LinkedIn SDUI containers
                    for html_frag, text_frag in _extract_structural_cards_from_html(page.content()):
                        card_items.append((html_frag, text_frag, None))

                if not card_items:
                    self._save_debug_snapshot(page)
                    summary.warnings.append(
                        f"No post cards matched on {page.url} (saved snapshot to scratch/debug_last_search.html)."
                    )
                    return summary

                for card_html, card_text, card_locator in card_items:
                    summary.cards_scanned += 1
                    emails = extract_emails(card_text, card_html)
                    if not emails:
                        continue
                    summary.emails_extracted += len(emails)

                    decision = matches_strict_filter(
                        card_text,
                        target_roles=target_roles,
                        exclusion_keywords=exclusion_keywords,
                    )
                    if not decision.accepted:
                        if "bench" in decision.reason.lower():
                            summary.filtered_bench += 1
                        elif "usa" in decision.reason.lower():
                            summary.filtered_non_usa += 1
                        elif decision.status == "mismatched_role":
                            summary.filtered_domain_mismatch += 1
                        else:
                            summary.filtered_irrelevant += 1
                        continue

                    post_url = ""
                    if card_locator is not None:
                        post_url = (
                            self._extract_urn_post_url(card_locator)
                            or self._copy_card_post_url(page, card_locator)
                        )
                    if not post_url:
                        post_url = self._fallback_post_url_from_html(card_html)

                    recruiter_name = _extract_recruiter_name_from_card_html(card_html)
                    stamp = current_timestamp()

                    for email_addr in emails:
                        records_to_save.append(
                            {
                                "recruiter_name": recruiter_name,
                                "recruiter_email": email_addr,
                                "role": role,
                                "post_url": post_url,
                                "job_description": " ".join(card_text.split()),
                                "email_sent_status": "pending",
                                "timestamp": stamp,
                            }
                        )
                    summary.accepted_count += len(emails)

        except ScraperAccessError:
            raise
        except PlaywrightError as exc:
            logger.error("Playwright scraping failure for role '%s': %s", role, exc)
            summary.blocked_reason = f"Playwright extraction error: {exc}"
            return summary
        finally:
            if context is not None:
                try:
                    context.close()
                except PlaywrightError:
                    pass
            if browser is not None:
                try:
                    browser.close()
                except PlaywrightError:
                    pass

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
) -> list[ScrapeSummary]:
    """Run opportunity search across all target roles for a candidate."""
    roles = [r.strip() for r in search_roles if r.strip()]
    results: list[ScrapeSummary] = []
    for role in roles:
        summary = provider.search_role(
            role=role,
            target_roles=roles,
            exclusion_keywords=exclusion_keywords,
            recruiters_path=recruiters_path,
        )
        results.append(summary)
    return results