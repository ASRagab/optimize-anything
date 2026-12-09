from __future__ import annotations

import math
import os
import time
from typing import Any, Callable

import httpx

API_URL = "https://api.typesafe.ai/v1/systemone"
API_KEY_ENV = "TYPESAFE_API_KEY"
DEFAULT_JEV_MODEL = "jev-latest"
HARD_CONSTRAINT_THRESHOLD = 0.5
SCORE_LEVELS = [
    "Fails the dimension: the quality is absent or wrong",
    "Weak on the dimension: present but with major gaps",
    "Adequate on the dimension: meets the basics with notable gaps",
    "Strong on the dimension: meets it well with only minor gaps",
]


class _JevError(Exception):
    pass


def _ask(client, body, headers):
    try:
        for delay in (0.5, 1.0, None):
            reply = client.post(API_URL, json=body, headers=headers)
            if delay is None or reply.status_code not in {429, 500, 502, 503, 504}:
                break
            try:
                delay = float(reply.headers.get("retry-after", delay))
            except ValueError:
                pass
            time.sleep(max(0.0, min(delay, 30.0)))
    except httpx.TimeoutException:
        raise _JevError("request timed out") from None
    except httpx.RequestError as error:
        raise _JevError(f"request failed: {error}") from None
    if reply.status_code >= 400:
        raise _JevError(f"HTTP {reply.status_code}: {reply.text[:300]}")
    try:
        data = reply.json()
    except ValueError:
        raise _JevError("response is not valid JSON") from None
    if not isinstance(data, dict):
        raise _JevError("response is not a JSON object")
    return data


def _answer(answers, question, field):
    item = answers.get(question)
    value = item.get(field) if isinstance(item, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise _JevError(f"answer {question} has no numeric '{field}'")
    return float(value)


def _score(reply, dims, constraints):
    answers = reply.get("answers")
    if not isinstance(answers, dict):
        raise _JevError("response has no 'answers' object")
    probabilities = [_answer(answers, f"c{index}", "noul") for index in range(len(constraints))]
    passed = all(value >= HARD_CONSTRAINT_THRESHOLD for value in probabilities)
    info = {"hard_constraints_satisfied": passed}
    explanation = []
    points = 0.0
    for index, dim in enumerate(dims):
        question, name = f"d{index}", dim["name"]
        level = _answer(answers, question, "score")
        confidence = _answer(answers, question, "confidence")
        levels = dim.get("levels") or SCORE_LEVELS
        top = len(levels) - 1
        value = max(0.0, min(1.0, level / top))
        points += value * dim["weight"]
        info[name] = value
        explanation.append(f"{name}: {value:.2f} ({levels[min(top, max(0, round(level)))]}; confidence {confidence:.2f})")
    info.update(reasoning="; ".join(explanation), jev_model=reply.get("model"), usage=reply.get("usage"))
    if not passed:
        info["hard_constraint_violation"] = True
        return 0.0, info
    total = sum(dim["weight"] for dim in dims)
    return (max(0.0, min(1.0, points / total)) if total > 0 else 0.0), info


def jev_judge_evaluator(
    objective: str, *, model: str | None = None,
    quality_dimensions: list[dict[str, Any]] | None = None, hard_constraints: list[str] | None = None,
    timeout: float = 60.0, api_key: str | None = None, client: httpx.Client | None = None,
) -> Callable[[str, Any | None], tuple[float, dict[str, Any]]]:
    if not isinstance(objective, str) or not objective.strip():
        raise ValueError("objective must be a non-empty string")
    key = api_key or os.environ.get(API_KEY_ENV)
    if not key:
        raise ValueError(f"{API_KEY_ENV} is not set")
    http = client or httpx.Client(timeout=timeout)
    dims = quality_dimensions or [{"name": "overall quality", "weight": 1.0}]
    constraints = hard_constraints or []
    headers = {"Authorization": f"Bearer {key}"}

    def evaluate(candidate: str, example: Any | None = None) -> tuple[float, dict[str, Any]]:
        state = {"objective": objective, "artifact": candidate}
        if example is not None:
            state["example"] = example
        questions = {
            f"d{index}": {
                "type": "score", "criteria": dim.get("levels") or SCORE_LEVELS,
                "instructions": f'How well does `artifact` satisfy the quality dimension "{dim["name"]}" for the goal stated in `objective`?',
            }
            for index, dim in enumerate(dims)
        }
        questions.update({
            f"c{index}": {"type": "noul", "instructions": f"Does `artifact` satisfy this requirement: {constraint}?"}
            for index, constraint in enumerate(constraints)
        })
        body = {"model": model or DEFAULT_JEV_MODEL, "state": state, "questions": questions}
        try:
            return _score(_ask(http, body, headers), dims, constraints)
        except _JevError as error:
            info: dict[str, Any] = dict.fromkeys((dim["name"] for dim in dims), 0.0)
            info.update(error=f"Jev call failed: {error}", reasoning="Jev call failed; returned fallback score 0.0.")
            return 0.0, info

    return evaluate
