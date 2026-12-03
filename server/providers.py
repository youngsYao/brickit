"""Worker-local provider controls and explicit Moonshot USD costing.

The official driver retains its tool, validation, critique and budget logic. Only
its completion factories are replaced, for the duration of one isolated worker
run. OpenAI keeps the original completion seam with explicit HTTP timeouts.
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import os
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

if TYPE_CHECKING:
    from .config import Settings


class ProviderBudgetExceeded(RuntimeError):
    """A safe stop before another charge after a spent or unpriced response."""


class ProviderRequestTimeout(TimeoutError):
    """A provider request timed out; its possible charge remains unknown."""


class ProviderRateLimited(RuntimeError):
    """The provider rejected requests after a bounded rate-limit retry window."""


class ProviderIncompleteResponse(RuntimeError):
    """A stream cannot be returned to the SDK as a complete model response."""

    def __init__(self, reason: str):
        self.reason = reason if reason in {"missing_usage", "missing_completion", "content_filter", "empty_response"} else "unknown"
        super().__init__(f"OpenAI stream rejected: {self.reason}")


MAX_RATE_LIMIT_RETRIES = 2
MAX_RATE_LIMIT_WAIT_SECONDS = 60
MAX_SERVER_ERROR_RETRIES = 2
RETRYABLE_SERVER_STATUSES = {500, 502, 503, 504}
KNOWN_RATE_ERROR_TYPES = {"engine_overloaded_error", "rate_limit_reached_error", "exceeded_current_quota_error"}


def _retry_after_seconds(exc: Exception) -> float | None:
    for headers in (getattr(exc, "headers", None), getattr(getattr(exc, "response", None), "headers", None)):
        if not headers:
            continue
        raw = next((value for key, value in headers.items() if key.lower() == "retry-after"), None)
        if raw is None:
            continue
        try:
            seconds = float(raw)
        except (TypeError, ValueError):
            try:
                reset = parsedate_to_datetime(str(raw))
                if reset.tzinfo is None:
                    reset = reset.replace(tzinfo=timezone.utc)
                seconds = (reset - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                continue
        if isfinite(seconds):
            return max(0, seconds)
    return None


def _rate_error_type(exc: Exception) -> str | None:
    bodies = [getattr(exc, "body", None)]
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            bodies.append(response.json())
        except (TypeError, ValueError):
            pass
    for body in bodies:
        if isinstance(body, dict):
            error = body.get("error", body)
            if isinstance(error, dict):
                for key in ("type", "code"):
                    if isinstance(error.get(key), str) and error[key] in KNOWN_RATE_ERROR_TYPES:
                        return error[key]
    # LiteLLM sometimes keeps the vendor's error type only in its message. It is
    # inspected locally; only these fixed type names are ever recorded.
    message = str(exc)
    return next((kind for kind in KNOWN_RATE_ERROR_TYPES if kind in message), None)


def _failure_details(exc: Exception) -> dict[str, Any]:
    import litellm

    status = getattr(exc, "status_code", None)
    if type(status) is not int or not 100 <= status <= 599:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if type(status) is not int or not 100 <= status <= 599:
        status = None
    if isinstance(exc, ProviderIncompleteResponse):
        category = "incomplete_response"
    elif status == 429:
        category = "rate_limit"
    elif isinstance(exc, (TimeoutError, litellm.Timeout)):
        category = "timeout"
    elif status in {401, 403}:
        category = "authentication"
    elif status is not None and 400 <= status < 500:
        category = "request_rejected"
    elif isinstance(exc, (ConnectionError, litellm.APIConnectionError)):
        category = "connection"
    else:
        category = "provider_error"
    name = type(exc).__name__
    result: dict[str, Any] = {
        "category": category,
        "exceptionType": name if name.isascii() and name.isidentifier() and len(name) <= 64 else "ProviderError",
        "statusCode": status,
    }
    if isinstance(exc, ProviderIncompleteResponse):
        result["reason"] = exc.reason
    if status == 429:
        result.update(errorType=_rate_error_type(exc), retryAfterSeconds=_retry_after_seconds(exc))
    return result


def safe_failure_details(exc: Exception) -> dict[str, Any]:
    """Retain only fixed categories, bounded type names, and HTTP status codes."""
    return _failure_details(exc)


def _retryable_rate_limit(exc: Exception, failure: dict[str, Any]) -> bool:
    if failure.get("errorType") == "exceeded_current_quota_error":
        return False
    # The same rate-limit type can describe a daily allowance. Waiting seconds
    # cannot resolve that condition. Raw provider text never enters metadata.
    message = str(exc).lower()
    return not any(marker in message for marker in ("tpd", "tokens per day", "daily", "每日", "每天", "insufficient_quota"))


def normalize_moonshot_api_base(value: str) -> str:
    """Accept a host or versioned base, without credentials in the URL."""
    parsed = urlsplit(value.strip())
    local_http = parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if (
        (parsed.scheme != "https" and not local_http)
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Invalid MOONSHOT_API_BASE")
    path = parsed.path.rstrip("/")
    if path.endswith("/chat/completions"):
        path = path.removesuffix("/chat/completions")
    if not path.endswith("/v1"):
        path += "/v1"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


@dataclass(frozen=True)
class MoonshotPricing:
    usd_per_cny: float
    # Official China pricing verified 2026-11-02. The default five-minute cache
    # write is included in the noncached input price; reasoning is output usage.
    input_cny_per_million: float = 13
    output_cny_per_million: float = 68
    cached_input_cny_per_million: float = 1.30

    @classmethod
    def from_settings(cls, settings: Settings) -> MoonshotPricing | None:
        rate = settings.moonshot_usd_per_cny
        base = normalize_moonshot_api_base(settings.moonshot_api_base)
        model = settings.model.split("/", 1)[-1]
        if (
            rate is None or not isfinite(rate) or not 0 < rate <= 1
            or model != "kimi-k3.1-pro"
            or urlsplit(base).hostname != "api.moonshot.cn"
        ):
            return None
        return cls(rate)

    def response_cost(self, response: Any) -> float | None:
        cny = self.response_cost_cny(response)
        return cny * self.usd_per_cny if cny is not None else None

    def response_cost_cny(self, response: Any) -> float | None:
        usage = getattr(response, "usage", None)
        prompt = _token_count(getattr(usage, "prompt_tokens", None))
        output = _token_count(getattr(usage, "completion_tokens", None))
        details = getattr(usage, "prompt_tokens_details", None)
        cached_value = getattr(details, "cached_tokens", None)
        if cached_value is None:
            cached_value = getattr(usage, "cached_tokens", 0)
        cached = _token_count(cached_value)
        # A successful chat request has input tokens. LiteLLM can fill an absent
        # usage object with zeroes; that must never masquerade as a free request.
        if prompt is None or prompt == 0 or output is None or cached is None or cached > prompt:
            return None
        return (
            (prompt - cached) * self.input_cny_per_million
            + cached * self.cached_input_cny_per_million
            + output * self.output_cny_per_million
        ) / 1_000_000


@dataclass
class MoonshotAccounting:
    pricing: MoonshotPricing | None
    known_cost_cny: float = 0
    responses: int = 0
    unknown_responses: int = 0
    failed_attempts: int = 0
    rate_limited_attempts: int = 0
    rate_limit_retries: int = 0
    server_error_retries: int = 0
    last_failure: dict[str, Any] | None = None

    def ensure_budget(self, max_cost_usd: float | None) -> None:
        if self.unknown_responses or (max_cost_usd is not None and self.failed_attempts):
            raise ProviderBudgetExceeded("Cannot continue after an unpriced Moonshot response")
        if max_cost_usd is not None and self.pricing is not None and self.known_cost_cny * self.pricing.usd_per_cny >= max_cost_usd:
            raise ProviderBudgetExceeded("Moonshot generation budget has been reached")

    def record(self, response: Any) -> None:
        self.responses += 1
        cny = self.pricing.response_cost_cny(response) if self.pricing else None
        if cny is None:
            self.unknown_responses += 1
        else:
            self.known_cost_cny += cny

    def record_failed_attempt(self, failure: dict[str, Any]) -> None:
        # A timeout, disconnected stream, or malformed response cannot establish
        # whether the provider billed work. Retain confirmed costs separately.
        self.failed_attempts += 1
        self.last_failure = failure

    def record_rate_limited_attempt(self, failure: dict[str, Any]) -> None:
        # An explicit HTTP 429 rejects the request. It contributes no confirmed
        # token charge and does not make successful-response accounting unknown.
        self.rate_limited_attempts += 1
        self.last_failure = failure

    def snapshot(self) -> dict[str, Any]:
        known = self.pricing is not None and self.unknown_responses == 0 and self.failed_attempts == 0
        return {
            "currency": "CNY",
            "costCny": self.known_cost_cny if known else None,
            "knownCostCny": self.known_cost_cny,
            "estimatedCostUsd": self.known_cost_cny * self.pricing.usd_per_cny if known else None,
            "usdPerCny": self.pricing.usd_per_cny if self.pricing else None,
            "usdIsEstimate": True,
            "responses": self.responses,
            "attempts": self.responses + self.failed_attempts + self.rate_limited_attempts,
            "unknownCostResponses": self.unknown_responses,
            "unknownCostAttempts": self.unknown_responses + self.failed_attempts,
            "failedAttempts": self.failed_attempts,
            "rateLimitedAttempts": self.rate_limited_attempts,
            "rateLimitRetries": self.rate_limit_retries,
            "serverErrorRetries": self.server_error_retries,
            "usageCostScope": "successful_responses",
            "lastFailure": self.last_failure,
            "inputCnyPerMillion": 13,
            "outputCnyPerMillion": 68,
            "cachedInputCnyPerMillion": 1.30,
            "pricingSource": "https://platform.kimi.com/docs/pricing/chat",
            "pricingVerifiedDate": "2026-11-02",
        }


def _token_count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not isfinite(value) or value < 0 or int(value) != value:
        return None
    return int(value)


def moonshot_completion(
    settings: Settings,
    *,
    complete: Callable[..., Any] | None = None,
    accounting: MoonshotAccounting | None = None,
    sleep: Callable[[float], None] | None = None,
    checkpoint_path: Path | None = None,
    on_wait: Callable[[float], None] | None = None,
) -> Callable[..., Any]:
    """Build a narrow Moonshot request adapter, without changing LiteLLM globals."""
    if complete is None:
        if settings.moonshot_stream:
            from .moonshot_stream import stream_completion

            complete = stream_completion
        else:
            import litellm

            complete = litellm.completion
    api_base = normalize_moonshot_api_base(settings.moonshot_api_base)
    pricing = MoonshotPricing.from_settings(settings)
    accounting = accounting if accounting is not None else MoonshotAccounting(pricing)
    sleep = sleep if sleep is not None else time.sleep

    def call(**kwargs: Any) -> Any:
        # The SDK's builder has its own post-response guard. This shared check
        # also covers every request inside the multi-call visual critique loop.
        accounting.ensure_budget(settings.max_cost)
        model = str(kwargs.get("model") or settings.model)
        name = model.split("/", 1)[1] if "/" in model else model
        if name != settings.model.split("/", 1)[-1]:
            raise ValueError("Moonshot helper model requires its own verified pricing")
        api_key = os.environ.get("MOONSHOT_API_KEY", "").strip()
        if not api_key:
            # LiteLLM's OpenAI-compatible route can otherwise fall back to an
            # unrelated OPENAI_API_KEY. Never send another provider's credential.
            raise ValueError("Missing MOONSHOT_API_KEY")
        # Passing None inherits LiteLLM's default. Its Moonshot timeout resolver
        # also changes Timeout(None) into 600 seconds. For an explicitly unlimited
        # request, use its OpenAI-compatible route to the same verified CN URL;
        # this route preserves the HTTPX object through every transport phase.
        if settings.request_timeout is None:
            import httpx

            request_timeout = httpx.Timeout(None)
        else:
            request_timeout = min(float(kwargs.get("timeout") or settings.request_timeout), settings.request_timeout)
        routed: dict[str, Any] = {
            "model": f"openai/{name}" if settings.request_timeout is None else f"moonshot/{name}",
            "messages": copy.deepcopy(kwargs.get("messages", [])),
            "api_key": api_key,
            "api_base": api_base,
            "max_completion_tokens": settings.moonshot_max_output_tokens,
            "reasoning_effort": settings.moonshot_reasoning_effort,
            "timeout": request_timeout,
            "num_retries": 0,
            "max_retries": 0,
            # The driver exposes ordinary function tools, never proxy MCP tools.
            # Avoid importing LiteLLM's optional MCP/proxy extras for this path.
            "_skip_mcp_handler": True,
        }
        if settings.request_timeout is None:
            routed["allowed_openai_params"] = ["reasoning_effort"]
            # The official transcript omits empty reasoning. The native Moonshot
            # transformer fills that API-required field; do the same on this
            # compatibility route while preserving all actual reasoning verbatim.
            for message in routed["messages"]:
                if message.get("role") == "assistant" and message.get("tool_calls") and not message.get("reasoning_content"):
                    message["reasoning_content"] = " "
        if settings.moonshot_stream and checkpoint_path is not None:
            routed["progress_path"] = checkpoint_path.with_name(checkpoint_path.stem + "-progress.json")
        for name in ("tools", "tool_choice"):
            if kwargs.get(name) is not None:
                routed[name] = copy.deepcopy(kwargs[name])
        # The critic's prompt already describes its exact JSON shape. Moonshot
        # accepts JSON mode without the SDK-specific Pydantic schema extension.
        if kwargs.get("response_format") is not None:
            routed["response_format"] = {"type": "json_object"}
        if checkpoint_path is not None:
            from .storage import atomic_json

            # Keep the exact pre-request conversation for recovery. It contains
            # private image/reasoning context, never credentials or HTTP headers.
            agent = kwargs.get("_checkpoint_agent", "loop")
            target = checkpoint_path if agent == "loop" else checkpoint_path.with_name(
                f"{checkpoint_path.stem}-{agent}{checkpoint_path.suffix}"
            )
            atomic_json(target, {"model": settings.model, "agent": "builder" if agent == "loop" else agent,
                                 "messages": kwargs.get("messages", [])})
            target.chmod(0o600)
        rate_retries = server_retries = 0
        while True:
            accounting.ensure_budget(settings.max_cost)
            try:
                response = complete(**routed)
                break
            except Exception as exc:
                failure = _failure_details(exc)
                if checkpoint_path is not None:
                    # Private diagnostics explain account-side rejections without
                    # leaking raw provider text into public job/error reports.
                    diagnostic_message = str(exc).replace(api_key, "[redacted]")[:2000]
                    diagnostic = checkpoint_path.with_name(checkpoint_path.stem + "-last-error.json")
                    atomic_json(diagnostic, {**failure, "message": diagnostic_message,
                                             "at": datetime.now(timezone.utc).isoformat()})
                    diagnostic.chmod(0o600)
                if failure["statusCode"] == 429:
                    accounting.record_rate_limited_attempt(failure)
                    wait = failure["retryAfterSeconds"]
                    if wait is None:
                        wait = 30 * (2 ** rate_retries)
                    unlimited_wait = (
                        settings.max_cost is None and settings.timeout is None
                        and settings.request_timeout is None
                        and failure["retryAfterSeconds"] is not None
                        and failure.get("errorType") != "exceeded_current_quota_error"
                    )
                    if (
                        rate_retries == MAX_RATE_LIMIT_RETRIES
                        or (wait > MAX_RATE_LIMIT_WAIT_SECONDS and not unlimited_wait)
                        or (not unlimited_wait and not _retryable_rate_limit(exc, failure))
                    ):
                        raise ProviderRateLimited("Moonshot rate limit prevented the request") from exc
                    rate_retries += 1
                    accounting.rate_limit_retries += 1
                    if on_wait is not None:
                        on_wait(wait)
                    if routed.get("progress_path") is not None:
                        from datetime import timedelta

                        progress_path = Path(routed["progress_path"])
                        atomic_json(progress_path, {
                            "stage": "waiting_rate_limit", "waitSeconds": wait,
                            "resumeAt": (datetime.now(timezone.utc) + timedelta(seconds=wait)).isoformat(),
                        })
                        progress_path.chmod(0o600)
                    remaining = wait
                    while remaining > 0:
                        interval = min(60, remaining)
                        sleep(interval)
                        remaining -= interval
                    continue
                accounting.record_failed_attempt(failure)
                if (
                    settings.max_cost is None
                    and failure["statusCode"] in RETRYABLE_SERVER_STATUSES
                    and server_retries < MAX_SERVER_ERROR_RETRIES
                ):
                    # An explicitly unlimited run may recover from transient
                    # server failures. Their possible charges remain unknown.
                    wait = 30 * (2 ** server_retries)
                    server_retries += 1
                    accounting.server_error_retries += 1
                    sleep(wait)
                    continue
                if failure["category"] == "timeout":
                    raise ProviderRequestTimeout("Moonshot request timed out") from exc
                raise
        # Do not inherit a price for a different billing region from LiteLLM's
        # catalog. Unknown pricing/usage stays unknown, preserving SDK stop guards.
        hidden = getattr(response, "_hidden_params", None)
        if not isinstance(hidden, dict):
            hidden = {}
            response._hidden_params = hidden
        hidden["response_cost"] = pricing.response_cost(response) if pricing else None
        accounting.record(response)
        return response

    return call


def openai_stream_completion(**kwargs: Any) -> Any:
    """Collect a complete OpenAI stream without changing SDK response semantics."""
    import litellm
    from brickwright.driver.completion import _merge_choices, _route

    routed = _route(kwargs)
    chunks = list(litellm.completion(**{
        **routed, "stream": True, "stream_options": {"include_usage": True},
    }))
    # Do not let an empty/truncated stream or guessed local token count become
    # a successful paid response. Transport exceptions propagate before here.
    if not any(
        _token_count(getattr(getattr(chunk, "usage", None), "prompt_tokens", None)) not in {None, 0}
        and _token_count(getattr(getattr(chunk, "usage", None), "completion_tokens", None)) is not None
        for chunk in chunks
    ):
        raise ProviderIncompleteResponse("missing_usage")
    if not any(
        # A metered length response belongs to the SDK's native truncation
        # recovery loop. Its retries must not be mistaken for transport failure.
        getattr(choice, "finish_reason", None) in {"stop", "tool_calls", "function_call", "length"}
        for chunk in chunks for choice in getattr(chunk, "choices", [])
    ):
        filtered = any(getattr(choice, "finish_reason", None) == "content_filter" for chunk in chunks for choice in getattr(chunk, "choices", []))
        raise ProviderIncompleteResponse("content_filter" if filtered else "missing_completion")
    response = litellm.stream_chunk_builder(chunks, messages=kwargs.get("messages"))
    if response is None:
        raise ProviderIncompleteResponse("empty_response")
    # stream_chunk_builder does not always preserve the response cost used by
    # BrickWright's accounting. Retain unknown pricing as unknown, never zero.
    try:
        cost = litellm.completion_cost(completion_response=response)
    except Exception:
        cost = None
    response._hidden_params["response_cost"] = cost if isinstance(cost, (float, int)) and isfinite(cost) and cost >= 0 else None
    if str(routed.get("model", "")).startswith("openai/responses/"):
        response = _merge_choices(response)
    for choice in response.choices:
        if choice.finish_reason == "length":
            # SDK truncation recovery runs only when no tool calls are present.
            # Never execute a partial batch from an output-limited response.
            choice.message.tool_calls = None
            choice.message.function_call = None
    return response


def is_native_openai_reasoning_model(model: str) -> bool:
    """Return True only for OpenAI native reasoning models that accept reasoning_effort."""
    name = model.strip()
    for prefix in ("openai/responses/", "openai/", "maas/"):
        if name.startswith(prefix):
            name = name[len(prefix):]
    return name.startswith(("gpt-6", "gpt-5", "o1", "o3", "o4"))


def _normalize_openai_compatible_model(model: str) -> str:
    cleaned = model.strip()
    if cleaned.startswith("maas/"):
        return "openai/" + cleaned[len("maas/"):]
    if cleaned and "/" not in cleaned:
        return "openai/" + cleaned
    return cleaned


def _is_default_openai_host(api_base: str) -> bool:
    if not api_base:
        return True
    host = (urlsplit(api_base).hostname or "").lower().rstrip(".")
    return host in {"", "api.openai.com"}


def normalize_critique_json_content(text: str) -> str:
    """Extract a valid critique JSON object if a VLM wraps it in markdown fences or prose."""
    stripped = text.strip()
    if not stripped:
        return text

    def _valid_critique_dict(obj: Any) -> bool:
        return (
            isinstance(obj, dict)
            and isinstance(obj.get("differences_description"), str)
            and isinstance(obj.get("done"), bool)
        )

    try:
        parsed = json.loads(stripped)
        if _valid_critique_dict(parsed):
            return stripped
    except ValueError:
        pass

    fenced = re.findall(r"```(?:json)?\s*([\s\S]*?)```", stripped, flags=re.IGNORECASE)
    for block in fenced:
        candidate = block.strip()
        try:
            parsed = json.loads(candidate)
            if _valid_critique_dict(parsed):
                return json.dumps(parsed, ensure_ascii=False)
        except ValueError:
            continue

    decoder = json.JSONDecoder()
    idx = 0
    while idx < len(stripped):
        start = stripped.find("{", idx)
        if start < 0:
            break
        try:
            parsed, end = decoder.raw_decode(stripped, start)
        except ValueError:
            idx = start + 1
            continue
        if _valid_critique_dict(parsed):
            return json.dumps(parsed, ensure_ascii=False)
        idx = max(end, start + 1)
    return text


@dataclass(frozen=True)
class CompatiblePricing:
    """Optional custom token pricing for OpenAI-compatible / Huawei Cloud MaaS models."""

    input_cny_per_million: float
    output_cny_per_million: float
    usd_per_cny: float

    @classmethod
    def from_settings(cls, settings: Settings) -> CompatiblePricing | None:
        inp = settings.compatible_input_cny_per_million
        out = settings.compatible_output_cny_per_million
        rate = settings.compatible_usd_per_cny
        if inp is None or out is None or rate is None:
            return None
        if not (isfinite(inp) and isfinite(out) and isfinite(rate) and inp >= 0 and out >= 0 and 0 < rate <= 1):
            return None
        return cls(inp, out, rate)

    def response_cost(self, response: Any) -> float | None:
        usage = getattr(response, "usage", None)
        prompt = _token_count(getattr(usage, "prompt_tokens", None))
        output = _token_count(getattr(usage, "completion_tokens", None))
        if prompt is None or prompt == 0 or output is None:
            return None
        cny = (prompt * self.input_cny_per_million + output * self.output_cny_per_million) / 1_000_000
        return cny * self.usd_per_cny


@dataclass
class OpenAIAccounting:
    """Standard-model estimates, never a claim about a proxy's actual bill."""

    known_estimated_cost_usd: float = 0
    responses: int = 0
    unknown_responses: int = 0
    unpriced_metered_responses: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    vision_responses: int = 0
    failed_attempts: int = 0
    server_error_retries: int = 0
    last_failure: dict[str, Any] | None = None
    pricing: CompatiblePricing | None = None
    allow_unpriced: bool = False
    max_cost_unlimited: bool = False

    def ensure_budget(self, max_cost_usd: float | None) -> None:
        if self.unknown_responses or (max_cost_usd is not None and self.failed_attempts):
            raise ProviderBudgetExceeded("Cannot continue after an unpriced OpenAI response")
        if max_cost_usd is not None and self.known_estimated_cost_usd >= max_cost_usd:
            raise ProviderBudgetExceeded("OpenAI generation estimate budget has been reached")

    def record(self, response: Any, *, allow_unpriced: bool | None = None) -> None:
        self.responses += 1
        usage = getattr(response, "usage", None)
        prompt = _token_count(getattr(usage, "prompt_tokens", None))
        output = _token_count(getattr(usage, "completion_tokens", None))
        if prompt is not None:
            self.prompt_tokens += prompt
        if output is not None:
            self.completion_tokens += output

        hidden = getattr(response, "_hidden_params", None)
        cost = (hidden or {}).get("response_cost") if isinstance(hidden, dict) else None
        if cost is None and self.pricing is not None:
            computed = self.pricing.response_cost(response)
            if computed is not None:
                if not isinstance(hidden, dict):
                    hidden = {}
                    response._hidden_params = hidden
                hidden["response_cost"] = computed
                cost = computed

        if isinstance(cost, (float, int)) and not isinstance(cost, bool) and isfinite(cost) and cost >= 0:
            self.known_estimated_cost_usd += cost
            return

        can_accept_unpriced = self.max_cost_unlimited or (self.allow_unpriced if allow_unpriced is None else allow_unpriced)
        if can_accept_unpriced and prompt is not None and prompt > 0 and output is not None:
            self.unpriced_metered_responses += 1
            if not isinstance(hidden, dict):
                hidden = {}
                response._hidden_params = hidden
            # Keep BrickWright's internal RunTracker unblocked across multi-turn
            # builder/viewpoint/critique loops while snapshot() reports actualCostUsd=None.
            hidden["response_cost"] = 0.0
            return

        self.unknown_responses += 1

    def snapshot(self) -> dict[str, Any]:
        estimate_complete = (
            self.unknown_responses == 0
            and self.unpriced_metered_responses == 0
            and self.failed_attempts == 0
        )
        basis = (
            "Metered token usage; custom OpenAI-compatible model price unverified"
            if self.unpriced_metered_responses
            else "LiteLLM standard model catalog; provider billing unverified"
        )
        result: dict[str, Any] = {
            "currency": "USD", "usdIsEstimate": True,
            "pricingBasis": basis,
            "actualCostUsd": None,
            "estimatedCostUsd": self.known_estimated_cost_usd if estimate_complete else None,
            "knownEstimatedCostUsd": self.known_estimated_cost_usd,
            "estimateComplete": estimate_complete,
            "responses": self.responses,
            "attempts": self.responses + self.failed_attempts,
            "failedAttempts": self.failed_attempts,
            "unknownCostResponses": self.unknown_responses,
            "unknownCostAttempts": self.unknown_responses + self.failed_attempts,
            "serverErrorRetries": self.server_error_retries,
            "usageCostScope": "successful_responses",
            "lastFailure": self.last_failure,
        }
        if self.unpriced_metered_responses or self.vision_responses:
            result["unpricedMeteredResponses"] = self.unpriced_metered_responses
            result["totalTokens"] = self.prompt_tokens + self.completion_tokens
            result["visionResponses"] = self.vision_responses
        return result


