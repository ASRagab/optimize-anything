from __future__ import annotations

import json
import math
from typing import Any, Callable, Mapping

from .base import (
    AuthSource, AuthenticationError, BackendCapabilities, BackendStatus, BackendUnavailable,
    Cancelled, CompletionRequest, CompletionResult, ConfigurationError, InvalidResponse,
    QuotaExceeded, RateLimitError, Timeout, Usage, _result, _started, thaw_json, validate_capabilities,
)
from .schema import strip_code_fences

_KEYWORDS = set(('type properties required additionalProperties items enum const minimum maximum '
                 'minLength maxLength minItems maxItems description title default examples $schema').split())
_TYPES = dict(object=dict, array=list, string=str, integer=int, number=(int, float),
              boolean=bool, null=type(None))
_SIZE_LIMITS = ('minLength', 'maxLength', 'minItems', 'maxItems')
_RANGE_LIMITS = ('minimum', 'maximum')


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_schema(schema):
    if not _KEYWORDS.issuperset(schema):
        raise ConfigurationError('unsupported JSON Schema keyword')
    kind = schema.get('type')
    if kind is not None and not (isinstance(kind, str) and kind in _TYPES):
        raise ConfigurationError('unsupported JSON Schema type')
    children = schema.get('properties', {})
    if not isinstance(children, Mapping):
        raise ConfigurationError('schema properties must be an object')
    for child in children.values():
        if not isinstance(child, Mapping):
            raise ConfigurationError('schema property must be an object')
        _check_schema(child)
    child = schema.get('items')
    if child is not None:
        if not isinstance(child, Mapping):
            raise ConfigurationError('schema items must be an object')
        _check_schema(child)
    required = schema.get('required', ())
    if not (isinstance(required, (tuple, list)) and all(isinstance(name, str) for name in required)):
        raise ConfigurationError('schema required must be a list of strings')
    if type(schema.get('additionalProperties', True)) is not bool:
        raise ConfigurationError('schema additionalProperties must be a boolean')
    if not isinstance(schema.get('enum', ()), (tuple, list)):
        raise ConfigurationError('schema enum must be an array')
    for name in _RANGE_LIMITS:
        bound = schema.get(name)
        if bound is not None and not (_number(bound) and math.isfinite(bound)):
            raise ConfigurationError('schema numeric bound must be finite')
    for name in _SIZE_LIMITS:
        bound = schema.get(name)
        if bound is not None and not (isinstance(bound, int) and not isinstance(bound, bool) and bound >= 0):
            raise ConfigurationError('schema size bound must be nonnegative')


def _in_range(value, schema, lower, upper):
    return not (value < schema.get(lower, -math.inf) or value > schema.get(upper, math.inf))


def _valid(value, schema):
    kind = schema.get('type')
    if kind is not None and not isinstance(value, _TYPES[kind]):
        return False
    if kind in ('integer', 'number') and isinstance(value, bool):
        return False
    if kind == 'number' and not math.isfinite(value):
        return False
    if 'const' in schema and value != schema['const']:
        return False
    if 'enum' in schema and value not in schema['enum']:
        return False
    if isinstance(value, dict):
        children = schema.get('properties', {})
        if not value.keys() >= set(schema.get('required', ())):
            return False
        additional = schema.get('additionalProperties', True)
        return all(_valid(item, children[key]) if key in children else additional for key, item in value.items())
    if isinstance(value, list):
        if 'items' in schema and not all(_valid(item, schema['items']) for item in value):
            return False
        return _in_range(len(value), schema, 'minItems', 'maxItems')
    if isinstance(value, str):
        return _in_range(len(value), schema, 'minLength', 'maxLength')
    if _number(value):
        return _in_range(value, schema, *_RANGE_LIMITS)
    return True


