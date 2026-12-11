import enum
import gc
import os
import socket
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Optional, Sequence, Union
from unittest import mock

import pytest
import redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import NoScriptError, ResponseError, WatchError
from redis.lock import Lock

from sentry_redis_tools import (
    ConfigNotSetError,
    NoDefaultClusterError,
    RedisClient,
    RedisClientPipeline,
    RedisClientScript,
    RedisClusterClient,
    StrictRedisClient,
    UnknownUseCaseError,
    UnsupportedCommandError,
    get_client,
    override_config,
    set_config,
)
from sentry_redis_tools import config as config_module
from sentry_redis_tools import redis_client as redis_client_module
from sentry_redis_tools.prefixed_client import PrefixedRedisClusterClient
from sentry_redis_tools.metrics import Metrics
from sentry_redis_tools.redis_client import QueuedCommand
from sentry_redis_tools.testing import MetricCall, RecordingMetrics
from tests.conftest import initialize_redis_cluster

try:
    from redis.commands.core import Script
except ImportError:
    from redis.client import Script

try:
    from redis.exceptions import RedisClusterException
except ImportError:
    from rediscluster.exceptions import RedisClusterException

# The single Redis from docker-compose.yml. Set the environment variable to
# run against another server, for example when port 6379 holds other data.
SINGLE_PORT = int(os.environ.get("SENTRY_REDIS_TOOLS_TEST_SINGLE_PORT", "6379"))
CLUSTER_PORT = 16379

SINGLE: dict[str, Any] = {"kind": "single", "host": "127.0.0.1", "port": SINGLE_PORT}
CLUSTER: dict[str, Any] = {
    "kind": "cluster",
    "hosts": [{"host": "127.0.0.1", "port": CLUSTER_PORT}],
}
# The primaries of the test cluster (docker-compose.yml).
CLUSTER_PORTS = [16379, 16380, 16381]

# Keys in three different slots of the test cluster.
CROSS_SLOT_KEYS = ["a", "b", "c"]


@pytest.fixture(autouse=True)
def restore_config(monkeypatch: pytest.MonkeyPatch) -> None:
    # Puts the config state back after a test that calls `set_config`.
    monkeypatch.setattr(config_module, "_state", config_module._get_state())


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
    return port


def _flush(kind: str) -> None:
    if kind == "single":
        redis.StrictRedis(port=SINGLE_PORT).flushdb()
    else:
        initialize_redis_cluster()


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
        "clusters": {"default": SINGLE, "rl": CLUSTER},
    }
    with override_config(config):
        client = get_client("ratelimits")
    assert client.use_case == "ratelimits"
    assert client.cluster_name == "rl"


def test_default_cluster_when_not_routed() -> None:
    config = {
        "routes": {"ratelimits": "rl"},
        "clusters": {"default": SINGLE, "rl": CLUSTER},
    }
    with override_config(config):
        client = get_client("other")
    assert client.cluster_name == "default"


def test_no_default_cluster() -> None:
    config = {"routes": {"ratelimits": "rl"}, "clusters": {"rl": CLUSTER}}
    with override_config(config):
        with pytest.raises(NoDefaultClusterError):
            get_client("other")


def test_kind_of_client() -> None:
    config = {"routes": {"c": "rl"}, "clusters": {"default": SINGLE, "rl": CLUSTER}}
    with override_config(config):
        single = get_client("s")
        cluster = get_client("c")
    assert type(single) is StrictRedisClient
    assert type(cluster) is RedisClusterClient
    assert isinstance(single, RedisClient)
    assert isinstance(cluster, RedisClient)
    assert isinstance(single, redis.StrictRedis)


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


@pytest.mark.parametrize("cluster", [SINGLE, CLUSTER], ids=["single", "cluster"])
def test_use_cases_on_one_cluster_share_the_backing_client(
    cluster: dict[str, Any],
) -> None:
    with override_config({"clusters": {"default": cluster}}):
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
    with override_config({"clusters": {"default": CLUSTER}}):
        inner = get_client("a")
        assert inner is not outer
        assert inner.cluster_name == "default"
        assert type(inner) is RedisClusterClient
    after = get_client("a")
    assert after is not inner
    assert after is not outer
    assert type(after) is StrictRedisClient


def test_client_keeps_its_cluster_after_a_cache_drop() -> None:
    set_config({"clusters": {"default": SINGLE}})
    client = get_client("a")
    with override_config({"clusters": {"default": CLUSTER}}):
        assert type(client) is StrictRedisClient
        assert client._backing is not get_client("a")._backing


# No connection before the first command.


def test_no_build_before_the_first_command(builds: _BuildCounter) -> None:
    with override_config({"clusters": {"default": SINGLE, "c": CLUSTER}}):
        single = get_client("s")
        cluster = get_client("c")
        for client in (single, cluster):
            repr(client)
            str(client)
            assert client.use_case
            assert client.cluster_name
            client.close()
        del single, cluster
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


@pytest.mark.parametrize("args", [("GET", "k"), ("INCR", "k"), ("EVAL", "return 1", 0)])
@pytest.mark.parametrize(
    "error", [redis.TimeoutError, redis.ConnectionError, redis.ReadOnlyError]
)
@mock.patch("time.sleep")
def test_errors_resend_any_command(
    time_sleep: mock.Mock, error: type[Exception], args: tuple[Any, ...]
) -> None:
    cluster = {**SINGLE, "client_args": {"_retries": 3}}
    with override_config({"clusters": {"default": cluster}}):
        client = get_client("a")
        with mock.patch(
            "redis.StrictRedis.execute_command", side_effect=error()
        ) as execute_command:
            with pytest.raises(error):
                client.execute_command(*args)
    assert execute_command.call_count == 4


def test_cluster_connects_on_the_first_command() -> None:
    port = _closed_port()
    cluster = {**CLUSTER, "hosts": [{"host": "127.0.0.1", "port": port}]}
    with override_config({"clusters": {"default": cluster}}):
        client = get_client("a")
        repr(client)
        assert client._backing.client is None
        with pytest.raises(Exception):
            client.get("k")


# Refused commands and helpers.


@pytest.mark.parametrize("cluster", [SINGLE, CLUSTER], ids=["single", "cluster"])
def test_unsupported_command(builds: _BuildCounter, cluster: dict[str, Any]) -> None:
    with override_config({"clusters": {"default": cluster}}):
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


