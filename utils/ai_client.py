"""
utils/ai_client.py — small, dependency-free LLM client.

Providers (select with the AI_PROVIDER env var):
  gemini  Google Gemini API (default whenever GEMINI_API_KEY is set).
          Uses the plain REST endpoint, so no extra pip package is needed.
  openai  Legacy provider (paid).  Only used if explicitly selected or if
          OPENAI_API_KEY is the only key present.  Requires `pip install openai`.
  none    Disable all AI features.  The app then relies on deterministic
          keyword matching only.

Design rules
  * API keys come from the environment (.env) only.  They are never logged,
    never put in URLs (Gemini key is sent in a header) and never included in
    exception messages.
  * Every failure is turned into an AIError subclass with a human-readable,
    key-free message.  Callers decide how to degrade.
  * Auth failures and exhausted daily quota "trip a breaker" so the rest of the
    run does not keep hammering a key that cannot work.
"""

from __future__ import annotations

import json
import os
import random
import re
import time
import urllib.error
import urllib.request

# A model that is listed as free-tier ("Free of charge" input/output) on
# https://ai.google.dev/gemini-api/docs/pricing .  Free-tier availability
# changes over time, so it can be overridden with GEMINI_MODEL.
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"

GEMINI_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

# Models that Google lists as NOT available on the free tier.  Using one with a
# free key fails (or, with billing enabled, costs money), so warn early.
_KNOWN_PAID_ONLY_PREFIXES = ("gemini-4-carbon", "gemini-4-neon", "gemini-3.1-pro", "gemini-2.5-pro")


class AIError(Exception):
    """Base class for all AI-client errors (messages never contain API keys)."""


class AINotConfigured(AIError):
    """No usable provider / API key configured."""


class AIAuthError(AIError):
    """The API key was rejected (invalid, revoked, or lacks permission)."""


class AIQuotaError(AIError):
    """Rate limit or quota exhausted (HTTP 429 / RESOURCE_EXHAUSTED)."""

    def __init__(self, message: str, retry_after: float | None = None, daily: bool = False):
        super().__init__(message)
        self.retry_after = retry_after
        self.daily = daily


class AIRequestError(AIError):
    """Any other failure (bad request, network, server error, blocked content)."""


# ──────────────────────────────────────────────────────────
# Configuration helpers
# ──────────────────────────────────────────────────────────

def _gemini_key() -> str:
    return (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()


def get_provider() -> str:
    """Return 'gemini', 'openai' or 'none' based on the environment."""
    explicit = os.environ.get("AI_PROVIDER", "").strip().lower()
    if explicit in ("gemini", "openai", "none"):
        return explicit
    if _gemini_key():
        return "gemini"
    if os.environ.get("OPENAI_API_KEY", "").strip():
        return "openai"
    return "none"


def is_enabled() -> bool:
    """True if a provider is selected AND has a key available."""
    provider = get_provider()
    if provider == "gemini":
        return bool(_gemini_key())
    if provider == "openai":
        return bool(os.environ.get("OPENAI_API_KEY", "").strip())
    return False


def model_name() -> str:
    provider = get_provider()
    if provider == "gemini":
        return os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL
    if provider == "openai":
        return os.environ.get("OPENAI_MODEL", "").strip() or "gpt-4o-mini"
    return ""


# ──────────────────────────────────────────────────────────
# Circuit breaker (avoid pointless repeat calls within one process)
# ──────────────────────────────────────────────────────────

_disabled_reason: str | None = None


def disabled_reason() -> str | None:
    return _disabled_reason


def reset() -> None:
    """Clear the circuit breaker (used by tests and after config changes)."""
    global _disabled_reason
    _disabled_reason = None


def _trip(reason: str) -> None:
    global _disabled_reason
    _disabled_reason = reason


# ──────────────────────────────────────────────────────────
# HTTP transport (separate function so tests can replace it)
# ──────────────────────────────────────────────────────────

def _http_post(url: str, headers: dict, body: dict, timeout: float) -> tuple[int, str]:
    """POST JSON, return (status_code, response_text).  Never raises on HTTP errors."""
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (fixed https URL)
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        # The reason string comes from the socket layer and does not include headers.
        raise AIRequestError(f"Network error while contacting the AI service: {exc}") from None


def _sleep(seconds: float) -> None:  # indirection for tests
    time.sleep(seconds)


# ──────────────────────────────────────────────────────────
# Gemini
# ──────────────────────────────────────────────────────────

def _error_message(text: str) -> str:
    """Pull the human-readable message out of a Google API error body."""
    try:
        return str(json.loads(text).get("error", {}).get("message", "")) or text[:300]
    except (ValueError, AttributeError):
        return text[:300]


def _retry_delay(text: str) -> float | None:
    """Parse the 'retryDelay': '13s' hint Google includes in 429 bodies."""
    match = re.search(r'"retryDelay"\s*:\s*"([\d.]+)s"', text)
    return float(match.group(1)) if match else None


def _gemini_generate(prompt: str, *, system: str | None, max_output_tokens: int,
                     temperature: float, timeout: float, max_attempts: int) -> str:
    key = _gemini_key()
    if not key:
        raise AINotConfigured(
            "GEMINI_API_KEY is not set. Get a free key at https://aistudio.google.com/apikey "
            "and add it to your .env file."
        )
    model = model_name()
    if model.startswith(_KNOWN_PAID_ONLY_PREFIXES):
        raise AINotConfigured(
            f"Model '{model}' is not available on the Gemini free tier. "
            f"Set GEMINI_MODEL={DEFAULT_GEMINI_MODEL} (or another free-tier model)."
        )

    body: dict = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": temperature, "maxOutputTokens": max_output_tokens},
    }
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}

    url = GEMINI_ENDPOINT.format(model=model)
    headers = {"Content-Type": "application/json", "x-goog-api-key": key}

    last_error: AIError | None = None
    for attempt in range(1, max_attempts + 1):
        status, text = _http_post(url, headers, body, timeout)

        if status == 200:
            return _parse_gemini_response(text)

        message = _error_message(text)

        if status in (400, 401, 403) and (
            "api key" in message.lower() or status in (401, 403)
        ):
            _trip("Gemini API key was rejected")
            raise AIAuthError(
                f"Gemini rejected the API key (HTTP {status}). Check GEMINI_API_KEY in .env "
                f"and that the Gemini API is enabled for its project. Details: {message}"
            )
        if status == 404:
            raise AIRequestError(
                f"Gemini model '{model}' was not found or is retired. "
                f"Try GEMINI_MODEL={DEFAULT_GEMINI_MODEL}. Details: {message}"
            )
        if status == 400:
            raise AIRequestError(f"Gemini rejected the request (HTTP 400): {message}")

        if status == 429:
            delay = _retry_delay(text)
            daily = "perday" in text.lower().replace("_", "").replace(" ", "")
            last_error = AIQuotaError(
                "Gemini free-tier quota or rate limit reached (HTTP 429). "
                "Wait and retry later; limits are per project and reset daily at midnight "
                "Pacific time. Check your limits in Google AI Studio.",
                retry_after=delay,
                daily=daily,
            )
            if daily:
                _trip("Gemini daily quota exhausted")
                raise last_error
            if attempt < max_attempts and delay is not None and delay <= 30:
                _sleep(delay + random.uniform(0, 1))
                continue
            raise last_error

        if status >= 500 and attempt < max_attempts:
            last_error = AIRequestError(f"Gemini server error (HTTP {status}).")
            _sleep(min(2 ** attempt, 20) + random.uniform(0, 1))
            continue

        raise AIRequestError(f"Gemini request failed (HTTP {status}): {message}")

    raise last_error or AIRequestError("Gemini request failed.")


