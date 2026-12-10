from __future__ import annotations

import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Sequence

from .base import (
    AuthenticationError, BackendStatus, BackendUnavailable, CompletionRequest, CompletionResult,
    ConfigurationError, InvalidResponse, Timeout, Usage, _result, _started, validate_capabilities,
)
from .schema import (
    MAX_OUTPUT_BYTES, MAX_PROMPT_BYTES, SUBSCRIPTION_CAPABILITIES, subscription_model,
    subscription_output, subscription_prompt, subscription_schema,
)

_AUTH_FAILURE = 'Sign in to Claude Code with a Claude subscription'
_OUTPUT_SCHEMA = dict(type='object', properties=dict(payload=dict(type='string')),
                      required=['payload'], additionalProperties=False)
_HELP_FLAGS = ('--tools', '--disable-slash-commands', '--strict-mcp-config', '--mcp-config',
               '--no-session-persistence', '--output-format', '--json-schema', '--permission-prompts')
_AUTH_ENV_NAMES = {'CLAUDECODE', 'API_KEY_HELPER'}
_AUTH_ENV_PREFIXES = ('ANTHROPIC_', 'CLAUDE_CODE_', 'AWS_', 'GOOGLE_', 'CLOUDSDK_', 'GCP_',
                      'VERTEX_', 'BEDROCK_', 'AZURE_', 'FOUNDRY_')


@dataclass(frozen=True)
class _ProcessOutput:
    returncode: int
    stdout: bytes
    stderr: bytes


def _terminate(process):
    def send(sig, fallback):
        try:
            os.killpg(process.pid, sig)
        except PermissionError:
            if sig != getattr(signal, 'SIGKILL', None):
                raise
            # macOS can report EPERM while an exited group is disappearing.
            # Probe only: another destructive signal could target a reused group ID.
            for _ in range(4):
                time.sleep(0.01)
                try:
                    os.killpg(process.pid, 0)
                except ProcessLookupError:
                    if process.poll() is None:
                        fallback()
                    return
                except PermissionError:
                    continue
                raise
            raise
        except (AttributeError, ProcessLookupError):
            if process.poll() is None:
                fallback()

    send(signal.SIGTERM, process.terminate)
    with suppress(subprocess.TimeoutExpired):
        process.wait(timeout=2)
    send(getattr(signal, 'SIGKILL', signal.SIGTERM), process.kill)
    if process.poll() is None:
        process.wait(timeout=2)


def _remaining(deadline):
    interval = deadline - time.monotonic()
    if interval <= 0:
        raise Timeout('Claude completion timed out')
    return interval


def _run_bounded(
    argv: Sequence[str], *, stdin: bytes, env: Mapping[str, str], cwd: str,
    timeout: float, max_output: int,
) -> _ProcessOutput:
    pipe = subprocess.PIPE
    with subprocess.Popen(argv, stdin=pipe, stdout=pipe, stderr=pipe,
                          cwd=cwd, env=env, start_new_session=True) as process:
        deadline = time.monotonic() + timeout
        assert process.stdin is not None and process.stdout is not None and process.stderr is not None
        streams = {stream.fileno(): stream for stream in (process.stdin, process.stdout, process.stderr)}
        stdout_fd, stderr_fd = process.stdout.fileno(), process.stderr.fileno()
        output = {stdout_fd: bytearray(), stderr_fd: bytearray()}
        pending = memoryview(stdin)
        size = 0
        try:
            with selectors.DefaultSelector() as poller:
                for fd in output:
                    os.set_blocking(fd, False)
                    poller.register(fd, selectors.EVENT_READ)
                if pending:
                    os.set_blocking(process.stdin.fileno(), False)
                    poller.register(process.stdin, selectors.EVENT_WRITE)
                else:
                    process.stdin.close()
                while poller.get_map():
                    for key, mode in poller.select(min(_remaining(deadline), 0.25)):
                        if mode == selectors.EVENT_WRITE:
                            try:
                                pending = pending[os.write(key.fd, pending[:65536]):]
                            except BrokenPipeError:
                                pending = pending[:0]
                            except BlockingIOError:
                                continue
                            keep_open = bool(pending)
                        else:
                            try:
                                data = os.read(key.fd, 65536)
                            except BlockingIOError:
                                continue
                            size += len(data)
                            if size > max_output:
                                raise InvalidResponse('Claude output exceeded the configured limit')
                            output[key.fd].extend(data)
                            keep_open = bool(data)
                        if not keep_open:
                            poller.unregister(key.fd)
                            streams[key.fd].close()
            try:
                code = process.wait(timeout=_remaining(deadline))
            except subprocess.TimeoutExpired:
                raise Timeout('Claude completion timed out') from None
            return _ProcessOutput(code, bytes(output[stdout_fd]), bytes(output[stderr_fd]))
        finally:
            _terminate(process)


def _safe_environment(environ):
    result = {}
    for name, value in environ.items():
        upper_name = name.upper()
        if upper_name not in _AUTH_ENV_NAMES and not upper_name.startswith(_AUTH_ENV_PREFIXES):
            result[name] = value
    return result


def _read_response(raw, message, error_type):
    try:
        return json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise error_type(message) from None


