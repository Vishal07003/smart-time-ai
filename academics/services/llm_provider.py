"""
Configurable LLM Provider Abstraction for SMART-TIME AI.

Supports Ollama and OpenAI-compatible HTTP endpoints via environment variables
or Django settings, using `httpx` without requiring paid APIs or mandatory keys.
"""

from dataclasses import dataclass
import json
import logging
import os
from typing import Any, Dict, Optional

import httpx
from django.conf import settings

logger = logging.getLogger(__name__)


class LLMProviderError(Exception):
    """Raised when an LLM request fails; marked retryable for transient issues."""

    def __init__(self, message: str, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class LLMConfig:
    provider: str  # "ollama" | "openai_compatible"
    base_url: str
    model: str
    api_key: Optional[str] = None
    timeout_seconds: float = 30.0


def _get_setting(name: str, default: Optional[str] = None) -> Optional[str]:
    val = os.environ.get(name)
    if val is not None and str(val).strip() != "":
        return str(val).strip()
    val = getattr(settings, name, None)
    if val is not None and str(val).strip() != "":
        return str(val).strip()
    return default


def get_llm_config() -> Optional[LLMConfig]:
    """
    Resolve LLM configuration from environment variables or Django settings.
    Returns None if no LLM provider is configured.
    """
    provider = (_get_setting("LLM_PROVIDER") or "").lower()
    ollama_url = _get_setting("OLLAMA_BASE_URL")
    api_base = _get_setting("LLM_API_BASE") or _get_setting("OPENAI_API_BASE")
    api_key = _get_setting("LLM_API_KEY") or _get_setting("OPENAI_API_KEY")
    gemini_key = _get_setting("GEMINI_API_KEY")
    gemini_model = _get_setting("GEMINI_MODEL")
    model = _get_setting("LLM_MODEL")
    timeout_raw = _get_setting("LLM_TIMEOUT_SECONDS", "30")
    try:
        timeout = float(timeout_raw) if timeout_raw else 30.0
    except ValueError:
        timeout = 30.0

    if not provider:
        if gemini_key:
            provider = "gemini"
        elif api_base:
            provider = "openai_compatible"
        elif ollama_url:
            provider = "ollama"
        else:
            return None

    if provider == "gemini":
        if not gemini_key:
            return None
        return LLMConfig(
            provider="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            model=gemini_model or model or "gemini-2.0-flash",
            api_key=gemini_key,
            timeout_seconds=timeout,
        )

    if provider == "ollama":
        base_url = (ollama_url or api_base or "http://localhost:11434").rstrip("/")
        return LLMConfig(
            provider="ollama",
            base_url=base_url,
            model=model or "llama3.2",
            api_key=api_key,
            timeout_seconds=timeout,
        )

    if provider in ("openai", "openai_compatible"):
        if not api_base:
            return None
        return LLMConfig(
            provider="openai_compatible",
            base_url=api_base.rstrip("/"),
            model=model or "gpt-4o-mini",
            api_key=api_key,
            timeout_seconds=timeout,
        )

    logger.warning("Unsupported LLM_PROVIDER configured: %s", provider)
    return None


def is_llm_configured() -> bool:
    """Return True if an LLM provider is configured."""
    return get_llm_config() is not None


def _extract_json_object(raw_text: str) -> Dict[str, Any]:
    """Parse a JSON object from LLM text, stripping markdown fences if present."""
    text = (raw_text or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2 and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object, got {type(parsed).__name__}")
    return parsed


def call_llm_json(
    system_prompt: str,
    user_prompt: str,
    config: Optional[LLMConfig] = None,
) -> Dict[str, Any]:
    """
    Send a chat completion request and return a parsed JSON dictionary.
    Raises LLMProviderError on network, HTTP, or JSON parsing failures.
    """
    cfg = config or get_llm_config()
    if cfg is None:
        raise LLMProviderError("No LLM provider is configured.", retryable=False)

    headers: Dict[str, str] = {"Content-Type": "application/json"}
    if cfg.provider == "gemini":
        if not cfg.api_key:
            raise LLMProviderError("GEMINI_API_KEY is not configured.", retryable=False)
        headers["x-goog-api-key"] = cfg.api_key
        url = f"{cfg.base_url}/models/{cfg.model}:generateContent"
        payload: Dict[str, Any] = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }
    else:
        if cfg.api_key:
            headers["Authorization"] = f"Bearer {cfg.api_key}"

        if cfg.provider == "ollama":
            url = f"{cfg.base_url}/api/chat"
            payload = {
                "model": cfg.model,
                "stream": False,
                "format": "json",
                "options": {"temperature": 0.1},
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
        else:
            url = f"{cfg.base_url}/v1/chat/completions"
            if cfg.base_url.endswith("/v1"):
                url = f"{cfg.base_url}/chat/completions"
            payload = {
                "model": cfg.model,
                "temperature": 0.1,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }

    try:
        with httpx.Client(timeout=cfg.timeout_seconds) as client:
            response = client.post(url, headers=headers, json=payload)
            response.raise_for_status()
            body = response.json()
    except httpx.TimeoutException as exc:
        logger.warning("LLM request timed out (%s, model=%s): %s", cfg.provider, cfg.model, type(exc).__name__)
        raise LLMProviderError(
            "AI service timed out while interpreting your requirement. Please try again.",
            retryable=True,
        ) from exc
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code if exc.response is not None else "unknown"
        logger.warning("LLM HTTP error (%s, model=%s, status=%s)", cfg.provider, cfg.model, status)
        raise LLMProviderError(
            f"AI service returned an error (HTTP {status}). Please try again.",
            retryable=True,
        ) from exc
    except httpx.RequestError as exc:
        logger.warning("LLM connection error (%s, model=%s): %s", cfg.provider, cfg.model, type(exc).__name__)
        raise LLMProviderError(
            "Could not reach the AI service. Please try again.",
            retryable=True,
        ) from exc
    except ValueError as exc:
        logger.warning("LLM returned non-JSON response (%s, model=%s)", cfg.provider, cfg.model)
        raise LLMProviderError(
            "AI service returned an unreadable response. Please try again.",
            retryable=True,
        ) from exc

    try:
        if cfg.provider == "gemini":
            content = body["candidates"][0]["content"]["parts"][0]["text"]
        elif cfg.provider == "ollama":
            content = body["message"]["content"]
        else:
            content = body["choices"][0]["message"]["content"]
        return _extract_json_object(content)
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        logger.warning("LLM JSON payload extraction failed (%s, model=%s): %s", cfg.provider, cfg.model, type(exc).__name__)
        raise LLMProviderError(
            "AI service returned an invalid structured format. Please try again.",
            retryable=True,
        ) from exc
