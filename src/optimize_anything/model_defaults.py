from __future__ import annotations

import os
from collections.abc import Mapping

DEFAULT_PROPOSER_MODEL = "openai/gpt-5.6-sol"
DEFAULT_EVALUATOR_MODEL = "openai/gpt-5.6-luna"


def resolve_proposer_model(explicit_model: str | None, environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    return explicit_model or env.get("OPTIMIZE_ANYTHING_MODEL") or DEFAULT_PROPOSER_MODEL
