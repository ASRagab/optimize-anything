import json
import statistics
import sys
from contextlib import contextmanager

from .cli import (
    _backend_spec,
    _error,
    _evaluator_for_args,
    _intake_requested,
    _load_intake,
    _normalize_intake,
    _read_seed,
    _subscription_concurrency,
    _warn_http_cwd,
)
from .model_defaults import DEFAULT_EVALUATOR_MODEL


def _print_json(data):
    print(json.dumps(data, indent=2, default=str))
    return 0


def _cmd_intake(args):
    fields = ("artifact_class", "execution_mode", "evaluation_pattern", "hard_constraints", "evaluator_cwd")
    individual = {field: getattr(args, field) for field in fields if getattr(args, field) is not None}
    if _intake_requested(args):
        if individual:
            return _error("Error: provide individual flags or --intake-json/--intake-file, not both")
        normalized = _load_intake(args)
    else:
        normalized = _normalize_intake(individual)
    return 1 if normalized is None else _print_json(normalized)


def _cmd_generate_evaluator(args):
    from .evaluator_generator import generate_evaluator_script

    seed = _read_seed(args.seed_file)
    if seed is None:
        return 1
    intake = _load_intake(args)
    if intake is None and _intake_requested(args):
        return 1
    backend = args.judge_backend or "api"
    model = args.model or (DEFAULT_EVALUATOR_MODEL if backend == "api" else None)
    fallback = args.openai_api_fallback_model if backend == "codex" else args.anthropic_api_fallback_model
    script = generate_evaluator_script(
        seed=seed, objective=args.objective, evaluator_type=args.evaluator_type, intake=intake,
        model=model, dataset=args.dataset, backend=backend, api_base=args.api_base,
        api_fallback=not args.no_api_fallback, api_fallback_model=fallback,
        max_concurrency=args.subscription_concurrency,
    )
    print(script, end="")
    return 0


def _cmd_explain(args):
    seed = _read_seed(args.seed_file)
    if seed is None:
        return 1
    objective = args.objective or "maximize evaluator score"
    print(f"Seed: {len(seed)} chars\nObjective: {objective}\n")
    print("gepa will evolve the seed through LLM-guided mutations,\nscoring each variant with your evaluator.")
    return 0


def _cmd_budget(args):
    seed = _read_seed(args.seed_file)
    if seed is None:
        return 1
    length = len(seed)
    recommendations = (
        (100, 50, "Short artifact"), (500, 100, "Medium artifact"),
        (2_000, 200, "Long artifact"), (float("inf"), 300, "Very long artifact"),
    )
    _, budget, rationale = next(item for item in recommendations if length < item[0])
    return _print_json({"recommended_budget": budget, "rationale": rationale, "seed_length": length})


@contextmanager
def _completion_backend(args, backend_name, model, role):
    from .llm_backends.factory import create_backend

    spec = _backend_spec(args, backend_name, model, _subscription_concurrency(args))
    client = create_backend(spec, role=role)
    if backend_name != "api":
        client.preflight()
    yield client


def _cmd_score(args):
    artifact = _read_seed(args.artifact_file)
    if artifact is None:
        return 1
    intake = _load_intake(args)
    if _intake_requested(args) and intake is None:
        return 1
    judge = args.judge_backend or "api"
    try:
        with _completion_backend(args, judge, args.judge_model, "score") as backend:
            evaluator, label = _evaluator_for_args(args, intake, judge, backend, role="score")
            if evaluator is None:
                return _error(label)
            _warn_http_cwd(args)
            score, details = evaluator(artifact)
    except Exception as error:
        return _error(f"Error: evaluator call failed: {error}")
    return _print_json({"score": score, **details})


def _parse_validation_provider(provider):
    label, _, model = provider.partition(":")
    return (label, model or None) if label in ("codex", "claude") else ("api", provider)


def _validate_provider(args, artifact, provider, intake):
    from .llm_judge import llm_judge_evaluator

    backend_name, model = _parse_validation_provider(provider)
    try:
        with _completion_backend(args, backend_name, model, "validation") as backend:
            evaluator = llm_judge_evaluator(
                args.objective, model=model, quality_dimensions=intake.get("quality_dimensions"),
                hard_constraints=intake.get("hard_constraints"), api_base=args.api_base,
                backend=backend, role="validation",
            )
            score, side_info = evaluator(artifact)
        score = float(score)
    except Exception as error:
        return {"provider": provider, "score": None, "error": str(error)}, None
    details = side_info if isinstance(side_info, dict) else {}
    if details.get("error"):
        return {**details, "provider": provider, "score": None, "error": str(details["error"])}, None
    return {"provider": provider, "score": score, **details}, score


def _cmd_validate(args):
    artifact = _read_seed(args.artifact_file)
    if artifact is None:
        return 1
    if len(args.providers) < 2:
        return _error("Error: --providers requires at least 2 model strings")
    intake = _load_intake(args)
    if _intake_requested(args) and intake is None:
        return 1
    scores = []
    results = []
    for provider in args.providers:
        details, score = _validate_provider(args, artifact, provider, intake or {})
        results.append(details)
        if score is not None:
            scores.append(score)
    stats = {
        "mean": statistics.mean(scores) if scores else None,
        "stddev": statistics.stdev(scores) if len(scores) > 1 else (0.0 if scores else None),
        "min": min(scores, default=None),
        "max": max(scores, default=None),
    }
    _print_json({
        "artifact_file": args.artifact_file,
        "objective": args.objective,
        "results": results,
        "providers": results,
        "summary": {"successful": len(scores), "failed": len(results) - len(scores), **stats},
        **stats,
    })
    return 0 if scores else _error("Error: all providers failed")


def _cmd_analyze(args):
    from .llm_judge import analyze_for_dimensions

    artifact = _read_seed(args.artifact_file)
    if artifact is None:
        return 1
    name = args.analysis_backend or "api"
    model = args.judge_model
    print(f"Analyzing artifact with {name}:{model or 'provider default'}...", file=sys.stderr)
    try:
        with _completion_backend(args, name, model, "analysis") as backend:
            result = analyze_for_dimensions(
                artifact=artifact, objective=args.objective, model=model, api_base=args.api_base,
                timeout=args.timeout, temperature=args.temperature, backend=backend,
            )
    except Exception as error:
        return _error(f"Error: {error}")
    return _print_json(result)