@pytest.mark.parametrize("cluster", [SINGLE, CLUSTER], ids=["single", "cluster"])
def test_helpers_build_nothing(builds: _BuildCounter, cluster: dict[str, Any]) -> None:
    with override_config({"clusters": {"default": cluster}}):
        client = get_client("a")
        assert isinstance(client.register_script("return 1"), RedisClientScript)
        client.lock("lk", timeout=10)
    assert builds.calls == 0


def test_cross_slot_keys_are_in_different_slots() -> None:
    plain = initialize_redis_cluster()
    slots = {plain.cluster_keyslot(key) for key in CROSS_SLOT_KEYS}
    assert len(slots) == len(CROSS_SLOT_KEYS)


# The shared data-command suite.


@dataclass
class Case:
    client: Any
    decode: bool
    kind: str
    # True when each command runs in a pipeline of a cluster client.
    cluster_pipeline: bool = False

    def t(self, value: str) -> Union[str, bytes]:
        """
        `value` as the client returns it.
        """
        return value if self.decode else value.encode()


@pytest.fixture(
    params=[
        ("single", True),
        ("single", False),
        ("cluster", True),
        ("cluster", False),
    ],
    ids=["single-decode", "single-bytes", "cluster-decode", "cluster-bytes"],
)
def case(request: pytest.FixtureRequest) -> Iterator[Case]:
    kind, decode = request.param
    _flush(kind)
    cluster = SINGLE if kind == "single" else CLUSTER
    with override_config({"clusters": {"default": cluster}}):
        yield Case(get_client("test", decode_responses=decode), decode, kind)


class _OneCommandPipeline:
    """
    Runs each method call as the only command of a new pipeline, and returns
    its reply. `options` are the arguments of `pipeline()`.
    """

    def __init__(self, client: RedisClient, options: dict[str, Any]) -> None:
        self._client = client
        self._options = options

    def __getattr__(self, name: str) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            pipe = self._client.pipeline(**self._options)
            assert getattr(pipe, name)(*args, **kwargs) is pipe
            assert len(pipe) == 1
            [reply] = pipe.execute()
            return reply

        return call


# Per-key commands run directly and in a pipeline. The cluster kind has no
# transactions.
_DATA_CASES = [
    ("single", True, None),
    ("single", False, None),
    ("cluster", True, None),
    ("cluster", False, None),
    ("single", True, {"transaction": True}),
    ("single", False, {"transaction": True}),
    ("single", True, {"transaction": False}),
    ("single", False, {"transaction": False}),
    ("cluster", True, {}),
    ("cluster", False, {}),
    ("cluster", True, {"transaction": False}),
    ("cluster", False, {"transaction": False}),
]


def _data_case_id(param: tuple[str, bool, Optional[dict[str, Any]]]) -> str:
    kind, decode, options = param
    name = f"{kind}-{'decode' if decode else 'bytes'}"
    if options is None:
        return name
    return f"{name}-pipeline-{options.get('transaction', 'default')}"


@pytest.fixture(params=_DATA_CASES, ids=[_data_case_id(p) for p in _DATA_CASES])
def data_case(request: pytest.FixtureRequest) -> Iterator[Case]:
    kind, decode, options = request.param
    _flush(kind)
    cluster = SINGLE if kind == "single" else CLUSTER
    with override_config({"clusters": {"default": cluster}}):
        client = get_client("test", decode_responses=decode)
        if options is None:
            yield Case(client, decode, kind)
        else:
            yield Case(
                _OneCommandPipeline(client, options),
                decode,
                kind,
                cluster_pipeline=kind == "cluster",
            )


def test_strings(data_case: Case) -> None:
    case = data_case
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


def test_ttl(data_case: Case) -> None:
    case = data_case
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


def test_hashes(data_case: Case) -> None:
    case = data_case
    c = case.client
    assert c.hset("h", mapping={"a": "1", "b": "2"}) == 2
    assert c.hget("h", "a") == case.t("1")
    assert c.hgetall("h") == {case.t("a"): case.t("1"), case.t("b"): case.t("2")}
    assert c.hincrby("h", "a", 2) == 3
    assert c.hexists("h", "b")
    assert c.hdel("h", "b") == 1
    assert c.hlen("h") == 1


def test_lists(data_case: Case) -> None:
    case = data_case
    c = case.client
    assert c.rpush("l", "a", "b") == 2
    assert c.lpush("l", "z") == 3
    assert c.lrange("l", 0, -1) == [case.t("z"), case.t("a"), case.t("b")]
    assert c.lpop("l") == case.t("z")
    assert c.llen("l") == 2


def test_sets(data_case: Case) -> None:
    case = data_case
    c = case.client
    assert c.sadd("st", "a", "b") == 2
    assert c.smembers("st") == {case.t("a"), case.t("b")}
    assert c.sismember("st", "a")
    assert c.srem("st", "a") == 1
    assert c.scard("st") == 1


def test_sorted_sets(data_case: Case) -> None:
    case = data_case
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


def test_hyperloglog(data_case: Case) -> None:
    c = data_case.client
    assert c.pfadd("hll", "a", "b", "c")
    if not data_case.cluster_pipeline:
        # Both cluster pipeline classes block `pfcount`.
        assert c.pfcount("hll") == 3


def test_mset_and_mget_same_slot(case: Case) -> None:
    c = case.client
    assert c.mset({"{u}a": "1", "{u}b": "2"})
    assert c.mget(["{u}b", "{u}missing", "{u}a"]) == [case.t("2"), None, case.t("1")]
    assert c.mget("{u}a", "{u}b") == [case.t("1"), case.t("2")]


def test_msetnx_same_slot(case: Case) -> None:
    c = case.client
    assert c.msetnx({"{u}a": "1", "{u}b": "2"})
    assert c.msetnx({"{u}b": "3", "{u}c": "4"}) is False
    assert c.mget(["{u}a", "{u}b", "{u}c"]) == [case.t("1"), case.t("2"), None]


def test_delete_unlink_exists_touch_cross_slot(case: Case) -> None:
    c = case.client
    for key in CROSS_SLOT_KEYS:
        c.set(key, "v")
    assert c.exists(*CROSS_SLOT_KEYS, "missing") == 3
    assert c.touch(*CROSS_SLOT_KEYS, "missing") == 3
    assert c.delete("a", "b", "missing") == 2
    assert c.unlink("c") == 1
    assert c.exists(*CROSS_SLOT_KEYS) == 0


