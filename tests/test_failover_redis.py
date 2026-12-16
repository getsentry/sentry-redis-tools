from contextlib import ExitStack
from typing import Any, Callable, Iterator

import pytest

from redis.exceptions import ConnectionError, ReadOnlyError, TimeoutError

from sentry_redis_tools import RedisClient, get_client, override_config
from sentry_redis_tools.failover_redis import FailoverRedis

from unittest import mock


@pytest.fixture(params=["direct", "get_client"])
def make_client(request: pytest.FixtureRequest) -> Iterator[Callable[..., Any]]:
    """
    Build a `FailoverRedis` with the given arguments, or a use case client
    with the same arguments in `client_args`.
    """
    with ExitStack() as stack:

        # Any: redis-py keyword arguments
        def make(**client_args: Any) -> FailoverRedis | RedisClient:  # noqa: ANN401
            if request.param == "direct":
                return FailoverRedis(**client_args)
            cluster = {
                "kind": "single",
                "host": "127.0.0.1",
                "client_args": client_args,
            }
            stack.enter_context(override_config({"clusters": {"default": cluster}}))
            return get_client("test")

        yield make


@mock.patch("redis.StrictRedis.execute_command")
@mock.patch("time.sleep")
def test_retries(
    time_sleep: mock.Mock,
    execute_command: mock.Mock,
    make_client: Callable[..., Any],
) -> None:
    client = make_client(_retries=5)
    assert client._retries == 5
    execute_command.side_effect = ConnectionError()
    with pytest.raises(ConnectionError):
        client.get("key")
    assert time_sleep.call_count == 5


@mock.patch("redis.StrictRedis.execute_command")
@mock.patch("time.sleep")
def test_recover(
    time_sleep: mock.Mock,
    execute_command: mock.Mock,
    make_client: Callable[..., Any],
) -> None:
    client = make_client(_retries=5)
    assert client._retries == 5
    execute_command.side_effect = [
        ConnectionError(),
        TimeoutError(),
        ReadOnlyError(),
        "value",
    ]
    assert client.get("key") == "value"
    assert time_sleep.call_count == 3


@mock.patch("redis.StrictRedis.execute_command")
@mock.patch("time.sleep")
def test_fixed_backoff(
    time_sleep: mock.Mock,
    execute_command: mock.Mock,
    make_client: Callable[..., Any],
) -> None:
    client = make_client(_backoff_max=1.0, _backoff_min=1.0)
    assert client._retries == 10
    execute_command.side_effect = ConnectionError()
    with pytest.raises(ConnectionError):
        client.get("key")
    assert time_sleep.call_args_list == 10 * [((1.0,), {})]


@mock.patch("redis.StrictRedis.execute_command")
@mock.patch("time.sleep")
def test_max_backoff(
    time_sleep: mock.Mock,
    execute_command: mock.Mock,
    make_client: Callable[..., Any],
) -> None:
    client = make_client(_backoff_max=1.0, _backoff_min=0.5)
    assert client._retries == 10
    execute_command.side_effect = ConnectionError()
    with pytest.raises(ConnectionError):
        client.get("key")
    assert all(a[0][0] <= 1.0 for a in time_sleep.call_args_list)


@mock.patch("redis.client.Pipeline._execute_transaction")
@mock.patch("time.sleep")
def test_pipeline_execute_not_retried_and_raises(
    time_sleep: mock.Mock, execute_transaction: mock.Mock
) -> None:
    client = FailoverRedis(_retries=5)
    execute_transaction.side_effect = ConnectionError()
    pipe = client.pipeline()
    pipe.get("key")
    with pytest.raises(ConnectionError):
        pipe.execute()
    assert time_sleep.call_count == 0


@mock.patch("time.sleep")
def test_pipeline_empty_execute_returns_empty(time_sleep: mock.Mock) -> None:
    client = FailoverRedis(_retries=5)
    assert client.pipeline().execute() == []
    assert time_sleep.call_count == 0