def openai_completion(
    settings: Settings, *, complete: Callable[..., Any], accounting: OpenAIAccounting,
    on_wait: Callable[[float], None] | None = None, sleep: Callable[[float], None] | None = None,
    agent: str = "loop",
) -> Callable[..., Any]:
    """Retry discarded failed requests only for an explicitly unlimited budget."""
    sleep = sleep if sleep is not None else time.sleep

    def call(**kwargs: Any) -> Any:
        # Disable nested client retries: this adapter owns and counts every
        # possible paid attempt, including failures midway through a stream.
        routed = {**kwargs, "num_retries": 0, "max_retries": 0}
        target_model = _normalize_openai_compatible_model(str(routed.get("model") or settings.model))
        if target_model:
            routed["model"] = target_model
        native_reasoning = is_native_openai_reasoning_model(target_model)
        if not native_reasoning:
            if not settings.reasoning_effort or settings.reasoning_effort == "none":
                routed.pop("reasoning_effort", None)
            else:
                routed["reasoning_effort"] = settings.reasoning_effort
                allowed = list(routed.get("allowed_openai_params") or [])
                if "reasoning_effort" not in allowed:
                    allowed.append("reasoning_effort")
                routed["allowed_openai_params"] = allowed
            if routed.get("response_format") is not None and not isinstance(routed["response_format"], dict):
                routed["response_format"] = {"type": "json_object"}

        retries = 0
        stripped_reasoning = False
        stripped_response_format = False
        while True:
            accounting.ensure_budget(settings.max_cost)
            try:
                response = complete(**copy.deepcopy(routed))
            except Exception as exc:
                failure = safe_failure_details(exc)
                if not native_reasoning and failure["statusCode"] == 400:
                    lowered = str(exc).lower()
                    if (
                        "reasoning_effort" in routed
                        and not stripped_reasoning
                        and any(tok in lowered for tok in ("reasoning_effort", "unknown", "extra", "invalid", "unrecognized"))
                    ):
                        routed.pop("reasoning_effort", None)
                        stripped_reasoning = True
                        continue
                    if "response_format" in routed and not stripped_response_format and agent == "critique":
                        routed.pop("response_format", None)
                        stripped_response_format = True
                        continue
                accounting.failed_attempts += 1
                accounting.last_failure = failure
                if settings.max_cost is None and failure["statusCode"] in RETRYABLE_SERVER_STATUSES and retries < MAX_SERVER_ERROR_RETRIES:
                    wait = 30 * (2 ** retries)
                    retries += 1
                    accounting.server_error_retries += 1
                    if on_wait is not None:
                        on_wait(wait)
                    sleep(wait)
                    continue
                raise
            if agent == "critique":
                choices = getattr(response, "choices", None) or []
                if choices:
                    msg = getattr(choices[0], "message", None)
                    content = getattr(msg, "content", None)
                    if isinstance(content, str):
                        msg.content = normalize_critique_json_content(content)
            accounting.record(response)
            return response

    return call


