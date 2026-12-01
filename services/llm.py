"""Google Gemini helpers (``google-genai`` SDK). Optional: every caller has a non-AI fallback."""
from __future__ import annotations

import json

from pydantic import ValidationError

from utils.config import get_setting

DEFAULT_MODEL = "gemini-3.8-flash"
REQUEST_TIMEOUT_MS = 120_000


def llm_available() -> bool:
    return bool(get_setting("GEMINI_API_KEY"))


def model_name() -> str:
    return get_setting("GEMINI_MODEL", DEFAULT_MODEL) or DEFAULT_MODEL


def _client():
    from google import genai
    from google.genai import types

    return genai.Client(api_key=get_setting("GEMINI_API_KEY"),
                        http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS))


def _response_text(response, purpose: str) -> str:
    feedback = getattr(response, "prompt_feedback", None)
    if feedback is not None and getattr(feedback, "block_reason", None):
        raise RuntimeError(f"Gemini blocked the request ({feedback.block_reason}).")
    candidates = getattr(response, "candidates", None) or []
    reason = str(getattr(candidates[0], "finish_reason", "") or "") if candidates else ""
    if "MAX_TOKENS" in reason:
        raise RuntimeError("The Gemini response was truncated (max output tokens reached).")
    if any(r in reason for r in ("SAFETY", "RECITATION", "PROHIBITED", "BLOCKLIST")):
        raise RuntimeError(f"Gemini declined to {purpose} ({reason}).")
    text = (response.text or "").strip()
    if not text:
        raise RuntimeError("Gemini returned no text output.")
    return text


def call_llm_json(system: str, user: str, schema: dict) -> dict:
    """Gemini request constrained to a JSON ``schema``; returns the parsed object."""
    from google.genai import types

    response = _client().models.generate_content(
        model=model_name(),
        contents=user,
        config=types.GenerateContentConfig(system_instruction=system, response_mime_type="application/json",
                                           response_json_schema=schema),
    )
    return json.loads(_response_text(response, "interpret this request"))


def call_llm_text(system: str, user: str) -> str:
    from google.genai import types

    response = _client().models.generate_content(
        model=model_name(), contents=user, config=types.GenerateContentConfig(system_instruction=system))
    return _response_text(response, "generate insights")


def describe_llm_error(exc: Exception) -> str:
    try:
        import httpx
        from google.genai import errors
    except ImportError:
        return "the 'google-genai' package is not installed"
    if isinstance(exc, errors.ClientError):
        msg = (getattr(exc, "message", "") or str(exc)).lower()
        if exc.code in (401, 403) or "api key" in msg:
            return "the Gemini API key was rejected"
        if exc.code == 404:
            return f"model '{model_name()}' was not found"
        if exc.code == 429:
            return "the Gemini API rate limit or quota was reached"
        return f"the Gemini API returned HTTP {exc.code}"
    if isinstance(exc, errors.ServerError):
        return f"the Gemini API had a server error (HTTP {exc.code})"
    if isinstance(exc, (httpx.TransportError, ConnectionError, TimeoutError)):
        return "the Gemini API could not be reached"
    if isinstance(exc, (json.JSONDecodeError, ValidationError)):
        return "the AI output failed schema validation"
    return str(exc) or exc.__class__.__name__
