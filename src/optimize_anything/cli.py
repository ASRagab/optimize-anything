from __future__ import annotations

import argparse
import inspect
import json
import shlex
import sys
from typing import Any, Callable, TypedDict

from .llm_backends.base import Role
from .model_defaults import DEFAULT_EVALUATOR_MODEL
from .preflight import _preflight_command_evaluator, _preflight_http_evaluator


EvaluatorFn = Callable[..., tuple[float, dict[str, Any]]]


class _ScoreRangeOptions(TypedDict, total=False):
    score_range: str


_BACKENDS = ("api", "codex", "claude")
_API_BASE_HELP = "Override API base URL for litellm calls."


def _add_subscription_options(parser):
    add = parser.add_argument
    add("--subscription-concurrency", type=int, default=1, help="Maximum concurrent calls per subscription provider (default: 1).")
    add("--no-api-fallback", action="store_true", help="Never switch a subscription request to a billed API call.")
    for provider, subscription in (("OpenAI", "Codex"), ("Anthropic", "Claude")):
        add(f"--{provider.lower()}-api-fallback-model", help=f"{provider} API model used if an eligible {subscription} subscription call fails.")


def _add_intake_options(parser):
    parser.add_argument("--intake-json", help="Evaluator intake spec as an inline JSON string")
    parser.add_argument("--intake-file", help="Path to evaluator intake specification JSON file")


def _add_evaluator_transport(parser, *, intake=False):
    add = parser.add_argument
    add("--evaluator-command", nargs="+", help="Shell command for evaluation")
    add("--evaluator-url", help="HTTP endpoint for evaluation")
    if intake:
        _add_intake_options(parser)
    add("--evaluator-cwd", help="Working directory for evaluator command execution")


def _add_judge_options(parser, *, scoring=False):
    add = parser.add_argument
    description = "for LLM-as-judge scoring" if scoring else "for built-in LLM-as-judge evaluation"
    add("--judge-model", help=(
        f"LiteLLM model string {description}. Judge: openai/gpt-5.6-luna. "
        "Mutually exclusive with --evaluator-command and --evaluator-url."
    ))
    add("--jev-model", help=(
        "TypeSafe Jev model (e.g. jev-latest, jev-1.14.0) used as the evaluator. "
        "Requires TYPESAFE_API_KEY. Mutually exclusive with the other evaluator sources."
    ))
    purpose = "LLM scoring" if scoring else "the built-in LLM judge"
    add("--judge-backend", choices=_BACKENDS, help=f"Backend for {purpose} (default: api).")
    _add_subscription_options(parser)
    if scoring:
        add("--objective", help="Objective for the LLM judge (required with --judge-model).")
    judge_help = "Override objective for the LLM judge. Falls back to --objective." if scoring else (
        "Objective for the LLM judge. Falls back to --objective if not set."
    )
    add("--judge-objective", help=judge_help)
    api_base_help = _API_BASE_HELP if scoring else (
        "Override API base URL for litellm calls (e.g. https://openrouter.ai/api/v1 or http://localhost:11434/v1)."
    )
    add("--api-base", help=api_base_help)


def _add_evaluator_scoring_options(parser):
    parser.add_argument("--task-model", help="Optional task model metadata to forward to evaluators.")
    parser.add_argument("--score-range", choices=("unit", "any"), default="unit", help=(
        "Score validation mode for command/http evaluators: unit (0..1) or any finite float."
    ))


