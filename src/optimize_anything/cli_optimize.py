import json
import sys
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .cli import (
    _backend_spec,
    _error,
    _evaluator_for_args,
    _intake_requested,
    _load_intake,
    _read_seed,
    _subscription_concurrency,
    _warn_http_cwd,
)
from .dataset import load_dataset
from .model_defaults import resolve_proposer_model
from .persist import (
    _copy_cache_from_run,
    _print_judge_plateau_advisory,
    _print_optimize_diff,
    _save_run_dir,
    _timestamped_run_dir,
)
from .spec_loader import SpecLoadError, load_spec


@dataclass(frozen=True)
class OptimizationBackends:
    proposer_lm: Any
    proposer_model: str | None
    judge: Any
    judge_name: str
    coordinator: Any
    plan: dict[str, Any]


def _apply_spec_to_args(args, spec):
    merged = copy(args)
    for name, value in spec.items():
        if value is None or name == "intake":
            continue
        if name == "parallel" and getattr(args, "workers", None) is not None:
            continue
        flag = "model" if name == "proposer_model" else name
        if flag == "early_stop_threshold":
            use_spec = getattr(args, flag, None) == 0.005
        elif flag == "early_stop_window":
            use_spec = getattr(args, flag, None) == 10
        elif flag in ("cache", "early_stop"):
            use_spec = value is True and not getattr(args, flag, False)
        else:
            use_spec = getattr(args, flag, None) is None
        if use_spec:
            setattr(merged, flag, value)
    if not _intake_requested(merged) and spec.get("intake"):
        merged.intake_json = json.dumps(spec["intake"])
    return merged


def _resolve_optimize_seed(args):
    if args.seed_file is not None:
        seed = _read_seed(args.seed_file)
        return seed is not None, seed
    if not args.no_seed:
        _error("Error: provide seed_file or pass --no-seed")
        return False, None
    if (getattr(args, "proposer_backend", None) or "api") == "api":
        if not (args.objective and args.model):
            _error("Error: seedless mode (--no-seed) requires both --objective and --model")
            return False, None
    elif not args.objective:
        _error("Error: seedless mode (--no-seed) requires --objective")
        return False, None
    return True, None


def _validate_optimize_args(args):
    if args.budget is None:
        args.budget = 100
    if args.budget < 1:
        return "Error: --budget must be at least 1"
    if args.proposals_per_iteration is None:
        args.proposals_per_iteration = 1
    if args.proposals_per_iteration < 1:
        return "Error: --proposals-per-iteration must be a positive integer"
    if args.early_stop_window < 1:
        return "Error: --early-stop-window must be at least 1"
    if args.early_stop_threshold < 0:
        return "Error: --early-stop-threshold must be non-negative"
    if args.cache_from and not args.cache:
        return "Error: --cache-from requires --cache"
    if args.valset and not args.dataset:
        return "Error: --valset requires --dataset"
    if args.parallel is False and args.workers is not None:
        return "Error: --workers requires parallel execution; spec workers require parallel execution too."
    return None


def _load_dataset_arg(path):
    if path is not None:
        try:
            return load_dataset(path)
        except ValueError as error:
            _error(f"Error: {error}")
    return None


def _prepare_optimize_inputs(args):
    if getattr(args, "spec_file", None):
        try:
            args = _apply_spec_to_args(args, load_spec(args.spec_file))
        except SpecLoadError as error:
            _error(f"Error loading spec file: {error}")
            return None

    valid, seed = _resolve_optimize_seed(args)
    if not valid:
        return None
    issue = _validate_optimize_args(args)
    if issue is not None:
        _error(issue)
        return None
    dataset = _load_dataset_arg(args.dataset)
    if args.dataset and dataset is None:
        return None
    valset = _load_dataset_arg(args.valset)
    if args.valset and valset is None:
        return None
    intake = _load_intake(args)
    if _intake_requested(args) and intake is None:
        return None
    if args.output is not None and Path(args.output).is_dir():
        _error(f"Error: --output must be a file path, got directory: {args.output}")
        return None
    return args, seed, dataset, valset, intake


@contextmanager
def _optimization_backends(args):
    from .llm_backends.coordination import RunCoordinator
    from .llm_backends.factory import BackendLanguageModel, create_backend

    proposer_name = getattr(args, "proposer_backend", None) or "api"
    judge_name = getattr(args, "judge_backend", None) or "api"
    judge_selected = bool(args.judge_model) or judge_name != "api"
    proposer_model = resolve_proposer_model(args.model) if proposer_name == "api" else args.model
    concurrency = _subscription_concurrency(args)
    coordinator = RunCoordinator.create(dict.fromkeys(("codex", "claude"), concurrency))

    def connect(name, model, role):
        spec = _backend_spec(
            args, name, model, concurrency, role_fallback=getattr(args, f"{role}_api_fallback", None),
            role_fallback_model=getattr(args, f"{role}_api_fallback_model", None),
        )
        return create_backend(spec, role=role, coordinator=coordinator)

    try:
        with coordinator.exported_environment():
            proposer = connect(proposer_name, proposer_model, "proposer")
            lm = BackendLanguageModel(
                proposer, model=proposer_model, timeout_seconds=None if proposer_name == "api" else 120.0,
            )
            if proposer_name != "api":
                proposer.preflight()
            judge = connect(judge_name, args.judge_model, "judge") if judge_selected else None
            if judge is not None and judge_name != "api":
                judge.preflight()
            plan = {
                "proposer": {"backend": proposer_name, "model": proposer_model},
                "judge": {"backend": judge_name if judge_selected else None, "model": args.judge_model},
                "api_fallback": not getattr(args, "no_api_fallback", False),
                "subscription_concurrency": concurrency,
                "custom_api_base": bool(args.api_base),
            }
            print(f"Backend plan: {json.dumps(plan, sort_keys=True)}", file=sys.stderr)
            yield OptimizationBackends(lm, proposer_model, judge, judge_name, coordinator, plan)
    finally:
        coordinator.close()


