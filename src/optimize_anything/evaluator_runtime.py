from __future__ import annotations

import json
import math
import re
import sys
from collections.abc import Callable, Mapping
from typing import Any, TextIO

from .llm_backends.base import Role
from .llm_backends.schema import score_output_schema, strip_code_fences

RUNTIME_CONTRACT_VERSION = 1
_PREFLIGHT = "__optimize_anything_preflight__"


def _resolve_backend(config: Mapping[str, Any], *, role: Role) -> Any:
    from .llm_backends.base import BackendSpec
    from .llm_backends.factory import create_backend

    return create_backend(BackendSpec(
        backend=config.get("backend", "api"), model=config.get("model"), api_base=config.get("api_base"),
        api_fallback=config.get("api_fallback", False), api_fallback_model=config.get("api_fallback_model"),
        max_concurrency=config.get("max_concurrency", 1),
    ), role=role)


def _failure(error, reasoning):
    return {"score": 0.0, "error": error, "reasoning": reasoning}


def _input_error(line, config):
    version = config.get("min_runtime_contract_version")
    if not isinstance(version, int) or isinstance(version, bool) or not 1 <= version <= RUNTIME_CONTRACT_VERSION:
        return None, _failure("incompatible_runtime", "Generated evaluator runtime contract is incompatible; upgrade optimize-anything.")
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return None, _failure("invalid_input", "Input must be valid JSON.")
    if not isinstance(payload, dict):
        return None, _failure("invalid_input", "Input must be a JSON object.")
    return payload, None


def _preflight_result(candidate, config):
    if candidate == _PREFLIGHT:
        return {"score": 1.0, "reasoning": "Evaluator runtime is ready."}
    if config.get("evaluator_type") == "composite":
        failures = []
        if not candidate.strip():
            failures.append("candidate must not be empty")
        if len(candidate) > 12000:
            failures.append("candidate exceeds max_len=12000")
        if re.search(r"TODO|TBD|\[FILL\]", candidate):
            failures.append("candidate contains placeholder tokens")
        if failures:
            return {"score": 0.0, "reasoning": "Hard constraints failed", "hard_constraint_failures": failures,
                    "hard_constraints_satisfied": False}
    if config.get("backend", "api") == "api":
        from .llm_backends.litellm_backend import model_environment

        model = config.get("model")
        environment = model_environment(str(model or ""))
        if not environment.get("keys_in_environment"):
            required = " or ".join(environment.get("missing_keys", [])) or "the provider's required credentials"
            return {"score": 0.0,
                    "reasoning": f"Missing API key or model authentication for {model}. Set {required}.",
                    "error": "missing_api_key"}
    return None


def _request(candidate, example, config):
    from .llm_backends.base import CompletionRequest

    dims = config.get("quality_dimensions", ())
    constraints = config.get("hard_constraints", ())
    sections = [
        f"## Objective\n{config['objective']}", f"## Template Family\n{config['template_family']}",
        f"## Rubric Summary\n{config['rubric_summary']}",
        "## Quality Dimensions\n" + "\n".join(f"- {name} (weight={weight})" for name, weight in dims),
        "## Hard Constraints\n" + ("\n".join(f"- {item}" for item in constraints) or "(none)"),
        "## Example Context (optional)\n" + ("(none)" if example is None else json.dumps(example, ensure_ascii=False, indent=2)),
        f"## Artifact to Evaluate\n```\n{candidate}\n```",
    ]
    prompt = "Assess the artifact against the objective and rubric.\n" + "\n\n".join(sections)
    prompt += ('\n\nReturn only a JSON object with "reasoning", a numeric "score" in [0,1], '
               'a score for each named dimension, and "hard_constraints_satisfied" when there are constraints.')
    return CompletionRequest(
        prompt=prompt, role="judge", model=config.get("model"), timeout_seconds=60.0,
        output_schema=score_output_schema([str(name) for name, _ in dims], include_hard_constraints=bool(constraints)),
        prompt_contract_version="generated-evaluator-v1", schema_contract_version="generated-evaluator-v1",
    )


def _bounded_score(value):
    if isinstance(value, bool):
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(1.0, number)) if math.isfinite(number) else 0.0


_RESERVED = {"score", "reasoning", "dimension_scores", "error", "hard_constraints_satisfied", "hard_constraint_failures"}


def _result(completion, config):
    from .llm_backends.provenance import completion_event

    parsed = completion.structured
    if parsed is None:
        parsed = json.loads(strip_code_fences(completion.text))
    if isinstance(parsed, Mapping):
        dimensions = {name: _bounded_score(parsed.get(name)) for name, _ in config.get("quality_dimensions", ())}
        result = {"score": _bounded_score(parsed.get("score")),
                  "reasoning": str(parsed.get("reasoning", "No reasoning provided.")),
                  "dimension_scores": dimensions,
                  **{name: score for name, score in dimensions.items() if name not in _RESERVED}}
        if config.get("hard_constraints") and parsed.get("hard_constraints_satisfied") is False:
            result.update(score=0.0, hard_constraints_satisfied=False)
        elif config.get("evaluator_type") == "composite":
            result["hard_constraints_satisfied"] = True
    else:
        result = _failure("invalid_response", "Judge returned non-object JSON.")
    try:
        result["llm_provenance"] = completion_event(completion)
    except (AttributeError, TypeError):
        pass
    return result


def run_generated_evaluator(
    config: Mapping[str, Any], *, backend_resolver: Callable[..., Any] | None = None,
    input_stream: TextIO | None = None, output_stream: TextIO | None = None,
) -> int:
    source = sys.stdin if input_stream is None else input_stream
    destination = sys.stdout if output_stream is None else output_stream
    resolve = backend_resolver or _resolve_backend
    backend = None
    for line in source:
        if not line.strip():
            continue
        payload, result = _input_error(line, config)
        if result is None:
            candidate = str(payload.get("candidate", ""))
            result = _preflight_result(candidate, config)
        if result is None:
            try:
                if backend is None:
                    backend = resolve(config, role="judge")
                example = payload.get("example") if config.get("dataset") else None
                result = _result(backend.complete(_request(candidate, example, config)), config)
            except ImportError:
                result = _failure("runtime_backend_unavailable", "Install a compatible optimize-anything runtime and backend extra.")
            except Exception as error:
                result = _failure("evaluator_failed", f"Evaluator failed: {type(error).__name__}.")
        destination.write(json.dumps(result, ensure_ascii=False) + "\n")
    return 0