class ClaudeCliBackend:
    capabilities = SUBSCRIPTION_CAPABILITIES

    def __init__(
        self, *, executable: str = 'claude', model: str | None = None,
        runner: Callable[..., _ProcessOutput] = _run_bounded, environ: Mapping[str, str] | None = None,
    ) -> None:
        self.executable, self.model = executable, model
        self._runner, self._environ = runner, environ

    def _run(self, args, *, cwd, stdin=b'', timeout=10, max_output=65536):
        environ = os.environ if self._environ is None else self._environ
        try:
            return self._runner(args, cwd=cwd, stdin=stdin, env=_safe_environment(environ),
                                timeout=timeout, max_output=max_output)
        except (OSError, subprocess.SubprocessError):
            raise BackendUnavailable('Claude Code could not be started') from None

    def preflight(self) -> BackendStatus:
        executable = self.executable if os.sep in self.executable else shutil.which(self.executable)
        if executable is None or not Path(executable).is_file():
            raise BackendUnavailable('Install Claude Code and sign in with `claude auth login`')
        with tempfile.TemporaryDirectory(prefix='optimize-claude-preflight-') as directory:
            version = self._run([executable, '--version'], cwd=directory)
            numeric = re.search(rb'(\d+)\.(\d+)\.(\d+)', version.stdout)
            if not numeric or version.returncode or tuple(int(part) for part in numeric.groups()) < (2, 1, 278):
                raise BackendUnavailable('Claude Code 2.1.278 or newer is required')
            help_info = self._run([executable, '--help'], cwd=directory)
            text = help_info.stdout.decode(errors='replace')
            if help_info.returncode or not all(flag in text for flag in _HELP_FLAGS):
                raise BackendUnavailable('Claude Code lacks required isolation flags')
            login = self._run([executable, 'auth', 'status'], cwd=directory)
        if login.returncode != 0:
            raise AuthenticationError(_AUTH_FAILURE)
        account = _read_response(login.stdout, 'Claude auth status was not valid JSON', BackendUnavailable)
        if not (isinstance(account, dict) and account.get('loggedIn')):
            raise AuthenticationError(_AUTH_FAILURE)
        if (account.get('authMethod'), account.get('apiProvider')) != ('claude.ai', 'firstParty'):
            raise AuthenticationError('Claude Code is not using a Claude subscription')
        return BackendStatus(ready=True, backend='claude', auth_class='subscription', auth_source='claude_subscription')

    def _invoke(self, prompt, model, schema, timeout):
        with tempfile.TemporaryDirectory(prefix='optimize-claude-') as directory:
            config = Path(directory, 'mcp.json')
            descriptor = os.open(config, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(b'{"mcpServers":{}}')
            args = [self.executable, '-p', '--safe-mode', '--tools', '', '--disable-slash-commands',
                    '--strict-mcp-config', '--mcp-config', str(config), '--no-session-persistence',
                    '--permission-mode', 'dontAsk', '--permission-prompts', 'none', '--no-chrome',
                    '--output-format', 'json']
            if model:
                args += ['--model', model]
            if schema is not None:
                args += ['--json-schema', json.dumps(_OUTPUT_SCHEMA, separators=(',', ':'))]
            return self._run(args, cwd=directory, stdin=prompt, timeout=timeout or 120, max_output=MAX_OUTPUT_BYTES)

    def complete(self, request: CompletionRequest) -> CompletionResult:
        validate_capabilities(request, self.capabilities)
        model = subscription_model('Claude', request.model or self.model)
        schema = subscription_schema(request.output_schema)
        prompt = subscription_prompt(request)
        if schema is not None:
            serialized = json.dumps(schema, ensure_ascii=False)
            prompt = f'{prompt}\n\nReturn a JSON value matching this schema inside the payload string:\n{serialized}'
        raw_prompt = prompt.encode('utf-8')
        if len(raw_prompt) > MAX_PROMPT_BYTES:
            raise ConfigurationError('Claude input exceeds the supported size')
        self.preflight()
        timing = _started()
        output = self._invoke(raw_prompt, model, schema, request.timeout_seconds)
        if output.returncode != 0:
            raise BackendUnavailable('Claude completion failed')
        response = _read_response(output.stdout, 'Claude returned malformed JSON', InvalidResponse)
        if not isinstance(response, dict) or response.get('is_error'):
            raise InvalidResponse('Claude returned an invalid completion')
        structured = None
        if schema is None:
            text = response.get('result')
            if not isinstance(text, str) or not text:
                raise InvalidResponse('Claude omitted completion text')
        else:
            wrapper = response.get('structured_output')
            payload = wrapper.get('payload') if isinstance(wrapper, dict) else None
            if not isinstance(payload, str):
                raise InvalidResponse('Claude omitted structured output')
            structured = subscription_output('Claude', payload, schema)
            text = json.dumps(structured, ensure_ascii=False)
        usage_data = response.get('usage') or {}
        usage = None
        if isinstance(usage_data, dict):
            usage = Usage(usage_data.get('input_tokens'), usage_data.get('output_tokens'))
        return _result(request, 'claude', model, text, timing=timing, auth_source='claude_subscription',
                       actual_model=response.get('model') or model, structured=structured, usage=usage)
