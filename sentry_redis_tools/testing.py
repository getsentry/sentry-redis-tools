"""
Helpers for tests of code that uses `sentry_redis_tools`.
"""

from typing import Literal, NamedTuple, Optional, Union

from sentry_redis_tools.metrics import Metrics, Tags

__all__ = ["MetricCall", "RecordingMetrics"]


class MetricCall(NamedTuple):
    """
    One call to a `RecordingMetrics`. `tags` is a copy of the tags given, and
    empty when none were given.
    """

    type: Literal["increment", "gauge", "timing"]
    name: str
    value: Union[int, float]
    tags: dict[str, str]


class RecordingMetrics(Metrics):
    """
    A metrics backend that keeps each call in `calls`, in order, for assertions.

    Example::

        metrics = RecordingMetrics()
        set_config(config, metrics=metrics)
        get_client("my-use-case").get("k")
        assert [c.name for c in metrics.calls] == [
            "redis.client.command",
            "redis.client.duration",
        ]
    """

    def __init__(self) -> None:
        self.calls: list[MetricCall] = []

    def increment(
        self, name: str, value: Union[int, float] = 1, tags: Optional[Tags] = None
    ) -> None:
        self.calls.append(MetricCall("increment", name, value, dict(tags or {})))

    def gauge(
        self, name: str, value: Union[int, float], tags: Optional[Tags] = None
    ) -> None:
        self.calls.append(MetricCall("gauge", name, value, dict(tags or {})))

    def timing(
        self, name: str, value: Union[int, float], tags: Optional[Tags] = None
    ) -> None:
        self.calls.append(MetricCall("timing", name, value, dict(tags or {})))
