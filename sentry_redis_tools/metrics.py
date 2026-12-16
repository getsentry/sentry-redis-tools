from abc import abstractmethod
from typing import Mapping, Optional, Protocol, override, runtime_checkable

Tags = Mapping[str, str]


@runtime_checkable
class Metrics(Protocol):
    """
    An abstract class that defines the interface for metrics backends.
    """

    @abstractmethod
    def increment(
        self, name: str, value: float = 1, tags: Optional[Tags] = None
    ) -> None:
        """
        Increments a counter metric by a given value.
        """
        raise NotImplementedError

    @abstractmethod
    def gauge(self, name: str, value: float, tags: Optional[Tags] = None) -> None:
        """
        Sets a gauge metric to the given value.
        """
        raise NotImplementedError

    @abstractmethod
    def timing(self, name: str, value: float, tags: Optional[Tags] = None) -> None:
        """
        Records a timing metric.
        """
        raise NotImplementedError


class DummyMetricsBackend(Metrics):
    """
    Default metrics backend that does not record anything.
    """

    @override
    def increment(
        self, name: str, value: float = 1, tags: Optional[Tags] = None
    ) -> None:
        pass

    @override
    def gauge(self, name: str, value: float, tags: Optional[Tags] = None) -> None:
        pass

    @override
    def timing(self, name: str, value: float, tags: Optional[Tags] = None) -> None:
        pass
