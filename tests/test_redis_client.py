import enum
import gc
import os
import socket
from dataclasses import dataclass
from typing import Any, Iterator, Union
from unittest import mock

import pytest
import redis

from sentry_redis_tools import (
    ConfigNotSetError,
    NoDefaultClusterError,
    RedisClient,
    StrictRedisClient,
    UnknownUseCaseError,
    UnsupportedCommandError,
    get_client,
    override_config,
    set_config,
)
from sentry_redis_tools import config as config_module
from sentry_redis_tools import redis_client as redis_client_module

# The single Redis from docker-compose.yml. Set the environment variable to
# run against another server, for example when port 6379 holds other data.
SINGLE_PORT = int(os.environ.get("SENTRY_REDIS_TOOLS_TEST_SINGLE_PORT", "6379"))

SINGLE: dict[str, Any] = {"kind": "single", "host": "127.0.0.1", "port": SINGLE_PORT}
OTHER_SINGLE: dict[str, Any] = {**SINGLE, "db": 1}


@pytest.fixture(autouse=True)
def restore_config(monkeypatch: pytest.MonkeyPatch) -> None:
    # Puts the config state back after a test that calls `set_config`.
    monkeypatch.setattr(config_module, "_state", config_module._get_state())


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
    return port


def _flush() -> None:
    redis.StrictRedis(port=SINGLE_PORT).flushdb()


class _BuildCounter:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        raise AssertionError("the backing client was built")


@pytest.fixture
def builds(monkeypatch: pytest.MonkeyPatch) -> _BuildCounter:
    counter = _BuildCounter()
    monkeypatch.setattr(redis_client_module, "_build_backing", counter)
    return counter


# Resolution and errors.


def test_config_not_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_module, "_state", None)
    with pytest.raises(ConfigNotSetError):
        get_client("ratelimits")


def test_unknown_use_case() -> None:
    set_config({"clusters": {"default": SINGLE}}, use_cases=["ratelimits"])
    with pytest.raises(UnknownUseCaseError):
        get_client("other")


def test_any_use_case_when_use_cases_is_not_given() -> None:
    set_config({"clusters": {"default": SINGLE}})
    assert get_client("anything").cluster_name == "default"


def test_route() -> None:
    config = {
        "routes": {"ratelimits": "rl"},
        "clusters": {"default": SINGLE, "rl": OTHER_SINGLE},
    }
    with override_config(config):
        client = get_client("ratelimits")
    assert client.use_case == "ratelimits"
    assert client.cluster_name == "rl"


def test_default_cluster_when_not_routed() -> None:
    config = {
        "routes": {"ratelimits": "rl"},
        "clusters": {"default": SINGLE, "rl": OTHER_SINGLE},
    }
    with override_config(config):
        client = get_client("other")
    assert client.cluster_name == "default"


def test_no_default_cluster() -> None:
    config = {"routes": {"ratelimits": "rl"}, "clusters": {"rl": OTHER_SINGLE}}
    with override_config(config):
        with pytest.raises(NoDefaultClusterError):
            get_client("other")


def test_kind_of_client() -> None:
    with override_config({"clusters": {"default": SINGLE}}):
        client = get_client("s")
    assert type(client) is StrictRedisClient
    assert isinstance(client, RedisClient)
    assert isinstance(client, redis.StrictRedis)


def test_cluster_kind_is_not_supported_yet() -> None:
    cluster = {"kind": "cluster", "hosts": [{"host": "127.0.0.1", "port": 16379}]}
    with override_config({"clusters": {"default": cluster}}):
        with pytest.raises(NotImplementedError, match="cluster kind"):
            get_client("a")


def test_str_enum_use_case_shares_the_client() -> None:
    class UseCase(enum.StrEnum):
        RATELIMITS = "ratelimits"

    set_config({"clusters": {"default": SINGLE}}, use_cases=UseCase)
    client = get_client(UseCase.RATELIMITS)
    assert client is get_client("ratelimits")
    assert type(client.use_case) is str


# Caching.


def test_same_client_for_same_use_case() -> None:
    with override_config({"clusters": {"default": SINGLE}}):
        assert get_client("a") is get_client("a")
        assert get_client("a") is not get_client("a", decode_responses=False)


