"""
Helpers for tests of code that uses `get_client`
"""

import time

from sentry_redis_tools import factory as _factory

__all__ = ["drain_delegators"]


def drain_delegators(timeout: float = 5.0) -> None:
    """
    Wait until the delegators of the current config have sent every queued write to
    their secondaries. Raises `TimeoutError` after `timeout` seconds.
    """
    deadline = time.monotonic() + timeout
    for worker in list(_factory._workers.values()):
        if not worker.drain(deadline - time.monotonic()):
            raise TimeoutError(
                f"use case {worker.use_case!r} still has writes queued for "
                f"secondary {worker.secondary!r} after {timeout} s"
            )
