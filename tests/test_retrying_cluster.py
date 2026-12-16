import pytest

from typing import Callable, Iterator, Type
from unittest import mock

from redis.exceptions import BusyLoadingError, ConnectionError
from sentry_redis_tools import RedisClient, get_client, override_config
from sentry_redis_tools.clients import RedisCluster
from sentry_redis_tools.retrying_cluster import ClusterError, RetryingRedisCluster

from tests.conftest import initialize_redis_cluster


@pytest.fixture(params=["direct", "get_client"])
def make_client(
    request: pytest.FixtureRequest,
) -> Iterator[Callable[[], RedisCluster | RedisClient]]:
    """
    Return a function that builds a `RetryingRedisCluster`, or a use case
    client backed by one.
    """
    if request.param == "direct":
        yield lambda: initialize_redis_cluster(cls=RetryingRedisCluster)
        return
    cluster = {"kind": "cluster", "hosts": [{"host": "127.0.0.1", "port": 16379}]}
    with override_config({"clusters": {"default": cluster}}):

        def make() -> RedisClient:
            client = get_client("test")
            # Build the backing client, as `initialize_redis_cluster` does.
            client.get("key")
            return client

        yield make


@pytest.mark.parametrize(
    "exception_cls",
    [
        ConnectionError,
        BusyLoadingError,
        ClusterError,
        KeyError,
    ],
)
@mock.patch("sentry_redis_tools.clients.RedisCluster.execute_command")
def test_basic(
    execute_command: mock.Mock,
    exception_cls: Type[Exception],
    make_client: Callable[[], RedisCluster | RedisClient],
) -> None:
    client = make_client()

    execute_command.side_effect = exception_cls()
    execute_command.reset_mock()

    with pytest.raises(exception_cls):
        client.get("key")

    assert execute_command.call_args_list == [
        mock.call("GET", "key"),
        mock.call("GET", "key"),
    ]

    execute_command.side_effect = [exception_cls(), None]

    assert client.get("key") is None

    assert execute_command.call_args_list == [
        mock.call("GET", "key"),
        mock.call("GET", "key"),
        mock.call("GET", "key"),
        mock.call("GET", "key"),
    ]
