from __future__ import annotations

from collections.abc import Mapping
from math import isfinite
from numbers import Real
from typing import Any

MIN_LEVELS, MAX_LEVELS = 2, 10
DEFAULT_ARTIFACT_CLASS = "general_text"
DEFAULT_EVALUATION_PATTERN = "judge"
DEFAULT_EXECUTION_MODE = "command"
ALLOWED_EVALUATION_PATTERNS = {"verification", "judge", "simulation", "composite"}
ALLOWED_EXECUTION_MODES = {"command", "http"}
DEFAULT_QUALITY_DIMENSIONS = (("correctness", 0.4), ("clarity", 0.35), ("conciseness", 0.25))


def _text(field, value):
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    if cleaned := value.strip():
        return cleaned
    raise ValueError(f"{field} must be a non-empty string")


def _choice(data, field, default, choices):
    selected = _text(field, data.get(field, default)).lower()
    if selected in choices:
        return selected
    raise ValueError(f"{field} must be one of: " + ", ".join(repr(item) for item in sorted(choices)))


def _levels(value, field):
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list of strings")
    if not MIN_LEVELS <= len(value) <= MAX_LEVELS:
        raise ValueError(f"{field} must contain {MIN_LEVELS} to {MAX_LEVELS} levels")
    for index, level in enumerate(value):
        if not isinstance(level, str) or not level.strip():
            raise ValueError(f"{field}[{index}] must be a non-empty string")
    return [level.strip() for level in value]


def _quality(dimensions):
    if dimensions is None:
        return [dict(name=name, weight=weight) for name, weight in DEFAULT_QUALITY_DIMENSIONS]
    if not isinstance(dimensions, list):
        raise ValueError("quality_dimensions must be a list of objects")
    if not dimensions:
        raise ValueError("quality_dimensions must contain at least one dimension")

    cleaned = {}
    for index, item in enumerate(dimensions):
        field = f"quality_dimensions[{index}]"
        if not isinstance(item, Mapping):
            raise ValueError(f"{field} must be an object with 'name' and 'weight'")
        for key in ("name", "weight"):
            if key not in item:
                raise ValueError(f"{field} missing required field '{key}'")
        name = _text(f"{field}.name", item["name"])
        weight = item["weight"]
        if not isinstance(weight, Real) or isinstance(weight, bool):
            raise ValueError(f"{field}.weight must be numeric")
        weight = float(weight)
        if not isfinite(weight):
            raise ValueError(f"{field}.weight must be finite")
        if weight <= 0:
            raise ValueError(f"{field}.weight must be > 0")
        if name in cleaned:
            raise ValueError(f"Duplicate quality dimension name: '{name}'")
        dimension = dict(name=name, weight=weight)
        if item.get("levels") is not None:
            dimension["levels"] = _levels(item["levels"], f"{field}.levels")
        cleaned[name] = dimension

    # Allocate ten-thousandths by largest remainder, with ties in input order.
    rows = list(cleaned.values())
    total = sum(row["weight"] for row in rows)
    scaled = [row["weight"] / total * 10000 for row in rows]
    units = list(map(int, scaled))
    order = sorted(range(len(rows)), key=lambda i: units[i] - scaled[i])
    for index in order[:10000 - sum(units)]:
        units[index] += 1
    for row, count in zip(rows, units):
        row["weight"] = count / 10000
    return rows


def _constraints(values):
    if values is None:
        return []
    if not isinstance(values, list):
        raise ValueError("hard_constraints must be a list of strings")
    cleaned = {}
    for index, item in enumerate(values):
        if not isinstance(item, str):
            raise ValueError(f"hard_constraints[{index}] must be a string")
        if item := item.strip():
            cleaned[item] = None
    return list(cleaned)


def normalize_intake_spec(data: Mapping[str, Any] | None) -> dict[str, Any]:
    if data is None:
        data = {}
    if not isinstance(data, Mapping):
        raise ValueError("intake spec must be a mapping")
    normalized = dict(
        artifact_class=_text("artifact_class", data.get("artifact_class", DEFAULT_ARTIFACT_CLASS)),
        quality_dimensions=_quality(data.get("quality_dimensions")),
        hard_constraints=_constraints(data.get("hard_constraints")),
        evaluation_pattern=_choice(data, "evaluation_pattern", DEFAULT_EVALUATION_PATTERN, ALLOWED_EVALUATION_PATTERNS),
        execution_mode=_choice(data, "execution_mode", DEFAULT_EXECUTION_MODE, ALLOWED_EXECUTION_MODES),
    )
    cwd = data.get("evaluator_cwd")
    if cwd is not None and not isinstance(cwd, str):
        raise ValueError("evaluator_cwd must be a string or None")
    normalized["evaluator_cwd"] = (cwd.strip() or None) if cwd is not None else None
    return normalized
