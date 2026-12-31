import contextvars
import enum
import gc
import logging
import os
import random
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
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
from sentry_redis_tools import delegator as delegator_module
from sentry_redis_tools import factory as factory_module
from sentry_redis_tools import redis_client as redis_client_module
from sentry_redis_tools.config import TtlPolicy
from sentry_redis_tools.prefixed_client import PrefixedRedisClusterClient
from sentry_redis_tools.metrics import Metrics, Tags
from sentry_redis_tools.delegator import (
    ClusterDelegatorClient,
    StrictDelegatorClient,
)
from sentry_redis_tools.redis_client import QueuedCommand
from sentry_redis_tools.retrying_cluster import ClusterError
from sentry_redis_tools.testing import drain_delegators
from tests.conftest import initialize_redis_cluster
from tests.recording_metrics import MetricCall, RecordingMetrics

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

# The secondary of most delegator tests: db 1 of the single Redis, so it can be
# told apart from a primary on db 0.
SINGLE_DB1: dict[str, Any] = {**SINGLE, "db": 1}


@pytest.fixture(autouse=True)
def restore_config(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # Puts the config state back after the test. `override_config` takes the TTL
    # policy from this state, so most tests can write keys with no TTL.
    state = config_module._State(
        config_module.UseCaseConfig({}, {}), ttl_policy=TtlPolicy.REPORT
    )
    monkeypatch.setattr(config_module, "_state", state)
    yield
    # Mirrored writes must not land in the next test.
    drain_delegators()


def _delegator(
    primary: dict[str, Any], secondary: dict[str, Any], exposure: float = 1.0
) -> dict[str, Any]:
    """
    A config whose `default` is a delegator from `primary` to `secondary`
    """
    return {
        "clusters": {
            "default": {
                "kind": "delegator",
                "clusters": [
                    {"name": "primary", "primary": True},
                    {"name": "secondary", "primary": False, "exposure": exposure},
                ],
            },
            "primary": primary,
            "secondary": secondary,
        }
    }


def _config(kind: str, delegated: bool) -> dict[str, Any]:
    """
    A config whose `default` is a cluster of `kind`, or a delegator from it to
    db 1 of the single Redis
    """
    cluster = SINGLE if kind == "single" else CLUSTER
    if not delegated:
        return {"clusters": {"default": cluster}}
    redis.StrictRedis(port=SINGLE_PORT, db=1).flushdb()
    return _delegator(cluster, SINGLE_DB1)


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
    monkeypatch.setattr(factory_module, "_build_backing", counter)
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
        (kind, decode, delegated)
        for delegated in (False, True)
        for kind in ("single", "cluster")
        for decode in (True, False)
    ],
    ids=lambda p: f"{p[0]}-{'decode' if p[1] else 'bytes'}"
    + ("-delegator" if p[2] else ""),
)
def case(request: pytest.FixtureRequest) -> Iterator[Case]:
    kind, decode, delegated = request.param
    _flush(kind)
    with override_config(_config(kind, delegated)):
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


# Each case also runs on a delegator from that kind.
_DATA_PARAMS = [(*p, delegated) for delegated in (False, True) for p in _DATA_CASES]


def _data_case_id(
    param: tuple[str, bool, Optional[dict[str, Any]], bool],
) -> str:
    kind, decode, options, delegated = param
    name = f"{kind}-{'decode' if decode else 'bytes'}"
    if options is not None:
        name = f"{name}-pipeline-{options.get('transaction', 'default')}"
    return f"{name}-delegator" if delegated else name


@pytest.fixture(params=_DATA_PARAMS, ids=[_data_case_id(p) for p in _DATA_PARAMS])
def data_case(request: pytest.FixtureRequest) -> Iterator[Case]:
    kind, decode, options, delegated = request.param
    _flush(kind)
    with override_config(_config(kind, delegated)):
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
    c.set("t", "v")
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


@pytest.fixture(
    params=[("single", False), ("cluster", False), ("single", True), ("cluster", True)],
    ids=["single", "cluster", "single-delegator", "cluster-delegator"],
)
def kind_case(request: pytest.FixtureRequest) -> Iterator[tuple[str, RedisClient]]:
    kind, delegated = request.param
    _flush(kind)
    with override_config(_config(kind, delegated)):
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
    client = Recording(
        "test", "default", backing, key_prefix=PREFIX, ttl_policy=TtlPolicy.REPORT
    )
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
    # A delegator's secondary shares the server's script cache: its mirrored
    # `EVAL` must not arrive after the flush.
    drain_delegators()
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