def test_use_cases_on_one_cluster_share_the_backing_client() -> None:
    with override_config({"clusters": {"default": SINGLE}}):
        a = get_client("a")
        b = get_client("b")
        a.set("k", "v")
        assert b.get("k") == "v"
        assert a is not b
        assert a._backing is b._backing
        assert a._backing.client is not None
        assert get_client("a", decode_responses=False)._backing is not a._backing


def test_set_config_drops_the_caches() -> None:
    set_config({"clusters": {"default": SINGLE}})
    before = get_client("a")
    set_config({"clusters": {"default": SINGLE}})
    after = get_client("a")
    assert after is not before
    assert after._backing is not before._backing


def test_override_config_drops_the_caches() -> None:
    set_config({"clusters": {"default": SINGLE}})
    outer = get_client("a")
    with override_config({"clusters": {"default": OTHER_SINGLE}}):
        inner = get_client("a")
        assert inner is not outer
        assert inner.cluster_name == "default"
    after = get_client("a")
    assert after is not inner
    assert after is not outer


def test_client_keeps_its_cluster_after_a_cache_drop() -> None:
    set_config({"clusters": {"default": SINGLE}})
    client = get_client("a")
    with override_config({"clusters": {"default": OTHER_SINGLE}}):
        assert client._backing is not get_client("a")._backing


# No connection before the first command.


def test_no_build_before_the_first_command(builds: _BuildCounter) -> None:
    with override_config({"clusters": {"default": SINGLE}}):
        client = get_client("s")
        repr(client)
        str(client)
        assert client.use_case
        assert client.cluster_name
        client.close()
        del client
        gc.collect()
    assert builds.calls == 0


def test_single_connects_on_the_first_command() -> None:
    cluster = {**SINGLE, "port": _closed_port(), "client_args": {"_retries": 0}}
    with override_config({"clusters": {"default": cluster}}):
        client = get_client("a")
        repr(client)
        assert client._backing.client is None
        with pytest.raises(redis.ConnectionError):
            client.get("k")


# Retries.


@pytest.mark.parametrize(
    "args, sends",
    [
        (("GET", "k"), 4),
        (("INCR", "k"), 1),
        (("EVAL", "return 1", 0), 1),
        (("BLPOP", "k", 10), 1),
        (("XREAD", "BLOCK", 10000, "STREAMS", "s", "$"), 1),
        (("PUBLISH", "channel", "message"), 1),
    ],
)
@pytest.mark.parametrize("error", [redis.TimeoutError, redis.ConnectionError])
@mock.patch("time.sleep")
def test_connection_errors_resend_only_safe_commands(
    time_sleep: mock.Mock,
    error: type[Exception],
    args: tuple[Any, ...],
    sends: int,
) -> None:
    cluster = {**SINGLE, "client_args": {"_retries": 3}}
    with override_config({"clusters": {"default": cluster}}):
        client = get_client("a")
        with mock.patch(
            "redis.StrictRedis.execute_command", side_effect=error()
        ) as execute_command:
            with pytest.raises(error):
                client.execute_command(*args)
    assert execute_command.call_count == sends


@mock.patch("time.sleep")
def test_write_resent_after_read_only_error(time_sleep: mock.Mock) -> None:
    cluster = {**SINGLE, "client_args": {"_retries": 3}}
    with override_config({"clusters": {"default": cluster}}):
        client = get_client("a")
        with mock.patch(
            "redis.StrictRedis.execute_command",
            side_effect=[redis.ReadOnlyError(), 1],
        ) as execute_command:
            assert client.incr("k") == 1
    assert execute_command.call_count == 2


@pytest.mark.parametrize("args", [("GET", "k"), ("INCR", "k"), ("EVAL", "return 1", 0)])
@pytest.mark.parametrize("error", [redis.TimeoutError, redis.ConnectionError])
@mock.patch("time.sleep")
def test_any_command_resent_when_connect_fails(
    time_sleep: mock.Mock, error: type[Exception], args: tuple[Any, ...]
) -> None:
    cluster = {**SINGLE, "client_args": {"_retries": 3}}
    with override_config({"clusters": {"default": cluster}}):
        client = get_client("a")
        with mock.patch(
            "redis.connection.Connection.connect", side_effect=error()
        ) as connect:
            with pytest.raises(error):
                client.execute_command(*args)
    assert connect.call_count == 4


# Refused commands and helpers.


