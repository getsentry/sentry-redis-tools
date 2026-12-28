"""
Helpers for tests of code that uses `get_client`
"""

import time

from sentry_redis_tools import redis_client as _redis_client

__all__ = ["drain_delegators"]


def drain_delegators(timeout: float = 5.0) -> None:
    """
    Wait until the delegators of the current config have sent every queued write to
    their secondaries. Raises `TimeoutError` after `timeout` seconds.
    """
    deadline = time.monotonic() + timeout
    for worker in list(_redis_client._workers.values()):
        if not worker.drain(deadline - time.monotonic()):
            raise TimeoutError(
                f"secondary {worker.name!r} still has queued writes after {timeout} s"
            )
