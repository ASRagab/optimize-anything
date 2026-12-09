from __future__ import annotations

import json
import math
from typing import Any, Callable

from .llm_backends.base import CompletionBackend, CompletionRequest, InvalidResponse, Role, SamplingOptions
from .llm_backends.litellm_backend import LiteLLMBackend
from .llm_backends.provenance import completion_event
from .llm_backends.schema import score_output_schema, strip_code_fences

_JUDGE_SYSTEM_PROMPT = "Evaluate the artifact objectively. Respond with one JSON object and no surrounding text."
_ANALYSIS_SYSTEM_PROMPT = "Identify measurable ways to improve the artifact. Respond with one JSON object."


class _Judge:
    def __init__(self, objective, model, backend, api_base, timeout, temperature):
        if not isinstance(objective, str) or not objective.strip():
            raise ValueError("objective must be a non-empty string")
        self.structured = backend is not None
        if backend is None:
            if not isinstance(model, str) or not model.strip():
                raise ValueError("model must be a non-empty string")
            backend = LiteLLMBackend(model=model, api_base=api_base)
        self.backend = backend
        self.model = model
        self.timeout = timeout
        self.temperature = temperature

    def complete(self, prompt, role, schema, system_prompt=_JUDGE_SYSTEM_PROMPT):
        sampling = None if self.temperature is None else SamplingOptions(temperature=self.temperature)
        return self.backend.complete(CompletionRequest(
            prompt=prompt, system_prompt=system_prompt, model=self.model, role=role,
            timeout_seconds=self.timeout, sampling=sampling,
            output_schema=schema if self.structured else None, json_mode=not self.structured,
        ))


def _score_prompt(candidate, objective, dims, constraints, task_model=None, example=None):
    sections = [f"## Objective\n{objective}", f"## Task Model Context\n{task_model or '(not provided)'}"]
    instructions = ['Return a JSON object with "score" in [0.0, 1.0] and a brief "reasoning" string.']
    if dims:
        dimensions = "\n".join(f"- {dim['name']} (weight={dim['weight']:.4f})" for dim in dims)
        sections.append(f"## Quality Dimensions (higher is better, weights shown)\n{dimensions}")
        instructions.append("Include each dimension by its exact name with a score in [0.0, 1.0], and aggregate using the given weights.")
        items = "\n".join(f"- {value}" for value in constraints) or "(none)"
        sections.append(f"## Hard Constraints (all must be satisfied; if any is violated, score must be 0.0)\n{items}")
        instructions.append('Set "hard_constraints_satisfied" to true only when every constraint passes. Any violation sets "score" to 0.0.')
        instructions.append('\nExample:\n{"score": 0.65, "reasoning": "Accurate but wordy.", "accuracy": 0.8, "brevity": 0.5, "hard_constraints_satisfied": true}')
    else:
        instructions.append('\nExample:\n{"score": 0.65, "reasoning": "Accurate but wordy."}')
    context = "(none)" if example is None else json.dumps(example, ensure_ascii=False, indent=2)
    sections.extend((f"## Example Context (optional)\n{context}", f"## Artifact to Evaluate\n```\n{candidate}\n```",
                     "## Required JSON Output\n" + "\n".join(instructions)))
    return "\n\n".join(sections) + "\n"


