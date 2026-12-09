from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any, Literal, Mapping, Protocol, get_args
from uuid import uuid4

Role = Literal['proposer', 'judge', 'analysis', 'score', 'validation']
BackendName = Literal['api', 'codex', 'claude']
AuthClass = Literal['api', 'subscription']
AuthSource = Literal['chatgpt', 'claude_subscription', 'openai_api', 'anthropic_api', 'other_api']
JsonValue = Any


class BackendError(Exception):
    category = 'backend_error'


class BackendUnavailable(BackendError):
    category = 'backend_unavailable'


class AuthenticationError(BackendError):
    category = 'authentication'


class RateLimitError(BackendError):
    category = 'rate_limit'


class QuotaExceeded(BackendError):
    category = 'quota_exceeded'


class Timeout(BackendError):
    category = 'timeout'


class Cancelled(BackendError):
    category = 'cancelled'


class InvalidResponse(BackendError):
    category = 'invalid_response'


class ConfigurationError(BackendError):
    category = 'configuration'


def _immutable(value):
    if isinstance(value, (tuple, list)):
        return tuple(map(_immutable, value))
    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _immutable(child) for key, child in value.items()})
    return value


def thaw_json(value: Any) -> Any:
    if isinstance(value, tuple):
        return list(map(thaw_json, value))
    if isinstance(value, Mapping):
        return {key: thaw_json(child) for key, child in value.items()}
    return value


def _validate_model(model):
    if model is not None and not (isinstance(model, str) and model.strip()):
        raise ConfigurationError('model must be a non-empty string')


@dataclass(frozen=True)
class SamplingOptions:
    temperature: float | None = None
    top_p: float | None = None
    max_output_tokens: int | None = None

    def __post_init__(self) -> None:
        temp, top, tokens = self.temperature, self.top_p, self.max_output_tokens
        if temp is not None and not (math.isfinite(temp) and temp >= 0):
            raise ConfigurationError('temperature must be finite and nonnegative')
        if top is not None and not (math.isfinite(top) and 0 < top <= 1):
            raise ConfigurationError('top_p must be between zero and one')
        if tokens is not None and not (isinstance(tokens, int) and tokens > 0):
            raise ConfigurationError('max_output_tokens must be positive')


@dataclass(frozen=True)
class CompletionRequest:
    prompt: str
    role: Role
    model: str | None = None
    output_schema: Mapping[str, object] | None = None
    json_mode: bool = False
    timeout_seconds: float | None = None
    sampling: SamplingOptions | None = None
    system_prompt: str | None = None
    messages: tuple[Mapping[str, Any], ...] | None = None
    prompt_contract_version: str = '1'
    schema_contract_version: str = '1'

    def __post_init__(self) -> None:
        if not (isinstance(self.prompt, str) and self.prompt):
            raise ConfigurationError('prompt must be a non-empty string')
        if self.role not in get_args(Role):
            raise ConfigurationError('unsupported completion role')
        _validate_model(self.model)
        timeout = self.timeout_seconds
        if timeout is not None and not (math.isfinite(timeout) and timeout > 0):
            raise ConfigurationError('timeout must be finite and positive')
        schema = self.output_schema
        if schema is not None:
            if not isinstance(schema, Mapping):
                raise ConfigurationError('output schema must be a mapping')
            object.__setattr__(self, 'output_schema', _immutable(schema))
        if type(self.json_mode) is not bool:
            raise ConfigurationError('json_mode must be a boolean')
        if self.sampling is not None and not isinstance(self.sampling, SamplingOptions):
            raise ConfigurationError('sampling must be SamplingOptions')
        messages = self.messages
        if messages is None:
            return
        if not (isinstance(messages, (tuple, list)) and messages):
            raise ConfigurationError('messages must be a non-empty sequence')
        if not all(isinstance(item, Mapping) for item in messages):
            raise ConfigurationError('each message must be a mapping')
        object.__setattr__(self, 'messages', _immutable(messages))


@dataclass(frozen=True)
class Usage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cost: float | None = None


@dataclass(frozen=True)
class FallbackRecord:
    source_backend: str
    reason: str
    switched_at: str


@dataclass(frozen=True)
class CompletionResult:
    text: str
    structured: JsonValue | None
    requested_backend: str
    actual_backend: str
    requested_model: str | None
    actual_model: str | None
    auth_class: AuthClass
    auth_source: AuthSource
    usage: Usage | None = None
    fallback: FallbackRecord | None = None
    role: Role | None = None
    started_at: str | None = None
    duration_seconds: float | None = None
    retry_count: int = 0
    prompt_contract_version: str = '1'
    schema_contract_version: str = '1'
    call_id: str = field(default_factory=lambda: uuid4().hex)

    def __post_init__(self) -> None:
        object.__setattr__(self, 'structured', _immutable(self.structured))


@dataclass(frozen=True)
class BackendSpec:
    backend: BackendName = 'api'
    model: str | None = None
    api_base: str | None = None
    api_fallback: bool = False
    api_fallback_model: str | None = None
    max_concurrency: int = 1

    def __post_init__(self) -> None:
        if self.backend not in get_args(BackendName):
            raise ConfigurationError('unsupported backend')
        _validate_model(self.model)
        if self.max_concurrency < 1:
            raise ConfigurationError('max_concurrency must be positive')


@dataclass(frozen=True)
class BackendCapabilities:
    structured_output: bool = True
    model_override: bool = True
    sampling: bool = True
    cancellation: bool = False
    usage_reporting: bool = False


@dataclass(frozen=True)
class BackendStatus:
    ready: bool
    backend: str
    auth_class: AuthClass
    auth_source: AuthSource | None = None
    detail: str | None = None


class CompletionBackend(Protocol):
    @property
    def capabilities(self) -> BackendCapabilities: ...

    def preflight(self) -> BackendStatus: ...

    def complete(self, request: CompletionRequest) -> CompletionResult: ...


def validate_capabilities(request: CompletionRequest, capabilities: BackendCapabilities) -> None:
    for attribute, feature, description in (
        ('output_schema', 'structured_output', 'structured output'),
        ('model', 'model_override', 'model override'),
        ('sampling', 'sampling', 'sampling controls'),
    ):
        if getattr(request, attribute) is not None and not getattr(capabilities, feature):
            raise ConfigurationError(f'backend does not support {description}')


def _started():
    return datetime.now(timezone.utc).isoformat(), time.monotonic()


def _result(request, backend, model, text, *, timing, auth_source, actual_model, structured, usage):
    timestamp, start = timing
    return CompletionResult(
        text, structured, backend, backend, model, actual_model,
        'api' if backend == 'api' else 'subscription', auth_source,
        usage=usage, started_at=timestamp, duration_seconds=time.monotonic() - start,
        role=request.role, prompt_contract_version=request.prompt_contract_version,
        schema_contract_version=request.schema_contract_version,
    )