def _add_optimize_parser(commands):
    parser = commands.add_parser("optimize", help="Run optimization")
    add = parser.add_argument
    add("seed_file", nargs="?", help="Path to seed artifact file")
    add("--no-seed", action="store_true", help="Run without a seed file; GEPA bootstraps from --objective.")
    _add_evaluator_transport(parser, intake=True)
    add("--objective", help="Natural language objective")
    add("--background", help="Domain context")
    add("--dataset", help="Path to training dataset JSONL file")
    add("--valset", help="Path to validation dataset JSONL file")
    add("--budget", type=int, help="Max evaluator calls (default: 100)")
    add("--output", "-o", help="Output file for best candidate")
    add("--model", help=(
        "LiteLLM model string for the proposer LLM. Proposer: openai/gpt-5.6-sol or "
        "anthropic/claude-sonnet-5. Falls back to OPTIMIZE_ANYTHING_MODEL env var."
    ))
    add("--proposer-backend", choices=_BACKENDS, help="Backend for proposal generation (default: api).")
    _add_judge_options(parser)
    add("--diff", action="store_true", help="After optimization, print a unified diff of seed vs best artifact to stderr")
    add("--run-dir", help=(
        "Directory to save run artifacts. Creates <path>/run-<timestamp>/ "
        "with seed.txt, best_artifact.txt, summary.json, and GEPA runtime artifacts."
    ))
    add("--parallel", action="store_true", default=None, help="Enable parallel evaluator calls (default).")
    add("--no-parallel", dest="parallel", action="store_false", help="Run evaluator calls serially.")
    add("--workers", type=int, help="Maximum worker count for parallel evaluation.")
    add("--proposals-per-iteration", type=int, help=(
        "Candidate mutations per GEPA iteration (default: 1). Independent of evaluator --workers."
    ))
    add("--cache", action="store_true", help="Enable evaluator result caching.")
    add("--cache-from", help="Path to a previous run directory whose fitness_cache/ entries should be reused. Requires --cache.")
    add("--early-stop", action="store_true", help="Enable plateau-based early stopping (auto-enabled when budget > 30).")
    add("--early-stop-window", type=int, default=10, help="Plateau window size for early stopping.")
    add("--early-stop-threshold", type=float, default=0.005, help="Minimum required score improvement over the early-stop window.")
    add("--spec-file", help="Path to a TOML spec file for repeatable optimization runs.")
    _add_evaluator_scoring_options(parser)