def validate_structured(text: str, schema: Mapping[str, Any]) -> Any:
    _check_schema(schema)
    cleaned = strip_code_fences(text)
    try:
        value = json.loads(cleaned)
    except (ValueError, TypeError):
        raise InvalidResponse('provider returned malformed JSON') from None
    if not _valid(value, schema):
        raise InvalidResponse('provider response did not satisfy output schema')
    return value


def _api_failure(exc):
    class_name = type(exc).__name__
    lower = class_name.lower()
    for fragments, error, detail in (
        (('cancel',), Cancelled, 'completion cancelled'),
        (('timeout',), Timeout, 'completion timed out'),
        (('authentication', 'permission', 'unauthorized'), AuthenticationError, 'authentication failed'),
        (('quota', 'budget'), QuotaExceeded, 'quota exceeded'),
        (('ratelimit', 'rate_limit'), RateLimitError, 'rate limited'),
        (('badrequest', 'invalidrequest'), ConfigurationError, 'rejected completion request'),
    ):
        if any(fragment in lower for fragment in fragments):
            return error(f'API {detail}')
    return BackendUnavailable(f'API completion unavailable ({class_name})')


def _extract_usage(response):
    fields = getattr(response, 'usage', None)
    if fields is None:
        return None
    names = ('prompt_tokens', 'completion_tokens', 'total_tokens')
    values = (fields.get(name) if isinstance(fields, Mapping) else getattr(fields, name, None) for name in names)
    return Usage(*values)


def model_environment(model: str) -> dict[str, Any]:
    from litellm import validate_environment

    return validate_environment(model)


def _auth_source(model: str | None) -> AuthSource:
    if model and model.startswith('anthropic/'):
        return 'anthropic_api'
    if model and model.startswith(('openai/', 'azure/')):
        return 'openai_api'
    return 'other_api'


def _messages(request):
    if request.messages is not None:
        return thaw_json(request.messages)
    user = dict(role='user', content=request.prompt)
    if request.system_prompt is None:
        return [user]
    return [dict(role='system', content=request.system_prompt), user]


class LiteLLMBackend:
    capabilities = BackendCapabilities(usage_reporting=True)

    def __init__(
        self, model: str | None = None, *, api_base: str | None = None,
        completion: Callable[..., Any] | None = None,
    ) -> None:
        self.model = model
        self.api_base = api_base
        self._completion = completion

    def preflight(self) -> BackendStatus:
        return BackendStatus(True, 'api', 'api', _auth_source(self.model))

    def complete(self, request: CompletionRequest) -> CompletionResult:
        validate_capabilities(request, self.capabilities)
        model = request.model or self.model
        if not model:
            raise ConfigurationError('API model is required')
        schema = request.output_schema
        if schema is not None:
            _check_schema(schema)
        options = dict(model=model, messages=_messages(request))
        if request.role == 'proposer':
            options.update(num_retries=3, drop_params=True)
        if request.json_mode or schema is not None:
            options['response_format'] = dict(type='json_object')
        sampling = request.sampling
        controls = dict(timeout=request.timeout_seconds, base_url=self.api_base or None,
                        temperature=getattr(sampling, 'temperature', None),
                        top_p=getattr(sampling, 'top_p', None),
                        max_tokens=getattr(sampling, 'max_output_tokens', None))
        options.update((key, value) for key, value in controls.items() if value is not None)
        completion = self._completion
        if completion is None:
            from litellm import completion as litellm_completion

            completion = litellm_completion

        timing = _started()
        try:
            response = completion(**options)
        except Exception as exc:
            raise _api_failure(exc) from None
        try:
            text = response.choices[0].message.content
        except (AttributeError, IndexError, KeyError, TypeError):
            raise InvalidResponse('API response did not include completion content') from None
        if not isinstance(text, str) or not text:
            raise InvalidResponse('API response content was empty or non-text')
        structured = validate_structured(text, schema) if schema is not None else None
        return _result(request, 'api', model, text, timing=timing, auth_source=_auth_source(model),
                       actual_model=getattr(response, 'model', None) or model, structured=structured,
                       usage=_extract_usage(response))
