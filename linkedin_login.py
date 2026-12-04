"""Playwright-based LinkedIn authentication and session persistence."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from playwright.sync_api import (
    Browser,
    BrowserContext,
    Error as PlaywrightError,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

from logger_util import get_logger

logger = get_logger("linkedin_login")

LINKEDIN_BASE_URL = "https://www.linkedin.com"
LINKEDIN_LOGIN_URL = "https://www.linkedin.com/login"
LINKEDIN_FEED_URL = "https://www.linkedin.com/feed/"

DESKTOP_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

# Selectors indicating an authenticated LinkedIn feed/navigation state (SDUI + legacy)
AUTH_READY_SELECTORS: tuple[str, ...] = (
    "nav.global-nav",
    "header#global-nav",
    "nav[aria-label*='Primary']",
    "[data-view-name='navigation-homepage']",
    "[data-view-name='navigation-mynetwork']",
    "a[href*='/mynetwork']",
    "a[href*='/messaging']",
    "a[href*='/notifications']",
    "input[aria-label*='Search']",
    "input[placeholder*='Search']",
    "button[aria-label*='Search']",
    "a[href*='/feed/']",
)

# URL fragments indicating unauthenticated or security-verification states
LOGIN_OR_CHALLENGE_URL_FRAGMENTS: tuple[str, ...] = (
    "/login",
    "/uas/login",
    "/checkpoint/",
    "/challenge/",
    "/authwall",
)


@dataclass(frozen=True)
class SessionStatus:
    """Result of validating or establishing a LinkedIn Playwright session."""

    valid: bool
    session_path: Path
    reason: str
    requires_manual_login: bool = False
    checkpoint_detected: bool = False


def is_authenticated_url(url: str) -> bool:
    """Return True if URL does not point to a login, authwall, or security challenge."""
    lowered = (url or "").lower()
    if "linkedin.com" not in lowered:
        return False
    return not any(fragment in lowered for fragment in LOGIN_OR_CHALLENGE_URL_FRAGMENTS)


def is_challenge_url(url: str) -> bool:
    """Return True if LinkedIn redirected to a security/CAPTCHA/MFA checkpoint."""
    lowered = (url or "").lower()
    return any(fragment in lowered for fragment in ("/checkpoint/", "/challenge/", "/authwall"))


def _has_auth_nav_element(page: Page, wait_timeout_ms: int = 0) -> bool:
    """Check whether any global navigation selector is visible on the page."""
    combined_selector = ", ".join(AUTH_READY_SELECTORS)
    if wait_timeout_ms > 0:
        try:
            page.wait_for_selector(combined_selector, state="visible", timeout=wait_timeout_ms)
            return True
        except PlaywrightTimeoutError:
            pass
        except PlaywrightError:
            pass

    for selector in AUTH_READY_SELECTORS:
        try:
            locator = page.locator(selector).first
            if locator.count() > 0 and locator.is_visible():
                return True
        except PlaywrightError:
            continue
    return False


def _has_active_li_at_cookie(context: BrowserContext) -> bool:
    """Return True if the browser context holds a non-empty LinkedIn 'li_at' auth cookie."""
    try:
        cookies = context.cookies("https://www.linkedin.com")
    except PlaywrightError:
        return False
    return any(c.get("name") == "li_at" and bool(c.get("value")) for c in cookies)


def _is_session_json_well_formed(session_path: Path) -> tuple[bool, str]:
    """Validate that session.json exists and has Playwright storage_state structure."""
    if not session_path.exists():
        return False, f"Session file does not exist: {session_path.name}"
    try:
        data: Any = json.loads(session_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"Session file is unreadable or invalid JSON: {exc}"

    if not isinstance(data, dict) or not isinstance(data.get("cookies"), list):
        return False, "Session file does not contain valid Playwright 'cookies' state."
    if not data["cookies"]:
        return False, "Session file contains no saved cookies."
    return True, "Session JSON structure is valid."


def _save_storage_state_securely(context: BrowserContext, session_path: Path) -> None:
    """Persist Playwright storage state without logging sensitive cookie values."""
    session_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = session_path.with_suffix(".tmp")
    context.storage_state(path=str(tmp_path))
    tmp_path.replace(session_path)
    logger.info("Saved authenticated LinkedIn session state to %s", session_path.name)


def validate_session(
    session_path: Path,
    timeout_ms: int = 20000,
    headless: bool = True,
) -> SessionStatus:
    """Verify whether an existing session.json is still authenticated on LinkedIn."""
    ok, msg = _is_session_json_well_formed(session_path)
    if not ok:
        return SessionStatus(
            valid=False,
            session_path=session_path,
            reason=msg,
            requires_manual_login=True,
        )

    browser: Browser | None = None
    context: BrowserContext | None = None
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=headless)
            context = browser.new_context(
                storage_state=str(session_path),
                viewport={"width": 1366, "height": 768},
                user_agent=DESKTOP_USER_AGENT,
            )
            page = context.new_page()
            page.goto(LINKEDIN_FEED_URL, wait_until="domcontentloaded", timeout=timeout_ms)

            # Wait for client-side shell hydration before inspecting URL/DOM
            nav_detected = _has_auth_nav_element(page, wait_timeout_ms=min(timeout_ms, 10000))

            current_url = page.url
            if is_challenge_url(current_url):
                logger.warning("LinkedIn security verification required during session check.")
                return SessionStatus(
                    valid=False,
                    session_path=session_path,
                    reason="LinkedIn requested security verification; manual login required.",
                    requires_manual_login=True,
                    checkpoint_detected=True,
                )

            if not is_authenticated_url(current_url):
                logger.info("LinkedIn session expired (redirected to login).")
                return SessionStatus(
                    valid=False,
                    session_path=session_path,
                    reason="LinkedIn session has expired. Please re-authenticate manually.",
                    requires_manual_login=True,
                )

            if nav_detected or ("/feed" in current_url.lower() and _has_active_li_at_cookie(context)):
                _save_storage_state_securely(context, session_path)
                return SessionStatus(
                    valid=True,
                    session_path=session_path,
                    reason="LinkedIn session is active and valid.",
                )

            return SessionStatus(
                valid=False,
                session_path=session_path,
                reason="Unable to confirm LinkedIn global navigation element; re-login advised.",
                requires_manual_login=True,
            )
    except PlaywrightError as exc:
        logger.error("Playwright error while validating LinkedIn session: %s", exc)
        return SessionStatus(
            valid=False,
            session_path=session_path,
            reason=f"Browser session check failed: {exc}",
            requires_manual_login=False,
        )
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


def interactive_login(
    session_path: Path,
    timeout_seconds: int = 300,
) -> SessionStatus:
    """Launch a visible Chromium browser for manual LinkedIn authentication & verification.

    Never auto-fills passwords or bypasses CAPTCHAs/MFA. Waits until the operator reaches
    an authenticated LinkedIn feed page with global navigation visible, then saves state.
    """
    browser: Browser | None = None
    context: BrowserContext | None = None
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=False)
            context = browser.new_context(
                viewport={"width": 1366, "height": 768},
                user_agent=DESKTOP_USER_AGENT,
            )
            page = context.new_page()
            page.goto(LINKEDIN_LOGIN_URL, wait_until="domcontentloaded", timeout=30000)

            deadline_ms = max(timeout_seconds, 30) * 1000
            elapsed_ms = 0
            poll_ms = 1000

            while elapsed_ms < deadline_ms:
                if page.is_closed():
                    return SessionStatus(
                        valid=False,
                        session_path=session_path,
                        reason="Browser window was closed before login completed.",
                        requires_manual_login=True,
                    )

                current_url = page.url
                if is_authenticated_url(current_url) and (
                    _has_auth_nav_element(page)
                    or ("/feed" in current_url.lower() and _has_active_li_at_cookie(context))
                ):
                    _save_storage_state_securely(context, session_path)
                    return SessionStatus(
                        valid=True,
                        session_path=session_path,
                        reason="Manual LinkedIn authentication succeeded and session.json was saved.",
                    )

                page.wait_for_timeout(poll_ms)
                elapsed_ms += poll_ms

            return SessionStatus(
                valid=False,
                session_path=session_path,
                reason=f"Timed out after {timeout_seconds}s waiting for manual LinkedIn login.",
                requires_manual_login=True,
            )
    except PlaywrightError as exc:
        logger.error("Playwright error during interactive LinkedIn login: %s", exc)
        return SessionStatus(
            valid=False,
            session_path=session_path,
            reason=f"Failed to launch or complete browser authentication: {exc}",
            requires_manual_login=True,
        )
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