def _build_optimize_runtime(args, *, model):
    from gepa.optimize_anything import EngineConfig, GEPAConfig, ReflectionConfig
    from gepa.strategies.proposal_sampling import SameParentSampling

    from .stop import plateau_stop_callback

    run_dir = _timestamped_run_dir(args.run_dir) if getattr(args, "run_dir", None) else None
    if args.cache_from:
        if run_dir is None:
            return None, None, False, "Error: --cache-from requires --run-dir so cache can be copied into a new run"
        problem = _copy_cache_from_run(args.cache_from, run_dir)
        if problem is not None:
            return None, run_dir, False, f"Error: {problem}"

    active = bool(args.early_stop or (args.budget is not None and args.budget > 30))
    callbacks = [plateau_stop_callback(window=args.early_stop_window, threshold=args.early_stop_threshold)] if active else None
    parallel = args.parallel is not False or args.workers is not None
    options = {}
    if args.workers is not None:
        options["max_workers"] = args.workers
    if args.proposals_per_iteration > 1:
        options["sampling_strategy"] = SameParentSampling(n=args.proposals_per_iteration)
    configuration = GEPAConfig(
        engine=EngineConfig(
            max_metric_calls=args.budget, run_dir=run_dir, parallel=parallel,
            cache_evaluation=args.cache, track_best_outputs=False, **options,
        ),
        reflection=ReflectionConfig(reflection_lm=model),
        stop_callbacks=callbacks,
    )
    return configuration, run_dir, active, None


def _persist_optimize_outputs(*, args, seed, best_artifact, summary, gepa_run_dir):
    if args.output:
        try:
            with open(args.output, "w") as destination:
                content = best_artifact if isinstance(best_artifact, str) else json.dumps(best_artifact)
                destination.write(content)
        except OSError as error:
            return f"Error writing output file '{args.output}': {error}"
        summary["output_file"] = args.output
    if gepa_run_dir:
        saved = _save_run_dir(run_dir=gepa_run_dir, seed=seed or "", best_artifact=best_artifact, summary=summary)
        if saved:
            summary["run_dir"] = saved
    return None


def _run_optimize(args, seed, dataset, valset, intake, backend_state):
    from gepa.optimize_anything import optimize_anything

    from .llm_backends.provenance import aggregate_provenance
    from .result_contract import build_optimize_summary

    evaluator, label = _evaluator_for_args(
        args, intake, backend_state.judge_name, backend_state.judge, role="judge", intake_fallback=True,
    )
    if evaluator is None:
        return _error(label)
    _warn_http_cwd(args)
    print(f"Running optimization (budget: {args.budget}, evaluator: {label})...", file=sys.stderr)
    model = backend_state.proposer_lm
    configuration, run_dir, early_stop, problem = _build_optimize_runtime(args, model=model)
    if problem is not None:
        return _error(problem)
    try:
        result = optimize_anything(
            seed_candidate=seed, evaluator=evaluator, dataset=dataset, valset=valset,
            objective=args.objective, background=args.background, config=configuration,
        )
    except Exception as error:
        if any(token in str(error).lower() for token in ("api_key", "authentication", "unauthorized")):
            return _error(f"Error: optimization failed — API authentication error. Check your API key environment variables.\nDetail: {error}")
        return _error(f"Error: optimization failed: {error}")

    print("Optimization complete.", file=sys.stderr)
    summary = build_optimize_summary(result, requested_budget=args.budget, early_stop_active=early_stop)
    summary["backend_plan"] = backend_state.plan
    if backend_state.coordinator is not None:
        events = backend_state.coordinator.events()
        summary.update(llm_provenance=events, llm_provenance_summary=aggregate_provenance(events))
    best = summary["best_artifact"]
    problem = _persist_optimize_outputs(args=args, seed=seed, best_artifact=best, summary=summary, gepa_run_dir=run_dir)
    if problem is not None:
        return _error(problem)
    if args.diff:
        _print_optimize_diff(seed, best, file=sys.stderr)
    if args.judge_model and summary.get("plateau_detected"):
        _print_judge_plateau_advisory(
            judge_model=args.judge_model, proposer_model=backend_state.proposer_model,
            has_intake=intake is not None, file=sys.stderr,
        )
    print(json.dumps(summary, indent=2, default=str))
    attempted = getattr(model, "attempted_calls", 0)
    if attempted and getattr(model, "failed_calls", 0) == attempted:
        return _error(
            f"Error: all {attempted} proposer call(s) failed; no candidates were "
            "proposed and the result is the unmodified seed. Check --model, "
            "--api-base, base-URL env vars, and API keys."
        )
    return 0


def _cmd_optimize(args):
    prepared = _prepare_optimize_inputs(args)
    if prepared is None:
        return 1
    args, seed, dataset, valset, intake = prepared
    try:
        with _optimization_backends(args) as backends:
            return _run_optimize(args, seed, dataset, valset, intake, backends)
    except Exception as error:
        return _error(f"Error: backend preflight failed: {error}")
