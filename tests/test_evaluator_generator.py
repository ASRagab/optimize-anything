"""Tests for evaluator generator."""
import builtins
import io
import json
import subprocess
import sys
from types import SimpleNamespace
from pathlib import Path
from typing import Any

import pytest

from optimize_anything.evaluator_generator import generate_evaluator_script
from optimize_anything import evaluator_runtime


@pytest.mark.parametrize("evaluator_type", ["judge", "composite"])
def test_generated_python_evaluator_compiles(evaluator_type: str) -> None:
    script = generate_evaluator_script(
        seed="hello",
        objective="score quality",
        evaluator_type=evaluator_type,
    )

    compile(script, f"<generated-{evaluator_type}-evaluator>", "exec")


@pytest.mark.parametrize("evaluator_type", ["judge", "composite"])
def test_generated_python_evaluator_reports_missing_key_offline(
    evaluator_type: str,
    tmp_path: Path,
) -> None:
    script = generate_evaluator_script(
        seed="hello",
        objective="score quality",
        evaluator_type=evaluator_type,
    )
    script_path = tmp_path / f"{evaluator_type}_evaluator.py"
    script_path.write_text(script, encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, str(script_path)],
        input=json.dumps({"candidate": "hello"}),
        capture_output=True,
        text=True,
        check=True,
        env={"PYTHON_DOTENV_DISABLED": "1"},
    )

    result = json.loads(proc.stdout)
    assert result["error"] == "missing_api_key"


@pytest.mark.parametrize(
    ("model", "environment_key", "expected"),
    [
        ("openai/gpt-5.6-luna", "ANTHROPIC_API_KEY", False),
        ("gemini/gemini-3.6-flash", "GOOGLE_API_KEY", True),
    ],
)
def test_generated_judge_validates_selected_provider_environment(
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    environment_key: str,
    expected: bool,
) -> None:
    """R13/R5: the runtime must check the selected provider's credentials, not a
    hard-coded vendor, before an API judge call — otherwise users of other
    providers get a false missing-key error or a doomed provider call."""
    for name in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENROUTER_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.setenv(environment_key, "provider-key")
    script = generate_evaluator_script(
        seed="hello",
        objective="score quality",
        evaluator_type="judge",
        model=model,
    )
    namespace: dict[str, Any] = {"__name__": "generated_evaluator"}
    exec(compile(script, "<generated-judge-evaluator>", "exec"), namespace)
    dispatched = []

    class Backend:
        def complete(self, request):
            dispatched.append(request)
            return SimpleNamespace(structured={"score": 0.5, "reasoning": "ok"})

    output = io.StringIO()
    evaluator_runtime.run_generated_evaluator(
        namespace["CONFIG"],
        backend_resolver=lambda config, *, role: Backend(),
        input_stream=io.StringIO(json.dumps({"candidate": "hello"}) + "\n"),
        output_stream=output,
    )

    result = json.loads(output.getvalue())
    assert (result.get("error") != "missing_api_key") is expected
    assert bool(dispatched) is expected


def test_generated_judge_uses_provider_sampling_defaults() -> None:
    script = generate_evaluator_script(
        seed="hello",
        objective="score quality",
        evaluator_type="judge",
    )
    assert "temperature=" not in script


def test_generated_wrapper_runs_json_lines_through_installed_runtime(monkeypatch):
    script = generate_evaluator_script(
        seed="hello", objective="score quality", evaluator_type="judge",
        dataset=True, backend="codex",
        intake={"hard_constraints": ["No invented facts"]},
    )
    prompts = []

    class Backend:
        def complete(self, request):
            prompts.append(request.prompt)
            return SimpleNamespace(structured={"score": 0.7, "reasoning": "Useful"})

    monkeypatch.setattr(evaluator_runtime, "_resolve_backend", lambda config, *, role: Backend())
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(
        json.dumps({"candidate": "Answer", "example": {"expected": "Fact"}}) + "\n"
    ))
    monkeypatch.setattr(sys, "stdout", output)
    namespace = {"__name__": "generated_evaluator"}
    exec(compile(script, "<generated-evaluator>", "exec"), namespace)

    assert namespace["EVALUATOR_METADATA"]["min_runtime_contract_version"] == 1
    assert namespace["main"]() == 0
    assert json.loads(output.getvalue())["score"] == 0.7
    assert "No invented facts" in prompts[0]
    assert '"expected": "Fact"' in prompts[0]