def test_rename_same_slot(case: Case) -> None:
    c = case.client
    c.set("{u}a", "v")
    assert c.rename("{u}a", "{u}b")
    assert c.get("{u}b") == case.t("v")


def test_rename_missing_key(case: Case) -> None:
    with pytest.raises(ResponseError):
        case.client.rename("{u}a", "{u}b")


# Each call has keys in different slots. The other multi-key methods are the
# cluster library's own, so their cross-slot behavior is the library's.
CROSS_SLOT_CALLS: dict[str, Any] = {
    "execute_command": lambda c: c.execute_command("MGET", "a", "b"),
    "pfcount": lambda c: c.pfcount("a", "b"),
}


@pytest.mark.parametrize("call", CROSS_SLOT_CALLS.values(), ids=CROSS_SLOT_CALLS.keys())
def test_cross_slot_keys_raise_on_cluster(call: Any) -> None:
    initialize_redis_cluster()
    with override_config({"clusters": {"default": CLUSTER}}):
        client = get_client("test")
        client.set("a", "1")
        with pytest.raises(RedisClusterException, match="same key slot"):
            call(client)
        assert client.get("a") == "1"
        assert client.exists("b") == 0


@pytest.mark.skipif(
    not redis_client_module._REDIS_PY_CLUSTER, reason="redis-py-cluster 2.x only"
)
def test_redis_py_cluster_keeps_its_cross_slot_methods() -> None:
    initialize_redis_cluster()
    with override_config({"clusters": {"default": CLUSTER}}):
        c = get_client("test")
        assert c.mset({"a": "1", "b": "2"})
        assert c.mget(["a", "b"]) == ["1", "2"]


def test_nonatomic_cross_slot_on_cluster() -> None:
    initialize_redis_cluster()
    with override_config({"clusters": {"default": CLUSTER}}):
        c = get_client("test")
        assert c.mset_nonatomic({key: f"v{key}" for key in CROSS_SLOT_KEYS}) == [
            True,
            True,
            True,
        ]
        assert c.mget_nonatomic(["c", "missing", "a"], "b") == [
            "vc",
            None,
            "va",
            "vb",
        ]
        assert c.mget_nonatomic([]) == []
        assert c.mset_nonatomic({}) == []


def test_scan_iter(case: Case) -> None:
    c = case.client
    for key in CROSS_SLOT_KEYS:
        c.set(key, "v")
    assert sorted(c.scan_iter()) == [case.t(key) for key in CROSS_SLOT_KEYS]
    assert list(c.scan_iter(match="b*")) == [case.t("b")]


# Pipelines.


def _plain(kind: str) -> Any:
    # A client of the same server that does not flush and has no checks.
    if kind == "single":
        return redis.StrictRedis(port=SINGLE_PORT)
    return _plain_cluster()


@pytest.fixture(params=["single", "cluster"])
def kind_case(request: pytest.FixtureRequest) -> Iterator[tuple[str, RedisClient]]:
    kind = request.param
    _flush(kind)
    cluster = SINGLE if kind == "single" else CLUSTER
    with override_config({"clusters": {"default": cluster}}):
        yield kind, get_client("test")


def test_pipeline_is_the_backing_pipeline(kind_case: tuple[str, RedisClient]) -> None:
    _, c = kind_case
    pipe = c.pipeline()
    assert isinstance(pipe, RedisClientPipeline)
    assert isinstance(pipe, type(pipe)._backing_class)
    repr(pipe)
    assert len(pipe) == 0
    with pytest.raises(UnsupportedCommandError):
        pipe.execute_command("FLUSHDB")
    assert pipe.execute() == []
    pipe.reset()
    with c.pipeline() as other:
        other.set("a", "1")
    assert len(other) == 0
    del pipe, other
    gc.collect()


def test_pipeline_refuses_an_unknown_backing_pipeline(
    kind_case: tuple[str, RedisClient],
) -> None:
    _, c = kind_case
    backing = c._backing.get()
    with mock.patch.object(type(backing), "pipeline", return_value=object()):
        with pytest.raises(TypeError, match="expected a"):
            c.pipeline()


def test_pipeline_replies_in_queue_order(kind_case: tuple[str, RedisClient]) -> None:
    _, c = kind_case
    pipe = c.pipeline(transaction=False)
    pipe.set("a", "1").incr("n").rpush("l", "x", "y")
    pipe.get("a")
    pipe.lrange("l", 0, -1)
    pipe.get("missing")
    assert len(pipe) == 6
    assert pipe.execute() == [True, 1, 2, "1", ["x", "y"], None]
    assert len(pipe) == 0
    assert pipe.execute() == []


def test_pipeline_reply_errors_stay_in_place(
    kind_case: tuple[str, RedisClient],
) -> None:
    _, c = kind_case
    pipe = c.pipeline(transaction=False)
    pipe.set("s", "v").lpush("s", "x").get("s")
    replies = pipe.execute(raise_on_error=False)
    assert replies[0] is True
    assert isinstance(replies[1], ResponseError)
    assert replies[2] == "v"


@pytest.mark.parametrize(
    "refused",
    [
        lambda p: p.execute_command("FLUSHDB"),
        lambda p: p.execute_command("CONFIG GET", "maxmemory"),
        lambda p: p.execute_command("NOSUCH"),
        lambda p: p.client_id(),
        lambda p: p.pubsub(),
    ],
    ids=["flushdb", "config-get", "unknown", "client-id", "pubsub"],
)
def test_pipeline_refuses_admin_commands_when_queued(
    kind_case: tuple[str, RedisClient], refused: Callable[[Any], Any]
) -> None:
    kind, c = kind_case
    pipe = c.pipeline(transaction=False)
    pipe.set("a", "1")
    with pytest.raises(UnsupportedCommandError):
        refused(pipe)
    assert len(pipe) == 1
    assert pipe.execute() == [True]
    # `FLUSHDB` did not run.
    assert _plain(kind).get("a") == b"1"


def test_single_pipeline_refuses_admin_methods() -> None:
    _flush("single")
    with override_config({"clusters": {"default": SINGLE}}):
        pipe = get_client("test").pipeline()
        pipe.set("a", "1")
        with pytest.raises(UnsupportedCommandError):
            pipe.flushdb()
        with pytest.raises(UnsupportedCommandError):
            pipe.config_get("maxmemory")
        assert pipe.execute() == [True]
    assert _plain("single").get("a") == b"1"


