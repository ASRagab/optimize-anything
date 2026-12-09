from __future__ import annotations

import importlib
import json
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from .base import (
    AuthenticationError, BackendStatus, BackendUnavailable, Cancelled, CompletionRequest,
    CompletionResult, ConfigurationError, InvalidResponse, RateLimitError, Timeout, Usage,
    _result, _started, validate_capabilities,
)
from .schema import (
    MAX_OUTPUT_BYTES, MAX_PROMPT_BYTES, SUBSCRIPTION_CAPABILITIES, subscription_model,
    subscription_output, subscription_prompt, subscription_schema,
)

_SDK_VERSION = '0.156.0'
_DISABLED_FEATURES = (
    'shell_tool', 'unified_exec', 'code_mode_host', 'view_image', 'multi_agent_v2', 'multi_agent',
    'apps', 'plugins', 'plugin_sharing', 'remote_plugin', 'computer_use', 'image_generation',
    'browser_use', 'browser_use_external', 'in_app_browser', 'workspace_dependencies',
    'skill_mcp_dependency_install',
)
_ISOLATION = (
    'project_doc_max_bytes=0', 'project_doc_fallback_filenames=[]', 'web_search="disabled"',
    'model_max_output_tokens=8192', *(f'features.{name}=false' for name in _DISABLED_FEATURES),
    'include_apply_patch_tool=false', 'mcp_servers={}',
)


def _load_sdk():
    try:
        return importlib.import_module('openai_codex')
    except ImportError:
        raise BackendUnavailable("Install the Codex backend with `pip install 'optimize-anything[codex]'`") from None


def _verify_account(client):
    try:
        status = client.account()
    except Exception:
        raise BackendUnavailable('Could not verify saved Codex authentication') from None
    account = getattr(status, 'account', None)
    identity = getattr(account, 'root', account)
    if getattr(identity, 'type', None) != 'chatgpt':
        raise AuthenticationError('Sign in to Codex through ChatGPT with `codex login`')


def _run_turn(handle, timeout):
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='codex-turn')
    try:
        pending = pool.submit(handle.run)
        try:
            return pending.result(timeout=timeout or 120)
        except FutureTimeout:
            with suppress(Exception):
                handle.interrupt()
            with suppress(Exception):
                pending.result(timeout=5)
            raise Timeout('Codex completion timed out') from None
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _text(result):
    status = getattr(result, 'status', None)
    state = getattr(status, 'value', status)
    if state == 'interrupted':
        raise Cancelled('Codex turn was cancelled')
    if state != 'completed' or getattr(result, 'error', None) is not None:
        raise BackendUnavailable('Codex turn did not complete')
    text = getattr(result, 'final_response', None)
    if not isinstance(text, str) or not text:
        raise InvalidResponse('Codex omitted completion text')
    if len(text.encode('utf-8')) > MAX_OUTPUT_BYTES:
        raise InvalidResponse('Codex output exceeded the configured limit')
    return text


def _usage(result):
    total = getattr(getattr(result, 'usage', None), 'total', None)
    if total is None:
        return None
    return Usage(getattr(total, 'input_tokens', None), getattr(total, 'output_tokens', None),
                 getattr(total, 'total_tokens', None))


