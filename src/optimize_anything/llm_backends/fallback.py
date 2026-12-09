from __future__ import annotations

import os
import sys
import time
from dataclasses import replace
from datetime import datetime, timezone
from threading import Lock
from typing import Callable

from .base import (
    AuthenticationError, BackendCapabilities, BackendStatus, BackendUnavailable, CompletionBackend,
    CompletionRequest, CompletionResult, ConfigurationError, FallbackRecord, QuotaExceeded,
    RateLimitError, Timeout,
)
from .coordination import RunCoordinator
from .provenance import completion_event

_ELIGIBLE = (BackendUnavailable, AuthenticationError, RateLimitError, QuotaExceeded)
_VENDORS = {'claude': 'anthropic', 'codex': 'openai'}


def _same_vendor(source, model):
    return source in _VENDORS and bool(model and model.startswith(f'{_VENDORS[source]}/'))


def fallback_ready(source_backend: str, model: str | None) -> bool:
    return _same_vendor(source_backend, model) and bool(os.getenv(f'{_VENDORS[source_backend].upper()}_API_KEY'))


_environment_ready = fallback_ready


class FallbackBackend:
    def __init__(
        self, *, primary: CompletionBackend, fallback: CompletionBackend, source_backend: str,
        fallback_model: str | None, fallback_ready: Callable[[], bool] | None = None,
        coordinator: RunCoordinator | None = None,
    ) -> None:
        if source_backend not in _VENDORS:
            raise ConfigurationError('fallback source must be a subscription backend')
        self.primary, self.fallback = primary, fallback
        self.source_backend, self.fallback_model = source_backend, fallback_model
        self.coordinator = coordinator
        self.capabilities = getattr(primary, 'capabilities', BackendCapabilities())
        self._ready = fallback_ready or (lambda: _environment_ready(source_backend, fallback_model))
        self._preflight_failure: str | None = None
        self._circuits: dict[str, str] = {}
        self._lock = Lock()

    def _available(self):
        return _same_vendor(self.source_backend, self.fallback_model) and self._ready()

    def _reason(self, role):
        if self.coordinator is not None:
            return self.coordinator.circuit_reason(self.source_backend, role)
        with self._lock:
            return self._circuits.get(role)

    def _switch(self, role, reason):
        if self.coordinator is not None:
            opened = self.coordinator.open_circuit(self.source_backend, role, reason)
        else:
            with self._lock:
                opened = role not in self._circuits
                self._circuits.setdefault(role, reason)
        if opened:
            print(f'Warning: {role} switched from {self.source_backend} to API model '
                  f'{self.fallback_model} after {reason}; API billing may apply.', file=sys.stderr)
        return reason

    def preflight(self) -> BackendStatus:
        try:
            return self.primary.preflight()
        except _ELIGIBLE as failure:
            if not self._available():
                raise
            self._preflight_failure = failure.category
            return BackendStatus(True, self.source_backend, 'subscription',
                                 detail=f'API fallback available after {failure.category}')

    def _try_primary(self, request):
        try:
            result = self.primary.complete(request)
        except _ELIGIBLE as failure:
            if not self._available():
                raise
            return self._switch(request.role, failure.category), None
        if result.actual_backend != self.source_backend:
            raise ConfigurationError('subscription adapter reported another backend')
        return None, result

    def _choose(self, request):
        reason = self._reason(request.role)
        if reason is not None:
            return reason, None
        if self._preflight_failure is not None:
            return self._switch(request.role, self._preflight_failure), None
        if self.coordinator is None:
            return self._try_primary(request)
        start = time.monotonic()
        timeout = request.timeout_seconds
        with self.coordinator.slot(self.source_backend, timeout_seconds=timeout):
            reason = self._reason(request.role)
            if reason is not None:
                return reason, None
            if timeout is not None:
                remaining = timeout - (time.monotonic() - start)
                if remaining <= 0:
                    raise Timeout('subscription completion timed out waiting for a provider slot')
                request = replace(request, timeout_seconds=remaining)
            return self._try_primary(request)

    def complete(self, request: CompletionRequest) -> CompletionResult:
        reason, result = self._choose(request)
        routing: dict[str, object] = {}
        if reason is not None:
            if not self._available():
                raise BackendUnavailable('API fallback is not ready')
            result = self.fallback.complete(replace(request, model=self.fallback_model))
            if result.actual_backend != 'api':
                raise ConfigurationError('fallback adapter did not use API')
            record = FallbackRecord(self.source_backend, reason, datetime.now(timezone.utc).isoformat())
            routing.update(requested_backend=self.source_backend, requested_model=request.model, fallback=record)
        resolved = replace(result, **routing, role=request.role,
                           prompt_contract_version=request.prompt_contract_version,
                           schema_contract_version=request.schema_contract_version)
        if self.coordinator is not None:
            self.coordinator.record_event(completion_event(resolved))
        return resolved
