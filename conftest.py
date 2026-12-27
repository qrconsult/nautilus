import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scheduler_safety.tests.isolation_guard import (  # noqa: E402
    install_guard,
    reset_scheduler_env,
    restore_scheduler_env,
    snapshot_scheduler_env,
)

# Pytest process must never write production launch/heartbeat/DB paths.
install_guard()

_SCHEDULER_ENV_STACK: list[dict[str, str]] = []


def pytest_collection_modifyitems(items):
    """Bridge Django's @tag('network') onto pytest's network marker."""
    for item in items:
        test_function = getattr(item, 'obj', None)
        test_class = getattr(item, 'cls', None)
        tags = set(getattr(test_function, 'tags', ()))
        tags.update(getattr(test_class, 'tags', ()))
        if 'network' in tags:
            item.add_marker(pytest.mark.network)


def pytest_runtest_setup(item):
    """Isolate scheduler/onchain env per test; explicit dev/test opt-out only."""
    _SCHEDULER_ENV_STACK.append(snapshot_scheduler_env())
    reset_scheduler_env(allow_unguarded=True)


def pytest_runtest_teardown(item, nextitem):
    if not _SCHEDULER_ENV_STACK:
        return
    restore_scheduler_env(_SCHEDULER_ENV_STACK.pop())