def test_cluster_pipeline_keeps_the_backing_blocks() -> None:
    _flush("cluster")
    with override_config({"clusters": {"default": CLUSTER}}):
        pipe = get_client("test").pipeline()
        with pytest.raises(RedisClusterException):
            pipe.pfcount("hll")
        with pytest.raises(RedisClusterException):
            pipe.mget(["a", "b"])
        with pytest.raises(RedisClusterException):
            pipe.delete("a", "b")
        assert len(pipe) == 0


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.pipeline(transaction=True),
        lambda c: c.pipeline(True),
        lambda c: c.pipeline(shard_hint="a"),
        lambda c: c.transaction(lambda pipe: None, "a"),
    ],
    ids=["transaction", "positional", "shard-hint", "helper"],
)
def test_cluster_refuses_transactions(
    builds: _BuildCounter, call: Callable[[Any], Any]
) -> None:
    with override_config({"clusters": {"default": CLUSTER}}):
        with pytest.raises(UnsupportedCommandError):
            call(get_client("test"))
    assert builds.calls == 0


@pytest.mark.parametrize(
    "call",
    [
        lambda p: p.watch("a"),
        lambda p: p.multi(),
        lambda p: p.unwatch(),
        lambda p: p.transaction(lambda pipe: None, "a"),
    ],
    ids=["watch", "multi", "unwatch", "helper"],
)
def test_cluster_pipeline_refuses_transactions(call: Callable[[Any], Any]) -> None:
    with override_config({"clusters": {"default": CLUSTER}}):
        pipe = get_client("test").pipeline()
        with pytest.raises(UnsupportedCommandError):
            call(pipe)


@pytest.fixture
def single() -> Iterator[RedisClient]:
    _flush("single")
    with override_config({"clusters": {"default": SINGLE}}):
        yield get_client("test")


def test_watch_raises_when_the_key_changes(single: RedisClient) -> None:
    pipe = single.pipeline()
    pipe.watch("k")
    _plain("single").set("k", "other")
    pipe.multi()
    pipe.set("k", "mine")
    with pytest.raises(WatchError):
        pipe.execute()
    assert _plain("single").get("k") == b"other"


def test_watch_then_multi_queues_until_execute(single: RedisClient) -> None:
    single.set("k", "1")
    with single.pipeline() as pipe:
        pipe.watch("k")
        # After `watch` and before `multi`, commands run at once.
        assert pipe.get("k") == "1"
        pipe.multi()
        assert pipe.set("k", "2") is pipe
        assert _plain("single").get("k") == b"1"
        assert pipe.execute() == [True]
    assert _plain("single").get("k") == b"2"


def test_transaction_helper_retries(single: RedisClient) -> None:
    single.set("k", "0")
    calls: list[int] = []

    def incr(pipe: Any) -> int:
        value = int(pipe.get("k"))
        if not calls:
            _plain("single").set("k", "10")
        calls.append(value)
        pipe.multi()
        pipe.set("k", value + 1)
        return value + 1

    assert single.transaction(incr, "k", value_from_callable=True) == 11
    assert calls == [0, 10]
    assert single.get("k") == "11"


def test_pipeline_keeps_the_queue_when_the_hook_raises(
    kind_case: tuple[str, RedisClient],
) -> None:
    _, c = kind_case
    pipe = c.pipeline(transaction=False)
    pipe.set("a", "1")
    with mock.patch.object(type(c), "_send_pipeline", side_effect=ValueError) as hook:
        for _ in range(2):
            with pytest.raises(ValueError):
                pipe.execute()
    # The hook sees the command again, so a refused command stays refused.
    for call in hook.call_args_list:
        assert [command.entry.name for command in call.args[0]] == ["SET"]
    assert pipe.execute() == [True]
    assert len(pipe) == 0


def test_pipeline_can_retry_when_it_gets_no_connection(single: RedisClient) -> None:
    pipe = single.pipeline()
    pipe.set("a", "1")
    with mock.patch.object(
        pipe.connection_pool, "get_connection", side_effect=RedisConnectionError
    ):
        with pytest.raises(RedisConnectionError):
            pipe.execute()
    assert pipe.execute() == [True]
    assert single.get("a") == "1"


def test_pipeline_hook_sees_the_queue() -> None:
    class Recording(PrefixedRedisClusterClient):
        def _send_pipeline(
            self,
            commands: Sequence[QueuedCommand],
            transaction: bool,
            send: Callable[[], list[Any]],
        ) -> list[Any]:
            replies = send()
            seen.append((list(commands), transaction, replies))
            return replies

    seen: list[tuple[list[QueuedCommand], bool, list[Any]]] = []
    _flush("cluster")
    with override_config({"clusters": {"default": CLUSTER}}):
        backing = get_client("test")._backing
    client = Recording("test", "default", backing, key_prefix=PREFIX)
    pipe = client.pipeline()
    pipe.execute_command("SET", "a", "v")
    pipe.rpush("{q}1", "x").blpop(["{q}1"], timeout=1)
    assert pipe.execute() == [True, 1, ("{q}1", "x")]
    [(commands, transaction, replies)] = seen
    assert [command.entry.name for command in commands] == ["SET", "RPUSH", "BLPOP"]
    assert [command.args for command in commands] == [
        ("SET", "a", "v"),
        ("RPUSH", "{q}1", "x"),
        ("BLPOP", "{q}1", 1),
    ]
    assert [command.sent_args for command in commands] == [
        ("SET", f"{PREFIX}a", "v"),
        ("RPUSH", f"{PREFIX}{{q}}1", "x"),
        ("BLPOP", f"{PREFIX}{{q}}1", 1),
    ]
    assert transaction is False
    # The hook gets the replies before the prefix is removed.
    assert replies[2] == (f"{PREFIX}{{q}}1", "x")


# Scripts.

COUNTER_SCRIPT = "return redis.call('incrby', KEYS[1], ARGV[1])"


def _flush_scripts(kind: str) -> None:
    # The command table refuses `SCRIPT FLUSH`, so a plain client sends it.
    ports = [SINGLE_PORT] if kind == "single" else CLUSTER_PORTS
    for port in ports:
        redis.StrictRedis(port=port).script_flush()


