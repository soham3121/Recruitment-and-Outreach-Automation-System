"""Unified LLM client with Gemini (primary), Groq (fallback), and OpenRouter (secondary fallback)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Sequence

import requests

from logger_util import get_logger
from settings import AppSettings

logger = get_logger("ai_client")

DEFAULT_PROVIDER_ORDER: tuple[str, ...] = ("gemini", "groq", "openrouter")

_NON_LATIN_LETTER_RE = re.compile(
    r"[\u0400-\u04FF\u0600-\u06FF\u0900-\u097F\u3040-\u30FF\u4E00-\u9FFF\uAC00-\uD7AF\u0E00-\u0E7F]"
)
_ACCENTED_LATIN_RE = re.compile(r"[áéíóúñüàèìòùçâêîôûäößãõčćđšžłńśźżğış]", re.IGNORECASE)
_ENGLISH_STOPWORDS_RE = re.compile(
    r"\b(?:the|and|for|with|years?|experience|skills?|required|location|hiring|looking|remote|contract|resume|please|send|share|role|client)\b",
    re.IGNORECASE,
)
_NON_ENGLISH_LATIN_WORDS_RE = re.compile(
    r"\b(?:para|con|los|las|una|unos|requisitos|experiencia|años|ubicación|trabajo|empresa|"
    r"pour|avec|dans|poste|compétences|années|expérience|recherche|entreprise|"
    r"und|mit|für|jahre|erfahrung|kenntnisse|standort|suchen|anforderungen|"
    r"vaga|experiência|anos|trabalho|conhecimentos|requisitos)\b",
    re.IGNORECASE,
)


def is_likely_english(text: str) -> bool:
    """Return True if text appears to already be written in English."""
    cleaned = (text or "").strip()
    if not cleaned:
        return True

    non_latin_count = len(_NON_LATIN_LETTER_RE.findall(cleaned))
    if non_latin_count >= 3:
        return False

    non_eng_words = len(_NON_ENGLISH_LATIN_WORDS_RE.findall(cleaned))
    eng_words = len(_ENGLISH_STOPWORDS_RE.findall(cleaned))
    if non_eng_words >= 2 and non_eng_words >= eng_words:
        return False

    accented_count = len(_ACCENTED_LATIN_RE.findall(cleaned))
    if accented_count >= 4 and eng_words <= 2:
        return False

    return True


class AIProviderError(RuntimeError):
    """Raised when all configured AI providers fail or none are configured."""


@dataclass(frozen=True)
class AIResponse:
    """Structured response metadata from an LLM call."""

    provider: str
    model: str
    raw_text: str
    parsed_json: dict[str, Any] | None = None


def _strip_json_fences(text: str) -> str:
    """Extract JSON payload from optional markdown code fences."""
    cleaned = (text or "").strip()
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, re.IGNORECASE)
    if fence_match:
        return fence_match.group(1).strip()
    return cleaned


def _parse_json_object(raw_text: str) -> dict[str, Any]:
    """Parse a JSON object from model output, handling surrounding prose or fences."""
    candidate = _strip_json_fences(raw_text)
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("Model output did not contain a valid JSON object.")
        parsed = json.loads(candidate[start : end + 1])

    if not isinstance(parsed, dict):
        raise ValueError("Expected top-level JSON object from model output.")
    return parsed


class AIClient:
    """Multi-provider LLM client with ordered automatic fallback."""

    def __init__(
        self,
        settings: AppSettings,
        timeout_seconds: float = 45.0,
        session: requests.Session | None = None,
    ) -> None:
        self.settings = settings
        self.timeout_seconds = timeout_seconds
        self._session = session or requests.Session()

    def _is_key_configured(self, provider: str) -> bool:
        return provider in self.settings.configured_ai_providers()

    def _call_gemini(
        self,
        system_prompt: str,
        user_prompt: str,
        expect_json: bool,
        temperature: float,
    ) -> tuple[str, str]:
        model = self.settings.gemini_model
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent?key={self.settings.gemini_api_key}"
        )
        generation_config: dict[str, Any] = {"temperature": temperature}
        if expect_json:
            generation_config["responseMimeType"] = "application/json"

        payload: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": generation_config,
        }
        resp = self._session.post(url, json=payload, timeout=self.timeout_seconds)
        resp.raise_for_status()
        data = resp.json()

        candidates = data.get("candidates") or []
        if not candidates:
            raise ValueError("Gemini returned no candidates.")
        parts = candidates[0].get("content", {}).get("parts") or []
        text = "".join(str(part.get("text", "")) for part in parts).strip()
        if not text:
            raise ValueError("Gemini returned empty response text.")
        return model, text

    def _call_openai_compatible(
        self,
        url: str,
        api_key: str,
        model: str,
        system_prompt: str,
        user_prompt: str,
        expect_json: bool,
        temperature: float,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[str, str]:
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        if extra_headers:
            headers.update(extra_headers)

        payload: dict[str, Any] = {
            "model": model,
            "temperature": temperature,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if expect_json:
            payload["response_format"] = {"type": "json_object"}

        resp = self._session.post(
            url,
            headers=headers,
            json=payload,
            timeout=self.timeout_seconds,
        )
        resp.raise_for_status()
        data = resp.json()

        choices = data.get("choices") or []
        if not choices:
            raise ValueError("Provider returned no completion choices.")
        content = str(choices[0].get("message", {}).get("content", "")).strip()
        if not content:
            raise ValueError("Provider returned empty completion content.")
        return model, content

    def _dispatch_provider(
        self,
        provider: str,
        system_prompt: str,
        user_prompt: str,
        expect_json: bool,
        temperature: float,
    ) -> tuple[str, str]:
        if provider == "gemini":
            return self._call_gemini(system_prompt, user_prompt, expect_json, temperature)
        if provider == "groq":
            return self._call_openai_compatible(
                url="https://api.groq.com/openai/v1/chat/completions",
                api_key=self.settings.groq_api_key,
                model=self.settings.groq_model,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                expect_json=expect_json,
                temperature=temperature,
            )
        if provider == "openrouter":
            return self._call_openai_compatible(
                url="https://openrouter.ai/api/v1/chat/completions",
                api_key=self.settings.openrouter_api_key,
                model=self.settings.openrouter_model,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                expect_json=expect_json,
                temperature=temperature,
                extra_headers={"X-Title": "C2C-Recruitment-Automation"},
            )
        raise ValueError(f"Unsupported AI provider: {provider}")

    def generate_json(
        self,
        system_prompt: str,
        user_prompt: str,
        required_keys: Sequence[str] = (),
        provider_order: Sequence[str] = DEFAULT_PROVIDER_ORDER,
        temperature: float = 0.2,
    ) -> AIResponse:
        """Call configured AI providers in order until valid JSON with required_keys is returned."""
        errors: list[str] = []
        active_providers = [p for p in provider_order if self._is_key_configured(p)]
        if not active_providers:
            raise AIProviderError(
                "No AI API keys are configured. Set GEMINI_API_KEY, GROQ_API_KEY, or "
                "OPENROUTER_API_KEY in .env."
            )

        for provider in active_providers:
            try:
                model, raw_text = self._dispatch_provider(
                    provider=provider,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    expect_json=True,
                    temperature=temperature,
                )
                parsed = _parse_json_object(raw_text)
                missing = [k for k in required_keys if k not in parsed]
                if missing:
                    raise ValueError(f"Missing expected JSON keys: {missing}")

                logger.info("AI JSON request succeeded via %s (%s)", provider, model)
                return AIResponse(
                    provider=provider,
                    model=model,
                    raw_text=raw_text,
                    parsed_json=parsed,
                )
            except Exception as exc:
                logger.warning("AI provider '%s' failed: %s", provider, exc)
                errors.append(f"{provider}: {exc}")

        raise AIProviderError("All AI providers failed: " + " | ".join(errors))

    def generate_text(
        self,
        system_prompt: str,
        user_prompt: str,
        provider_order: Sequence[str] = DEFAULT_PROVIDER_ORDER,
        temperature: float = 0.3,
    ) -> AIResponse:
        """Call configured AI providers in order and return plain text response."""
        errors: list[str] = []
        active_providers = [p for p in provider_order if self._is_key_configured(p)]
        if not active_providers:
            raise AIProviderError(
                "No AI API keys are configured. Set GEMINI_API_KEY, GROQ_API_KEY, or "
                "OPENROUTER_API_KEY in .env."
            )

        for provider in active_providers:
            try:
                model, raw_text = self._dispatch_provider(
                    provider=provider,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    expect_json=False,
                    temperature=temperature,
                )
                logger.info("AI text request succeeded via %s (%s)", provider, model)
                return AIResponse(provider=provider, model=model, raw_text=raw_text)
            except Exception as exc:
                logger.warning("AI provider '%s' failed: %s", provider, exc)
                errors.append(f"{provider}: {exc}")

        raise AIProviderError("All AI providers failed: " + " | ".join(errors))

    def translate_to_english(
        self,
        text: str,
        provider_order: Sequence[str] = DEFAULT_PROVIDER_ORDER,
    ) -> str:
        """Translate a non-English job description or post into clear English."""
        system_prompt = (
            "You are a precise technical translator. Translate the following job post or job description "
            "accurately into clear English. Preserve all email addresses, URLs, numbers, years of experience, "
            "locations, visa terms, and technical skill names verbatim. Output ONLY the English translation "
            "with no commentary or markdown fences."
        )
        resp = self.generate_text(
            system_prompt=system_prompt,
            user_prompt=text,
            provider_order=provider_order,
            temperature=0.1,
        )
        translated = _strip_json_fences(resp.raw_text).strip()
        if not translated:
            raise AIProviderError("AI returned an empty translation.")
        return translated


def translate_to_english_if_needed(
    text: str,
    settings: AppSettings | None = None,
    ai_client: AIClient | None = None,
) -> tuple[str, bool]:
    """Translate text to English when non-English and an AI client is available.

    Returns (result_text, was_translated).
    """
    cleaned = (text or "").strip()
    if not cleaned or is_likely_english(cleaned):
        return text, False

    client = ai_client
    if client is None and settings is not None and settings.configured_ai_providers():
        client = AIClient(settings)
    if client is None or not client.settings.configured_ai_providers():
        logger.warning("Non-English job description detected, but no AI provider is configured.")
        return text, False

    try:
        translated = client.translate_to_english(cleaned)
        return translated, True
    except Exception as exc:
        logger.warning("Failed to translate job description to English (%s); keeping original.", exc)
        return text, False