VISION_REFERENCE_PROMPT = (
    "You are an expert LEGO architectural analyst preparing a build specification for a "
    "code-writing LEGO engineer who cannot see images directly. Analyze the attached reference "
    "photograph (and user request) in precise, concrete structural detail:\n"
    "1. Subject identity and overall 3D silhouette.\n"
    "2. Approximate proportions (width : depth : height in LEGO studs/plates) and symmetry axes.\n"
    "3. Vertical layer-by-layer breakdown from ground foundation to roof/top features.\n"
    "4. Distinctive architectural/geometric elements (arches, columns, windows, sloped roofs, eaves, recesses, bases).\n"
    "5. Exact dominant and accent color mapping (using standard LEGO color names).\n"
    "6. Conservative inference for unseen rear/side faces so the model forms one coherent 3D object.\n"
    "Be thorough, concise, and factual."
)

VISION_RENDER_COMPARE_PROMPT = (
    "You are an expert LEGO visual inspector assisting a code-writing LEGO engineer who cannot "
    "see images directly. You are given:\n"
    "1. The target reference image.\n"
    "2. A newly rendered multi-view image of the engineer's current LEGO build.\n"
    "Compare the current LEGO build against the target reference. Report concretely:\n"
    "- Overall silhouette, orientation, and proportions (what matches vs what is too tall/wide/thin).\n"
    "- Missing, misaligned, or inaccurate structural details (roof shape, arches, windows, pillars, base).\n"
    "- Color mismatches.\n"
    "- Specific, actionable next code edits needed, or state clearly if the visual appearance closely matches "
    "and is ready to finalize."
)


