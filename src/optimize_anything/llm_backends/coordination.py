from __future__ import annotations

import fcntl
import json
import math
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping, get_args
from uuid import uuid4

from .base import ConfigurationError, Role, Timeout
from .provenance import EVENT_KEYS

COORDINATION_DIR_ENV = 'OPTIMIZE_ANYTHING_COORDINATION_DIR'
COORDINATION_ID_ENV = 'OPTIMIZE_ANYTHING_COORDINATION_ID'
_PROVIDERS = ('codex', 'claude')
_SAFE_VALUE = re.compile(r'[A-Za-z0-9_./:+@-]{1,128}')
_MAX_EVENT_BYTES = 4096
_MAX_LOG_BYTES = 1 << 20


class _SlotLease:
    def __init__(self, fd):
        self._fd = fd

    def release(self) -> None:
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.release()


def _check_provider(provider):
    if provider not in _PROVIDERS:
        raise ConfigurationError('unsupported subscription provider')


def _safe_value(value):
    if isinstance(value, str):
        return _SAFE_VALUE.fullmatch(value) is not None
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class RunCoordinator:
    def __init__(self, path: Path, *, owner: bool = False) -> None:
        try:
            info = path.lstat()
        except OSError as exc:
            raise ConfigurationError('coordination directory is unavailable') from exc
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ConfigurationError('coordination directory is not private')
        self.path = path
        self._owner = owner
        try:
            data = json.loads((path / 'run.json').read_text())
            self.run_id = data['run_id']
            self.capacities = data['capacities']
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ConfigurationError('invalid coordination directory') from exc

    @classmethod
    def create(
        cls, capacities: Mapping[str, int] | None = None, *,
        max_concurrency: Mapping[str, int] | None = None,
    ) -> RunCoordinator:
        overrides = capacities or max_concurrency or {}
        selected = dict.fromkeys(_PROVIDERS, 1)
        for provider, count in overrides.items():
            if provider not in selected or not isinstance(count, int) or count <= 0:
                raise ConfigurationError('invalid provider capacity')
            selected[provider] = count
        locks = ['state.lock', 'events.lock', 'events.jsonl']
        for provider, count in selected.items():
            if count != 1:
                print(f'Warning: {provider} subscription concurrency set to {count}.', file=sys.stderr)
            locks.extend(f'slot-{provider}-{index}.lock' for index in range(count))
        path = Path(tempfile.mkdtemp(prefix='optimize-anything-run-'))
        try:
            path.chmod(0o700)
            metadata = dict(run_id=uuid4().hex, capacities=selected)
            (path / 'run.json').write_text(json.dumps(metadata))
            (path / 'circuits.json').write_text('{}')
            for name in locks:
                (path / name).touch(mode=0o600)
            return cls(path, owner=True)
        except BaseException:
            shutil.rmtree(path, ignore_errors=True)
            raise

    @classmethod
    def attach(cls, path: str | os.PathLike[str], *, expected_run_id: str | None = None) -> RunCoordinator:
        attached = cls(Path(path))
        if expected_run_id not in (None, attached.run_id):
            raise ConfigurationError('coordination run identifier mismatch')
        return attached

    @classmethod
    def from_environment(cls) -> RunCoordinator | None:
        directory, identity = (os.getenv(key) for key in (COORDINATION_DIR_ENV, COORDINATION_ID_ENV))
        if directory and identity:
            return cls.attach(directory, expected_run_id=identity)
        if directory or identity:
            raise ConfigurationError('incomplete coordination environment')
        return None

    def child_environment(self) -> dict[str, str]:
        return dict(zip((COORDINATION_DIR_ENV, COORDINATION_ID_ENV), (str(self.path), self.run_id)))

    @contextmanager
    def exported_environment(self) -> Iterator[None]:
        exported = self.child_environment()
        old_values = [(name, os.getenv(name)) for name in exported]
        os.environ.update(exported)
        try:
            yield
        finally:
            for name, value in old_values:
                if value is not None:
                    os.environ[name] = value
                else:
                    os.environ.pop(name, None)

    def __enter__(self) -> RunCoordinator:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def close(self) -> None:
        if self._owner:
            shutil.rmtree(self.path)
            self._owner = False

    def _lease(self, name, *, blocking):
        fd = os.open(self.path / name, os.O_RDWR | os.O_NOFOLLOW)
        try:
            flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
            fcntl.flock(fd, flags)
        except BaseException:
            os.close(fd)
            raise
        return _SlotLease(fd)

    def try_acquire_slot(self, provider: str) -> _SlotLease | None:
        _check_provider(provider)
        for index in range(self.capacities[provider]):
            try:
                return self._lease(f'slot-{provider}-{index}.lock', blocking=False)
            except BlockingIOError:
                continue
        return None

    @contextmanager
    def slot(self, provider: str, *, timeout_seconds: float | None = None) -> Iterator[None]:
        start = time.monotonic()
        while (lease := self.try_acquire_slot(provider)) is None:
            if timeout_seconds is not None and time.monotonic() - start >= timeout_seconds:
                raise Timeout('provider slot wait timed out')
            time.sleep(0.02)
        with lease:
            yield

    def circuit_reason(self, provider: str, role: str) -> str | None:
        _check_provider(provider)
        if role not in get_args(Role):
            raise ConfigurationError('unsupported completion role')
        with self._lease('state.lock', blocking=True):
            return json.loads((self.path / 'circuits.json').read_text()).get(f'{provider}:{role}')

    def open_circuit(self, provider: str, role: str, reason: str) -> bool:
        _check_provider(provider)
        if role not in get_args(Role) or _SAFE_VALUE.fullmatch(reason) is None:
            raise ConfigurationError('invalid circuit state')
        with self._lease('state.lock', blocking=True):
            key = f'{provider}:{role}'
            target = self.path / 'circuits.json'
            values = json.loads(target.read_text())
            if key in values:
                return False
            values[key] = reason
            with tempfile.NamedTemporaryFile(mode='w', dir=self.path, delete=False) as output:
                pending = Path(output.name)
                try:
                    json.dump(values, output)
                    output.flush()
                    os.fsync(output.fileno())
                    pending.replace(target)
                finally:
                    pending.unlink(missing_ok=True)
        return True

    def record_event(self, event: Mapping[str, Any]) -> bool:
        record = {'run_id': self.run_id}
        record.update((name, value) for name in EVENT_KEYS if _safe_value(value := event.get(name)))
        raw = (json.dumps(record, sort_keys=True, separators=(',', ':')) + '\n').encode()
        if len(raw) > _MAX_EVENT_BYTES:
            return False
        with self._lease('events.lock', blocking=True):
            path = self.path / 'events.jsonl'
            if path.stat().st_size + len(raw) > _MAX_LOG_BYTES:
                return False
            descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
            with os.fdopen(descriptor, 'ab') as output:
                output.write(raw)
                output.flush()
                os.fsync(output.fileno())
        return True

    def events(self) -> list[dict[str, Any]]:
        with self._lease('events.lock', blocking=True):
            lines = (self.path / 'events.jsonl').read_text().splitlines()
        return list(map(json.loads, lines))