def _add_tool_parsers(commands):
    parser = commands.add_parser("generate-evaluator", help="Generate an evaluator script")
    add = parser.add_argument
    add("seed_file", help="Path to seed artifact file")
    add("--objective", required=True, help="Natural language objective")
    add("--evaluator-type", choices=("judge", "command", "http", "composite"), default="judge", help=(
        "Script type: 'judge' (Python runtime), 'command' (bash), 'http' (Python server), or 'composite'"
    ))
    add("--model", help=(
        "LiteLLM model to hardcode in generated judge/composite evaluators "
        f"(API default: {DEFAULT_EVALUATOR_MODEL}; subscription default: provider choice)"
    ))
    add("--judge-backend", choices=_BACKENDS, help="Backend configured in generated judge/composite evaluators.")
    add("--api-base", help="API base for the generated evaluator runtime.")
    _add_subscription_options(parser)
    add("--dataset", action="store_true", help="Generate dataset-aware template (expects {'candidate': '...', 'example': {...}} input).")
    _add_intake_options(parser)

    parser = commands.add_parser("intake", help="Normalize evaluator intake specification")
    add = parser.add_argument
    add("--artifact-class", help="Type of artifact being optimized")
    add("--execution-mode", choices=("command", "http"), help="Evaluator transport")
    add("--evaluation-pattern", choices=("verification", "judge", "simulation", "composite"), help="Scoring strategy")
    add("--hard-constraint", action="append", dest="hard_constraints", help="Hard constraint (repeatable)")
    add("--evaluator-cwd", help="Working directory for evaluator")
    _add_intake_options(parser)

    parser = commands.add_parser("explain", help="Explain optimization plan")
    parser.add_argument("seed_file", help="Path to seed artifact file")
    parser.add_argument("--objective", help="Natural language objective")

    parser = commands.add_parser("budget", help="Recommend evaluation budget")
    parser.add_argument("seed_file", help="Path to seed artifact file")

    parser = commands.add_parser("score", help="Score an artifact with an evaluator (without optimizing)")
    parser.add_argument("artifact_file", help="Path to artifact file to score")
    _add_evaluator_transport(parser)
    _add_judge_options(parser, scoring=True)
    _add_intake_options(parser)
    _add_evaluator_scoring_options(parser)

    parser = commands.add_parser("validate", help="Cross-validate an artifact with multiple LLM judge providers")
    add = parser.add_argument
    add("artifact_file", help="Path to artifact file to validate")
    add("--providers", nargs="+", required=True, help=(
        "Two or more LiteLLM provider model strings. Validation: "
        "openai/gpt-5.6-luna anthropic/claude-sonnet-5 gemini/gemini-3.6-flash"
    ))
    _add_subscription_options(parser)
    add("--objective", required=True, help="Objective for LLM judge scoring.")
    _add_intake_options(parser)
    add("--api-base", help=_API_BASE_HELP)

    parser = commands.add_parser("analyze", help="Analyze an artifact to discover quality dimensions for optimization")
    add = parser.add_argument
    add("artifact_file", help="Path to artifact file to analyze")
    add("--judge-model", help="LiteLLM model string for the LLM judge. Judge: openai/gpt-5.6-luna.")
    add("--analysis-backend", choices=_BACKENDS, help="Backend for scoring and dimension discovery (default: api).")
    _add_subscription_options(parser)
    add("--objective", required=True, help="Natural language scoring objective")
    add("--api-base", help=_API_BASE_HELP)
    add("--temperature", type=float, help="Sampling temperature for LLM calls (default: provider model default)")
    add("--timeout", type=float, default=60.0, help="Max seconds per LLM call (default: 60.0)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="optimize-anything", description="Optimize any text artifact using gepa")
    commands = parser.add_subparsers(dest="command", required=True)
    _add_optimize_parser(commands)
    _add_tool_parsers(commands)
    args = parser.parse_args(argv)
    if args.command == "analyze" and args.analysis_backend in (None, "api") and not args.judge_model:
        parser.error("analyze with the API backend requires --judge-model")
    if args.command == "optimize":
        from .cli_optimize import _cmd_optimize

        return _cmd_optimize(args)
    from . import cli_tools

    return {
        "generate-evaluator": cli_tools._cmd_generate_evaluator,
        "intake": cli_tools._cmd_intake,
        "explain": cli_tools._cmd_explain,
        "budget": cli_tools._cmd_budget,
        "score": cli_tools._cmd_score,
        "validate": cli_tools._cmd_validate,
        "analyze": cli_tools._cmd_analyze,
    }[args.command](args)


def _error(message):
    print(message, file=sys.stderr)
    return 1


def _warn_http_cwd(args):
    if args.evaluator_url and args.evaluator_cwd:
        print(
            "Warning: --evaluator-cwd has no effect when using --evaluator-url. "
            "The HTTP evaluator runs in the server's own working directory.",
            file=sys.stderr,
        )


def _call_factory_with_compat(factory, *args, **kwargs):
    parameters = inspect.signature(factory).parameters
    if not any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
        accepted = {}
        for name, value in kwargs.items():
            if name in parameters:
                accepted[name] = value
            else:
                print(f"Warning: evaluator factory does not accept '{name}', skipping", file=sys.stderr)
        kwargs = accepted
    return factory(*args, **kwargs)


def _resolve_evaluator(
    *, evaluator_command: list[str] | None, evaluator_url: str | None, judge_model: str | None,
    judge_objective: str | None, objective: str | None, evaluator_cwd: str | None,
    intake_spec: dict[str, Any] | None, jev_model: str | None = None,
    allow_intake_fallback: bool = False, api_base: str | None = None, task_model: str | None = None,
    score_range: str = "unit", judge_backend: str = "api", completion_backend: object | None = None,
    completion_role: Role = "judge",
) -> tuple[EvaluatorFn | None, str]:
    intake = intake_spec or {}
    judge = bool(judge_model) or judge_backend != "api"
    source_count = sum(map(bool, (evaluator_command, evaluator_url, judge)))
    goal = judge_objective or objective
    rubric = dict(quality_dimensions=intake.get("quality_dimensions"), hard_constraints=intake.get("hard_constraints") or None)
    if jev_model:
        if source_count:
            return None, "Error: --jev-model cannot be combined with --evaluator-command, --evaluator-url, --judge-model, or --judge-backend"
        if not goal:
            return None, "Error: --jev-model requires --objective or --judge-objective"
        from .jev_judge import jev_judge_evaluator

        try:
            return jev_judge_evaluator(
                goal, model=jev_model, quality_dimensions=rubric["quality_dimensions"],
                hard_constraints=rubric["hard_constraints"],
            ), f"Jev judge ({jev_model})"
        except ValueError as error:
            return None, f"Error: {error}"
    if source_count > 1:
        return None, "Error: provide only one of --evaluator-command, --evaluator-url, --judge-model, or --judge-backend"
    if not source_count:
        if allow_intake_fallback and intake_spec is not None:
            mode = intake_spec["execution_mode"]
            required_flag = "command" if mode == "command" else "url"
            return None, f"Error: intake execution_mode='{mode}' requires --evaluator-{required_flag}"
        return None, "Error: provide --evaluator-command, --evaluator-url, --judge-model, or a subscription --judge-backend"
    if judge:
        if not goal:
            source = "--judge-model" if judge_backend == "api" else "the built-in judge"
            return None, f"Error: {source} requires --objective or --judge-objective"
        from .llm_judge import llm_judge_evaluator

        model_label = judge_model or "provider default"
        if judge_backend != "api":
            model_label = f"{judge_backend}:{model_label}"
        evaluator = _call_factory_with_compat(
            llm_judge_evaluator, goal, model=judge_model, **rubric, api_base=api_base,
            task_model=task_model, backend=completion_backend, role=completion_role,
        )
        return evaluator, f"LLM judge ({model_label})"

    from .evaluators import command_evaluator, http_evaluator

    options: _ScoreRangeOptions = {"score_range": score_range} if score_range == "any" else {}
    if evaluator_command:
        cwd = evaluator_cwd if evaluator_cwd is not None else intake.get("evaluator_cwd")
        preflight_error = _preflight_command_evaluator(evaluator_command, cwd=cwd, **options)
        if preflight_error is not None:
            return None, preflight_error
        evaluator = _call_factory_with_compat(command_evaluator, evaluator_command, cwd=cwd, task_model=task_model, **options)
        return evaluator, shlex.join(evaluator_command)
    assert evaluator_url is not None
    preflight_error = _preflight_http_evaluator(evaluator_url, **options)
    if preflight_error is not None:
        return None, preflight_error
    return _call_factory_with_compat(http_evaluator, evaluator_url, task_model=task_model, **options), evaluator_url


def _read_seed(path: str) -> str | None:
    try:
        with open(path) as source:
            return source.read()
    except FileNotFoundError:
        _error(f"Error: file not found: {path}")
    except OSError as error:
        _error(f"Error reading {path}: {error}")
    return None


def _normalize_intake(data):
    from .intake import normalize_intake_spec

    try:
        return normalize_intake_spec(data)
    except ValueError as error:
        _error(f"Error: invalid intake spec: {error}")
        return None


def _load_and_normalize_intake_spec(*, intake_json: str | None, intake_file: str | None) -> dict[str, Any] | None:
    if intake_json is not None and intake_file is not None:
        _error("Error: provide either --intake-json or --intake-file, not both")
        return None
    if intake_json is None and intake_file is None:
        return None
    try:
        if intake_file is None:
            assert intake_json is not None
            data = json.loads(intake_json)
        else:
            with open(intake_file) as source:
                data = json.load(source)
    except json.JSONDecodeError as error:
        location = "for --intake-json" if intake_file is None else f"in --intake-file '{intake_file}'"
        _error(f"Error: invalid JSON {location}: {error.msg} (line {error.lineno}, column {error.colno})")
        return None
    except FileNotFoundError:
        _error(f"Error: intake file not found: {intake_file}")
        return None
    except OSError as error:
        _error(f"Error reading intake file '{intake_file}': {error}")
        return None
    return _normalize_intake(data)


def _intake_requested(args):
    return args.intake_json is not None or args.intake_file is not None


def _load_intake(args):
    return _load_and_normalize_intake_spec(intake_json=args.intake_json, intake_file=args.intake_file)


def _evaluator_for_args(args, intake, judge_name, backend, *, role, intake_fallback=False):
    return _resolve_evaluator(
        evaluator_command=args.evaluator_command, evaluator_url=args.evaluator_url,
        evaluator_cwd=args.evaluator_cwd, judge_model=args.judge_model,
        jev_model=getattr(args, "jev_model", None), objective=args.objective,
        judge_objective=args.judge_objective, intake_spec=intake, allow_intake_fallback=intake_fallback,
        api_base=args.api_base, task_model=args.task_model, score_range=args.score_range,
        judge_backend=judge_name, completion_backend=backend, completion_role=role,
    )


def _backend_spec(args, name, model, concurrency, *, role_fallback=None, role_fallback_model=None):
    from .llm_backends.factory import resolve_backend_spec

    openai = getattr(args, "openai_api_fallback_model", None)
    anthropic = getattr(args, "anthropic_api_fallback_model", None)
    if role_fallback_model:
        if name == "codex" and openai is None:
            openai = role_fallback_model
        if name == "claude" and anthropic is None:
            anthropic = role_fallback_model
    return resolve_backend_spec(
        backend=name, model=model, api_base=getattr(args, "api_base", None), max_concurrency=concurrency,
        no_api_fallback=getattr(args, "no_api_fallback", False) or role_fallback is False,
        openai_api_fallback_model=openai, anthropic_api_fallback_model=anthropic,
    )


def _subscription_concurrency(args):
    value = getattr(args, "subscription_concurrency", 1)
    if value < 1:
        raise ValueError("--subscription-concurrency must be at least 1")
    return value


if __name__ == "__main__":
    raise SystemExit(main())
