from __future__ import annotations

from typing import Any

_FAILURE_WORDS = ("error", "fail", "timeout", "invalid", "exception")


def _numbers(pairs):
    for key, value in pairs:
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        yield key, number


def _best_index(result, scores):
    if not scores:
        return None
    hint = getattr(result, "best_idx", None)
    if isinstance(hint, int) and 0 <= hint < len(scores):
        return hint
    return max(range(len(scores)), key=scores.__getitem__)


def _diagnostics(rows, index, score):
    if isinstance(rows, list) and index is not None and index < len(rows):
        row = rows[index]
        if isinstance(row, dict):
            ordered = sorted(_numbers(row.items()), key=lambda pair: pair[1], reverse=True)
            if ordered:
                return [dict(name=str(key), value=value) for key, value in ordered[:3]]
    return [] if score is None else [dict(name="overall_score", value=score)]


def _failure_signal(rows, scores):
    peaks = {}
    latest = {}
    if isinstance(rows, list):
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            named = ((str(key), value) for key, value in row.items())
            failures = ((name, value) for name, value in named
                        if any(word in name.lower() for word in _FAILURE_WORDS))
            for name, value in _numbers(failures):
                if name not in peaks or value > peaks[name]:
                    peaks[name] = value
                if index == len(rows) - 1:
                    latest[name] = value
    metrics = [dict(name=name, latest=round(latest.get(name, 0.0), 6), max=round(peak, 6))
               for name, peak in peaks.items() if peak > 0]
    if metrics:
        metrics.sort(key=lambda item: item["max"], reverse=True)
        return dict(
            kind="failure_diagnostic_metrics",
            message="Evaluator diagnostics include failure-oriented metrics. "
                    "Verify evaluator command/runtime wiring and output contract.",
            metrics=metrics[:3],
        )
    if len(scores) >= 3 and all(abs(value) < 1e-12 for value in scores):
        return dict(
            kind="repeated_zero_scores",
            message="All candidate scores are 0.0 across optimization iterations. "
                    "This often indicates evaluator command/runtime or JSON contract failures.",
            num_candidates=len(scores),
        )
    return None


def _plateau(scores):
    if len(scores) < 3:
        return False, "Run more optimization iterations before assessing plateau behavior."
    recent = scores[-5:]
    if max(recent) - min(recent) < 0.01 and scores[-1] - scores[0] < 0.02:
        return True, "Scores have flattened. Improve evaluator diagnostics, refine the objective, or increase budget."
    return False, "No strong plateau detected. Continue iterating or tighten constraints to target specific gains."


def build_optimize_summary(
    result: Any, *, requested_budget: int | None = None, early_stop_active: bool = False,
) -> dict[str, Any]:
    raw = getattr(result, "val_aggregate_scores", None)
    scores = [number for _, number in _numbers(enumerate(raw))] if isinstance(raw, list) else []
    best_index = _best_index(result, scores)
    best = scores[best_index] if best_index is not None else None
    initial, latest = (scores[0], scores[-1]) if scores else (None, None)
    subscores = getattr(result, "val_aggregate_subscores", None)
    diagnostics = _diagnostics(subscores, best_index, best)
    plateau, guidance = _plateau(scores)
    failure = _failure_signal(subscores, scores)
    calls = getattr(result, "total_metric_calls", None)
    count = len(scores)
    counted_calls = calls if isinstance(calls, int) else 0
    summary = dict(
        best_artifact=getattr(result, "best_candidate", None),
        total_metric_calls=calls,
        score_summary=dict(
            initial=initial, latest=latest, best=best,
            delta_latest_vs_initial=round(latest - initial, 6) if latest is not None and initial is not None else None,
            delta_best_vs_initial=round(best - initial, 6) if best is not None and initial is not None else None,
            num_candidates=count,
        ),
        top_diagnostics=diagnostics,
        plateau_detected=plateau,
        plateau_guidance=guidance,
    )
    if failure is not None:
        summary["evaluator_failure_signal"] = failure
    summary["budget_utilization"] = dict(
        requested=requested_budget, evaluator_calls=counted_calls, candidates_accepted=count,
        efficiency=round(count / max(counted_calls, 1), 4),
    )
    if early_stop_active and requested_budget is not None and isinstance(calls, int) and calls < requested_budget:
        iteration = getattr(result, "num_full_val_evals", None)
        if not isinstance(iteration, int):
            iteration = max(0, len(raw) - 1) if isinstance(raw, list) else None
        summary.update(early_stopped=True, stopped_at_iteration=iteration)
    return summary
