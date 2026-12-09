from __future__ import annotations

import json
from collections import Counter
from hashlib import sha256
from typing import Any, Iterable, Mapping

from .base import CompletionRequest, CompletionResult

_ATTRIBUTION = ('role', 'requested_backend', 'actual_backend', 'requested_model', 'actual_model',
                'auth_class', 'auth_source', 'started_at', 'duration_seconds', 'retry_count',
                'prompt_contract_version', 'schema_contract_version')
_COUNTS = ('actual_backend', 'actual_model', 'auth_class', 'role')
_TOKENS = ('input_tokens', 'output_tokens', 'total_tokens')
EVENT_KEYS = (*_ATTRIBUTION, *_TOKENS, 'call_id', 'fallback_source', 'fallback_reason')


def completion_event(result: CompletionResult, *, call_id: str | None = None) -> dict[str, Any]:
    fields = {name: getattr(result, name) for name in _ATTRIBUTION}
    fields['call_id'] = call_id or result.call_id
    if result.usage is not None:
        fields.update((name, getattr(result.usage, name)) for name in _TOKENS)
    if result.fallback is not None:
        fields.update(fallback_source=result.fallback.source_backend, fallback_reason=result.fallback.reason)
    return dict((name, value) for name, value in fields.items() if value is not None)


def aggregate_provenance(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    counts: dict[str, Counter[str]] = {field: Counter() for field in _COUNTS}
    tokens = dict.fromkeys(_TOKENS, 0)
    causes: Counter[str] = Counter()
    routes = set()
    size = 0
    for event in events:
        size += 1
        routes.add(event.get('actual_backend'))
        for field in counts:
            counts[field][str(event.get(field, 'unknown'))] += 1
        for field in tokens:
            value = event.get(field)
            if isinstance(value, int):
                tokens[field] += value
        if 'fallback_reason' in event:
            causes[str(event['fallback_reason'])] += 1
    return dict(call_count=size, counts={k: dict(v) for k, v in counts.items()}, usage=tokens,
                fallback_causes=dict(causes), mixed_backend=len(routes) > 1)


def cache_fingerprint(request: CompletionRequest, result: CompletionResult, *, input_identity: str) -> str:
    key = {name: getattr(request, name) for name in ('role', 'prompt_contract_version', 'schema_contract_version')}
    key.update(input_identity=input_identity, actual_backend=result.actual_backend,
               auth_class=result.auth_class, actual_model=result.actual_model or 'provider-default')
    return sha256(json.dumps(key, separators=(',', ':'), sort_keys=True).encode('utf-8')).hexdigest()