def _script_exists(kind: str, key: str, sha: str) -> bool:
    # On a cluster, the script is cached on the primary of the key's slot.
    port = SINGLE_PORT
    if kind == "cluster":
        node = redis.StrictRedis(port=CLUSTER_PORT)
        slot = node.execute_command("CLUSTER KEYSLOT", key)
        slots = node.execute_command("CLUSTER SLOTS")
        [port] = [int(e[2][1]) for e in slots if e[0] <= slot <= e[1]]
    [exists] = redis.StrictRedis(port=port).script_exists(sha)
    return bool(exists)


def test_registered_script_runs_after_script_flush(
    kind_case: tuple[str, RedisClient],
) -> None:
    kind, c = kind_case
    script = c.register_script(COUNTER_SCRIPT)
    assert script(keys=["k"], args=[1]) == 1
    _flush_scripts(kind)
    assert not _script_exists(kind, "k", script.sha)
    # `EVALSHA` fails with `NOSCRIPT`, and `EVAL` runs and caches it.
    assert script(keys=["k"], args=[2]) == 3
    assert _script_exists(kind, "k", script.sha)
    assert script(keys=["k"], args=[3]) == 6


def test_registered_script_in_a_pipeline(kind_case: tuple[str, RedisClient]) -> None:
    kind, c = kind_case
    script = c.register_script(COUNTER_SCRIPT)
    _flush_scripts(kind)
    pipe = c.pipeline(transaction=False)
    assert script(keys=["k"], args=[1], client=pipe) is pipe
    pipe.get("k")
    assert script(keys=["k"], args=[2], client=pipe) is pipe
    assert pipe.execute() == [1, "1", 3]


def test_registered_script_needs_a_use_case_client(single: RedisClient) -> None:
    script = single.register_script(COUNTER_SCRIPT)
    with pytest.raises(TypeError):
        script(keys=["k"], args=[1], client=_plain("single"))


def test_redis_py_script_on_single(single: RedisClient) -> None:
    # sentry's `load_redis_script` makes scripts this way.
    script = Script(None, COUNTER_SCRIPT.encode())
    assert script(keys=["k"], args=[1], client=single) == 1
    _flush_scripts("single")
    assert script(keys=["k"], args=[2], client=single) == 3
    _flush_scripts("single")
    pipe = single.pipeline(transaction=False)
    script(keys=["k"], args=[3], client=pipe)
    script(keys=["k"], args=[4], client=pipe)
    assert pipe.execute() == [6, 10]


# Locks.


def test_lock(kind_case: tuple[str, RedisClient]) -> None:
    _, c = kind_case
    with c.lock("lk", timeout=10) as lock:
        assert lock.locked()
        assert not c.lock("lk", timeout=10).acquire(blocking=False)
    assert not c.exists("lk")


def test_lock_does_not_change_the_redis_py_lock_class(single: RedisClient) -> None:
    with single.lock("lk", timeout=10) as lock:
        assert isinstance(type(lock).lua_release, RedisClientScript)
    assert not isinstance(Lock.lua_release, RedisClientScript)
    with _plain("single").lock("plain", timeout=10):
        pass


