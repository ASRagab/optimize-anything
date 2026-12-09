from __future__ import annotations

from gepa.utils.stop_condition import StopperProtocol


def plateau_stop_callback(window: int = 10, threshold: float = 0.005) -> StopperProtocol:
    if window < 1:
        raise ValueError("window must be at least 1")
    if threshold < 0:
        raise ValueError("threshold must be non-negative")
    recent_bests = []

    def stop(state):
        try:
            values = state.program_full_scores_val_set
            if not values:
                return False
            best = max(map(float, values))
        except Exception:
            return False
        recent_bests.append(best)
        if len(recent_bests) <= window:
            return False
        start, *recent = recent_bests[-window - 1:]
        recent_bests[:] = recent
        return max(recent) - start <= threshold

    return stop