class CodexSdkBackend:
    capabilities = SUBSCRIPTION_CAPABILITIES

    def __init__(self, *, model: str | None = None, sdk_module: Any = None, auth_path: Path | None = None) -> None:
        self.model = model
        self._sdk_module = sdk_module
        saved_dir = Path(os.getenv('CODEX_HOME', str(Path.home() / '.codex')))
        self._auth_path = auth_path or saved_dir / 'auth.json'

    def _module(self):
        sdk = _load_sdk() if self._sdk_module is None else self._sdk_module
        if getattr(sdk, '__version__', None) != _SDK_VERSION:
            raise BackendUnavailable(f'Codex SDK {_SDK_VERSION} is required for the isolation profile')
        if not all(hasattr(sdk, control) for control in ('Codex', 'CodexConfig', 'Sandbox', 'ApprovalMode')):
            raise BackendUnavailable('Codex SDK lacks required isolation controls')
        if not (hasattr(sdk.Sandbox, 'read_only') and hasattr(sdk.ApprovalMode, 'deny_all')):
            raise BackendUnavailable('Codex SDK lacks read-only or deny-all controls')
        return sdk

    @contextmanager
    def _isolated_client(self, sdk, *, preflight=False):
        prefix = 'optimize-codex-preflight-' if preflight else 'optimize-codex-'
        with tempfile.TemporaryDirectory(prefix=prefix) as workspace, tempfile.TemporaryDirectory(
            prefix='optimize-codex-home-',
        ) as private_home:
            if not preflight and any(Path(workspace).iterdir()):
                raise BackendUnavailable('Codex workspace was not empty')
            login = self._auth_path
            if login.is_symlink() or not login.is_file():
                raise BackendUnavailable('Saved Codex login was not found; run `codex login`')
            Path(private_home, 'auth.json').symlink_to(login)
            env = {'CODEX_HOME': private_home, 'CODEX_API_KEY': '', 'OPENAI_API_KEY': ''}
            settings = sdk.CodexConfig(cwd=workspace, config_overrides=_ISOLATION, env=env)
            with sdk.Codex(config=settings) as client:
                _verify_account(client)
                yield client, workspace

    def preflight(self) -> BackendStatus:
        sdk = self._module()
        try:
            with self._isolated_client(sdk, preflight=True):
                pass
        except (BackendUnavailable, AuthenticationError):
            raise
        except Exception:
            raise BackendUnavailable('Codex isolation preflight failed') from None
        return BackendStatus(ready=True, backend='codex', auth_class='subscription', auth_source='chatgpt')

    def _invoke(self, sdk, prompt, model, schema, timeout):
        actual_model = model
        try:
            with self._isolated_client(sdk) as (client, workspace):
                if model is None:
                    try:
                        catalog = client.models()
                    except Exception:
                        raise BackendUnavailable(
                            'Could not retrieve the Codex model catalog; select an explicit Codex model'
                        ) from None
                    model = next((item.model for item in catalog.data if item.is_default), None)
                    if not model:
                        raise BackendUnavailable(
                            'Codex catalog has no default model; select an explicit Codex model'
                        )
                    actual_model = model
                isolation = dict(sandbox=sdk.Sandbox.read_only, approval_mode=sdk.ApprovalMode.deny_all)
                thread = client.thread_start(
                    **isolation, cwd=workspace, ephemeral=True, model=model,
                    base_instructions='Return only the requested answer. Do not use tools.',
                    developer_instructions='Do not access files, network tools, or external services.',
                    config=dict(project_doc_max_bytes=0, web_search='disabled'),
                )
                result = _run_turn(thread.turn(prompt, output_schema=schema, **isolation), timeout)
                with suppress(Exception):
                    actual_model = getattr(thread.read().thread, 'model', None) or model
        except (BackendUnavailable, AuthenticationError, Timeout):
            raise
        except Exception as exc:
            busy = getattr(sdk, 'ServerBusyError', ())
            if isinstance(exc, busy):
                raise RateLimitError('Codex is temporarily rate limited') from None
            try:
                details = json.loads(str(exc))
            except (ValueError, TypeError):
                details = None
            if isinstance(details, dict) and isinstance(details.get('error'), dict):
                if details['error'].get('code') == 'model_not_found':
                    raise BackendUnavailable(
                        'Codex model is not available to this account; select an explicit available Codex model'
                    ) from None
            raise BackendUnavailable('Codex completion failed') from None
        return result, actual_model

    def complete(self, request: CompletionRequest) -> CompletionResult:
        validate_capabilities(request, self.capabilities)
        sdk = self._module()
        model = subscription_model('Codex', request.model or self.model)
        schema = subscription_schema(request.output_schema)
        prompt = subscription_prompt(request)
        if len(prompt.encode('utf-8')) > MAX_PROMPT_BYTES:
            raise ConfigurationError('Codex input exceeds the supported size')
        timing = _started()
        result, actual_model = self._invoke(sdk, prompt, model, schema, request.timeout_seconds)
        text = _text(result)
        structured = None if schema is None else subscription_output('Codex', text, schema)
        return _result(request, 'codex', model, text, timing=timing, auth_source='chatgpt',
                       actual_model=actual_model, structured=structured, usage=_usage(result))
