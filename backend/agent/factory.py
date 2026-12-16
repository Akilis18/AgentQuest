import os
from dataclasses import dataclass
from math import isfinite

from groq import Groq

from .provider import DecisionError, DecisionProvider, ErrorKind
from .providers.groq_provider import STRICT_MODELS, GroqProvider, ResponseMode


@dataclass(frozen=True)
class GroqSettings:
    model: str
    response_mode: ResponseMode
    timeout: float
    max_output_tokens: int


def groq_settings() -> GroqSettings:
    provider = os.getenv("AGENT_PROVIDER", "groq").strip()
    model = os.getenv("AGENT_MODEL", "openai/gpt-oss-20b").strip()
    mode = os.getenv("AGENT_RESPONSE_MODE", "strict").strip()
    if provider != "groq":
        raise DecisionError(ErrorKind.CONFIGURATION, "AGENT_PROVIDER must be groq.")
    if not model or any(character.isspace() for character in model):
        raise DecisionError(ErrorKind.CONFIGURATION, "AGENT_MODEL must be a valid model ID.")
    if mode not in ("strict", "json_object"):
        raise DecisionError(ErrorKind.CONFIGURATION, "AGENT_RESPONSE_MODE must be strict or json_object.")
    if mode == "strict" and model not in STRICT_MODELS:
        raise DecisionError(
            ErrorKind.CONFIGURATION, "Strict output is unavailable for this configured model. Use json_object explicitly."
        )
    try:
        timeout = float(os.getenv("AGENT_TIMEOUT_SECONDS", "30"))
        max_tokens = int(os.getenv("AGENT_MAX_OUTPUT_TOKENS", "500"))
        if not isfinite(timeout) or timeout <= 0 or max_tokens <= 0:
            raise ValueError
    except ValueError:
        raise DecisionError(
            ErrorKind.CONFIGURATION, "The inference timeout and token limit must be positive and finite."
        ) from None
    return GroqSettings(model, mode, timeout, max_tokens)


def groq_api_key() -> str:
    key = os.getenv("GROQ_API_KEY", "").strip()
    if not key:
        raise DecisionError(ErrorKind.MISSING_CREDENTIALS, "Set GROQ_API_KEY before requesting live inference.")
    return key


def create_provider() -> DecisionProvider:
    settings = groq_settings()
    client = Groq(api_key=groq_api_key(), timeout=settings.timeout, max_retries=0)
    return GroqProvider(client, model=settings.model, max_output_tokens=settings.max_output_tokens,
                        response_mode=settings.response_mode)