class VisionBridge:
    """Translate image_url blocks in builder messages using a dedicated VLM (Route B)."""

    def __init__(
        self,
        *,
        vision_model: str,
        vision_complete: Callable[..., Any],
        accounting: OpenAIAccounting,
        vision_api_base: str = "",
        vision_api_key: str = "",
        cache_path: Path | None = None,
    ):
        self.vision_model = _normalize_openai_compatible_model(vision_model)
        self.vision_complete = vision_complete
        self.accounting = accounting
        self.vision_api_base = vision_api_base
        self.vision_api_key = vision_api_key
        self.cache_path = cache_path
        self._cache: dict[str, str] = self._load_cache()

    def _load_cache(self) -> dict[str, str]:
        if self.cache_path is None or not self.cache_path.is_file():
            return {}
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}
        except (OSError, ValueError):
            pass
        return {}

    def _save_cache(self) -> None:
        if self.cache_path is None:
            return
        from .storage import atomic_json

        atomic_json(self.cache_path, self._cache)
        self.cache_path.chmod(0o600)

    def _describe_image(
        self,
        *,
        image_block: dict[str, Any],
        reference_block: dict[str, Any] | None,
        context_text: str,
        timeout: Any,
    ) -> str:
        is_reference = reference_block is None
        if is_reference:
            user_content: list[dict[str, Any]] = [
                {"type": "text", "text": f"Target subject request:\n{context_text or 'Match the uploaded photograph.'}"},
                image_block,
            ]
            system_prompt = VISION_REFERENCE_PROMPT
            prefix = "[Vision Reference Blueprint]\n"
        else:
            user_content = [
                {"type": "text", "text": "Target reference image:"},
                reference_block,
                {"type": "text", "text": "Current rendered LEGO build views to inspect:"},
                image_block,
            ]
            system_prompt = VISION_RENDER_COMPARE_PROMPT
            prefix = "[Vision Render Inspection]\n"

        call_kwargs: dict[str, Any] = {
            "model": self.vision_model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            "timeout": timeout,
        }
        if self.vision_api_base:
            call_kwargs["api_base"] = self.vision_api_base
        if self.vision_api_key:
            call_kwargs["api_key"] = self.vision_api_key

        response = self.vision_complete(**call_kwargs)
        self.accounting.vision_responses += 1
        choices = getattr(response, "choices", None) or []
        text = ""
        if choices:
            text = (getattr(getattr(choices[0], "message", None), "content", None) or "").strip()
        if not text:
            text = "The reference image was inspected; proceed with balanced proportions matching the prompt."
        return prefix + text

    def translate_builder_messages(self, messages: list[dict[str, Any]], *, timeout: Any) -> list[dict[str, Any]]:
        """Return a deep-copied text-only message list for text/code builder models."""
        copied = copy.deepcopy(messages)
        reference_block: dict[str, Any] | None = None
        reference_digest: str | None = None

        for message in copied:
            content = message.get("content")
            if not isinstance(content, list):
                continue
            text_parts = [
                str(item.get("text", "")).strip()
                for item in content
                if isinstance(item, dict) and item.get("type") == "text" and item.get("text")
            ]
            context_text = "\n".join(text_parts)
            new_content: list[dict[str, Any]] = []
            for item in content:
                if not (isinstance(item, dict) and item.get("type") == "image_url"):
                    new_content.append(item)
                    continue
                url = str((item.get("image_url") or {}).get("url") or "")
                digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
                if reference_block is None:
                    reference_block = copy.deepcopy(item)
                    reference_digest = digest
                    compare_ref = None
                else:
                    compare_ref = None if digest == reference_digest else reference_block
                cached = self._cache.get(digest)
                if cached is None:
                    cached = self._describe_image(
                        image_block=item,
                        reference_block=compare_ref,
                        context_text=context_text,
                        timeout=timeout,
                    )
                    self._cache[digest] = cached
                    self._save_cache()
                new_content.append({"type": "text", "text": cached})
            if new_content and all(isinstance(part, dict) and part.get("type") == "text" for part in new_content):
                message["content"] = "\n\n".join(str(part.get("text", "")) for part in new_content if part.get("text"))
            else:
                message["content"] = new_content
        return copied


