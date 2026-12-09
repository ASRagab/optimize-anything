from pathlib import Path
import tomllib
from typing import Any


class SpecLoadError(ValueError):
    pass


def _read_toml(path):
    if not path.exists():
        raise SpecLoadError(f"spec file not found: {path}")
    try:
        with path.open("rb") as source:
            return tomllib.load(source)
    except tomllib.TOMLDecodeError as error:
        if "Cannot overwrite a value" in str(error):
            section = ""
            model_keys = set()
            model_tables = set()
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("[") and "]" in line:
                    section = line[1:].split("]", 1)[0]
                    model_tables.add(section)
                elif section == "model" and "=" in line:
                    model_keys.add(line.split("=", 1)[0].strip())
            for role in ("proposer", "judge"):
                qualified = f"model.{role}"
                if role in model_keys and qualified in model_tables:
                    raise SpecLoadError(f"{qualified} scalar conflicts with [{qualified}] table; choose one") from error
        raise SpecLoadError(f"invalid TOML in spec file '{path}': {error}") from error


def _checked(name, value, kind):
    if kind == "string":
        valid = isinstance(value, str)
    elif kind == "boolean":
        valid = isinstance(value, bool)
    elif kind == "positive integer":
        valid = isinstance(value, int) and value > 0
    else:
        valid = isinstance(value, (int, float)) and not value < 0
    if not valid:
        raise SpecLoadError(f"{name} must be a {kind}")
    return float(value) if kind == "non-negative number" else value


def load_spec(spec_path: str | Path) -> dict[str, Any]:
    path = Path(spec_path).expanduser().resolve()
    raw = _read_toml(path)
    result = dict.fromkeys((
        "seed_file", "objective", "background", "budget", "output", "parallel",
        "workers", "proposals_per_iteration", "cache", "cache_from", "early_stop",
        "early_stop_window", "early_stop_threshold", "evaluator_command", "evaluator_url",
        "evaluator_cwd", "judge_model", "jev_model", "proposer_model", "judge_backend",
        "proposer_backend", "judge_api_fallback", "proposer_api_fallback",
        "judge_api_fallback_model", "proposer_api_fallback_model", "task_model", "intake",
    ))
    optimization = raw.get("optimization", {})
    groups = (
        ("string", ("seed_file", "objective", "background", "output", "task_model")),
        ("positive integer", ("budget", "workers", "proposals_per_iteration", "early_stop_window")),
        ("boolean", ("parallel", "cache", "early_stop")),
        ("string", ("cache_from",)),
        ("non-negative number", ("early_stop_threshold",)),
    )
    for kind, group_fields in groups:
        for field in group_fields:
            if field in optimization:
                value = _checked(f"optimization.{field}", optimization[field], kind)
                if field in {"seed_file", "cache_from"}:
                    value = str(path.parent / Path(value).expanduser())
                result[field] = value

    evaluator = raw.get("evaluator", {})
    if "command" in evaluator:
        command = evaluator["command"]
        if not isinstance(command, list) or not command:
            raise SpecLoadError("evaluator.command must be a non-empty list of strings")
        if any(not isinstance(part, str) for part in command):
            raise SpecLoadError("evaluator.command must be a list of strings")
        result["evaluator_command"] = command
    for field, target in (("url", "evaluator_url"), ("jev_model", "jev_model"), ("cwd", "evaluator_cwd")):
        if field in evaluator:
            value = _checked(f"evaluator.{field}", evaluator[field], "string")
            result[target] = str(path.parent / Path(value).expanduser()) if field == "cwd" else value

    models = raw.get("model", {})
    for role in ("judge", "proposer"):
        if role not in models:
            continue
        configured = models[role]
        label = f"model.{role}"
        if isinstance(configured, str):
            result.update({f"{role}_model": configured, f"{role}_backend": "api"})
            continue
        if not isinstance(configured, dict):
            raise SpecLoadError(f"{label} must be a string or table")
        fields = {"model": "string", "api_fallback": "boolean", "api_fallback_model": "string"}
        unknown = configured.keys() - fields.keys() - {"backend"}
        if unknown:
            raise SpecLoadError(f"{label} has unknown keys: {', '.join(sorted(unknown))}")
        backend = configured.get("backend", "api")
        if backend not in ("api", "codex", "claude"):
            raise SpecLoadError(f"{label}.backend must be api, codex, or claude")
        result[f"{role}_backend"] = backend
        if backend != "api":
            result[f"{role}_api_fallback"] = True
        for field, kind in fields.items():
            if field in configured:
                result[f"{role}_{field}"] = _checked(f"{label}.{field}", configured[field], kind)

    if raw.get("intake"):
        result["intake"] = dict(raw["intake"])
    return result