def test_lock_with_the_redis_py_lock_class(
    single: RedisClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As if no plain redis-py lock was made yet, so the scripts are not set.
    for name in ("lua_release", "lua_extend", "lua_reacquire"):
        monkeypatch.setattr(Lock, name, None)
    with single.lock("lk", timeout=10, lock_class=Lock) as lock:
        assert isinstance(lock, Lock)
        assert type(lock) is not Lock
    assert not isinstance(Lock.lua_release, RedisClientScript)
    with _plain("single").lock("plain", timeout=10):
        pass


# Key prefix.

PREFIX = "test-gw1:"

# redis-py 4.x sends `KEYS` to one node unless told otherwise. redis-py-cluster
# 2.x sends it to every primary.
ALL_PRIMARIES: dict[str, Any] = (
    {"target_nodes": redis.RedisCluster.PRIMARIES} if redis.VERSION >= (4,) else {}
)


@pytest.fixture(params=[True, False], ids=["decode", "bytes"])
def prefixed(request: pytest.FixtureRequest) -> Iterator[Case]:
    _flush("cluster")
    with override_config({"clusters": {"default": {**CLUSTER, "key_prefix": PREFIX}}}):
        yield Case(
            get_client("test", decode_responses=request.param),
            request.param,
            "cluster",
        )


def test_key_prefix_picks_the_client_class() -> None:
    config = {
        "clusters": {
            "default": {**CLUSTER, "key_prefix": PREFIX},
            "plain": CLUSTER,
            "single": SINGLE,
        },
        "routes": {"p": "plain", "s": "single"},
    }
    with override_config(config):
        assert type(get_client("test")) is PrefixedRedisClusterClient
        assert type(get_client("p")) is RedisClusterClient
        assert type(get_client("s")) is StrictRedisClient


def test_key_prefix_on_the_server(prefixed: Case) -> None:
    prefixed.client.set("a", "v")
    plain = _plain_cluster()
    assert plain.get(f"{PREFIX}a") == b"v"
    assert plain.get("a") is None
    assert prefixed.client.key_prefix == PREFIX


def _plain_cluster() -> Any:
    # A cluster client that does not flush.
    if redis.VERSION >= (4,):
        return redis.RedisCluster.from_url(f"redis://127.0.0.1:{CLUSTER_PORT}")
    from rediscluster import RedisCluster

    return RedisCluster(startup_nodes=[{"host": "127.0.0.1", "port": CLUSTER_PORT}])


def test_key_prefix_reads_and_replies(prefixed: Case) -> None:
    c, t = prefixed.client, prefixed.t
    c.mset_nonatomic({key: f"v{key}" for key in CROSS_SLOT_KEYS})
    c.set(b"bin", b"x")
    assert c.get("a") == t("va")
    assert c.get(b"bin") == t("x")
    assert c.mget_nonatomic(CROSS_SLOT_KEYS) == [t("va"), t("vb"), t("vc")]
    assert sorted(c.keys("*", **ALL_PRIMARIES)) == sorted(
        [t(k) for k in [*CROSS_SLOT_KEYS, "bin"]]
    )
    assert sorted(c.scan_iter()) == sorted([t(k) for k in [*CROSS_SLOT_KEYS, "bin"]])
    assert list(c.scan_iter(match="a*")) == [t("a")]
    c.set("{u}a", "va")
    assert c.rename("{u}a", "{u}renamed")
    assert c.get("{u}renamed") == t("va")
    assert c.delete("a", "b", "c", "{u}renamed") == 4
    assert sorted(c.keys(**ALL_PRIMARIES)) == [t("bin")]


def test_key_prefix_groups_by_the_prefixed_slot(prefixed: Case) -> None:
    # "a" and "k68769" share a slot, but their prefixed keys do not.
    c, t = prefixed.client, prefixed.t
    keys = ["a", "k68769"]
    assert c._slot("a") == c._slot("k68769")
    assert c._slot(f"{PREFIX}a") != c._slot(f"{PREFIX}k68769")
    assert c.mset_nonatomic({key: key for key in keys}) == [True, True]
    assert c.mget_nonatomic(keys) == [t(key) for key in keys]
    assert c.exists(*keys) == 2
    assert c.delete(*keys) == 2


def test_key_prefix_list_pop_reply(prefixed: Case) -> None:
    c, t = prefixed.client, prefixed.t
    c.rpush("{q}1", "x")
    assert c.blpop(["{q}1", "{q}2"], timeout=1) == (t("{q}1"), t("x"))


def test_key_prefix_script_reply(prefixed: Case) -> None:
    c, t = prefixed.client, prefixed.t
    script = "return {KEYS[1], {KEYS[2], ARGV[1]}}"
    assert c.eval(script, 2, "{s}a", "{s}b", "v") == [t("{s}a"), [t("{s}b"), t("v")]]


def test_key_prefix_refuses_commands_that_see_every_worker(prefixed: Case) -> None:
    with pytest.raises(UnsupportedCommandError):
        prefixed.client.scan(0)
    with pytest.raises(UnsupportedCommandError):
        prefixed.client.randomkey()
    with pytest.raises(UnsupportedCommandError):
        prefixed.client.dbsize()


def test_key_prefix_in_pipelines(prefixed: Case) -> None:
    c, t = prefixed.client, prefixed.t
    pipe = c.pipeline()
    pipe.set("a", "1").rpush("{q}1", "x")
    pipe.blpop(["{q}1", "{q}2"], timeout=1)
    pipe.get("a")
    assert pipe.execute() == [True, 1, (t("{q}1"), t("x")), t("1")]
    plain = _plain_cluster()
    assert plain.get(f"{PREFIX}a") == b"1"
    assert plain.get("a") is None


@pytest.mark.parametrize(
    "queue",
    [
        lambda p: p.blpop(CROSS_SLOT_KEYS, timeout=1),
        lambda p: p.zunionstore("d", CROSS_SLOT_KEYS),
        lambda p: p.exists(*CROSS_SLOT_KEYS),
    ],
    ids=["blpop", "zunionstore", "exists"],
)
def test_cluster_pipeline_refuses_cross_slot_keys_when_queued(
    queue: Callable[[Any], Any],
) -> None:
    _flush("cluster")
    with override_config({"clusters": {"default": CLUSTER}}):
        pipe = get_client("test").pipeline()
        pipe.set("a", "1")
        with pytest.raises(RedisClusterException):
            queue(pipe)
        assert pipe.execute() == [True]


def test_key_prefix_pipeline_checks_the_prefixed_slot(prefixed: Case) -> None:
    # "a" and "k68769" share a slot, but their prefixed keys do not.
    pipe = prefixed.client.pipeline()
    with pytest.raises(RedisClusterException):
        pipe.blpop(["a", "k68769"], timeout=1)
    assert len(pipe) == 0


def test_key_prefix_on_script_keys_and_replies(prefixed: Case) -> None:
    c, t = prefixed.client, prefixed.t
    script = c.register_script(
        "redis.call('set', KEYS[1], ARGV[1]); return {KEYS[1], ARGV[1], 7}"
    )
    assert script(keys=["s1"], args=["v"]) == [t("s1"), t("v"), 7]
    pipe = c.pipeline()
    script(keys=["s2"], args=["w"], client=pipe)
    assert pipe.execute() == [[t("s2"), t("w"), 7]]
    plain = _plain_cluster()
    assert plain.get(f"{PREFIX}s1") == b"v"
    assert plain.get(f"{PREFIX}s2") == b"w"
    assert plain.get("s1") is None


def test_key_prefix_on_the_lock_key(prefixed: Case) -> None:
    plain = _plain_cluster()
    with prefixed.client.lock("lk", timeout=10):
        assert plain.get(f"{PREFIX}lk") is not None
        assert plain.get("lk") is None
    assert plain.get(f"{PREFIX}lk") is None


# Metrics.

METRICS_CLUSTER = "main"


def _recorded(kind: str, metrics: Metrics) -> RedisClient:
    _flush(kind)
    cluster = SINGLE if kind == "single" else CLUSTER
    set_config(
        {"routes": {"uc": METRICS_CLUSTER}, "clusters": {METRICS_CLUSTER: cluster}},
        metrics=metrics,
    )
    return get_client("uc")


@pytest.fixture
def metrics() -> RecordingMetrics:
    return RecordingMetrics()


@pytest.fixture(params=["single", "cluster"])
def recorded(
    request: pytest.FixtureRequest, metrics: RecordingMetrics
) -> tuple[str, RedisClient]:
    return request.param, _recorded(request.param, metrics)


@pytest.fixture
def recorded_single(metrics: RecordingMetrics) -> RedisClient:
    return _recorded("single", metrics)


def _calls(metrics: RecordingMetrics) -> list[tuple[str, str, dict[str, str]]]:
    """
    The calls without their values. Counters count 1, and timings are
    seconds.
    """
    for call in metrics.calls:
        if call.type == "timing":
            assert isinstance(call.value, float)
            assert call.value >= 0
        else:
            assert call.value == 1
    return [(call.type, call.name, call.tags) for call in metrics.calls]


def _command(
    kind: str, command: str, pipeline: bool = False
) -> tuple[str, str, dict[str, str]]:
    tags = {
        "use_case": "uc",
        "cluster": METRICS_CLUSTER,
        "kind": kind,
        "command": command,
        "pipeline": "true" if pipeline else "false",
    }
    return ("increment", "redis.client.command", tags)


def _duration(kind: str, command: str) -> tuple[str, str, dict[str, str]]:
    tags = {
        "use_case": "uc",
        "cluster": METRICS_CLUSTER,
        "kind": kind,
        "command": command,
    }
    return ("timing", "redis.client.duration", tags)


def _error(command: str, error: str) -> tuple[str, str, dict[str, str]]:
    tags = {
        "use_case": "uc",
        "cluster": METRICS_CLUSTER,
        "command": command,
        "error": error,
    }
    return ("increment", "redis.client.error", tags)


def _crossslot(command: str) -> tuple[str, str, dict[str, str]]:
    tags = {"use_case": "uc", "cluster": METRICS_CLUSTER, "command": command}
    return ("increment", "redis.client.crossslot", tags)


def _crossslot_count(metrics: RecordingMetrics) -> int:
    return sum(call.name == "redis.client.crossslot" for call in metrics.calls)


def test_metrics_of_one_command(
    recorded: tuple[str, RedisClient], metrics: RecordingMetrics
) -> None:
    kind, c = recorded
    assert c.set("k", "v", ex=60)
    assert _calls(metrics) == [_command(kind, "SET"), _duration(kind, "SET")]


@pytest.mark.parametrize(
    "kind,transaction,unit",
    [
        ("single", False, "PIPELINE"),
        ("single", True, "MULTI"),
        ("cluster", False, "PIPELINE"),
    ],
    ids=["single", "single-transaction", "cluster"],
)
def test_metrics_of_one_pipeline(
    metrics: RecordingMetrics, kind: str, transaction: bool, unit: str
) -> None:
    c = _recorded(kind, metrics)
    pipe = c.pipeline(transaction=transaction)
    pipe.set("k", "v").get("k")
    assert metrics.calls == []
    assert pipe.execute() == [True, "v"]
    assert _calls(metrics) == [
        _command(kind, "SET", pipeline=True),
        _command(kind, "GET", pipeline=True),
        _duration(kind, unit),
    ]


def test_metrics_of_a_reset_pipeline(
    recorded: tuple[str, RedisClient], metrics: RecordingMetrics
) -> None:
    _, c = recorded
    pipe = c.pipeline(transaction=False)
    pipe.set("k", "v")
    pipe.reset()
    assert pipe.execute() == []
    assert metrics.calls == []


def test_metrics_of_a_command_error(
    recorded: tuple[str, RedisClient],
    metrics: RecordingMetrics,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kind, c = recorded
    error = redis.exceptions.ConnectionError("down")

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(c._backing.get(), "execute_command", fail)
    with pytest.raises(redis.exceptions.ConnectionError) as raised:
        c.get("k")
    assert raised.value is error
    assert _calls(metrics) == [
        _command(kind, "GET"),
        _error("GET", "ConnectionError"),
        _duration(kind, "GET"),
    ]


@pytest.mark.parametrize(
    "kind,transaction,unit",
    [
        ("single", False, "PIPELINE"),
        ("single", True, "MULTI"),
        ("cluster", False, "PIPELINE"),
    ],
    ids=["single", "single-transaction", "cluster"],
)
def test_metrics_of_a_pipeline_error(
    metrics: RecordingMetrics,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    transaction: bool,
    unit: str,
) -> None:
    c = _recorded(kind, metrics)
    error = redis.exceptions.ConnectionError("down")

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise error

    pipe = c.pipeline(transaction=transaction)
    pipe.get("k")
    monkeypatch.setattr(type(pipe)._backing_class, "execute", fail)
    with pytest.raises(redis.exceptions.ConnectionError) as raised:
        pipe.execute()
    assert raised.value is error
    assert _calls(metrics) == [
        _command(kind, "GET", pipeline=True),
        _error(unit, "ConnectionError"),
        _duration(kind, unit),
    ]


def test_metrics_of_an_error_reply(
    recorded_single: RedisClient, metrics: RecordingMetrics
) -> None:
    pipe = recorded_single.pipeline(transaction=False)
    # redis-py `incr` sends `INCRBY`.
    pipe.set("s", "v").execute_command("INCR", "s")
    [ok, reply] = pipe.execute(raise_on_error=False)
    assert ok is True
    assert isinstance(reply, ResponseError)
    assert _calls(metrics) == [
        _command("single", "SET", pipeline=True),
        _command("single", "INCR", pipeline=True),
        _error("INCR", "ResponseError"),
        _duration("single", "PIPELINE"),
    ]


def test_metrics_of_a_server_error(
    recorded: tuple[str, RedisClient], metrics: RecordingMetrics
) -> None:
    kind, c = recorded
    c.set("s", "v")
    with pytest.raises(ResponseError):
        c.lpush("s", "x")
    assert _calls(metrics)[2:] == [
        _command(kind, "LPUSH"),
        _error("LPUSH", "ResponseError"),
        _duration(kind, "LPUSH"),
    ]


def test_metrics_of_an_empty_pipeline(
    recorded: tuple[str, RedisClient], metrics: RecordingMetrics
) -> None:
    _, c = recorded
    assert c.pipeline(transaction=False).execute() == []
    pipe = c.pipeline(transaction=False)
    pipe.get("k")
    pipe.execute()
    metrics.calls.clear()
    # The backing pipeline exists now, and its queue is empty.
    assert pipe.execute() == []
    assert metrics.calls == []


def test_metrics_of_an_empty_transaction_after_watch(
    recorded_single: RedisClient, metrics: RecordingMetrics
) -> None:
    pipe = recorded_single.pipeline()
    pipe.watch("k")
    _plain("single").set("k", "other")
    pipe.multi()
    with pytest.raises(WatchError):
        pipe.execute()
    assert _calls(metrics) == [
        _command("single", "WATCH"),
        _duration("single", "WATCH"),
        _error("MULTI", "WatchError"),
        _duration("single", "MULTI"),
    ]


def test_metrics_of_commands_sent_at_once_after_watch(
    recorded_single: RedisClient, metrics: RecordingMetrics
) -> None:
    recorded_single.set("{u}a", "1")
    metrics.calls.clear()
    with recorded_single.pipeline() as pipe:
        pipe.watch("{u}a")
        assert pipe.get("{u}a") == "1"
        assert pipe.mget("a", "b") == [None, None]
        pipe.multi()
        pipe.set("{u}a", "2")
        assert pipe.execute() == [True]
    assert _calls(metrics) == [
        _command("single", "WATCH"),
        _duration("single", "WATCH"),
        _command("single", "GET"),
        _duration("single", "GET"),
        _command("single", "MGET"),
        _crossslot("MGET"),
        _duration("single", "MGET"),
        _command("single", "SET", pipeline=True),
        _duration("single", "MULTI"),
    ]


def test_metrics_skip_refused_commands(
    recorded: tuple[str, RedisClient], metrics: RecordingMetrics
) -> None:
    _, c = recorded
    with pytest.raises(UnsupportedCommandError):
        c.execute_command("FLUSHDB")
    with pytest.raises(UnsupportedCommandError):
        c.pipeline().execute_command("FLUSHDB")
    assert metrics.calls == []


# Each call runs one command, or one pipeline, on the single kind.
CROSSSLOT_CALLS: dict[str, tuple[Callable[[RedisClient], Any], int, str]] = {
    "mget-tag": (lambda c: c.mget("{a}x", "{a}y"), 0, "MGET"),
    "mget": (lambda c: c.mget("a", "b"), 1, "MGET"),
    "pipeline-mget-tag": (
        lambda c: c.pipeline(transaction=False).mget("{a}x", "{a}y").execute(),
        0,
        "MGET",
    ),
    "pipeline-mget": (
        lambda c: c.pipeline(transaction=False).mget("a", "b").execute(),
        1,
        "MGET",
    ),
    "transaction-mget-tag": (
        lambda c: c.pipeline(transaction=True).mget("{a}x", "{a}y").execute(),
        0,
        "MULTI",
    ),
    "transaction-mget": (
        lambda c: c.pipeline(transaction=True).mget("a", "b").execute(),
        1,
        "MULTI",
    ),
    "transaction-gets": (
        lambda c: c.pipeline(transaction=True).get("a").get("b").execute(),
        1,
        "MULTI",
    ),
    "transaction-gets-tag": (
        lambda c: c.pipeline(transaction=True).get("{a}x").get("{a}y").execute(),
        0,
        "MULTI",
    ),
    "pipeline-gets": (
        lambda c: c.pipeline(transaction=False).get("a").get("b").execute(),
        0,
        "GET",
    ),
    "eval": (lambda c: c.eval("return 1", 2, "a", "b"), 1, "EVAL"),
    "eval-tag": (lambda c: c.eval("return 1", 2, "{a}x", "{a}y"), 0, "EVAL"),
}


@pytest.mark.parametrize(
    "call,count,command", CROSSSLOT_CALLS.values(), ids=CROSSSLOT_CALLS.keys()
)
def test_crossslot_on_single(
    recorded_single: RedisClient,
    metrics: RecordingMetrics,
    call: Callable[[RedisClient], Any],
    count: int,
    command: str,
) -> None:
    call(recorded_single)
    crossslot = [c for c in _calls(metrics) if c[1] == "redis.client.crossslot"]
    assert crossslot == [_crossslot(command)] * count


def test_crossslot_of_a_registered_script(
    recorded_single: RedisClient, metrics: RecordingMetrics
) -> None:
    script = recorded_single.register_script("return 1")
    _flush_scripts("single")
    assert script(keys=["a", "b"]) == 1
    # `EVALSHA` fails with `NOSCRIPT`, then `EVAL` runs.
    assert _calls(metrics) == [
        _command("single", "EVALSHA"),
        _crossslot("EVALSHA"),
        _error("EVALSHA", NoScriptError.__name__),
        _duration("single", "EVALSHA"),
        _command("single", "EVAL"),
        _crossslot("EVAL"),
        _duration("single", "EVAL"),
    ]
    metrics.calls.clear()
    assert script(keys=["a", "b"]) == 1
    assert _calls(metrics) == [
        _command("single", "EVALSHA"),
        _crossslot("EVALSHA"),
        _duration("single", "EVALSHA"),
    ]


def test_no_crossslot_on_cluster(metrics: RecordingMetrics) -> None:
    c = _recorded("cluster", metrics)
    pipe = c.pipeline(transaction=False)
    pipe.get("a").get("b")
    pipe.execute()
    assert c.mget_nonatomic(["a", "b", "c"]) == [None, None, None]
    assert c.exists("a", "b") == 0
    lock = c.lock("lk", timeout=10)
    assert lock.acquire(blocking=False)
    lock.release()
    assert len(metrics.calls) > 0
    assert _crossslot_count(metrics) == 0


def test_cluster_split_helpers_count_each_command(
    metrics: RecordingMetrics,
) -> None:
    c = _recorded("cluster", metrics)
    assert c.exists(*CROSS_SLOT_KEYS) == 0
    assert _calls(metrics) == [
        item
        for _ in CROSS_SLOT_KEYS
        for item in (_command("cluster", "EXISTS"), _duration("cluster", "EXISTS"))
    ]


def test_metrics_of_a_key_prefix_client(metrics: RecordingMetrics) -> None:
    _flush("cluster")
    cluster = {**CLUSTER, "key_prefix": PREFIX}
    set_config(
        {"clusters": {METRICS_CLUSTER: cluster}, "routes": {"uc": METRICS_CLUSTER}},
        metrics=metrics,
    )
    c = get_client("uc")
    assert type(c) is PrefixedRedisClusterClient
    assert c.set("k", "v")
    assert _calls(metrics) == [_command("cluster", "SET"), _duration("cluster", "SET")]


def test_no_metrics_backend(metrics: RecordingMetrics) -> None:
    _recorded("single", metrics).get("k")
    before = list(metrics.calls)
    _flush("single")
    set_config({"clusters": {"default": SINGLE}})
    c = get_client("uc")
    assert c.set("k", "v")
    pipe = c.pipeline()
    pipe.get("k").mget("a", "b")
    assert pipe.execute() == ["v", [None, None]]
    with pytest.raises(ResponseError):
        c.incr("k")
    assert c.register_script("return 1")(keys=["a", "b"]) == 1
    lock = c.lock("lk", timeout=10)
    assert lock.acquire(blocking=False)
    lock.release()
    assert metrics.calls == before


def test_client_keeps_its_metrics_backend(metrics: RecordingMetrics) -> None:
    c = _recorded("single", metrics)
    set_config({"clusters": {"default": SINGLE}}, metrics=RecordingMetrics())
    c.get("k")
    assert _calls(metrics) == [_command("single", "GET"), _duration("single", "GET")]


def test_recording_metrics() -> None:
    metrics = RecordingMetrics()
    assert isinstance(metrics, Metrics)
    metrics.increment("a")
    metrics.gauge("b", 2.5, tags={"t": "x"})
    metrics.timing("c", 3)
    assert metrics.calls == [
        MetricCall("increment", "a", 1, {}),
        MetricCall("gauge", "b", 2.5, {"t": "x"}),
        MetricCall("timing", "c", 3, {}),
    ]