def _recorded(
    kind: str, metrics: Metrics, ttl_policy: TtlPolicy = TtlPolicy.REPORT
) -> RedisClient:
    _flush(kind)
    cluster = SINGLE if kind == "single" else CLUSTER
    set_config(
        {"routes": {"uc": METRICS_CLUSTER}, "clusters": {METRICS_CLUSTER: cluster}},
        metrics=metrics,
        ttl_policy=ttl_policy,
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
    seconds. The TTL metrics have their own tests.
    """
    calls = [c for c in metrics.calls if not c.name.startswith("redis.client.ttl.")]
    for call in calls:
        if call.type == "timing":
            assert isinstance(call.value, float)
            assert call.value >= 0
        else:
            assert call.value == 1
    return [(call.type, call.name, call.tags) for call in calls]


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


def test_pipeline_counts_each_command_name_once(
    recorded: tuple[str, RedisClient], metrics: RecordingMetrics
) -> None:
    kind, c = recorded
    pipe = c.pipeline(transaction=False)
    pipe.set("a", "1").get("a").set("b", "2").set("c", "3")
    assert pipe.execute() == [True, "1", True, True]
    counts = [call for call in metrics.calls if call.name == "redis.client.command"]
    assert [(call.name, call.value, call.tags) for call in counts] == [
        ("redis.client.command", 3, _command(kind, "SET", pipeline=True)[2]),
        ("redis.client.command", 1, _command(kind, "GET", pipeline=True)[2]),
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


def test_metrics_of_a_registered_script(
    recorded_single: RedisClient, metrics: RecordingMetrics
) -> None:
    script = recorded_single.register_script("return 1")
    _flush_scripts("single")
    assert script(keys=["a", "b"]) == 1
    # `EVALSHA` fails with `NOSCRIPT`, then `EVAL` runs.
    assert _calls(metrics) == [
        _command("single", "EVALSHA"),
        _error("EVALSHA", NoScriptError.__name__),
        _duration("single", "EVALSHA"),
        _command("single", "EVAL"),
        _duration("single", "EVAL"),
    ]
    metrics.calls.clear()
    assert script(keys=["a", "b"]) == 1
    assert _calls(metrics) == [
        _command("single", "EVALSHA"),
        _duration("single", "EVALSHA"),
    ]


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
        ttl_policy=TtlPolicy.REPORT,
    )
    c = get_client("uc")
    assert type(c) is PrefixedRedisClusterClient
    assert c.set("k", "v")
    assert _calls(metrics) == [_command("cluster", "SET"), _duration("cluster", "SET")]


def test_no_metrics_backend(metrics: RecordingMetrics) -> None:
    _recorded("single", metrics).get("k")
    before = list(metrics.calls)
    _flush("single")
    set_config({"clusters": {"default": SINGLE}}, ttl_policy=TtlPolicy.REPORT)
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


# Delegator.


def _plain_db1() -> redis.StrictRedis:
    return redis.StrictRedis(port=SINGLE_PORT, db=1)


def _plain_of(cluster: dict[str, Any]) -> Any:
    if cluster is CLUSTER:
        return _plain_cluster()
    return redis.StrictRedis(port=SINGLE_PORT, db=cluster.get("db", 0))


def _delegator_metrics(
    metrics: Metrics,
    primary: dict[str, Any] = SINGLE,
    secondary: dict[str, Any] = SINGLE_DB1,
    exposure: float = 1.0,
) -> RedisClient:
    _flush("single")
    _plain_db1().flushdb()
    if CLUSTER in (primary, secondary):
        _flush("cluster")
    set_config(
        {**_delegator(primary, secondary, exposure), "routes": {"uc": "default"}},
        metrics=metrics,
        ttl_policy=TtlPolicy.REPORT,
    )
    return get_client("uc")


def _delegator_calls(
    metrics: RecordingMetrics, name: str
) -> list[tuple[Union[int, float], dict[str, str]]]:
    return [
        (call.value, call.tags)
        for call in metrics.calls
        if call.name == f"redis.delegator.secondary.{name}"
    ]


@pytest.fixture
def held_workers(monkeypatch: pytest.MonkeyPatch) -> Iterator[threading.Event]:
    """
    Workers wait for the event before they take anything from their queue
    """
    release = threading.Event()
    run = delegator_module._Worker._run

    def held(self: Any) -> None:
        release.wait()
        run(self)

    monkeypatch.setattr(delegator_module._Worker, "_run", held)
    yield release
    release.set()


@pytest.mark.parametrize(
    "primary,client_class",
    [(SINGLE, StrictDelegatorClient), (CLUSTER, ClusterDelegatorClient)],
    ids=["single", "cluster"],
)
def test_delegator_client_class(
    primary: dict[str, Any], client_class: type[RedisClient]
) -> None:
    config = {**_delegator(primary, SINGLE_DB1), "routes": {"direct": "primary"}}
    with override_config(config):
        client = get_client("test")
        direct = get_client("direct")
    assert type(client) is client_class
    assert client._backing is direct._backing


# Keys of the mixed workload, with hash tags so that a cluster takes each command.
_WORKLOAD_KEYS = [
    "{a}s",
    "{a}n",
    "{a}l",
    "{b}h",
    "{b}gone",
    "{b}z",
    "{b}set",
    "{b}m",
    "{c}u",
    "{c}old",
    "{c}new",
    "{c}e",
]


def _workload(client: RedisClient, transactions: bool) -> None:
    client.set("{a}s", "1", ex=100)
    client.incr("{a}n")
    client.expire("{a}n", 100)
    client.hset("{b}h", "f", "v")
    client.set("{b}gone", "x")
    client.delete("{b}gone")
    client.set("{c}u", "x")
    client.unlink("{c}u")
    client.set("{c}old", "x", ex=100)
    client.rename("{c}old", "{c}new")
    pipe = client.pipeline(transaction=False)
    pipe.rpush("{a}l", "x", "y").expire("{a}l", 100).zadd("{b}z", {"m": 1})
    pipe.execute()
    if transactions:
        pipe = client.pipeline(transaction=True)
        pipe.sadd("{b}set", "m").incrby("{b}m", 5)
        pipe.execute()
    client.eval("return redis.call('set', KEYS[1], ARGV[1])", 1, "{c}e", "v")


def _snapshot(
    plain: Any, keys: Sequence[str] = _WORKLOAD_KEYS
) -> dict[str, tuple[Any, bool]]:
    """
    Each of `keys` with its value and whether it has a TTL
    """
    reads: dict[bytes, Callable[[str], Any]] = {
        b"none": lambda k: None,
        b"string": plain.get,
        b"hash": plain.hgetall,
        b"list": lambda k: plain.lrange(k, 0, -1),
        b"set": plain.smembers,
        b"zset": lambda k: plain.zrange(k, 0, -1, withscores=True),
    }
    snapshot = {}
    for key in keys:
        kind = plain.type(key)
        kind = kind if isinstance(kind, bytes) else kind.encode()
        snapshot[key] = (reads[kind](key), plain.ttl(key) > 0)
    return snapshot


@pytest.mark.parametrize(
    "primary,secondary",
    [(SINGLE, SINGLE_DB1), (CLUSTER, SINGLE_DB1), (SINGLE, CLUSTER)],
    ids=["single-to-single", "cluster-to-single", "single-to-cluster"],
)
def test_delegator_mirrors_a_mixed_workload(
    metrics: RecordingMetrics, primary: dict[str, Any], secondary: dict[str, Any]
) -> None:
    client = _delegator_metrics(metrics, primary, secondary)
    _workload(client, transactions=primary is SINGLE)
    drain_delegators()
    expected = _snapshot(_plain_of(primary))
    assert expected["{c}new"] == (b"x", True)
    assert expected["{b}gone"] == (None, False)
    assert _snapshot(_plain_of(secondary)) == expected
    assert _delegator_calls(metrics, "dropped") == []


def test_delegator_moves_hash_tags_together(metrics: RecordingMetrics) -> None:
    client = _delegator_metrics(metrics, exposure=0.5)
    tags = [f"t{i}" for i in range(100)]
    for tag in tags:
        pipe = client.pipeline(transaction=False)
        for j in range(3):
            pipe.set(f"{{{tag}}}:{j}", "v", ex=100)
        pipe.execute()
    drain_delegators()
    secondary = _plain_db1()
    mirrored = {
        tag: secondary.exists(*[f"{{{tag}}}:{j}" for j in range(3)]) for tag in tags
    }
    assert set(mirrored.values()) == {0, 3}
    skipped = sum(value for value, _ in _delegator_calls(metrics, "skipped"))
    assert skipped == 3 * list(mirrored.values()).count(0)


def test_delegator_mirrors_to_each_secondary_by_its_exposure(
    metrics: RecordingMetrics,
) -> None:
    _flush("single")
    _flush("cluster")
    _plain_db1().flushdb()
    config = _delegator(SINGLE, SINGLE_DB1, exposure=0.0)
    config["clusters"]["default"]["clusters"].append(
        {"name": "other", "primary": False, "exposure": 1.0}
    )
    config["clusters"]["other"] = CLUSTER
    set_config(
        {**config, "routes": {"uc": "default"}},
        metrics=metrics,
        ttl_policy=TtlPolicy.REPORT,
    )
    client = get_client("uc")
    client.set("{a}k", "v", ex=100)
    # No keys, so slot 0: the first slot that any exposure above 0 selects.
    client.eval("return redis.call('set', 'e', '1')", 0)
    drain_delegators()
    assert _plain_db1().exists("{a}k", "e") == 0
    assert _plain_cluster().get("{a}k") == b"v"
    assert [
        (call.value, call.tags["secondary"])
        for call in metrics.calls
        if call.name == "redis.delegator.config"
    ] == [(0.0, "secondary"), (1.0, "other")]


def test_delegator_mirrors_nothing_when_the_primary_fails(
    metrics: RecordingMetrics,
) -> None:
    client = _delegator_metrics(metrics)
    _plain("single").set("s", "v")
    with pytest.raises(ResponseError):
        # On the secondary, which has no "s", this would make a list.
        client.lpush("s", "x")
    drain_delegators()
    assert _plain_db1().exists("s") == 0
    assert _delegator_calls(metrics, "enqueued") == []
    assert _delegator_calls(metrics, "dropped") == []


def test_delegator_mirroring_failure_does_not_fail_the_command(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class BrokenMetrics(RecordingMetrics):
        def increment(
            self, name: str, value: Union[int, float] = 1, tags: Optional[Tags] = None
        ) -> None:
            if name.startswith("redis.delegator."):
                raise RuntimeError("metrics are down")
            super().increment(name, value, tags)

    client = _delegator_metrics(BrokenMetrics())
    with caplog.at_level(logging.ERROR, logger="sentry_redis_tools"):
        assert client.set("k", "v") is True
    assert client.get("k") == "v"
    assert "redis delegator: mirroring failed for use case 'uc'" in caplog.text


def test_delegator_does_not_mirror_reads(metrics: RecordingMetrics) -> None:
    client = _delegator_metrics(metrics)
    client.get("k")
    client.pipeline(transaction=False).get("k").exists("k").execute()
    drain_delegators()
    assert _delegator_calls(metrics, "enqueued") == []


@pytest.mark.parametrize(
    "primary,transaction",
    [(SINGLE, False), (SINGLE, True), (CLUSTER, False)],
    ids=["single", "single-transaction", "cluster"],
)
def test_delegator_pipeline_error_mirrors_the_rest(
    metrics: RecordingMetrics, primary: dict[str, Any], transaction: bool
) -> None:
    client = _delegator_metrics(metrics, primary)
    _plain_of(primary).set("{a}s", "v")
    pipe = client.pipeline(transaction=transaction)
    pipe.set("{a}1", "1").lpush("{a}s", "x").set("{a}2", "2")
    with pytest.raises(
        ResponseError, match=r"^Command # 2 \(LPUSH \{a\}s x\) of pipeline caused error"
    ):
        pipe.execute()
    drain_delegators()
    assert _plain_db1().mget("{a}1", "{a}s", "{a}2") == [b"1", None, b"2"]
    # A mirrored LPUSH would succeed on the secondary and make "{a}s" a list.
    assert _plain_db1().exists("{a}s") == 0
    # Without `raise_on_error` the error stays in place, as on the primary's kind.
    pipe = client.pipeline(transaction=transaction)
    replies = pipe.set("{a}3", "3").lpush("{a}s", "x").execute(raise_on_error=False)
    assert replies[0] is True
    assert isinstance(replies[1], ResponseError)


def test_delegator_drops_a_whole_unit_when_the_queue_is_full(
    metrics: RecordingMetrics,
    monkeypatch: pytest.MonkeyPatch,
    held_workers: threading.Event,
) -> None:
    monkeypatch.setattr(delegator_module, "_QUEUE_SIZE", 2)
    client = _delegator_metrics(metrics)
    assert client.set("first", "1", ex=100)
    # Takes the last place in the queue as one unit, though it has two commands.
    pipe = client.pipeline(transaction=False)
    assert pipe.incr("n").expire("n", 100).execute() == [1, True]
    pipe = client.pipeline(transaction=False)
    assert pipe.incr("m").expire("m", 100).execute() == [1, True]
    held_workers.set()
    drain_delegators()
    secondary = _plain_db1()
    assert secondary.get("first") == b"1"
    assert (secondary.get("n"), secondary.ttl("n") > 0) == (b"1", True)
    assert secondary.exists("m") == 0
    assert _delegator_calls(metrics, "dropped") == [
        (2, {"use_case": "uc", "secondary": "secondary", "reason": "queue_full"})
    ]


def test_delegator_reports_the_queue_depth_after_each_batch(
    metrics: RecordingMetrics,
    monkeypatch: pytest.MonkeyPatch,
    held_workers: threading.Event,
) -> None:
    monkeypatch.setattr(delegator_module, "_BATCH_SIZE", 1)
    client = _delegator_metrics(metrics)
    client.set("a", "1", ex=100)
    client.set("b", "1", ex=100)
    held_workers.set()
    drain_delegators()
    assert _delegator_calls(metrics, "queue_depth") == [
        (1, {"use_case": "uc", "secondary": "secondary"}),
        (0, {"use_case": "uc", "secondary": "secondary"}),
    ]


def test_delegator_drops_a_batch_when_the_secondary_fails(
    metrics: RecordingMetrics,
) -> None:
    down = {**SINGLE, "port": _closed_port(), "client_args": {"_retries": 0}}
    client = _delegator_metrics(metrics, secondary=down)
    assert client.set("k", "v", ex=100)
    drain_delegators()
    assert _plain("single").get("k") == b"v"
    assert _delegator_calls(metrics, "dropped") == [
        (
            1,
            {
                "use_case": "uc",
                "secondary": "secondary",
                "reason": "error",
                "error": "ConnectionError",
            },
        )
    ]
    assert _delegator_calls(metrics, "queue_depth") == [
        (0, {"use_case": "uc", "secondary": "secondary"})
    ]
    assert _delegator_calls(metrics, "lag") == []


def test_delegator_counts_commands_that_fail_on_the_secondary(
    metrics: RecordingMetrics,
) -> None:
    client = _delegator_metrics(metrics)
    # A string on the secondary only, so the mirrored RPUSH fails there.
    _plain_db1().set("l", "v")
    pipe = client.pipeline(transaction=False)
    assert pipe.rpush("l", "x").set("k", "1").execute() == [1, True]
    drain_delegators()
    tags = {"use_case": "uc", "secondary": "secondary"}
    assert _delegator_calls(metrics, "written") == [(1, tags)]
    assert _delegator_calls(metrics, "dropped") == [
        (1, {**tags, "reason": "error", "error": "ResponseError"})
    ]


def test_delegator_records_its_config_outside_the_cache_lock() -> None:
    held: list[bool] = []

    class SlowMetrics(RecordingMetrics):
        def gauge(self, *args: Any, **kwargs: Any) -> None:
            held.append(factory_module._cache_lock.locked())

    set_config(_delegator(SINGLE, SINGLE_DB1), metrics=SlowMetrics())
    get_client("uc")
    get_client("uc")
    # Once, for the call that built the client
    assert held == [False]


def test_delegator_worker_does_not_start_in_the_callers_context(
    metrics: RecordingMetrics, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The Sentry SDK patches `Thread.start` to copy the trace it finds in the context
    trace: contextvars.ContextVar[str] = contextvars.ContextVar("trace")
    seen: list[Optional[str]] = []
    start = threading.Thread.start

    def recording_start(self: threading.Thread) -> None:
        seen.append(trace.get(None))
        start(self)

    monkeypatch.setattr(threading.Thread, "start", recording_start)
    client = _delegator_metrics(metrics)
    token = trace.set("caller")
    try:
        client.incr("n")
    finally:
        trace.reset(token)
    drain_delegators()
    assert seen == [None]
    assert _plain_db1().get("n") == b"1"


def test_delegator_has_one_worker_per_use_case_and_secondary() -> None:
    with override_config(_delegator(SINGLE, SINGLE_DB1)):
        a = get_client("a")
        a_bytes = get_client("a", decode_responses=False)
        b = get_client("b")
    assert a._secondaries[0].worker is a_bytes._secondaries[0].worker
    assert a._secondaries[0].worker is not b._secondaries[0].worker


@pytest.mark.parametrize(
    "error", [redis.TimeoutError, redis.ConnectionError], ids=["timeout", "connection"]
)
@pytest.mark.parametrize(
    "patched,call,count",
    [
        ("redis.StrictRedis.execute_command", lambda c: c.incr("n"), 1),
        (
            "redis.client.Pipeline._execute_pipeline",
            lambda c: c.pipeline(transaction=False).incr("n").incr("m").execute(),
            2,
        ),
    ],
    ids=["command", "pipeline"],
)
def test_delegator_counts_writes_the_primary_may_have_run(
    metrics: RecordingMetrics,
    patched: str,
    call: Callable[[RedisClient], Any],
    count: int,
    error: type[Exception],
) -> None:
    primary = {**SINGLE, "client_args": {"_retries": 0}}
    client = _delegator_metrics(metrics, primary=primary)
    with mock.patch(patched, side_effect=error()):
        with pytest.raises(error):
            call(client)
    drain_delegators()
    assert _plain_db1().exists("n", "m") == 0
    assert _delegator_calls(metrics, "dropped") == [
        (count, {"use_case": "uc", "secondary": "secondary", "reason": "unconfirmed"})
    ]


@pytest.mark.parametrize(
    "call,count",
    [
        (lambda c: c.incr("{a}n"), 1),
        (lambda c: c.pipeline().incr("{a}n").incr("{a}m").execute(), 2),
    ],
    ids=["command", "pipeline"],
)
def test_delegator_counts_writes_a_stalled_cluster_node_may_have_run(
    metrics: RecordingMetrics, call: Callable[[RedisClient], Any], count: int
) -> None:
    # A real stall, not a mock: redis-py-cluster ends its own retries with a
    # `ClusterError`, and a cluster pipeline gives the timeout as a reply.
    primary = {**CLUSTER, "client_args": {"socket_timeout": 0.05}}
    client = _delegator_metrics(metrics, primary=primary)
    node = redis.StrictRedis(port=CLUSTER_PORT)
    slot = node.execute_command("CLUSTER KEYSLOT", "{a}n")
    slots = node.execute_command("CLUSTER SLOTS")
    [port] = [int(e[2][1]) for e in slots if e[0] <= slot <= e[1]]
    owner = redis.StrictRedis(port=port)
    # Writes only: a node paused for every command does not run `CLIENT UNPAUSE`.
    owner.execute_command("CLIENT PAUSE", 60000, "WRITE")
    try:
        with pytest.raises((redis.TimeoutError, ClusterError)):
            call(client)
    finally:
        owner.execute_command("CLIENT UNPAUSE")
    assert _delegator_calls(metrics, "dropped") == [
        (count, {"use_case": "uc", "secondary": "secondary", "reason": "unconfirmed"})
    ]


def test_delegator_mirrors_writes_between_watch_and_multi(
    metrics: RecordingMetrics,
) -> None:
    client = _delegator_metrics(metrics)
    with client.pipeline() as pipe:
        pipe.watch("k")
        assert pipe.set("w", "1") is True
        pipe.multi()
        pipe.set("k", "2")
        assert pipe.execute() == [True]
    drain_delegators()
    assert _plain_db1().mget("w", "k") == [b"1", b"2"]
    # Each once: the write after `MULTI` is not also mirrored when it is queued.
    assert [value for value, _ in _delegator_calls(metrics, "enqueued")] == [1, 1]


def test_delegator_refuses_blocking_commands(builds: _BuildCounter) -> None:
    with override_config(_delegator(SINGLE, SINGLE_DB1)):
        client = get_client("test")
        with pytest.raises(UnsupportedCommandError):
            client.blpop("l", timeout=1)
    assert builds.calls == 0


@pytest.mark.parametrize(
    "args",
    [
        ("MSET", "a", "1", "b", "2"),
        ("EVAL", "return redis.call('set', 'e', '1')", 0),
    ],
    ids=["cross-slot", "no-keys"],
)
def test_delegator_drops_cross_slot_units_for_a_cluster_secondary(
    metrics: RecordingMetrics, held_workers: threading.Event, args: tuple[Any, ...]
) -> None:
    client = _delegator_metrics(metrics, secondary=CLUSTER)
    client.execute_command(*args)
    client.set("{a}ok", "1", ex=100)
    # Both units are queued before the worker sends anything, so they would
    # share a batch.
    held_workers.set()
    drain_delegators()
    plain = _plain_cluster()
    assert plain.get("{a}ok") == b"1"
    assert [plain.exists(key) for key in ("a", "b", "e")] == [0, 0, 0]
    assert _delegator_calls(metrics, "dropped") == [
        (1, {"use_case": "uc", "secondary": "secondary", "reason": "crossslot"})
    ]


def test_delegator_mirrors_cross_slot_writes_to_a_single_secondary(
    metrics: RecordingMetrics,
) -> None:
    client = _delegator_metrics(metrics)
    client.mset({"a": "1", "b": "2"})
    drain_delegators()
    assert _plain_db1().mget("a", "b") == [b"1", b"2"]
    assert _delegator_calls(metrics, "dropped") == []


# A secondary on another server than the primary: two databases of one server share
# its script cache.
_TWO_SERVERS = pytest.mark.parametrize(
    "primary,secondary",
    [(SINGLE, CLUSTER), (CLUSTER, SINGLE)],
    ids=["single-to-cluster", "cluster-to-single"],
)


def _load_on_primary(primary: dict[str, Any], script: str) -> str:
    """
    Remove every script, then load `script` on the primary with a plain client
    """
    _flush_scripts("single")
    _flush_scripts("cluster")
    ports = [SINGLE_PORT] if primary is SINGLE else CLUSTER_PORTS
    [sha] = {redis.StrictRedis(port=port).script_load(script) for port in ports}
    return str(sha)


@_TWO_SERVERS
@pytest.mark.parametrize("source", ["register_script", "SCRIPT LOAD", "EVAL"])
def test_delegator_sends_evalsha_as_eval(
    metrics: RecordingMetrics,
    primary: dict[str, Any],
    secondary: dict[str, Any],
    source: str,
) -> None:
    client = _delegator_metrics(metrics, primary, secondary)
    # A body for each case, since the client remembers bodies for the whole process
    script = f"return redis.call('append', KEYS[1], ARGV[1]) -- {source} {primary}"
    sha = _load_on_primary(primary, script)
    if source == "register_script":
        client.register_script(script)
    elif source == "SCRIPT LOAD":
        client.script_load(script)
    else:
        client.eval(script, 1, "other", "x")
    pipe = client.pipeline(transaction=False)
    pipe.set("k", "a", ex=100)
    pipe.execute_command("EVALSHA", sha.upper().encode(), 1, "k", "b")
    pipe.append("k", "c")
    assert pipe.execute() == [True, 2, 3]
    drain_delegators()
    assert _plain_of(secondary).get("k") == b"abc"
    assert _delegator_calls(metrics, "dropped") == []


@_TWO_SERVERS
def test_delegator_mirrors_a_lock_release_after_a_config_change(
    metrics: RecordingMetrics, primary: dict[str, Any], secondary: dict[str, Any]
) -> None:
    # redis-py registers the scripts of a lock class once in a process
    for _ in range(2):
        client = _delegator_metrics(metrics, primary, secondary)
        _load_on_primary(primary, Lock.LUA_RELEASE_SCRIPT)
        lock = client.lock("lk", timeout=100)
        assert lock.acquire()
        drain_delegators()
        assert _plain_of(secondary).exists("lk")
        lock.release()
        drain_delegators()
        assert not _plain_of(secondary).exists("lk")


def test_delegator_drops_a_script_with_an_unknown_body(
    metrics: RecordingMetrics, caplog: pytest.LogCaptureFixture
) -> None:
    client = _delegator_metrics(metrics, SINGLE, CLUSTER)
    # The log is once per process, so each run needs its own script.
    script = f"return redis.call('incr', KEYS[1]) -- {uuid.uuid4()}"
    sha = _load_on_primary(SINGLE, script)
    for expected in (1, 2):
        pipe = client.pipeline(transaction=False)
        pipe.execute_command("EVALSHA", sha, 1, "n")
        pipe.set("k", expected, ex=100)
        assert pipe.execute() == [expected, True]
    drain_delegators()
    assert _plain_cluster().get("k") == b"2"
    assert not _plain_cluster().exists("n")
    tags = {"use_case": "uc", "secondary": "secondary"}
    assert (
        _delegator_calls(metrics, "dropped")
        == [(1, {**tags, "reason": "noscript"})] * 2
    )
    assert _delegator_calls(metrics, "enqueued") == [(1, tags)] * 2
    [message] = [r.getMessage() for r in caplog.records]
    assert "'uc'" in message and sha in message


def test_drain_delegators_raises_after_the_timeout(
    metrics: RecordingMetrics, held_workers: threading.Event
) -> None:
    client = _delegator_metrics(metrics)
    client.set("k", "v", ex=100)
    with pytest.raises(TimeoutError):
        drain_delegators(timeout=0.01)
    held_workers.set()
    drain_delegators()
    assert _plain_db1().get("k") == b"v"


def test_delegator_worker_of_an_old_config_sends_its_queue_then_stops(
    metrics: RecordingMetrics,
    monkeypatch: pytest.MonkeyPatch,
    held_workers: threading.Event,
) -> None:
    monkeypatch.setattr(delegator_module, "_IDLE_SECONDS", 0.05)
    old = _delegator_metrics(metrics)
    old.set("a", "1", ex=100)
    [secondary] = old._secondaries
    thread = secondary.worker._thread
    set_config({"clusters": {"default": SINGLE}}, ttl_policy=TtlPolicy.REPORT)
    get_client("uc")
    held_workers.set()
    drain_delegators()
    assert _plain_db1().get("a") == b"1"
    thread.join(5)
    assert not thread.is_alive()
    # A caller can still hold the old client
    old.set("b", "1", ex=100)
    drain_delegators()
    assert _plain_db1().get("b") == b"1"


def test_delegator_sends_a_write_that_arrives_as_its_worker_stops(
    metrics: RecordingMetrics, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(delegator_module, "_IDLE_SECONDS", 0.01)
    client = _delegator_metrics(metrics)
    [secondary] = client._secondaries
    is_empty = secondary.worker.queue.empty
    writer = threading.Thread(target=client.incr, args=("n",))
    started = threading.Event()

    def empty() -> bool:
        # The worker checks this right before it stops, so write between the two
        result: bool = is_empty()
        if not started.is_set():
            writer.start()
            writer.join(0.2)
            started.set()
        return result

    monkeypatch.setattr(secondary.worker.queue, "empty", empty)
    client.incr("n")
    assert started.wait(5)
    writer.join(5)
    drain_delegators()
    assert _plain_db1().get("n") == b"2"


def test_delegator_sends_a_write_queued_when_no_thread_could_start(
    metrics: RecordingMetrics,
) -> None:
    client = _delegator_metrics(metrics)
    with mock.patch("threading.Thread.start", side_effect=RuntimeError):
        assert client.incr("n") == 1
    assert client.incr("n") == 2
    drain_delegators()
    assert _plain_db1().get("n") == b"2"


def test_delegator_in_a_forked_child(
    metrics: RecordingMetrics, held_workers: threading.Event
) -> None:
    client = _delegator_metrics(metrics)
    client.incr("parent")
    [secondary] = client._secondaries
    # As if other threads held them at the time of the fork
    locks = [
        factory_module._cache_lock,
        client._backing._lock,
        secondary.worker._lock,
        secondary.worker._backing._lock,
    ]
    for lock in locks:
        lock.acquire()
    pid = os.fork()
    if pid == 0:
        status = 1
        try:
            signal.alarm(10)  # ends a child that waits for a lock
            held_workers.set()
            get_client("uc").incr("child")
            drain_delegators()
            status = 0
        finally:
            os._exit(status)
    for lock in locks:
        lock.release()
    assert os.waitpid(pid, 0)[1] == 0
    secondary_db = _plain_db1()
    assert (secondary_db.get("child"), secondary_db.get("parent")) == (b"1", None)
    held_workers.set()
    drain_delegators()
    assert secondary_db.get("parent") == b"1"


_EXIT_SCRIPT = """
import atexit, multiprocessing, sys, time
from sentry_redis_tools import delegator, get_client, set_config
from sentry_redis_tools.config import TtlPolicy
from sentry_redis_tools.testing import drain_delegators
from tests.recording_metrics import RecordingMetrics

config, delay, process = {config!r}, {delay}, {process!r}

class Printing(RecordingMetrics):
    def increment(self, name, value=1, tags=None):
        if name.endswith("secondary.dropped"):
            print(tags["reason"], value, flush=True)

send = delegator._Worker._send

def slow(self, units):
    time.sleep(delay)
    send(self, units)

def main():
    delegator._Worker._send = slow
    set_config(config, metrics=Printing(), ttl_policy=TtlPolicy.REPORT)
    # Set before the first write, so it runs after the workers are closed
    atexit.register(lambda: get_client("uc").incr("late"))
    for _ in range(300):
        get_client("uc").incr("n")

if process == "main":
    main()
else:
    # The child must set its own exit hook, although its parent already set one
    set_config(config, ttl_policy=TtlPolicy.REPORT)
    get_client("uc").incr("parent")
    drain_delegators()
    child = multiprocessing.get_context("fork").Process(target=main)
    child.start()
    child.join()
"""


@pytest.mark.parametrize("process", ["main", "multiprocessing"])
@pytest.mark.parametrize(
    "delay,sent,dropped", [(0.2, 300, 1), (60, 0, 301)], ids=["sent", "too-slow"]
)
def test_delegator_sends_or_counts_queued_writes_at_exit(
    process: str, delay: float, sent: int, dropped: int
) -> None:
    config = _config("single", True)
    _flush("single")
    script = _EXIT_SCRIPT.format(config=config, delay=delay, process=process)
    start = time.monotonic()
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    assert time.monotonic() - start < 10
    assert int(_plain_db1().get("n") or 0) == sent
    counted = [line.split() for line in result.stdout.splitlines()]
    assert {reason for reason, _ in counted} == {"shutdown"}
    assert sum(int(value) for _, value in counted) == dropped


_EXIT_HOOK_SCRIPT = """
import atexit, time
from sentry_redis_tools import delegator, get_client, set_config
from sentry_redis_tools.config import TtlPolicy

delegator._IDLE_SECONDS = 0.05
set_config({config!r}, ttl_policy=TtlPolicy.REPORT)
client = get_client("uc")
client.incr("n")
[secondary] = client._secondaries
while secondary.worker._thread is not None:
    time.sleep(0.01)

send = delegator._Worker._send

def slow(self, units):
    # Without this, the write can be sent before the process ends by chance
    time.sleep(0.2)
    send(self, units)

delegator._Worker._send = slow
# Set after the first write, so it runs before the workers are closed
atexit.register(lambda: client.incr("n"))
"""


def test_delegator_sends_a_write_from_an_exit_hook_after_its_thread_stopped() -> None:
    config = _config("single", True)
    _flush("single")
    result = subprocess.run(
        [sys.executable, "-c", _EXIT_HOOK_SCRIPT.format(config=config)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert _plain_db1().get("n") == b"2"


class _StrKey(str, enum.Enum):
    A = "{x}1"


@pytest.mark.parametrize(
    "key",
    [
        "k",
        "{x}1",
        b"{x}1",
        memoryview(b"{x}1"),
        7,
        1.5,
        _StrKey.A,
        "{}x",
        "{}{x}",
        "{x",
        "x}{y}",
        "ключ{x}",
    ],
    ids=[
        "str",
        "str-tag",
        "bytes",
        "memoryview",
        "int",
        "float",
        "str-enum",
        "empty-tag",
        "empty-then-tag",
        "open-brace",
        "close-then-tag",
        "non-ascii",
    ],
)
def test_key_slot_is_the_slot_of_redis(key: Any) -> None:
    # A plain client encodes the key as redis-py sends it.
    slot = redis.StrictRedis(port=CLUSTER_PORT).execute_command("CLUSTER KEYSLOT", key)
    assert delegator_module._key_slot(key) == slot


def test_selected_slots_are_spread_over_the_slot_range() -> None:
    # Cluster nodes own ranges of slots, so a low exposure must not select
    # only the first ones.
    selected = [s for s in range(16384) if delegator_module._selected(s, 0.01)]
    assert len(selected) == 164
    thirds = [sum(s * 3 // 16384 == third for s in selected) for third in range(3)]
    assert min(thirds) > 40


_RANDOM_KEYS = ["{a}1", "{a}2", "{b}1", "{b}2", "c"]


def _random_write(rng: random.Random) -> tuple[Any, ...]:
    key = rng.choice(_RANDOM_KEYS)
    other = rng.choice([k for k in _RANDOM_KEYS if k[:3] == key[:3]])
    value = rng.choice(["1", "2", "x"])
    script = "return redis.call('set', KEYS[1], ARGV[1], 'EX', 100)"
    writes: list[tuple[Any, ...]] = [
        ("SET", key, value),
        ("SET", key, value, "EX", 100),
        ("SET", key, value, "NX"),
        ("INCR", key),
        ("APPEND", key, value),
        ("DEL", key, other),
        ("EXPIRE", key, 100),
        ("RENAME", key, other),
        ("HINCRBY", key, "f", 2),
        ("HDEL", key, "f"),
        ("RPUSH", key, value, "z"),
        ("LPOP", key),
        ("RPOPLPUSH", key, other),
        ("SADD", key, value),
        ("SUNIONSTORE", other, key),
        ("ZINCRBY", key, 1.5, "m"),
        ("ZPOPMIN", key),
        ("EVAL", script, 1, key, value),
    ]
    return rng.choice(writes)


@pytest.mark.parametrize("seed", range(100))
def test_delegator_random_writes(metrics: RecordingMetrics, seed: int) -> None:
    # Many writes fail on the primary (a key of another type), so this also checks
    # that a failed command is neither mirrored nor counted.
    rng = random.Random(seed)
    primary, secondary = [
        (SINGLE, SINGLE_DB1),
        (CLUSTER, SINGLE_DB1),
        (SINGLE, CLUSTER),
    ][seed % 3]
    exposure = rng.choice([1.0, rng.random()])
    client = _delegator_metrics(metrics, primary, secondary, exposure)
    succeeded = 0
    for _ in range(15):
        pipe = client.pipeline(transaction=False)
        for _ in range(rng.choice([1, 1, 5])):
            pipe.execute_command(*_random_write(rng))
        replies = pipe.execute(raise_on_error=False)
        succeeded += sum(not isinstance(reply, Exception) for reply in replies)
    drain_delegators()
    counts = {
        name: sum(value for value, _ in _delegator_calls(metrics, name))
        for name in ("skipped", "enqueued", "written", "dropped")
    }
    assert counts["dropped"] == 0
    assert counts["skipped"] + counts["enqueued"] == succeeded
    if exposure == 1.0:
        assert counts["written"] == counts["enqueued"]
        expected = _snapshot(_plain_of(primary), _RANDOM_KEYS)
        assert _snapshot(_plain_of(secondary), _RANDOM_KEYS) == expected


def test_selected_slots_stay_selected() -> None:
    # A ramp must not stop mirroring a key that it already mirrors.
    before: set[int] = set()
    for exposure in (0.0, 0.01, 0.1, 0.5, 0.9, 1.0):
        selected = {s for s in range(16384) if delegator_module._selected(s, exposure)}
        assert before <= selected
        before = selected
    assert len(before) == 16384


def test_delegator_metrics(
    metrics: RecordingMetrics, held_workers: threading.Event
) -> None:
    client = _delegator_metrics(metrics)
    assert client.set("k", "v", ex=60)
    # So that the worker's metrics come after the client's
    held_workers.set()
    drain_delegators()
    tags = {"use_case": "uc", "secondary": "secondary"}
    assert [
        (call.type, call.name, call.value, call.tags)
        for call in metrics.calls
        if call.type != "timing" and not call.name.startswith("redis.client.ttl.")
    ] == [
        (
            "gauge",
            "redis.delegator.config",
            1.0,
            {"use_case": "uc", "primary": "primary", "secondary": "secondary"},
        ),
        (
            "increment",
            "redis.client.command",
            1,
            {
                "use_case": "uc",
                "cluster": "default",
                "kind": "delegator",
                "command": "SET",
                "pipeline": "false",
            },
        ),
        ("increment", "redis.delegator.secondary.enqueued", 1, tags),
        ("increment", "redis.delegator.secondary.written", 1, tags),
        ("gauge", "redis.delegator.secondary.queue_depth", 0, tags),
    ]
    [lag] = [call for call in metrics.calls if call.name.endswith(".lag")]
    assert lag.type == "timing"
    assert lag.tags == tags
    assert lag.value >= 0