def _numeric(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _bounded(number):
    return max(0.0, min(1.0, number))


def _judge_score(text, dims, constraints):
    if not text:
        return 0.0, {"error": "LLM returned empty response"}
    raw = {"raw_response": text[:500]}
    try:
        response = json.loads(strip_code_fences(text))
    except json.JSONDecodeError as error:
        return 0.0, {"error": f"LLM returned malformed JSON: {error.msg}", **raw}
    if not isinstance(response, dict):
        return 0.0, {"error": "LLM returned non-object JSON", **raw}

    info = {name: value for name, value in response.items() if name != "score"}
    if constraints and not response.get("hard_constraints_satisfied", True):
        return 0.0, {**info, "hard_constraint_violation": True}
    if dims:
        weight = sum(dim["weight"] for dim in dims)
        if weight <= 0:
            return 0.0, info
        score = sum(_bounded(_numeric(response.get(dim["name"])) or 0.0) * dim["weight"] for dim in dims) / weight
    else:
        score = _numeric(response.get("score"))
        if score is None:
            return 0.0, {"error": "LLM 'score' field is not numeric", **raw, **info}
    if not math.isfinite(score):
        return 0.0, {"error": "LLM score is not finite", **info}
    return _bounded(score), info


def llm_judge_evaluator(
    objective: str, *, model: str | None = None,
    quality_dimensions: list[dict[str, Any]] | None = None, hard_constraints: list[str] | None = None,
    timeout: float = 60.0, temperature: float | None = None, api_base: str | None = None,
    task_model: str | None = None, backend: CompletionBackend | None = None, role: Role = "judge",
) -> Callable[[str, Any | None], tuple[float, dict[str, Any]]]:
    judge = _Judge(objective, model, backend, api_base, timeout, temperature)
    dims, constraints = quality_dimensions or [], hard_constraints or []

    def evaluate(candidate: str, example: Any | None = None) -> tuple[float, dict[str, Any]]:
        prompt = _score_prompt(candidate, objective, dims, constraints, task_model, example)
        names = [dim["name"] for dim in dims if isinstance(dim.get("name"), str) and dim["name"]]
        try:
            schema = score_output_schema(names, include_hard_constraints=bool(dims or constraints)) if judge.structured else None
            result = judge.complete(prompt, role, schema)
            raw = result.text
        except Exception as error:
            info: dict[str, Any] = dict.fromkeys(names, 0.0)
            info.update(error=f"LLM call failed: {type(error).__name__}: {error}",
                        reasoning="LLM judge call failed; returned fallback score 0.0.")
            if isinstance(error, InvalidResponse):
                info["raw_response"] = ""
            return 0.0, info
        score, info = _judge_score(raw, dims, constraints)
        info["llm_provenance"] = completion_event(result)
        return score, info

    return evaluate


_DIMENSION_FIELDS = {
    "name": {"type": "string", "minLength": 1}, "weight": {"type": "number"},
    "score": {"type": "number"}, "description": {"type": "string"},
}
_DIMENSIONS_SCHEMA = {
    "type": "object", "required": ["dimensions"], "additionalProperties": False,
    "properties": {"dimensions": {"type": "array", "minItems": 1, "items": {
        "type": "object", "required": list(_DIMENSION_FIELDS), "additionalProperties": False,
        "properties": _DIMENSION_FIELDS,
    }}},
}


def _discover_dimensions(text):
    if not text:
        raise RuntimeError("Dimension discovery returned empty response")
    try:
        parsed = json.loads(strip_code_fences(text))
    except json.JSONDecodeError as error:
        raise RuntimeError(f"Dimension discovery returned malformed JSON: {error.msg}") from error
    if not isinstance(parsed, dict):
        raise RuntimeError("Dimension discovery returned non-object JSON")
    dimensions = parsed.get("dimensions")
    if not isinstance(dimensions, list) or not dimensions:
        raise RuntimeError("Dimension discovery did not return a 'dimensions' array")
    valid = []
    for value in dimensions:
        name = value.get("name") if isinstance(value, dict) else None
        if isinstance(name, str) and name.strip():
            valid.append({
                "name": name.strip(), "weight": _bounded(_numeric(value.get("weight")) or 0.0),
                "score": _bounded(_numeric(value.get("score")) or 0.0),
                "description": str(value.get("description", "")),
            })
    if not valid:
        raise RuntimeError("No valid dimensions found in LLM response")
    return valid


def analyze_for_dimensions(
    artifact: str, objective: str, model: str | None = None, *, api_base: str | None = None,
    timeout: float = 60.0, temperature: float | None = None, backend: CompletionBackend | None = None,
) -> dict[str, Any]:
    judge = _Judge(objective, model, backend, api_base, timeout, temperature)
    try:
        score_schema = score_output_schema([], include_hard_constraints=False) if judge.structured else None
        initial = judge.complete(_score_prompt(artifact, objective, [], []), "analysis", score_schema)
        text = initial.text
    except Exception as error:
        raise RuntimeError(f"Scoring LLM call failed: {type(error).__name__}: {error}") from error
    score, info = _judge_score(text, [], [])
    if "error" in info:
        raise RuntimeError(f"Scoring failed: {info['error']}")

    prompt = (
        f'## Context\nCurrent score: {score:.2f} out of 1.0. Objective: "{objective}"\n\n'
        f"## Artifact\n```\n{artifact}\n```\n\n"
        "## Task\nIdentify 4-6 specific, measurable aspects where the artifact could improve. "
        "Avoid broad measures of overall quality. "
        'Each object needs a snake_case "name", relative "weight", current "score", and one-sentence "description". '
        "Keep weight and score in [0.0, 1.0], and make the weights sum to approximately 1.0.\n\n"
        '## Required JSON Output\nReturn a JSON object with:\n- "dimensions": array of dimension objects as described above\n\n'
        'Example:\n{"dimensions": [{"name": "setup_time", "weight": 0.25, "score": 0.7, '
        '"description": "Time required to complete setup."}]}\n'
    )
    try:
        discovery = judge.complete(prompt, "analysis", _DIMENSIONS_SCHEMA, _ANALYSIS_SYSTEM_PROMPT)
        text = discovery.text
    except Exception as error:
        raise RuntimeError(f"Dimension discovery LLM call failed: {type(error).__name__}: {error}") from error
    dimensions = _discover_dimensions(text)
    intake = json.dumps({"quality_dimensions": [{key: dim[key] for key in ("name", "weight")} for dim in dimensions]})
    recommendation = (
        f"Use the suggested dimensions with:\n  optimize-anything optimize <artifact> "
        f"--judge-model {model or '<provider-default>'} --objective \"{objective}\" --intake-json '{intake}'"
    )
    return {
        "current_score": score, "reasoning": info.get("reasoning", ""), "suggested_dimensions": dimensions,
        "intake_json": intake, "llm_provenance": [completion_event(initial), completion_event(discovery)],
        "recommendation": recommendation,
    }