def test_generated_wrapper_reports_missing_installed_runtime(monkeypatch):
    script = generate_evaluator_script(
        seed="hello", objective="score quality", backend="codex",
    )
    namespace = {"__name__": "generated_evaluator"}
    exec(compile(script, "<generated-evaluator>", "exec"), namespace)
    original_import = builtins.__import__

    def missing_runtime(name, *args, **kwargs):
        if name == "optimize_anything.evaluator_runtime":
            raise ImportError("runtime unavailable")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing_runtime)
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"candidate": "one"}\n'))
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)

    assert namespace["main"]() == 0
    result = json.loads(output.getvalue())
    assert result["score"] == 0.0
    assert result["error"] == "runtime_unavailable"
    assert "install or upgrade" in result["reasoning"].lower()


class TestGenerateEvaluatorScript:
    def test_command_evaluator_is_bash(self):
        script = generate_evaluator_script(seed="hello", objective="improve clarity", evaluator_type="command")
        assert script.startswith("#!/usr/bin/env bash")

    def test_command_evaluator_contains_objective(self):
        script = generate_evaluator_script(seed="hello", objective="improve clarity", evaluator_type="command")
        assert "improve clarity" in script

    def test_command_evaluator_contains_seed_length(self):
        script = generate_evaluator_script(seed="hello world", objective="test", evaluator_type="command")
        assert "11" in script  # len("hello world")

    def test_http_evaluator_is_python(self):
        script = generate_evaluator_script(seed="hello", objective="test", evaluator_type="http")
        assert "#!/usr/bin/env python3" in script

    def test_http_evaluator_has_server(self):
        script = generate_evaluator_script(seed="hello", objective="test", evaluator_type="http")
        assert "HTTPServer" in script
        assert "8000" in script

    def test_default_is_judge(self):
        """R13: default API judges use the installed runtime without embedding LiteLLM."""
        script = generate_evaluator_script(seed="x", objective="y")
        assert script.startswith("#!/usr/bin/env python3")
        assert "run_generated_evaluator" in script
        assert "litellm" not in script

    def test_default_api_composite_uses_runtime(self):
        """R13: composite wrappers also contain no direct LiteLLM import."""
        script = generate_evaluator_script(seed="x", objective="y", evaluator_type="composite")
        assert "run_generated_evaluator" in script
        assert "litellm" not in script

    def test_judge_evaluator_contains_runtime_config_and_objective(self):
        objective = "assess clarity and usefulness"
        script = generate_evaluator_script(
            seed="hello", objective=objective, evaluator_type="judge", backend="codex",
        )
        assert "litellm" not in script
        assert "runtime_contract_version" in script
        assert objective in script

    def test_default_judge_uses_current_evaluator_model(self) -> None:
        script = generate_evaluator_script(
            seed="hello",
            objective="score quality",
            evaluator_type="judge",
        )
        assert "MODEL = 'openai/gpt-5.6-luna'" in script

    def test_default_composite_uses_current_evaluator_model(self) -> None:
        script = generate_evaluator_script(
            seed="hello",
            objective="score quality",
            evaluator_type="composite",
        )
        assert "MODEL = 'openai/gpt-5.6-luna'" in script

    def test_judge_evaluator_embeds_backend_and_fallback_configuration(self):
        script = generate_evaluator_script(
            seed="hello", objective="test", evaluator_type="judge",
            backend="codex", api_fallback=False, max_concurrency=2,
        )
        assert "'backend': 'codex'" in script
        assert "'api_fallback': False" in script
        assert "'max_concurrency': 2" in script

    def test_objective_with_quotes_is_safe_in_command_script(self, tmp_path: Path):
        objective = 'Improve "install docs"\nfor O\'Reilly users'
        script = generate_evaluator_script(seed="hello", objective=objective, evaluator_type="command")

        script_path = tmp_path / "eval.sh"
        script_path.write_text(script)
        script_path.chmod(0o755)

        proc = subprocess.run(
            [str(script_path)],
            input=json.dumps({"candidate": "hello world"}),
            capture_output=True,
            text=True,
            check=True,
        )
        result = json.loads(proc.stdout)
        assert result["objective"] == objective

    def test_objective_with_quotes_is_safe_in_http_script(self):
        objective = 'Keep "BigQuery" SQL safe for O\'Reilly'
        script = generate_evaluator_script(
            seed="select * from table",
            objective=objective,
            evaluator_type="http",
        )
        assert f"OBJECTIVE = {objective!r}" in script

    def test_command_script_handles_large_candidate(self, tmp_path: Path):
        script = generate_evaluator_script(seed="hello", objective="test", evaluator_type="command")
        script_path = tmp_path / "eval.sh"
        script_path.write_text(script)
        script_path.chmod(0o755)

        large_candidate = "x" * 200_000
        proc = subprocess.run(
            [str(script_path)],
            input=json.dumps({"candidate": large_candidate}),
            capture_output=True,
            text=True,
            check=True,
        )
        result = json.loads(proc.stdout)
        assert result["length"] == 200_000

    def test_command_script_includes_diagnostics_keys(self):
        script = generate_evaluator_script(
            seed="hello",
            objective="test",
            evaluator_type="command",
            intake={
                "artifact_class": "instructional_content",
                "rubric_summary": "Prioritize clarity and examples",
            },
        )
        assert "template_family" in script
        assert "rubric_summary" in script
        assert "objective" in script

    def test_intake_selects_template_family_categories(self):
        instructional = generate_evaluator_script(
            seed="hello",
            objective="test",
            evaluator_type="command",
            intake={"artifact_class": "instructional_content"},
        )
        instruction_artifact = generate_evaluator_script(
            seed="hello",
            objective="test",
            evaluator_type="command",
            intake={"artifact_class": "instruction_artifact"},
        )
        executable = generate_evaluator_script(
            seed="hello",
            objective="test",
            evaluator_type="command",
            intake={"artifact_class": "executable_analytical"},
        )
        fallback = generate_evaluator_script(
            seed="hello",
            objective="test",
            evaluator_type="command",
            intake={"artifact_class": "unknown_type"},
        )

        assert "TEMPLATE_FAMILY = 'instructional_content'" in instructional
        assert "TEMPLATE_FAMILY = 'instruction_artifact'" in instruction_artifact
        assert "TEMPLATE_FAMILY = 'executable_analytical'" in executable
        assert "TEMPLATE_FAMILY = 'general_text'" in fallback

    def test_intake_quality_dimensions_are_embedded(self):
        script = generate_evaluator_script(
            seed="hello",
            objective="test",
            evaluator_type="command",
            intake={
                "quality_dimensions": [
                    {"name": "accuracy", "weight": 0.7},
                    {"name": "clarity", "weight": 0.3},
                ]
            },
        )
        assert "QUALITY_DIMENSIONS = [('accuracy', 0.7), ('clarity', 0.3)]" in script

    def test_subscription_composite_evaluator_has_constraints_and_judge(self):
        script = generate_evaluator_script(
            seed="hello", objective="test", evaluator_type="composite", backend="codex",
        )
        assert "'evaluator_type': 'composite'" in script
        assert "run_generated_evaluator" in script
        assert "litellm" not in script

    def test_dataset_flag_adds_example_extraction_for_all_types(self):
        for ev_type in ["judge", "command", "http", "composite"]:
            script = generate_evaluator_script(
                seed="hello",
                objective="test",
                evaluator_type=ev_type,
                dataset=True,
                backend="codex" if ev_type in {"judge", "composite"} else "api",
            )
            if ev_type in {"judge", "composite"}:
                assert "'dataset': True" in script
            else:
                assert "example" in script
                assert "data.get(\"example\")" in script
