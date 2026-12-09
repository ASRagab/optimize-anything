import difflib
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path


def _timestamped_run_dir(run_dir):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return str(Path(run_dir).expanduser() / f"run-{stamp}")


def _artifact_text(value):
    return value if isinstance(value, str) else json.dumps(value)


def _save_run_dir(*, run_dir, seed, best_artifact, summary):
    directory = Path(run_dir).expanduser()
    try:
        directory.mkdir(exist_ok=True, parents=True)
        for filename, value in (
            ("seed.txt", seed),
            ("best_artifact.txt", best_artifact),
        ):
            (directory / filename).write_text(_artifact_text(value))
        (directory / "summary.json").write_text(json.dumps(summary, default=str, indent=2))
    except OSError as exc:
        print(f"Warning: failed to write run-dir '{directory}': {exc}", file=sys.stderr)
        return None
    return str(directory)


def _copy_cache_from_run(source_run_dir, target_run_dir):
    source = Path(source_run_dir).expanduser()
    if not source.is_dir():
        return f"--cache-from directory does not exist: {source}"
    cache = source / "fitness_cache"
    if not cache.is_dir():
        return f"no fitness_cache found in --cache-from directory: {cache}"
    destination = Path(target_run_dir).expanduser()
    try:
        destination.mkdir(exist_ok=True, parents=True)
        shutil.copytree(cache, destination / cache.name, dirs_exist_ok=True)
    except OSError as exc:
        return f"failed to copy cache from '{cache}' to '{destination / cache.name}': {exc}"
    return None


def _print_optimize_diff(seed, best_artifact, *, file=None):
    if seed is None:
        print("(no diff: seedless mode has no seed artifact)", file=file)
        return
    before, after = (text.splitlines(keepends=True) for text in (seed, _artifact_text(best_artifact)))
    diff = "".join(difflib.unified_diff(before, after, "seed", "optimized"))
    if diff:
        print(f"\n--- diff: seed vs optimized ---\n{diff}--- end diff ---", file=file)
    else:
        print("(no diff: seed and optimized artifact are identical)", file=file)


def _print_judge_plateau_advisory(*, judge_model, proposer_model, has_intake, file=None):
    print("\nPlateau detected with LLM judge. Suggestions:", file=file)
    print(f"  1. Run `optimize-anything analyze <artifact> --judge-model {judge_model} --objective <objective>` to discover quality dimensions", file=file)
    advice = (f"Consider a stronger --model (current: {proposer_model})" if proposer_model
              else "Try specifying --model with a stronger proposer LLM")
    print(f"  2. {advice}", file=file)
    if not has_intake:
        print("  3. Try --intake-json with quality_dimensions for more granular scoring", file=file)