def _resolve_openai_endpoints(settings: Settings) -> tuple[str, str, str, str]:
    from .ai_settings import HUAWEICLOUD_MAAS_DEFAULT_BASE, normalize_base_url

    raw_builder_base = (
        os.environ.get("OPENAI_BASE_URL", "").strip()
        or os.environ.get("OPENAI_API_BASE", "").strip()
        or os.environ.get("MAAS_API_BASE", "").strip()
        or (HUAWEICLOUD_MAAS_DEFAULT_BASE if settings.model.startswith("maas/") or os.environ.get("MAAS_API_KEY", "").strip() else "")
    )
    builder_base = ""
    if raw_builder_base:
        try:
            builder_base = normalize_base_url(raw_builder_base)
        except ValueError:
            builder_base = raw_builder_base
    builder_key = (
        os.environ.get("OPENAI_API_KEY", "").strip()
        or os.environ.get("MAAS_API_KEY", "").strip()
    )

    raw_vision_base = settings.vision_api_base or os.environ.get("BRICK_IT_VISION_API_BASE", "").strip() or builder_base
    vision_base = ""
    if raw_vision_base:
        try:
            vision_base = normalize_base_url(raw_vision_base)
        except ValueError:
            vision_base = raw_vision_base
    vision_key = os.environ.get("BRICK_IT_VISION_API_KEY", "").strip()
    if not vision_key and vision_base == builder_base:
        vision_key = builder_key
    return builder_base, builder_key, vision_base, vision_key


