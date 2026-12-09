import json
from pathlib import Path
import shlex
import shutil
import subprocess


_PROBE = {"_protocol_version": 2, "candidate": "__optimize_anything_preflight__"}
_INTERPRETERS = {"bash", "sh", "zsh", "python", "python3", "node", "ruby", "perl"}


def _validate_evaluator_payload(result: object, score_range: str = "unit") -> str | None:
    from .evaluators import validate_evaluator_payload

    return validate_evaluator_payload(result, score_range=score_range)


def _check_command_paths(command, directory, cwd):
    executable = command[0]
    if cwd is not None:
        if not directory.exists():
            return f"evaluator cwd does not exist: {cwd}"
        if not directory.is_dir():
            return f"evaluator cwd is not a directory: {cwd}"
    if "/" in executable:
        target = directory / Path(executable).expanduser()
        if not target.exists():
            return f"command executable path not found: {executable}"
        if target.is_dir():
            return f"command executable is a directory: {executable}"
    elif not shutil.which(executable):
        return f"command executable not found in PATH: {executable}"

    if len(command) > 1 and Path(executable).name.lower() in _INTERPRETERS:
        script = command[1]
        if not script.startswith("-"):
            target = directory / Path(script).expanduser()
            if not target.exists():
                return f"script path not found: {script}. Use a correct relative path or set --evaluator-cwd."
            if target.is_dir():
                return f"script path is a directory: {script}"
    return None


def _preflight_command_evaluator(command: list[str], *, cwd: str | None, score_range: str = "unit") -> str | None:
    directory = Path.cwd() / Path(cwd).expanduser() if cwd is not None else Path.cwd()

    def failure(detail):
        return f"Error: evaluator preflight failed for command '{shlex.join(command)}' (cwd: {cwd or Path.cwd()}): {detail}"

    problem = _check_command_paths(command, directory, cwd)
    if problem:
        return failure(problem)
    try:
        completed = subprocess.run(
            command, input=json.dumps(_PROBE), cwd=str(directory) if cwd is not None else None,
            text=True, capture_output=True, timeout=10.0,
        )
    except FileNotFoundError:
        return failure(f"command executable not found: {command[0]}")
    except subprocess.TimeoutExpired:
        return failure("command timed out during preflight after 10.0s")
    if completed.returncode:
        detail = f"command exited with code {completed.returncode}"
        stderr = completed.stderr.strip()[:300]
        return failure(f"{detail}; stderr: {stderr}" if stderr else detail)
    output = completed.stdout.strip()
    try:
        parsed = json.loads(output)
    except json.JSONDecodeError as error:
        return failure(f"stdout is not valid JSON: {error.msg}; stdout: {output[:300] or '<empty stdout>'}")
    problem = _validate_evaluator_payload(parsed, score_range)
    return failure(problem) if problem is not None else None


def _preflight_http_evaluator(url: str, *, timeout: float = 10.0, score_range: str = "unit") -> str | None:
    import httpx

    prefix = "Error: HTTP evaluator preflight"
    location = f"(url: {url})"
    try:
        response = httpx.post(url, json=_PROBE.copy(), timeout=timeout)
        response.raise_for_status()
    except httpx.TimeoutException:
        return f"{prefix} timed out after {timeout}s {location}"
    except httpx.HTTPStatusError as error:
        return f"{prefix} returned HTTP {error.response.status_code} {location}"
    except httpx.ConnectError:
        return f"{prefix} failed — connection refused {location}. Is the evaluator server running?"
    except httpx.RequestError as error:
        return f"{prefix} request failed {location}: {error}"
    try:
        parsed = response.json()
    except ValueError:
        return f"{prefix} returned non-JSON response {location}: {response.text[:300] or '<empty body>'}"
    problem = _validate_evaluator_payload(parsed, score_range)
    return f"{prefix} response invalid {location}: {problem}" if problem is not None else None