def test_unsupported_command(builds: _BuildCounter) -> None:
    with override_config({"clusters": {"default": SINGLE}}):
        client = get_client("a")
        with pytest.raises(UnsupportedCommandError):
            client.flushall()
        with pytest.raises(UnsupportedCommandError):
            client.config_get("maxmemory")
        with pytest.raises(UnsupportedCommandError):
            client.execute_command("NOSUCH")
        with pytest.raises(UnsupportedCommandError):
            client.pubsub()
        with pytest.raises(UnsupportedCommandError):
            client.monitor()
        with pytest.raises(UnsupportedCommandError):
            client.client()
    assert builds.calls == 0


@pytest.mark.parametrize(
    "method", ["pipeline", "transaction", "lock", "register_script"]
)
def test_helpers_wait_for_infreng_1084(builds: _BuildCounter, method: str) -> None:
    with override_config({"clusters": {"default": SINGLE}}):
        client = get_client("a")
        with pytest.raises(NotImplementedError, match="INFRENG-1084"):
            getattr(client, method)("x")
    assert builds.calls == 0


# The shared data-command suite.


@dataclass
class Case:
    client: Any
    decode: bool

    def t(self, value: str) -> Union[str, bytes]:
        """
        `value` as the client returns it.
        """
        return value if self.decode else value.encode()


@pytest.fixture(params=[True, False], ids=["single-decode", "single-bytes"])
def case(request: pytest.FixtureRequest) -> Iterator[Case]:
    decode = request.param
    _flush()
    with override_config({"clusters": {"default": SINGLE}}):
        yield Case(get_client("test", decode_responses=decode), decode)


def test_strings(case: Case) -> None:
    c = case.client
    assert c.get("s") is None
    assert c.set("s", "v")
    assert c.get("s") == case.t("v")
    assert c.append("s", "w") == 2
    assert c.strlen("s") == 2
    assert c.setnx("s", "x") is False
    assert c.incr("n") == 1
    assert c.incrby("n", 5) == 6
    assert c.getset("n", "0") == case.t("6")


def test_ttl(case: Case) -> None:
    c = case.client
    c.set("t", "v", ex=100)
    assert 0 < c.ttl("t") <= 100
    assert c.persist("t")
    assert c.ttl("t") == -1
    assert c.expire("t", 50)
    assert 0 < c.pttl("t") <= 50_000
    assert c.pexpire("t", 20_000)
    assert 0 < c.pttl("t") <= 20_000
    assert c.setex("u", 30, "v")
    assert 0 < c.ttl("u") <= 30
    assert c.ttl("missing") == -2


def test_hashes(case: Case) -> None:
    c = case.client
    assert c.hset("h", mapping={"a": "1", "b": "2"}) == 2
    assert c.hget("h", "a") == case.t("1")
    assert c.hgetall("h") == {case.t("a"): case.t("1"), case.t("b"): case.t("2")}
    assert c.hincrby("h", "a", 2) == 3
    assert c.hexists("h", "b")
    assert c.hdel("h", "b") == 1
    assert c.hlen("h") == 1


def test_lists(case: Case) -> None:
    c = case.client
    assert c.rpush("l", "a", "b") == 2
    assert c.lpush("l", "z") == 3
    assert c.lrange("l", 0, -1) == [case.t("z"), case.t("a"), case.t("b")]
    assert c.lpop("l") == case.t("z")
    assert c.llen("l") == 2


def test_sets(case: Case) -> None:
    c = case.client
    assert c.sadd("st", "a", "b") == 2
    assert c.smembers("st") == {case.t("a"), case.t("b")}
    assert c.sismember("st", "a")
    assert c.srem("st", "a") == 1
    assert c.scard("st") == 1


def test_sorted_sets(case: Case) -> None:
    c = case.client
    assert c.zadd("z", {"a": 1, "b": 2}) == 2
    assert c.zincrby("z", 5, "a") == 6.0
    assert c.zrange("z", 0, -1, withscores=True) == [
        (case.t("b"), 2.0),
        (case.t("a"), 6.0),
    ]
    assert c.zscore("z", "b") == 2.0
    assert c.zrem("z", "b") == 1
    assert c.zcard("z") == 1


def test_hyperloglog(case: Case) -> None:
    c = case.client
    assert c.pfadd("hll", "a", "b", "c")
    assert c.pfcount("hll") == 3
