"""Test-only isolation guard for production scheduler launch/heartbeat paths.

The audit found that tests could write the real ``memory/scheduler_worker.json``
through an env leak and could lock the real ``memory/scheduler_worker.lock``.
This module installs a Python audit hook that rejects any test-process write to
protected production paths, and provides helpers used by ``conftest.py``.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys

from scheduler_safety.config import ALLOW_UNGUARDED_ENV

SCHEDULER_ENV_PREFIXES = ('NAUTILUS_SCHEDULER_', 'NAUTILUS_ONCHAIN_')

REPO_ROOT = Path(__file__).resolve().parents[2]

PROTECTED_RELATIVE = (
    Path('memory') / 'scheduler_worker.json',
    Path('memory') / 'scheduler_worker.lock',
    Path('memory') / 'scheduler_lease.lock',
    Path('memory') / 'knowledge' / 'dca_pifagor_onchain.json',
    Path('.env'),
    Path('db.sqlite3'),
    Path('db.sqlite3-wal'),
    Path('db.sqlite3-shm'),
    Path('logs') / 'scheduler_web_launch.log',
    Path('logs') / 'scheduler_dev.out.log',
    Path('logs') / 'scheduler_dev.err.log',
)

_WRITE_FLAGS = (
    getattr(os, 'O_WRONLY', 0)
    | getattr(os, 'O_RDWR', 0)
    | getattr(os, 'O_CREAT', 0)
    | getattr(os, 'O_TRUNC', 0)
    | getattr(os, 'O_APPEND', 0)
)
_INSTALLED = False
_PROTECTED_CACHE: tuple[str, ...] | None = None
_QUICK_MARKERS = (
    'scheduler_worker',
    'scheduler_lease',
    'dca_pifagor_onchain',
    '.env',
    'db.sqlite3',
    'scheduler_web_launch',
    'scheduler_dev.',
)


def protected_paths() -> tuple[str, ...]:
    global _PROTECTED_CACHE
    if _PROTECTED_CACHE is None:
        _PROTECTED_CACHE = tuple(
            os.path.normcase(str((REPO_ROOT / rel).resolve(strict=False)))
            for rel in PROTECTED_RELATIVE
        )
    return _PROTECTED_CACHE


def is_protected_path(path) -> bool:
    if path is None or isinstance(path, int):
        return False
    try:
        text = os.fsdecode(path)
    except (TypeError, ValueError):
        return False
    if not text:
        return False
    lowered = text.lower()
    if not any(marker in lowered for marker in _QUICK_MARKERS):
        return False
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    normalised = os.path.normcase(str(candidate.resolve(strict=False)))
    return normalised in protected_paths()


def _is_write_open(mode, flags) -> bool:
    if isinstance(mode, str) and any(ch in mode for ch in ('w', 'a', 'x', '+')):
        return True
    if isinstance(flags, int) and (flags & _WRITE_FLAGS):
        return True
    return False


def is_protected_write_target(path, mode=None, flags=None) -> bool:
    return is_protected_path(path) and _is_write_open(mode, flags)


def _audit_hook(event: str, args) -> None:
    try:
        if event == 'open':
            path, mode, flags = args[0], args[1], args[2]
            if not _is_write_open(mode, flags):
                return
            if is_protected_path(path):
                raise PermissionError(
                    f'Test isolation guard: write to protected production path is forbidden: {path!r}'
                )
        elif event in ('os.rename', 'os.replace'):
            for path in args[:2]:
                if is_protected_path(path):
                    raise PermissionError(
                        f'Test isolation guard: rename/replace of protected production path is forbidden: {path!r}'
                    )
        elif event in (
            'os.remove', 'os.unlink', 'os.rmdir', 'os.truncate',
            'os.chmod', 'os.utime', 'os.link', 'os.symlink',
        ):
            for path in args[:2]:
                if is_protected_path(path):
                    raise PermissionError(
                        f'Test isolation guard: modification of protected production path is forbidden: {path!r}'
                    )
    except PermissionError:
        raise
    except Exception:
        # Never let guard internals break unrelated test execution.
        return


def install_guard() -> None:
    global _INSTALLED
    if _INSTALLED:
        return
    sys.addaudithook(_audit_hook)
    _INSTALLED = True


def snapshot_scheduler_env() -> dict[str, str]:
    return {
        key: value for key, value in os.environ.items()
        if key.startswith(SCHEDULER_ENV_PREFIXES)
    }


def reset_scheduler_env(*, allow_unguarded: bool = True) -> None:
    for key in list(os.environ):
        if key.startswith(SCHEDULER_ENV_PREFIXES):
            os.environ.pop(key, None)
    if allow_unguarded:
        os.environ[ALLOW_UNGUARDED_ENV] = '1'


def restore_scheduler_env(baseline: dict[str, str]) -> None:
    for key in list(os.environ):
        if key.startswith(SCHEDULER_ENV_PREFIXES):
            os.environ.pop(key, None)
    os.environ.update(baseline)


__all__ = [
    'ALLOW_UNGUARDED_ENV',
    'PROTECTED_RELATIVE',
    'REPO_ROOT',
    'SCHEDULER_ENV_PREFIXES',
    'install_guard',
    'is_protected_path',
    'is_protected_write_target',
    'protected_paths',
    'reset_scheduler_env',
    'restore_scheduler_env',
    'snapshot_scheduler_env',
]
