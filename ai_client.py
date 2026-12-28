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

    def generate_recruiter_reply(
        self,
        recruiter_name: str,
        recruiter_email: str,
        recruiter_reply_text: str,
        reply_subject: str,
        original_subject: str,
        original_body: str,
        job_description: str,
        candidate_profile: dict[str, Any],
        role: str,
        provider_order: Sequence[str] = DEFAULT_PROVIDER_ORDER,
        temperature: float = 0.35,
    ) -> AIResponse:
        """Generate a unique, context-aware email reply to a recruiter's message."""
        cand_name = str(candidate_profile.get("name", "")).strip()
        cand_email = str(candidate_profile.get("email", "")).strip()
        cand_phone = str(candidate_profile.get("phone", "")).strip()
        cand_linkedin = str(candidate_profile.get("linkedin", "")).strip()
        cand_location = str(candidate_profile.get("location", "")).strip()
        cand_relocation = str(candidate_profile.get("relocation", "")).strip()
        cand_work_auth = str(candidate_profile.get("work_auth", "")).strip()
        cand_availability = str(candidate_profile.get("availability", "")).strip()
        cand_experience = str(candidate_profile.get("experience", "")).strip()

        system_prompt = (
            "You are a C2C IT staffing coordinator replying to a recruiter's email on behalf of a candidate. "
            "Write a natural, human, plain-text email reply tailored strictly to the recruiter's exact message.\n"
            "Adapt tone, length, and substance to the recruiter's intent:\n"
            "- Interview / call request: express clear interest, confirm readiness, and if specific calendar slots "
            "are requested that are not provided below, politely state that exact availability slots will follow shortly.\n"
            "- Questions (rate, visa, location, skills, availability): answer concisely using ONLY facts from the "
            "candidate profile and job context below; if a requested detail is missing, say you will confirm and share shortly.\n"
            "- Rejection / role closed / filled: thank them graciously and keep the door open for future C2C openings.\n"
            "- Forwarded / reviewing / 'will get back': send a brief, polite acknowledgment.\n"
            "Strict rules:\n"
            "- NEVER use boilerplate templates, generic filler, or markdown code fences.\n"
            "- NEVER include placeholder tokens like [Date], [Time], [Your Name], [Link], [Phone], or <TBD>.\n"
            "- NEVER invent skills, years of experience, rates, or interview times not present in the provided data.\n"
            "- Do NOT include a 'Subject:' line. Output ONLY the ready-to-send email body with greeting and sign-off."
        )

        profile_lines = [
            f"- Candidate Name: {cand_name or 'N/A'}",
            f"- Target Role: {role or 'N/A'}",
            f"- Experience: {cand_experience or 'N/A'}",
            f"- Work Authorization: {cand_work_auth or 'N/A'}",
            f"- Availability: {cand_availability or 'N/A'}",
            f"- Location: {cand_location or 'N/A'} (Open to Relocation: {cand_relocation or 'N/A'})",
            f"- Phone: {cand_phone or 'N/A'}",
            f"- Email: {cand_email or 'N/A'}",
        ]
        if cand_linkedin:
            profile_lines.append(f"- LinkedIn: {cand_linkedin}")

        user_prompt = (
            f"Recruiter Name: {recruiter_name or 'Recruiter'}\n"
            f"Recruiter Email: {recruiter_email}\n"
            f"Reply Subject: {reply_subject or original_subject}\n"
            f"Original Outreach Subject: {original_subject or 'N/A'}\n"
            f"Original Outreach Body:\n{(original_body or 'Not stored in history.')[:1500]}\n\n"
            f"Job Description Context:\n{(job_description or 'Not available.')[:1500]}\n\n"
            f"Candidate Profile:\n" + "\n".join(profile_lines) + "\n\n"
            f"Recruiter's Reply Message:\n{recruiter_reply_text[:2500]}"
        )

        resp = self.generate_text(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            provider_order=provider_order,
            temperature=temperature,
        )
        cleaned = _strip_json_fences(resp.raw_text).strip()
        cleaned = re.sub(r"^Subject\s*:[^\n]*\n+", "", cleaned, flags=re.IGNORECASE).strip()

        placeholder_re = re.compile(
            r"\[(?:your\s+name|date|time|link|url|phone|email|insert[^\]]*|rate|availability)\]",
            re.IGNORECASE,
        )
        if not cleaned:
            raise AIProviderError("AI returned an empty recruiter reply.")
        if placeholder_re.search(cleaned):
            raise AIProviderError("AI reply contained forbidden placeholder tokens.")

        return AIResponse(
            provider=resp.provider,
            model=resp.model,
            raw_text=cleaned,
            parsed_json=resp.parsed_json,
        )