@contextmanager
def worker_completion_provider(
    settings: Settings, *, checkpoint_path: Path | None = None,
    on_wait: Callable[[float], None] | None = None,
) -> Iterator[MoonshotAccounting | OpenAIAccounting | None]:
    """Install only inside the dedicated worker process, then restore every seam."""
    if settings.provider not in {"moonshot", "openai"}:
        yield None
        return

    builder_base = builder_key = vision_base = vision_key = ""
    if settings.provider == "openai":
        builder_base, builder_key, vision_base, vision_key = _resolve_openai_endpoints(settings)
        allow_unpriced = settings.max_cost is None or (
            settings.allow_unpriced_compatible
            and (
                not _is_default_openai_host(builder_base)
                or (bool(settings.vision_model) and not _is_default_openai_host(vision_base))
                or not is_native_openai_reasoning_model(settings.model)
            )
        )
        accounting: MoonshotAccounting | OpenAIAccounting = OpenAIAccounting(
            pricing=CompatiblePricing.from_settings(settings),
            allow_unpriced=allow_unpriced,
            max_cost_unlimited=(settings.max_cost is None),
        )
    else:
        accounting = MoonshotAccounting(MoonshotPricing.from_settings(settings))

    provider_complete = (
        moonshot_completion(settings, accounting=accounting, checkpoint_path=checkpoint_path, on_wait=on_wait)
        if settings.provider == "moonshot" else None
    )
    vision_model_full = _normalize_openai_compatible_model(settings.vision_model) if settings.vision_model else ""
    originals: list[tuple[Any, Callable[..., Any]]] = []
    try:
        for name in ("loop", "critique", "viewpoint"):
            module = importlib.import_module(f"brickwright.driver.{name}")
            original = module.litellm_complete
            originals.append((module, original))

            def factory(original=original, agent=name):
                fallback = original()
                base_transport = openai_stream_completion if settings.openai_stream else fallback
                openai_complete = (
                    openai_completion(
                        settings,
                        complete=base_transport,
                        accounting=accounting,
                        on_wait=on_wait,
                        agent=agent,
                    )
                    if settings.provider == "openai" else None
                )
                vision_bridge = (
                    VisionBridge(
                        vision_model=vision_model_full,
                        vision_complete=openai_completion(
                            settings,
                            complete=fallback,
                            accounting=accounting,
                            on_wait=on_wait,
                            agent="vision",
                        ),
                        accounting=accounting,
                        vision_api_base=vision_base,
                        vision_api_key=vision_key,
                        cache_path=(
                            checkpoint_path.with_name("vision-cache.json")
                            if checkpoint_path is not None
                            else None
                        ),
                    )
                    if settings.provider == "openai" and agent == "loop" and vision_model_full
                    else None
                )

                def complete(**kwargs: Any) -> Any:
                    prefix = str(kwargs.get("model", "")).split("/", 1)[0]
                    if provider_complete is not None and prefix in {"moonshot", "moonshotai"}:
                        return provider_complete(_checkpoint_agent=agent, **kwargs)
                    if settings.provider == "openai":
                        import httpx

                        if checkpoint_path is not None and agent == "loop":
                            from .storage import atomic_json

                            # The builder needs full render/image context for
                            # recovery. HTTP keys, headers and other call kwargs
                            # are deliberately excluded from this private file.
                            atomic_json(checkpoint_path, {"model": settings.model, "agent": "builder",
                                                         "messages": kwargs.get("messages", [])})
                            checkpoint_path.chmod(0o600)

                        # None is treated as "use the client default" by both
                        # LiteLLM and OpenAI. A Timeout object survives the GPT-6
                        # Responses bridge and disables every HTTP phase.
                        timeout_value = (
                            httpx.Timeout(None) if settings.request_timeout is None
                            else settings.request_timeout
                        )
                        call_kwargs = dict(kwargs)
                        call_kwargs["timeout"] = timeout_value

                        if agent in {"critique", "viewpoint"} and vision_model_full:
                            call_kwargs["model"] = vision_model_full
                            if vision_base and "api_base" not in call_kwargs:
                                call_kwargs["api_base"] = vision_base
                            if vision_key and "api_key" not in call_kwargs:
                                call_kwargs["api_key"] = vision_key
                        else:
                            if builder_base and "api_base" not in call_kwargs:
                                call_kwargs["api_base"] = builder_base
                            if builder_key and "api_key" not in call_kwargs:
                                call_kwargs["api_key"] = builder_key
                            if vision_bridge is not None and isinstance(call_kwargs.get("messages"), list):
                                call_kwargs["messages"] = vision_bridge.translate_builder_messages(
                                    call_kwargs["messages"],
                                    timeout=timeout_value,
                                )

                        return openai_complete(**call_kwargs)
                    return fallback(**kwargs)

                return complete

            module.litellm_complete = factory
        yield accounting
    finally:
        for module, original in reversed(originals):
            module.litellm_complete = original
