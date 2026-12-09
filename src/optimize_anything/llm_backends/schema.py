from __future__ import annotations

import json
import re

from .base import BackendCapabilities, ConfigurationError, InvalidResponse, thaw_json

SUBSCRIPTION_CAPABILITIES = BackendCapabilities(sampling=False, cancellation=True, usage_reporting=True)
MAX_OUTPUT_BYTES = 1 << 20
MAX_PROMPT_BYTES = 9_000_000


def score_output_schema(dimension_names: list[str], *, include_hard_constraints: bool) -> dict[str, object]:
    properties = dict(score={'type': 'number'}, reasoning={'type': 'string'})
    properties.update((name, {'type': 'number'}) for name in dimension_names)
    required = list(properties)
    if include_hard_constraints:
        key = 'hard_constraints_satisfied'
        properties[key] = {'type': 'boolean'}
        required.append(key)
    return dict(type='object', properties=properties, required=required, additionalProperties=False)


def reject_external_refs(value: object) -> None:
    if isinstance(value, list):
        for child in value:
            reject_external_refs(child)
    elif isinstance(value, dict):
        for key, child in value.items():
            if key == '$id' or (key in {'$ref', '$dynamicRef', '$recursiveRef'}
                                and not (isinstance(child, str) and child.startswith('#/'))):
                raise ConfigurationError('output schema may only use local references')
            reject_external_refs(child)


def strip_code_fences(text: str) -> str:
    text = text.strip()
    if not text.startswith('```'):
        return text
    _, _, text = text.partition('\n')
    if text.rstrip().endswith('```'):
        return text.rstrip()[:-3].rstrip()
    return text


def subscription_schema(value):
    if value is None:
        return None
    from jsonschema import Draft202012Validator, SchemaError

    schema = thaw_json(value)
    reject_external_refs(schema)
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        raise ConfigurationError('invalid output schema') from None
    return schema


def subscription_output(provider, text, schema):
    from jsonschema import Draft202012Validator, SchemaError, ValidationError

    try:
        data = json.loads(text)
        Draft202012Validator(schema).validate(data)
    except (ValueError, ValidationError, SchemaError):
        raise InvalidResponse(f'{provider} output did not match the requested schema') from None
    return data


def subscription_model(provider, model):
    if model is not None and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}', model) is None:
        raise ConfigurationError(f'invalid {provider} model name')
    return model


def subscription_prompt(request):
    if request.system_prompt:
        return 'System instruction:\n{}\n\nTask:\n{}'.format(request.system_prompt, request.prompt)
    return request.prompt
