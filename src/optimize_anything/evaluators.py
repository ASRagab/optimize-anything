from __future__ import annotations

import json
import os
import subprocess
from math import isfinite
from typing import Any, Callable

import httpx


def _request(candidate, example, model):
    data = {"_protocol_version": 2, "candidate": candidate}
    if example is not None:
        data["example"] = example
    if model is not None:
        data["task_model"] = model
    return data


def _failure(message, **details):
    return 0.0, {"error": message, **details}


def command_evaluator(
    command: list[str], *, timeout: float = 30.0, cwd: str | None = None,
    score_range: str = "unit", task_model: str | None = None,
) -> Callable[[str, Any | None], tuple[float, dict[str, Any]]]:
    def evaluate(candidate, example=None):
        data = json.dumps(_request(candidate, example, task_model))
        env = None if task_model is None else dict(os.environ, OPTIMIZE_ANYTHING_TASK_MODEL=task_model)
        try:
            completed = subprocess.run(command, input=data, timeout=timeout, cwd=cwd,
                                       env=env, capture_output=True, text=True)
        except FileNotFoundError:
            return _failure(f"Command executable not found: {command[0]}")
        except subprocess.TimeoutExpired:
            return _failure(f"Command timed out after {timeout}s")
        except OSError as exc:
            return _failure(f"Command failed to start: {exc}")

        if completed.returncode:
            return _failure(f"Command exited with code {completed.returncode}", stderr=completed.stderr.strip())
        try:
            output = json.loads(completed.stdout)
        except json.JSONDecodeError:
            return _failure("Command output is not valid JSON", stdout=completed.stdout.strip())
        return _parse_evaluator_result(output, score_range)

    return evaluate


def http_evaluator(
    url: str, *, timeout: float = 30.0, headers: dict[str, str] | None = None,
    score_range: str = "unit", task_model: str | None = None,
) -> Callable[[str, Any | None], tuple[float, dict[str, Any]]]:
    def evaluate(candidate, example=None):
        try:
            response = httpx.post(url, json=_request(candidate, example, task_model),
                                  headers=headers or {}, timeout=timeout)
            response.raise_for_status()
        except httpx.TimeoutException:
            return _failure(f"HTTP request timed out after {timeout}s")
        except httpx.HTTPStatusError as exc:
            return _failure(f"HTTP {exc.response.status_code}: {exc.response.text}")
        except httpx.RequestError as exc:
            return _failure(f"HTTP request failed: {exc}")

        try:
            output = response.json()
        except ValueError:
            return _failure("Response is not valid JSON", body=response.text[:500])
        return _parse_evaluator_result(output, score_range)

    return evaluate


def _score(value, score_range):
    try:
        score = float(value)
    except (TypeError, ValueError):
        return None, "numeric"
    if not isfinite(score):
        return None, "finite"
    if score_range == "unit" and not 0 <= score <= 1:
        return None, "between 0.0 and 1.0"
    return score, None


def validate_evaluator_payload(result: Any, score_range: str = "unit") -> str | None:
    if not isinstance(result, dict):
        return "evaluator output must be a JSON object"
    if "score" not in result:
        return "evaluator output missing required 'score' field"
    _, problem = _score(result["score"], score_range)
    return f"evaluator output 'score' must be {problem}" if problem else None


def _parse_evaluator_result(result, score_range="unit"):
    if not isinstance(result, dict):
        return _failure("Evaluator output must be a JSON object", received_type=type(result).__name__)
    details = {key: value for key, value in result.items() if key != "score"}
    if "score" not in result:
        details["error"] = "Evaluator output missing required 'score' field"
        return 0.0, details
    value = result["score"]
    score, problem = _score(value, score_range)
    if problem:
        details.update(error=f"Evaluator 'score' must be {problem}", score=value)
        return 0.0, details
    return score, details