def _parse_gemini_response(text: str) -> str:
    try:
        data = json.loads(text)
    except ValueError:
        raise AIRequestError("Gemini returned a response that is not valid JSON.") from None

    block = (data.get("promptFeedback") or {}).get("blockReason")
    if block:
        raise AIRequestError(f"Gemini blocked the prompt (reason: {block}).")

    candidates = data.get("candidates") or []
    if not candidates:
        raise AIRequestError("Gemini returned no candidates.")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    out = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
    if not out:
        reason = candidates[0].get("finishReason", "unknown")
        raise AIRequestError(f"Gemini returned an empty answer (finishReason: {reason}).")
    return out


# ──────────────────────────────────────────────────────────
# OpenAI (legacy, paid, optional)
# ──────────────────────────────────────────────────────────

def _openai_generate(prompt: str, *, system: str | None, max_output_tokens: int,
                     temperature: float) -> str:
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        raise AINotConfigured("OPENAI_API_KEY is not set.")
    try:
        import openai  # type: ignore
    except ImportError:
        raise AINotConfigured("The 'openai' package is not installed (pip install openai).") from None

    messages = ([{"role": "system", "content": system}] if system else []) + [
        {"role": "user", "content": prompt}
    ]
    try:
        client = openai.OpenAI(api_key=key)
        resp = client.chat.completions.create(
            model=model_name(), messages=messages,
            max_tokens=max_output_tokens, temperature=temperature,
        )
        return (resp.choices[0].message.content or "").strip()
    except Exception as exc:  # SDK raises many types; never echo the key
        name = type(exc).__name__
        if "Auth" in name:
            _trip("OpenAI API key was rejected")
            raise AIAuthError("OpenAI rejected the API key.") from None
        if "RateLimit" in name:
            raise AIQuotaError("OpenAI rate limit or quota reached.") from None
        raise AIRequestError(f"OpenAI request failed ({name}).") from None


# ──────────────────────────────────────────────────────────
# Public API
# ──────────────────────────────────────────────────────────

def generate_text(prompt: str, *, system: str | None = None, max_output_tokens: int = 512,
                  temperature: float = 0.0, timeout: float = 30.0, max_attempts: int = 3) -> str:
    """
    Send one prompt to the configured provider and return the text answer.

    Raises AINotConfigured / AIAuthError / AIQuotaError / AIRequestError.
    """
    if _disabled_reason:
        raise AIRequestError(f"AI disabled for this session: {_disabled_reason}.")
    provider = get_provider()
    if provider == "gemini":
        return _gemini_generate(
            prompt, system=system, max_output_tokens=max_output_tokens,
            temperature=temperature, timeout=timeout, max_attempts=max_attempts,
        )
    if provider == "openai":
        return _openai_generate(
            prompt, system=system, max_output_tokens=max_output_tokens, temperature=temperature
        )
    raise AINotConfigured("No AI provider configured (set GEMINI_API_KEY in .env).")
