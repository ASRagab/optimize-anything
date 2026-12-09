from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .intake import DEFAULT_QUALITY_DIMENSIONS, normalize_intake_spec
from .model_defaults import DEFAULT_EVALUATOR_MODEL

_LOCAL_SCORER = '''\
def evaluate(data):
    candidate = str(data.get("candidate", ""))
    length = len(candidate)
    larger = max(length, SEED_LENGTH)
    similarity = min(length, SEED_LENGTH) / larger if larger else 0.0
    example = data.get("example") if DATASET_MODE else None
    expected = str(example.get("expected", "")) if isinstance(example, dict) else ""
    overlap = float(bool(expected) and expected.lower() in candidate.lower())
    result = {
        "score": round(min(1.0, similarity + 0.2 * overlap), 4),
        "objective": OBJECTIVE,
        "template_family": TEMPLATE_FAMILY,
        "rubric_summary": RUBRIC_SUMMARY,
        "quality_dimensions": QUALITY_DIMENSIONS,
    }
    if HTTP_MODE:
        result.update(dataset_mode=DATASET_MODE, example_used=example is not None)
    else:
        dimension_score = round(similarity, 4)
        weighted = round(sum(weight * dimension_score for _, weight in QUALITY_DIMENSIONS), 4)
        result.update(
            score=round(min(1.0, weighted + 0.2 * overlap), 4) if expected else weighted,
            dimension_scores=dict.fromkeys((name for name, _ in QUALITY_DIMENSIONS), dimension_score),
            length=length, length_similarity=dimension_score, dataset_mode=DATASET_MODE,
            example_used=example is not None, expected_overlap=overlap,
        )
    return result
'''

_COMMAND_START = '''\
#!/usr/bin/env bash
set -e
payload=$(mktemp)
trap 'rm -f -- "$payload"' EXIT
cat > "$payload"
python3 - "$payload" <<'PY'
'''

_COMMAND = '''\
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as source:
        data = json.load(source)
except json.JSONDecodeError:
    result = {"score": 0.0, "error": "Input must be valid JSON"}
else:
    result = evaluate(data)
print(json.dumps(result))
'''

_HTTP = '''\
from http.server import BaseHTTPRequestHandler, HTTPServer

EVALUATE_PATH = "/evaluate"


class EvaluatorHandler(BaseHTTPRequestHandler):
    def send_json(self, status, payload):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode())

    def do_POST(self):
        if self.path != EVALUATE_PATH:
            self.send_json(404, {"error": f"Use POST {EVALUATE_PATH}"})
            return
        size = int(self.headers.get("Content-Length", 0))
        try:
            data = json.loads(self.rfile.read(size))
        except json.JSONDecodeError:
            self.send_json(400, {"score": 0.0, "error": "Input must be valid JSON"})
            return
        self.send_json(200, evaluate(data))

    def log_message(self, format, *args):
        pass


if __name__ == "__main__":
    with HTTPServer(("localhost", 8000), EvaluatorHandler) as server:
        print("Evaluator server running on http://localhost:8000/evaluate")
        server.serve_forever()
'''

_RUNTIME_MAIN = '''\
def main() -> int:
    try:
        from optimize_anything.evaluator_runtime import run_generated_evaluator
    except ImportError:
        import json
        import sys

        result = json.dumps({
            "score": 0.0, "error": "runtime_unavailable",
            "reasoning": "Install or upgrade optimize-anything to run this evaluator.",
        })
        for line in sys.stdin:
            if line.strip():
                print(result)
        return 0
    return run_generated_evaluator(CONFIG)


if __name__ == "__main__":
    raise SystemExit(main())
'''


def generate_evaluator_script(
    *, seed: str, objective: str, evaluator_type: str | None = None, intake: Mapping[str, Any] | None = None,
    model: str | None = DEFAULT_EVALUATOR_MODEL, dataset: bool = False, backend: str = "api",
    api_base: str | None = None, api_fallback: bool = False, api_fallback_model: str | None = None,
    max_concurrency: int = 1,
) -> str:
    spec = normalize_intake_spec(intake) if intake is not None else {}
    mode = "judge" if evaluator_type is None else evaluator_type.strip().lower()
    if mode not in {"judge", "command", "http", "composite"}:
        raise ValueError("evaluator_type must be 'judge', 'command', 'http', or 'composite'")
    family = spec.get("artifact_class", "").lower()
    if family not in {"instructional_content", "instruction_artifact", "executable_analytical"}:
        family = "general_text"
    if intake is None:
        dimensions = list(DEFAULT_QUALITY_DIMENSIONS)
        summary = "No rubric summary provided."
    else:
        dimensions = [(dim["name"], float(dim["weight"])) for dim in spec["quality_dimensions"]]
        summary = "quality_dimensions=" + ", ".join(f"{name}:{weight:.2f}" for name, weight in dimensions)

    if mode in {"judge", "composite"}:
        if backend == "api" and model is None:
            raise ValueError("API judge evaluators require a model")
        from .evaluator_runtime import RUNTIME_CONTRACT_VERSION

        metadata = {"min_runtime_contract_version": RUNTIME_CONTRACT_VERSION}
        config = {
            **metadata, "evaluator_type": mode, "objective": objective, "template_family": family,
            "rubric_summary": summary, "quality_dimensions": dimensions, "hard_constraints": spec.get("hard_constraints", []),
            "model": model, "dataset": dataset, "backend": backend, "api_base": api_base,
            "api_fallback": api_fallback, "api_fallback_model": api_fallback_model, "max_concurrency": max_concurrency,
        }
        return (f"#!/usr/bin/env python3\nMODEL = {model!r}\nEVALUATOR_METADATA = {metadata!r}\n"
                f"CONFIG = {config!r}\n\n\n" + _RUNTIME_MAIN)

    script = (f"import json\n\nSEED_LENGTH = {len(seed)}\nOBJECTIVE = {objective!r}\n"
              f"TEMPLATE_FAMILY = {family!r}\nRUBRIC_SUMMARY = {summary!r}\nQUALITY_DIMENSIONS = {dimensions!r}\n"
              f"DATASET_MODE = {dataset!r}\nHTTP_MODE = {mode == 'http'!r}\n\n\n" + _LOCAL_SCORER + "\n\n")
    if mode == "http":
        return "#!/usr/bin/env python3\n" + script + _HTTP
    return _COMMAND_START + script + _COMMAND + "PY\n"
