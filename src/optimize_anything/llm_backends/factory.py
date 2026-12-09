from __future__ import annotations

import json
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import Any

from .base import BackendName, BackendSpec, BackendStatus, CompletionBackend, CompletionRequest, CompletionResult, Role
from .coordination import RunCoordinator
from .fallback import FallbackBackend
from .litellm_backend import LiteLLMBackend
from .provenance import completion_event


def resolve_backend_spec(
    *, backend: BackendName, model: str | None, api_base: str | None = None,
    no_api_fallback: bool = False, openai_api_fallback_model: str | None = None,
    anthropic_api_fallback_model: str | None = None, max_concurrency: int = 1,
) -> BackendSpec:
    fallbacks = {'codex': ('openai/', openai_api_fallback_model),
                 'claude': ('anthropic/', anthropic_api_fallback_model)}
    fallback_model = None
    if backend in fallbacks:
        prefix, fallback_model = fallbacks[backend]
        if fallback_model is None and model and model.startswith(prefix):
            fallback_model = model
    return BackendSpec(backend, model, api_base, not no_api_fallback and fallback_model is not None,
                       fallback_model, max_concurrency)


def create_backend(spec: BackendSpec, *, role: Role, coordinator: RunCoordinator | None = None) -> CompletionBackend:
    if coordinator is None:
        coordinator = RunCoordinator.from_environment()
    provider = spec.backend
    primary: CompletionBackend
    if provider == 'api':
        primary = LiteLLMBackend(spec.model, api_base=spec.api_base)
        return primary if coordinator is None else _CoordinatedBackend(primary, None, coordinator)
    if provider == 'codex':
        from .codex_backend import CodexSdkBackend

        primary = CodexSdkBackend(model=spec.model)
    else:
        from .claude_backend import ClaudeCliBackend

        primary = ClaudeCliBackend(model=spec.model)
    if spec.api_fallback:
        return FallbackBackend(primary=primary, fallback=LiteLLMBackend(spec.api_fallback_model, api_base=spec.api_base),
                               source_backend=provider, fallback_model=spec.api_fallback_model, coordinator=coordinator)
    return _CoordinatedBackend(primary, provider, coordinator)


@dataclass
class _CoordinatedBackend:
    backend: CompletionBackend
    provider: str | None
    coordinator: RunCoordinator | None

    @property
    def capabilities(self):
        return self.backend.capabilities

    def preflight(self) -> BackendStatus:
        return self.backend.preflight()

    def complete(self, request: CompletionRequest) -> CompletionResult:
        wait: AbstractContextManager[None] = nullcontext()
        coordinator = self.coordinator
        if coordinator is not None and self.provider is not None:
            wait = coordinator.slot(self.provider, timeout_seconds=request.timeout_seconds)
        with wait:
            response = self.backend.complete(request)
        if coordinator is not None:
            coordinator.record_event(completion_event(response))
        return response


class BackendLanguageModel:
    def __init__(
        self, backend: CompletionBackend, *, model: str | None = None,
        timeout_seconds: float | None = 120.0,
    ) -> None:
        self.backend, self.model, self.timeout_seconds = backend, model, timeout_seconds
        self.attempted_calls = self.failed_calls = 0

    def __call__(self, prompt: str | list[dict[str, Any]]) -> str:
        messages = None
        if isinstance(prompt, str):
            text = prompt
        else:
            messages, text = tuple(prompt), json.dumps(prompt, ensure_ascii=False)
        self.attempted_calls += 1
        try:
            request = CompletionRequest(text, 'proposer', model=self.model,
                                        timeout_seconds=self.timeout_seconds, messages=messages)
            return self.backend.complete(request).text
        except Exception:
            self.failed_calls += 1
            raise
