import base64
import hashlib
import ipaddress
import json
import logging
import os
import random
import socket
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
from typing import Any
from urllib.parse import quote, urlparse

import requests
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from sqlalchemy.orm import Session

if "." in (__package__ or ""):
    from ..general import models
    from .prompt import GroundedPrompt, GroundingError, MissingEvidenceReferencesError, parse_grounded_answer
else:
    from general import models
    from ai.prompt import GroundedPrompt, GroundingError, MissingEvidenceReferencesError, parse_grounded_answer


# Provider Defaults (identifies the stored settings record and the deployment's Gemini fallback)
AI_SETTING_CATEGORY = "ai_generation"
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_GEMINI_MODEL = os.getenv("GOOGLE_GENERATION_MODEL", "gemini-3.5-flash-lite")
PROVIDER_CONNECT_TIMEOUT_SECONDS = 10
PROVIDER_MAX_ATTEMPTS = 3
PROVIDER_RETRYABLE_STATUSES = frozenset({502, 503, 504})
CONNECTION_PROBE_VERSION = "grounded-v2"
logger = logging.getLogger(__name__)


class ProviderError(RuntimeError):
    """Safe provider error that never contains an API key or full remote response."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class ProviderTimeoutError(ProviderError):
    """The provider could not connect or respond within its configured timeout."""


class ProviderText(str):
    """Text with non-sensitive usage metadata for reproducible evaluations."""

    def __new__(cls, value, *, input_tokens=0, output_tokens=0, latency_ms=0):
        result = super().__new__(cls, value)
        result.input_tokens = input_tokens
        result.output_tokens = output_tokens
        result.latency_ms = latency_ms
        return result


def _prompt_parts(prompt: str | GroundedPrompt):
    if isinstance(prompt, GroundedPrompt):
        return prompt.system_instruction, prompt.user_content, prompt.response_schema
    return "", prompt, None


def _provider_text(value: str, profile: dict, usage: dict, started: float, *, gemini=False):
    input_tokens = usage.get("promptTokenCount" if gemini else "prompt_tokens", 0) or 0
    output_tokens = usage.get("candidatesTokenCount" if gemini else "completion_tokens", 0) or 0
    if gemini:
        output_tokens += usage.get("thoughtsTokenCount", 0) or 0
    latency_ms = round((time.perf_counter() - started) * 1000)
    logger.info("AI generation provider=%s model=%s latency_ms=%s input_tokens=%s output_tokens=%s",
                profile.get("provider"), profile.get("model"), latency_ms, input_tokens, output_tokens)
    return ProviderText(value, input_tokens=input_tokens, output_tokens=output_tokens, latency_ms=latency_ms)


def _request_timeout(profile: dict[str, Any]) -> tuple[float, float]:
    # Fail unreachable connections promptly while retaining the model's response allowance.
    response_timeout = float(profile["timeout_seconds"])
    return min(PROVIDER_CONNECT_TIMEOUT_SECONDS, response_timeout), response_timeout


def _post_with_transient_retries(
    profile: dict[str, Any], endpoint: str, headers: dict[str, str], body: dict[str, Any],
) -> requests.Response:
    """Retry explicit transient HTTP failures, within the remaining response allowance.

    Network timeouts are not retried: the provider may already be generating an answer.
    Requests timeouts limit network inactivity rather than total wall-clock duration.
    """
    connect_timeout, response_timeout = _request_timeout(profile)
    deadline = time.monotonic() + response_timeout
    remaining = response_timeout
    for attempt in range(PROVIDER_MAX_ATTEMPTS):
        response = requests.post(
            endpoint, headers=headers, json=body,
            timeout=(min(connect_timeout, remaining), remaining),
        )
        if response.status_code not in PROVIDER_RETRYABLE_STATUSES or attempt == PROVIDER_MAX_ATTEMPTS - 1:
            return response
        delay = 2 ** attempt + random.uniform(0, 0.25)
        # Do not shorten a server-requested pause; leave long pauses for a later user request.
        try:
            delay = max(delay, float(response.headers.get("Retry-After", "0")))
        except (TypeError, ValueError):
            try:
                retry_at = parsedate_to_datetime(response.headers.get("Retry-After", ""))
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                delay = max(delay, (retry_at - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                pass
        if delay > 5 or time.monotonic() + delay >= deadline:
            return response
        logger.warning(
            "AI Provider Retry: status=%s next_attempt=%s delay_seconds=%.2f",
            response.status_code, attempt + 2, delay,
        )
        response.close()
        time.sleep(delay)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return response
    return response


def _log_provider_failure(attempt: str, exc: Exception) -> None:
    # Only ProviderError messages are sanitized; configuration exceptions may carry other details.
    logger.warning(
        "AI Provider Error: attempt=%s error_type=%s status=%s detail=%s",
        attempt, type(exc).__name__, getattr(exc, "status_code", None),
        str(exc) if isinstance(exc, ProviderError) else "",
    )


# Configuration Timestamp (records provider lifecycle events in a consistent UTC format)
def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# Encryption Key (derives a stable Fernet key from a Render-held deployment secret)
def _get_cipher() -> Fernet:
    source_secret = (
        os.getenv("AI_CONFIG_ENCRYPTION_KEY", "").strip()
        or os.getenv("SECRET_KEY", "").strip()
    )
    if not source_secret:
        raise HTTPException(
            status_code=503,
            detail=(
                "AI settings encryption is not configured. Add a stable SECRET_KEY or "
                "AI_CONFIG_ENCRYPTION_KEY in Render, deploy once, and try again."
            ),
        )
    if len(source_secret) < 32:
        raise HTTPException(
            status_code=503,
            detail="The Render encryption secret must contain at least 32 characters before AI keys can be saved.",
        )
    derived_key = base64.urlsafe_b64encode(hashlib.sha256(source_secret.encode("utf-8")).digest())
    return Fernet(derived_key)


# API Key Storage (encrypts provider credentials before they are written to the settings record)
def _encrypt_api_key(api_key: str) -> str:
    return _get_cipher().encrypt(api_key.encode("utf-8")).decode("ascii")


# API Key Recovery (decrypts stored credentials and reports an unavailable encryption key safely)
def _decrypt_api_key(ciphertext: str) -> str:
    try:
        return _get_cipher().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except InvalidToken:
        raise HTTPException(
            status_code=503,
            detail="The saved AI key cannot be decrypted. Restore the original encryption secret or enter the key again.",
        )


# Provider URL Validation (allows public HTTPS APIs while blocking internal-network access)
@lru_cache(maxsize=64)
def _validated_base_url(value: str, provider: str) -> str:
    clean = value.strip().rstrip("/")
    if provider == "openai_compatible" and clean.endswith("/chat/completions"):
        clean = clean[:-len("/chat/completions")].rstrip("/")
    if provider == "gemini" and not clean:
        return DEFAULT_GEMINI_BASE_URL

    parsed = urlparse(clean)
    allow_http = os.getenv("AI_ALLOW_HTTP_PROVIDERS", "false").lower() == "true"
    if parsed.scheme not in ({"https", "http"} if allow_http else {"https"}):
        raise HTTPException(status_code=422, detail="AI provider URLs must use HTTPS.")
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise HTTPException(status_code=422, detail="Enter a valid provider base URL without credentials or query parameters.")

    configured_hosts = {
        host.strip().lower()
        for host in os.getenv("AI_PROVIDER_HOST_ALLOWLIST", "").split(",")
        if host.strip()
    }
    hostname = parsed.hostname.lower()
    if configured_hosts and hostname not in configured_hosts:
        raise HTTPException(status_code=422, detail="This provider host is not in AI_PROVIDER_HOST_ALLOWLIST.")

    try:
        addresses = socket.getaddrinfo(hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror:
        raise HTTPException(status_code=422, detail="The AI provider hostname could not be resolved.")

    for address in addresses:
        ip = ipaddress.ip_address(address[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
            raise HTTPException(status_code=422, detail="Private or reserved AI provider addresses are not allowed.")
    return clean


# Environment Fallback Profile (builds generation settings that resolve the Gemini key from the environment)
def _default_profile() -> dict[str, Any]:
    return {
        "display_name": "Render Gemini fallback",
        "provider": "gemini",
        "base_url": DEFAULT_GEMINI_BASE_URL,
        "model": DEFAULT_GEMINI_MODEL,
        "temperature": 1.0,
        "max_tokens": 2048,
        "timeout_seconds": 45,
        "thinking_mode": "disabled",
        "reasoning_effort": "medium",
        "structured_output": "json_schema",
        "secret_source": "render_environment",
        "test_status": "environment",
        "tested_at": None,
        "latency_ms": None,
    }


# Provider Lifecycle State (normalizes the active, draft, and previous configuration slots)
def _setting_container(setting: models.IntegrationSetting | None) -> dict[str, Any]:
    if not setting or not isinstance(setting.config, dict):
        return {"active": None, "draft": None, "previous": None}
    return {
        "active": setting.config.get("active"),
        "draft": setting.config.get("draft"),
        "previous": setting.config.get("previous"),
    }


# Saved Key Reuse (retains a credential only when the draft matches its provider type and base URL)
def _find_reusable_secret(container: dict[str, Any], payload: dict[str, Any]) -> tuple[str | None, str | None]:
    for name in ("draft", "active", "previous"):
        candidate = container.get(name)
        if not isinstance(candidate, dict):
            continue
        if (
            candidate.get("provider") == payload.get("provider")
            and candidate.get("base_url", "").rstrip("/") == payload.get("base_url", "").rstrip("/")
            and candidate.get("api_key_ciphertext")
        ):
            return candidate["api_key_ciphertext"], "stored"
    return None, None


# Runtime Credential Resolution (prefers an encrypted stored key and permits Gemini's environment fallback)
def _resolve_api_key(profile: dict[str, Any]) -> str:
    ciphertext = profile.get("api_key_ciphertext")
    if ciphertext:
        return _decrypt_api_key(ciphertext)
    if profile.get("provider") == "gemini":
        environment_key = os.getenv("GOOGLE_API_KEY", "").strip()
        if environment_key:
            return environment_key
    raise HTTPException(status_code=422, detail="This provider does not have an API key.")


# Public Configuration View (exposes approved metadata and key availability without returning credentials)
def _public_profile(profile: dict[str, Any] | None) -> dict[str, Any] | None:
    if not profile:
        return None
    public_fields = (
        "display_name",
        "provider",
        "base_url",
        "model",
        "temperature",
        "max_tokens",
        "timeout_seconds",
        "thinking_mode",
        "reasoning_effort",
        "structured_output",
        "secret_source",
        "test_status",
        "test_protocol_version",
        "tested_at",
        "latency_ms",
        "activated_at",
    )
    public = {key: profile.get(key) for key in public_fields}
    public["reasoning_effort"] = profile.get("reasoning_effort", "medium")
    public["structured_output"] = profile.get("structured_output", "json_object")
    public["has_api_key"] = bool(profile.get("api_key_ciphertext")) or (
        profile.get("provider") == "gemini" and bool(os.getenv("GOOGLE_API_KEY", "").strip())
    )
    return public


# Settings Lookup (loads the response-generation configuration by its unique category)
def _get_setting(db: Session) -> models.IntegrationSetting | None:
    return db.query(models.IntegrationSetting).filter(
        models.IntegrationSetting.category == AI_SETTING_CATEGORY
    ).first()


# Administrative Settings View (returns public lifecycle profiles and the fixed document-embedding configuration)
def get_ai_settings(db: Session) -> dict[str, Any]:
    container = _setting_container(_get_setting(db))
    active = container["active"] or _default_profile()
    return {
        "active": _public_profile(active),
        "draft": _public_profile(container["draft"]),
        "previous": _public_profile(container["previous"]),
        "embedding": {
            "display_name": "Gemini document embeddings",
            "provider": "gemini",
            "model": "gemini-embedding-2",
            "managed_by": "Render environment",
            "change_supported": False,
        },
    }


# Draft Persistence (validates provider settings, secures the key, and resets connection-test results)
def save_ai_draft(db: Session, payload: dict[str, Any], updated_by: str) -> dict[str, Any]:
    provider = payload["provider"]
    base_url = _validated_base_url(payload.get("base_url", ""), provider)
    model = payload["model"].strip()
    display_name = payload["display_name"].strip()
    if not model or not display_name:
        raise HTTPException(status_code=422, detail="Display name and model ID are required.")

    setting = _get_setting(db)
    container = _setting_container(setting)
    # Credential Selection (uses a replacement key, a matching saved key, or the Gemini environment key)
    supplied_api_key = (payload.get("api_key") or "").strip()
    if supplied_api_key:
        ciphertext = _encrypt_api_key(supplied_api_key)
        secret_source = "stored"
    else:
        ciphertext, secret_source = _find_reusable_secret(container, {**payload, "base_url": base_url})
        if not ciphertext and provider == "gemini" and os.getenv("GOOGLE_API_KEY", "").strip():
            secret_source = "render_environment"
        elif not ciphertext:
            raise HTTPException(status_code=422, detail="Enter an API key for this provider.")

    draft = {
        "display_name": display_name,
        "provider": provider,
        "base_url": base_url,
        "model": model,
        "temperature": float(payload["temperature"]),
        "max_tokens": int(payload["max_tokens"]),
        "timeout_seconds": int(payload["timeout_seconds"]),
        "thinking_mode": payload.get("thinking_mode", "disabled"),
        "reasoning_effort": payload.get("reasoning_effort", "medium"),
        "structured_output": payload.get("structured_output", "json_object"),
        "api_key_ciphertext": ciphertext,
        "secret_source": secret_source,
        "test_status": "untested",
        "tested_at": None,
        "latency_ms": None,
        "updated_by": updated_by,
        "updated_at": _utc_now_iso(),
    }
    container["draft"] = draft

    if not setting:
        setting = models.IntegrationSetting(
            category=AI_SETTING_CATEGORY,
            provider=provider,
            mode="draft",
            config=container,
        )
        db.add(setting)
    else:
        setting.provider = (container["active"] or draft).get("provider", provider)
        setting.mode = "active" if container["active"] else "draft"
        setting.config = container
    db.commit()
    return get_ai_settings(db)


# Provider Dispatch (validates the endpoint and selects the matching generation API adapter)
def _provider_request(profile: dict[str, Any], prompt: str | GroundedPrompt, test_mode: bool = False) -> str:
    profile = dict(profile)
    provider = profile["provider"]
    profile["base_url"] = _validated_base_url(profile.get("base_url", ""), provider)
    if provider == "gemini":
        return _gemini_request(profile, prompt, test_mode)
    if provider == "openai_compatible":
        return _openai_compatible_request(profile, prompt, test_mode)
    raise ProviderError("Unsupported AI provider type.")


# Gemini Generation (uses the configured token budget and returns text with safe provider errors)
def _gemini_request(profile: dict[str, Any], prompt: str | GroundedPrompt, test_mode: bool) -> str:
    started = time.perf_counter()
    api_key = _resolve_api_key(profile)
    model = quote(profile["model"].removeprefix("models/"), safe="-._")
    endpoint = f"{profile['base_url']}/models/{model}:generateContent"
    system, user_content, schema = _prompt_parts(prompt)
    body = {
        "contents": [{"role": "user", "parts": [{"text": user_content}]}],
        "generationConfig": {
            "maxOutputTokens": profile["max_tokens"],
        },
    }
    config = body["generationConfig"]
    model_id = profile["model"].removeprefix("models/")
    if model_id.startswith("gemini-3"):
        # Gemini 3 uses provider sampling defaults; minimal is unsupported on Pro and 3.7/3.8 Flash.
        minimum = "low" if "pro" in model_id or model_id.startswith(("gemini-3.7-flash", "gemini-3.8-flash")) else "minimal"
        effort = profile.get("reasoning_effort", "medium")
        config["thinkingConfig"] = {"thinkingLevel": ("high" if effort == "max" else effort) if profile.get("thinking_mode") == "enabled" else minimum}
    else:
        config["temperature"] = 0 if test_mode else profile["temperature"]
        if model_id.startswith("gemini-2.5"):
            # Pro cannot disable thinking; an unset budget retains its supported provider default.
            if profile.get("thinking_mode") != "enabled" and "pro" not in model_id:
                config["thinkingConfig"] = {"thinkingBudget": 0}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    if schema:
        config.update({"responseMimeType": "application/json", "responseJsonSchema": schema})
    try:
        response = _post_with_transient_retries(
            profile, endpoint,
            {"Content-Type": "application/json", "x-goog-api-key": api_key}, body,
        )
        response.raise_for_status()
        data = response.json()
        parts = data["candidates"][0]["content"]["parts"]
        text = "".join(part.get("text", "") for part in parts if not part.get("thought")).strip()
        if data["candidates"][0].get("finishReason") == "MAX_TOKENS":
            raise ProviderError("The Gemini provider reached its output token limit. Increase Maximum output tokens or reduce reasoning effort.")
        if not text:
            raise ProviderError("The Gemini provider returned an empty response.")
        return _provider_text(text, profile, data.get("usageMetadata", {}), started, gemini=True)
    except requests.ConnectTimeout:
        raise ProviderTimeoutError(
            "The Gemini provider connection timed out. Check the provider URL and the backend's network access."
        ) from None
    except requests.Timeout:
        raise ProviderTimeoutError(
            f"The Gemini provider did not respond within {profile['timeout_seconds']} seconds. "
            "Increase Request timeout or use a faster model, then save and test again."
        ) from None
    except requests.RequestException as exc:
        status_code = exc.response.status_code if exc.response is not None else None
        suffix = f" (HTTP {status_code})" if status_code else ""
        raise ProviderError(f"The Gemini provider request failed{suffix}.", status_code=status_code) from None
    except (KeyError, IndexError, TypeError, ValueError):
        raise ProviderError("The Gemini provider returned an unsupported response format.")


# OpenRouter Diagnostics (use canonical categories without exposing raw provider messages).
def _openrouter_error(response: requests.Response, data: Any = None) -> ProviderError | None:
    """Classify allowlisted codes only; upstream messages may echo prompts or credentials."""
    if data is None:
        try:
            data = response.json()
        except (ValueError, TypeError):
            data = {}
    error = data.get("error") if isinstance(data, dict) else None
    http_status = response.status_code
    if http_status < 400 and not isinstance(error, dict):
        return None
    error = error if isinstance(error, dict) else {}
    metadata = error.get("metadata")
    kind = metadata.get("error_type") if isinstance(metadata, dict) else None
    typed = {
        "authentication": (401, "could not authenticate the API key. Check the key in the saved draft"),
        "payment_required": (402, "has insufficient credits for this request. Check account balance and key spending limits"),
        "permission_denied": (403, "denied this request. Check the key's model permissions and account policy"),
        "not_found": (404, "could not find the requested model or endpoint. Check the exact model ID and base URL"),
        "rate_limit_exceeded": (429, "rate limit was reached. Wait before retrying and check account limits"),
        "provider_unavailable": (502, "upstream provider is unavailable. Retry later or test another supported model"),
        "provider_overloaded": (503, "upstream provider is temporarily unavailable or overloaded. Retry later or test another supported model"),
        "timeout": (504, "upstream provider timed out. Retry later or test another supported model"),
        "context_length_exceeded": (400, "request exceeded the model's context limit. Reduce the input or output budget"),
        "max_tokens_exceeded": (400, "output token budget was exhausted. Increase Maximum output tokens and test again"),
    }
    classification = typed.get(kind) if isinstance(kind, str) else None
    if http_status >= 400:
        code = http_status
    else:
        reported_code = error.get("code")
        try:
            code = int(reported_code)
        except (TypeError, ValueError, OverflowError):
            code = classification[0] if classification else 502
        if not 400 <= code <= 599:
            code = classification[0] if classification else 502
    by_status = {value[0]: value[1] for value in typed.values() if value[0] != 400}
    by_status[505] = "provider or gateway rejected the HTTP protocol. Check the base URL and contact the provider if this persists"
    explanation = classification[1] if classification else by_status.get(code, "request failed. Check provider availability and the saved configuration")
    return ProviderError(f"OpenRouter {explanation} (HTTP {code}).", status_code=code)


def _check_openrouter_free_endpoints(profile: dict[str, Any]) -> None:
    """A public catalogue can identify unavailable free variants before spending tokens.

    Catalogue outages must not replace the actual connection test with a false failure.
    This check runs on explicit connection tests only, not on each staff question.
    """
    endpoint = f"{profile['base_url']}/models/{quote(profile['model'], safe='/')}/endpoints"
    budget = float(profile['timeout_seconds'])
    try:
        response = requests.get(endpoint, timeout=(min(5, budget), min(10, budget)), allow_redirects=False)
        try:
            if response.status_code != 200:
                return
            data = response.json()
        finally:
            response.close()
    except (requests.RequestException, ValueError):
        return
    details = data.get('data') if isinstance(data, dict) else None
    if isinstance(details, dict) and details.get('endpoints') == []:
        raise ProviderError(
            'The selected OpenRouter free model currently has no available provider endpoints. '
            'Choose an available model, save the draft, and test again.', status_code=503,
        )


# Compatible Generation (calls a chat-completions API and normalizes its text response).
def _openai_compatible_request(profile: dict[str, Any], prompt: str | GroundedPrompt, test_mode: bool, *, api_key: str | None = None) -> str:
    started = time.perf_counter()
    api_key = api_key or _resolve_api_key(profile)
    endpoint = f"{profile['base_url']}/chat/completions"
    system, user_content, schema = _prompt_parts(prompt)
    body: dict[str, Any] = {
        "model": profile["model"],
        "messages": ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": user_content}],
        "temperature": 0 if test_mode else profile["temperature"],
        "max_tokens": profile["max_tokens"],
        "stream": False,
    }
    # Thinking Controls (adds the provider-specific setting only for recognized DeepSeek and OpenRouter hosts)
    hostname = (urlparse(profile["base_url"]).hostname or "").lower()
    if hostname == "api.deepseek.com" or hostname.endswith(".deepseek.com"):
        body["thinking"] = {"type": profile.get("thinking_mode", "disabled")}
        if profile.get("thinking_mode") == "enabled":
            body.pop("temperature", None)
            effort = profile.get("reasoning_effort", "medium")
            body["reasoning_effort"] = "high" if effort == "medium" else effort
    elif hostname == "openrouter.ai":
        body["reasoning"] = {"enabled": profile.get("thinking_mode", "disabled") == "enabled"}
        if profile.get("thinking_mode") == "enabled":
            body["reasoning"]["effort"] = "high" if profile.get("reasoning_effort") == "max" else profile.get("reasoning_effort", "medium")
        if test_mode and profile['model'].endswith(':free'):
            _check_openrouter_free_endpoints(profile)

    if schema:
        output_mode = profile.get("structured_output", "json_object")
        if output_mode == "json_schema" and "deepseek.com" not in hostname:
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": "grounded_answer", "strict": True, "schema": schema}}
        elif output_mode != "prompt_only":
            body["response_format"] = {"type": "json_object"}

    try:
        response = _post_with_transient_retries(
            profile, endpoint,
            {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}, body,
        )
        response.raise_for_status()
        data = response.json()
        if hostname == "openrouter.ai":
            error = _openrouter_error(response, data)
            if error:
                raise error
        choice = data["choices"][0]
        if choice.get("finish_reason") == "length" and isinstance(prompt, GroundedPrompt):
            raise ProviderError("The provider reached its output token limit before completing a structured answer.")
        content = choice["message"]["content"]
        # Text Normalization (accepts plain message text or a list of text content parts)
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        text = str(content or "").strip()
        if not text:
            # Output Exhaustion (explains an empty answer when the provider consumed its token budget)
            if choice.get("finish_reason") == "length":
                raise ProviderError(
                    "The provider reached the output token limit before returning an answer. "
                    "Increase Maximum output tokens, or disable Thinking mode if the model supports it, "
                    "save the draft, and test again."
                )
            raise ProviderError("The provider returned an empty response.")
        return _provider_text(text, profile, data.get("usage", {}), started)
    except requests.ConnectTimeout:
        raise ProviderTimeoutError(
            "The AI provider connection timed out. Check the provider URL and the backend's network access."
        ) from None
    except requests.Timeout:
        raise ProviderTimeoutError(
            f"The AI provider did not respond within {profile['timeout_seconds']} seconds. "
            "Increase Request timeout or use a faster model, then save and test again."
        ) from None
    except requests.RequestException as exc:
        if hostname == "openrouter.ai" and exc.response is not None:
            raise _openrouter_error(exc.response) from None
        status_code = exc.response.status_code if exc.response is not None else None
        suffix = f" (HTTP {status_code})" if status_code else ""
        raise ProviderError(f"The AI provider request failed{suffix}.", status_code=status_code) from None
    except (KeyError, IndexError, TypeError, ValueError):
        raise ProviderError("The provider returned a response that is not OpenAI-compatible.")


# Draft Connection Test (persists success or failure and request latency for the saved configuration)
def test_ai_draft(db: Session) -> dict[str, Any]:
    setting = _get_setting(db)
    container = _setting_container(setting)
    draft = container.get("draft")
    if not setting or not draft:
        raise HTTPException(status_code=409, detail="Save a draft configuration before testing it.")

    # Copy before editing: in-place nested JSON changes are not tracked by SQLAlchemy.
    draft = dict(draft)
    started = time.monotonic()
    try:
        # JSON-object/prompt-only modes do not transmit a schema to the provider.
        # Give every mode a complete example, including the inline citation that
        # a JSON schema alone cannot guarantee inside the answer string.
        expected_response = {
            "answer": "CONNECTED [S1]",
            "status": "answered",
            "source_ids": ["S1"],
            "source_excerpts": [],
            "missing_information": [],
        }
        probe = GroundedPrompt(
            system_instruction=(
                "This is a synthetic connection and answer-format test. "
                "The only evidence is S1: connection value CONNECTED. "
                "Return only the JSON object shown below, without Markdown fences or extra text. "
                "The answer string must contain the literal inline citation [S1]. "
                "Listing S1 in source_ids alone does not satisfy the citation requirement.\n"
                "Expected response:\n" + json.dumps(expected_response)
            ),
            user_content=json.dumps({"question": "What is the connection value?", "evidence": [{"source_id": "S1", "text": "Connection value: CONNECTED"}]}),
            source_ids=("S1",),
        )
        raw_preview = _provider_request(draft, probe, test_mode=True)
        try:
            checked = parse_grounded_answer(raw_preview, probe.source_ids)
            if checked.status != "answered" or "CONNECTED" not in checked.answer or checked.source_ids != ["S1"]:
                raise GroundingError("The provider did not pass the structured evidence check.")
        except MissingEvidenceReferencesError as exc:
            raise ProviderError(
                f"{exc} The model responded but omitted the required [S1] citation in its answer. "
                "Try JSON schema output or another supported model, save the draft, and test again."
            ) from None
        except GroundingError as exc:
            raise ProviderError(str(exc)) from None
        preview = checked.answer
    except (ProviderError, HTTPException) as exc:
        draft["test_status"] = "failed"
        draft["tested_at"] = _utc_now_iso()
        draft["latency_ms"] = round((time.monotonic() - started) * 1000)
        container["draft"] = draft
        setting.config = container
        db.commit()
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(status_code=502, detail=str(exc))

    draft["test_status"] = "passed"
    draft["test_protocol_version"] = CONNECTION_PROBE_VERSION
    draft["tested_at"] = _utc_now_iso()
    draft["latency_ms"] = round((time.monotonic() - started) * 1000)
    container["draft"] = draft
    setting.config = container
    db.commit()
    return {"message": "Connection test passed.", "preview": preview[:120], **get_ai_settings(db)}


# Tested Draft Activation (requires a passed connection test and preserves one previous provider)
def activate_ai_draft(db: Session, updated_by: str) -> dict[str, Any]:
    setting = _get_setting(db)
    container = _setting_container(setting)
    draft = container.get("draft")
    if not setting or not draft:
        raise HTTPException(status_code=409, detail="There is no draft configuration to activate.")
    if draft.get("test_status") != "passed":
        raise HTTPException(status_code=409, detail="Test the draft successfully before activating it.")
    if draft.get("test_protocol_version") != CONNECTION_PROBE_VERSION:
        raise HTTPException(status_code=409, detail="Retest the draft with the current structured-answer check before activating it.")

    previous = container.get("active")
    if not previous:
        previous = _default_profile()
    draft["activated_at"] = _utc_now_iso()
    draft["activated_by"] = updated_by
    container = {"active": draft, "draft": None, "previous": previous}
    setting.provider = draft["provider"]
    setting.mode = "active"
    setting.config = container
    db.commit()
    return get_ai_settings(db)


# Provider Restoration (swaps active and previous profiles and discards the pending draft)
def rollback_ai_provider(db: Session, updated_by: str) -> dict[str, Any]:
    setting = _get_setting(db)
    container = _setting_container(setting)
    active = container.get("active")
    previous = container.get("previous")
    if not setting or not active or not previous:
        raise HTTPException(status_code=409, detail="There is no previous provider configuration to restore.")

    previous["activated_at"] = _utc_now_iso()
    previous["activated_by"] = updated_by
    container = {"active": previous, "draft": None, "previous": active}
    setting.provider = previous["provider"]
    setting.mode = "active"
    setting.config = container
    db.commit()
    return get_ai_settings(db)


# Live Response Generation (uses the active profile and attempts the configured Gemini fallback on failure)
def _validated_response(profile: dict, prompt: str | GroundedPrompt) -> str:
    response = _provider_request(profile, prompt)
    if isinstance(prompt, GroundedPrompt):
        try:
            parse_grounded_answer(response, prompt.source_ids)
        except MissingEvidenceReferencesError:
            raise
        except GroundingError as exc:
            raise ProviderError(str(exc)) from None
    return response


def generate_ai_response(db: Session, prompt: str | GroundedPrompt) -> str:
    setting = _get_setting(db)
    container = _setting_container(setting)
    active = container.get("active") or _default_profile()
    try:
        return _validated_response(active, prompt)
    except (ProviderError, HTTPException, MissingEvidenceReferencesError) as exc:
        _log_provider_failure("active", exc)
        fallback = _default_profile()
        # Fallback Eligibility (skips retrying the fallback model or calling it without an environment key)
        is_already_fallback = active.get("provider") == "gemini" and active.get("model") == fallback["model"]
        if is_already_fallback or not os.getenv("GOOGLE_API_KEY", "").strip():
            raise
        try:
            return _validated_response(fallback, prompt)
        except (ProviderError, HTTPException, MissingEvidenceReferencesError) as fallback_exc:
            _log_provider_failure("fallback", fallback_exc)
            raise


# Dashboard Provider Label (returns a readable name for the active profile or environment fallback)
def get_active_provider_name(db: Session) -> str:
    active = _setting_container(_get_setting(db)).get("active") or _default_profile()
    return active.get("display_name") or active.get("model") or "AI provider"
