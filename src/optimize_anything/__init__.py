from .evaluators import command_evaluator, http_evaluator
from .intake import normalize_intake_spec
from .llm_judge import llm_judge_evaluator
from .result_contract import build_optimize_summary

__all__ = [
    "optimize_anything", "command_evaluator", "http_evaluator",
    "llm_judge_evaluator", "normalize_intake_spec", "build_optimize_summary",
]


def __getattr__(name):
    if name == "optimize_anything":
        from gepa.optimize_anything import optimize_anything

        globals()[name] = optimize_anything
        return optimize_anything
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return sorted(set(globals()).union(__all__))
