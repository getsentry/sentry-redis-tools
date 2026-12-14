import logging
import time
import uuid
from typing import Any, Callable

import pytest
import redis
from redis.exceptions import ResponseError

from sentry_redis_tools import (
    MissingTTLError,
    RedisClient,
    get_client,
    override_config,
    set_config,
)
from sentry_redis_tools import config as config_module
from sentry_redis_tools import redis_client as redis_client_module
from sentry_redis_tools.commands import lookup_command
from sentry_redis_tools.config import TtlPolicy
from sentry_redis_tools.ttl import UnitCheck, check_unit
from tests.recording_metrics import RecordingMetrics
from tests.test_redis_client import (
    CLUSTER,
    PREFIX,
    SINGLE,
    SINGLE_PORT,
    _flush,
    _flush_scripts,
    _plain,
)

try:
    from redis.exceptions import RedisClusterException
except ImportError:
    from rediscluster.exceptions import RedisClusterException

Command = tuple[Any, ...]

redis_py_cluster_only = pytest.mark.skipif(
    not redis_client_module._REDIS_PY_CLUSTER, reason="redis-py-cluster 2.x only"
)


# The check of one unit, with no server.


def _check(*commands: Command) -> UnitCheck:
    return check_unit([(lookup_command(args), args) for args in commands])


@pytest.mark.parametrize(
    "commands,violations",
    [
        # One command
        ([("SET", "k", "v")], ["SET"]),
        ([("set", b"k", b"v", b"ex", b"60")], []),
        ([("SET", "k", "v", "KEEPTTL")], ["SET"]),
        ([("SET", "k", "v", "NX", "PX", 60)], []),
        ([("SET", "EX", "EX")], ["SET"]),
        ([("SET", "k", "v", "EX", "NX")], []),
        ([("SETEX", "k", 60, "v")], []),
        ([("PSETEX", "k", 60, "v")], []),
        ([("GETSET", "k", "v")], ["GETSET"]),
        ([("RESTORE", "k", 60, "data")], []),
        ([("RESTORE", "k", 0, "data")], ["RESTORE"]),
        ([("MSET", "a", 1, "b", 2)], ["MSET"]),
        ([("SORT", "k")], []),
        ([("SORT", "k", "STORE", "d")], ["SORT"]),
        ([("XGROUP CREATE", "k", "g", "$", "MKSTREAM")], ["XGROUP CREATE"]),
        ([("DEL", "k")], []),
        ([("HDEL", "k", "f")], []),
        ([("RENAME", "a", "b")], []),
        ([("COPY", "a", "b")], []),
        ([("EXPIRE", "k", 60)], []),
        ([("GET", "k")], []),
        ([("GETEX", "k")], []),
        ([("GETEX", "k", "EX", 60)], []),
        # The order in the unit
        ([("HSET", "k", "f", "v"), ("EXPIRE", "k", 60)], []),
        ([("EXPIRE", "k", 60), ("HSET", "k", "f", "v")], ["HSET"]),
        ([("HSET", "k", "f", "v"), ("EXPIRE", "other", 60)], ["HSET"]),
        ([("SET", "k", "v", "EX", 60), ("INCR", "k")], ["INCR"]),
        ([("SET", "k", "v"), ("GETEX", "k", "PX", 60)], []),
        ([("SET", "k", "v"), ("SET", "k", "v", "EX", 60)], []),
        (
            [("HSET", "k", "f", "v"), ("RENAME", "k", "d"), ("EXPIRE", "d", 60)],
            ["HSET"],
        ),
        # The same key as another type
        ([("SADD", "é", "m"), ("EXPIRE", "é".encode(), 60)], []),
        ([("SADD", 1, "m"), ("EXPIRE", b"1", 60)], []),
        # Every created key needs a TTL, and a source key does not
        ([("MSET", "a", 1, "b", 2), ("EXPIRE", "a", 60)], ["MSET"]),
        ([("MSET", "a", 1, "b", 2), ("EXPIRE", "a", 60), ("EXPIRE", "b", 60)], []),
        ([("BITOP", "AND", "d", "a", "b"), ("EXPIRE", "d", 60)], []),
        ([("ZUNIONSTORE", "d", 2, "a", "b"), ("EXPIRE", "d", 60)], []),
        ([("RPOPLPUSH", "a", "d"), ("EXPIRE", "d", 60)], []),
        ([("RPOPLPUSH", "a", "d"), ("EXPIRE", "a", 60)], ["RPOPLPUSH"]),
        # An `EXPIRE` with no time left deletes the key
        ([("HSET", "k", "f", "v"), ("EXPIRE", "k", 0)], []),
        # A bad TTL is left to the server, which refuses the command
        ([("SET", "k", "v", "EX", "soon")], []),
        # One violation for each command, in order
        ([("SET", "a", "v"), ("GET", "a"), ("INCR", "b")], ["SET", "INCR"]),
        ([("SET", "a", "v"), ("PERSIST", "b")], ["SET", "PERSIST"]),
    ],
)
def test_violations(commands: list[Command], violations: list[str]) -> None:
    assert _check(*commands).violations == violations


# A write with no TTL, then a command that sets a TTL only in some cases.
@pytest.mark.parametrize(
    "later,sets_ttl",
    [
        (("EXPIRE", "k", 60), True),
        (("EXPIRE", "k", 60, "NX"), True),
        (("EXPIRE", "k", 60, "LT"), True),
        (("EXPIRE", "k", 60, "XX"), False),
        (("PEXPIRE", "k", 60_000, "GT"), False),
        (("SET", "k", "v", "EX", 60), True),
        (("SET", "k", "v", "XX", "EX", 60), True),
        (("SET", "k", "v", "NX", "EX", 60), False),
        (("SETEX", "k", 60, "NX"), True),
        (("RESTORE", "k", 60_000, "<dump>", "REPLACE"), True),
        (("RESTORE", "k", 60_000, "<dump>"), False),
        # The server refuses these, and does not undo the earlier write.
        (("EXPIRE", "k", 60.0), False),
        (("RESTORE", "k", 60.0, "<dump>", "REPLACE"), False),
        (("SET", "k", "v", "EX", "soon"), False),
        (("SET", "k", "v", "EX", 0), False),
        (("SET", "k", "v", "EXAT", 0), False),
        (("SETEX", "k", 0, "v"), False),
        (("PSETEX", "k", -1, "v"), False),
        (("GETEX", "k", "EX", 0), False),
    ],
)
def test_later_expiry_agrees_with_the_server(later: Command, sets_ttl: bool) -> None:
    server = redis.StrictRedis(port=SINGLE_PORT)
    server.flushdb()
    server.execute_command("SET", "k", "v")
    dump = server.dump("k")
    later = tuple(dump if arg == "<dump>" else arg for arg in later)
    try:
        server.execute_command(*later)
    except ResponseError as e:
        assert any(
            reason in str(e)
            for reason in ("BUSYKEY", "invalid expire time", "not an integer")
        )
    assert (server.ttl("k") > 0) is sets_ttl

    assert _check(("SET", "k", "v"), later).violations == ([] if sets_ttl else ["SET"])


@pytest.mark.parametrize(
    "command,refused",
    [
        (("PERSIST", "k"), ["PERSIST"]),
        (("GETEX", "k", "PERSIST"), ["GETEX"]),
        (("GETEX", "PERSIST", "EX", 60), []),
        (("SET", "k", "v"), []),
    ],
)
def test_refused(command: Command, refused: list[str]) -> None:
    assert _check(command).refused == refused


def test_unchecked_scripts() -> None:
    names = ["EVAL", "EVALSHA", "FCALL", "EVAL_RO", "EVALSHA_RO", "FCALL_RO"]
    check = _check(*[(name, "x", 1, "k") for name in names])
    assert check.unchecked == ["EVAL", "EVALSHA", "FCALL"]
    assert check.violations == []


@pytest.mark.parametrize(
    "command,ttls",
    [
        (("SET", "k", "v", "EX", 60), [60]),
        (("SET", "k", "v", "PX", 1500), [1.5]),
        (("SETEX", "k", "60", "v"), [60]),
        (("PSETEX", "k", 1500, "v"), [1.5]),
        (("GETEX", "k", "EX", 60), [60]),
        (("EXPIRE", "k", 60), [60]),
        (("PEXPIRE", "k", 1500), [1.5]),
        (("RESTORE", "k", 1500, "data"), [1.5]),
        (("EXPIRE", "k", 0), []),
        (("EXPIRE", "k", -1), []),
        (("EXPIRE", "k", "soon"), []),
    ],
)
def test_ttls(command: Command, ttls: list[float]) -> None:
    assert _check(command).ttls == ttls


@pytest.mark.parametrize(
    "command",
    [
        lambda at: ("SET", "k", "v", "EXAT", at),
        lambda at: ("SET", "k", "v", "PXAT", at * 1000),
        lambda at: ("EXPIREAT", "k", at),
        lambda at: ("PEXPIREAT", "k", at * 1000),
        lambda at: ("RESTORE", "k", at * 1000, "data", "ABSTTL"),
    ],
    ids=["set-exat", "set-pxat", "expireat", "pexpireat", "restore-absttl"],
)
def test_absolute_ttls(command: Callable[[int], Command]) -> None:
    [seconds] = _check(command(int(time.time()) + 1000)).ttls
    assert seconds == pytest.approx(1000, abs=5)


# The policies, through the client.


@pytest.fixture(autouse=True)
def restore_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_module, "_state", config_module._get_state())


@pytest.fixture
def metrics() -> RecordingMetrics:
    return RecordingMetrics()


@pytest.fixture(params=["single", "cluster", "prefixed"])
def kind(request: pytest.FixtureRequest) -> str:
    kind: str = request.param
    return kind


def _client(
    kind: str,
    policy: TtlPolicy,
    metrics: RecordingMetrics,
    use_case: str = "uc",
    decode_responses: bool = True,
) -> RedisClient:
    _flush("single" if kind == "single" else "cluster")
    cluster = {
        "single": SINGLE,
        "cluster": CLUSTER,
        "prefixed": {**CLUSTER, "key_prefix": PREFIX},
    }[kind]
    set_config({"clusters": {"default": cluster}}, metrics=metrics, ttl_policy=policy)
    return get_client(use_case, decode_responses=decode_responses)


def _server_ttl(kind: str, key: str) -> int:
    """
    The TTL of a key as the server sees it: -1 is no TTL, -2 is no key
    """
    name = f"{PREFIX}{key}" if kind == "prefixed" else key
    ttl: int = _plain("single" if kind == "single" else "cluster").ttl(name)
    return ttl


def _ttl_calls(metrics: RecordingMetrics) -> list[tuple[str, float, dict[str, str]]]:
    prefix = "redis.client.ttl."
    return [
        (call.name[len(prefix) :], call.value, call.tags)
        for call in metrics.calls
        if call.name.startswith(prefix)
    ]


def _violation(
    command: str, policy: str, use_case: str = "uc"
) -> tuple[str, float, dict[str, str]]:
    tags = {"use_case": use_case, "command": command, "policy": policy}
    return ("violation", 1, tags)


def _names(metrics: RecordingMetrics) -> list[str]:
    return [call.name for call in metrics.calls]


def test_enforce_refuses_before_the_send(kind: str, metrics: RecordingMetrics) -> None:
    c = _client(kind, "enforce", metrics)
    with pytest.raises(MissingTTLError) as raised:
        c.set("secret", "v")
    assert "'uc'" in str(raised.value) and "SET" in str(raised.value)
    assert "secret" not in str(raised.value)
    assert _server_ttl(kind, "secret") == -2
    assert _ttl_calls(metrics) == [_violation("SET", "enforce")]
    assert _names(metrics) == ["redis.client.ttl.violation"]


def test_report_sends_counts_and_logs_once(
    kind: str, metrics: RecordingMetrics, caplog: pytest.LogCaptureFixture
) -> None:
    # The log is once per process, so each run needs its own use case.
    use_case = f"uc-{uuid.uuid4()}"
    with caplog.at_level(logging.WARNING, logger="sentry_redis_tools"):
        for _ in range(2):
            # A new config does not log again.
            c = _client(kind, "report", metrics, use_case)
            assert c.set("secret", "v")
            assert c.set("secret", "v")
        assert c.rpush("list", "v")
    assert _server_ttl(kind, "secret") == -1
    assert _ttl_calls(metrics) == [_violation("SET", "report", use_case)] * 4 + [
        _violation("RPUSH", "report", use_case)
    ]
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 2
    assert use_case in messages[0] and "SET" in messages[0]
    assert "secret" not in messages[0]
    assert "RPUSH" in messages[1]


def test_enforce_checks_a_pipeline_as_one_unit(
    kind: str, metrics: RecordingMetrics
) -> None:
    c = _client(kind, "enforce", metrics)
    with pytest.raises(MissingTTLError):
        c.hset("h", "f", "v")

    with c.pipeline() as pipe:
        pipe.hset("h", "f", "v")
        pipe.expire("h", 30)
        assert pipe.execute() == [1, True]
    assert 0 < _server_ttl(kind, "h") <= 30

    metrics.calls.clear()
    with c.pipeline() as pipe:
        pipe.expire("h", 10)
        pipe.hset("h2", "f", "v")
        pipe.incr("n")
        # The queue stays, so a second `execute()` is refused too.
        for _ in range(2):
            with pytest.raises(MissingTTLError):
                pipe.execute()
    assert _server_ttl(kind, "h") > 10
    assert _server_ttl(kind, "h2") == -2
    # redis-py `incr` sends `INCRBY`.
    assert (
        _ttl_calls(metrics)
        == [_violation("HSET", "enforce"), _violation("INCRBY", "enforce")] * 2
    )
    assert len(metrics.calls) == 4


@pytest.mark.parametrize("policy", ["enforce", "report"])
def test_persist_is_always_refused(
    kind: str, policy: TtlPolicy, metrics: RecordingMetrics
) -> None:
    c = _client(kind, policy, metrics)
    c.set("k", "v", ex=60)
    metrics.calls.clear()
    with pytest.raises(MissingTTLError):
        c.persist("k")
    with pytest.raises(MissingTTLError):
        c.execute_command("GETEX", "k", "PERSIST")
    pipe = c.pipeline()
    pipe.persist("k")
    with pytest.raises(MissingTTLError):
        pipe.execute()
    assert 0 < _server_ttl(kind, "k") <= 60
    assert _ttl_calls(metrics) == [
        _violation(name, policy) for name in ("PERSIST", "GETEX", "PERSIST")
    ]
    assert len(metrics.calls) == 3


def test_scripts_pass_and_count_as_unchecked(
    kind: str, metrics: RecordingMetrics
) -> None:
    c = _client(kind, "enforce", metrics)
    _flush_scripts("single" if kind == "single" else "cluster")
    script = c.register_script("return redis.call('set', KEYS[1], 'v')")
    assert script(keys=["k"])
    assert script(keys=["k"])
    # The first call falls back from `EVALSHA` to `EVAL`.
    assert _ttl_calls(metrics) == [
        ("unchecked", 1, {"use_case": "uc", "command": name})
        for name in ("EVALSHA", "EVAL", "EVALSHA")
    ]


def test_seconds_of_the_ttls_set(kind: str, metrics: RecordingMetrics) -> None:
    c = _client(kind, "enforce", metrics)
    assert c.set("k", "v", ex=60)
    pipe = c.pipeline()
    pipe.hset("h", "f", "v")
    pipe.expire("h", 30)
    pipe.execute()
    assert _ttl_calls(metrics) == [
        ("seconds", 60, {"use_case": "uc"}),
        ("seconds", 30, {"use_case": "uc"}),
    ]


def test_lock_needs_a_timeout(kind: str, metrics: RecordingMetrics) -> None:
    c = _client(kind, "enforce", metrics)
    with c.lock("lk", timeout=10):
        pass
    with pytest.raises(MissingTTLError):
        c.lock("lk").acquire(blocking=False)
    assert _server_ttl(kind, "lk") == -2


def test_uptime_ranking_pattern_is_a_violation(metrics: RecordingMetrics) -> None:
    # sentry `src/sentry/uptime/autodetect/ranking.py` sets the expiry in a
    # second pipeline.
    c = _client("cluster", "report", metrics)
    pipe = c.pipeline()
    pipe.zincrby("projects", 1, "p1")
    pipe.zincrby("urls", 1, "https://sentry.io")
    pipe.execute()
    pipe = c.pipeline()
    pipe.expire("projects", 60)
    pipe.expire("urls", 60)
    pipe.execute()
    assert _ttl_calls(metrics) == [
        _violation("ZINCRBY", "report"),
        _violation("ZINCRBY", "report"),
        ("seconds", 60, {"use_case": "uc"}),
        ("seconds", 60, {"use_case": "uc"}),
    ]


@pytest.mark.parametrize("policy,other", [("enforce", "report"), ("report", "enforce")])
def test_policy_override_of_one_use_case(policy: TtlPolicy, other: TtlPolicy) -> None:
    _flush("single")
    set_config(
        {"clusters": {"default": SINGLE}},
        ttl_policy=policy,
        ttl_policy_overrides={"special": other},
    )
    refused, passes = "special", "plain"
    if policy == "enforce":
        refused, passes = passes, refused
    with pytest.raises(MissingTTLError):
        get_client(refused).set("k", "v")
    assert get_client(passes).set("k", "v")


def test_override_config_changes_the_policy_in_the_block() -> None:
    _flush("single")
    config = {"clusters": {"default": SINGLE}}
    set_config(config)
    with override_config(
        config, ttl_policy="report", ttl_policy_overrides={"strict": "enforce"}
    ):
        assert get_client("uc").set("k", "v")
        with pytest.raises(MissingTTLError):
            get_client("strict").set("k", "v")
    with pytest.raises(MissingTTLError):
        get_client("uc").set("k", "v")


def test_enforce_refuses_a_write_before_a_bad_expiry(
    kind: str, metrics: RecordingMetrics
) -> None:
    c = _client(kind, "enforce", metrics)
    pipe = c.pipeline()
    pipe.hset("h", "f", "v")
    pipe.execute_command("EXPIRE", "h", 60.0)
    with pytest.raises(MissingTTLError):
        pipe.execute()
    assert _server_ttl(kind, "h") == -2
    assert _ttl_calls(metrics) == [_violation("HSET", "enforce")]


def test_enforce_after_watch(metrics: RecordingMetrics) -> None:
    c = _client("single", "enforce", metrics)
    with c.pipeline() as pipe:
        pipe.watch("k")
        with pytest.raises(MissingTTLError):
            pipe.set("k", "v")
        assert _server_ttl("single", "k") == -2
        # After `multi()`, the commands are one unit again.
        pipe.multi()
        pipe.set("k", "v")
        pipe.expire("k", 60)
        assert pipe.execute() == [True, True]


# Methods that redis-py-cluster builds from several commands.


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.rpoplpush("{u}list", "{u}d"),
        lambda c: c.brpoplpush("{u}list", "{u}d", timeout=1),
        lambda c: c.smove("{u}set", "{u}d", "m"),
        lambda c: c.sdiffstore("{u}d", ["{u}set", "{u}none"]),
        lambda c: c.sinterstore("{u}d", ["{u}set", "{u}set"]),
        lambda c: c.sunionstore("{u}d", ["{u}set", "{u}none"]),
    ],
    ids=[
        "rpoplpush",
        "brpoplpush",
        "smove",
        "sdiffstore",
        "sinterstore",
        "sunionstore",
    ],
)
def test_refused_move_or_store_changes_no_key(
    call: Callable[[Any], Any], metrics: RecordingMetrics
) -> None:
    c = _client("cluster", "enforce", metrics)
    plain = _plain("cluster")
    plain.rpush("{u}list", "a", "m")
    plain.sadd("{u}set", "a", "m")
    plain.set("{u}d", "old")
    with pytest.raises(MissingTTLError):
        call(c)
    assert plain.lrange("{u}list", 0, -1) == [b"a", b"m"]
    assert plain.smembers("{u}set") == {b"a", b"m"}
    assert plain.get("{u}d") == b"old"


def test_move_and_store_replies_on_cluster(metrics: RecordingMetrics) -> None:
    c = _client("cluster", "report", metrics)
    c.rpush("{u}list", "a", "b")
    c.sadd("{u}set", "a", "b")
    c.sadd("{u}other", "b")
    assert c.rpoplpush("{u}list", "{u}l2") == "b"
    assert c.brpoplpush("{u}list", "{u}l2", timeout=1) == "a"
    assert c.lrange("{u}l2", 0, -1) == ["a", "b"]
    assert c.sdiffstore("{u}d", ["{u}set", "{u}other"]) == 1
    assert c.sinterstore("{u}d", ["{u}set", "{u}other"]) == 1
    assert c.sunionstore("{u}d", ["{u}set", "{u}other"]) == 2
    assert c.smove("{u}set", "{u}s2", "a")
    assert c.smembers("{u}s2") == {"a"}
    with pytest.raises(RedisClusterException):
        c.sunionstore("a", ["b", "c"])


# The payload of `DUMP` is binary, so these clients do not decode replies.


@redis_py_cluster_only
def test_refused_cross_slot_rename_changes_no_key(metrics: RecordingMetrics) -> None:
    c = _client("cluster", "enforce", metrics, decode_responses=False)
    plain = _plain("cluster")
    plain.set("a", "new")
    plain.set("b", "old")
    with pytest.raises(MissingTTLError):
        c.rename("a", "b")
    assert plain.get("a") == b"new"
    assert plain.get("b") == b"old"
    assert _ttl_calls(metrics) == [_violation("RESTORE", "enforce")]


@redis_py_cluster_only
@pytest.mark.parametrize("kind", ["cluster", "prefixed"])
def test_cross_slot_rename(kind: str, metrics: RecordingMetrics) -> None:
    c = _client(kind, "enforce", metrics, decode_responses=False)
    c.set("a", "new", ex=60)
    c.set("b", "old", ex=600)
    assert c.rename("a", "b")
    assert c.get("b") == b"new"
    assert 0 < _server_ttl(kind, "b") <= 60
    assert _server_ttl(kind, "a") == -2

    assert c.renamenx("b", "c")
    assert c.get("c") == b"new"
    with pytest.raises(ResponseError, match="no such key"):
        c.rename("a", "c")
    with pytest.raises(ResponseError, match="are the same"):
        c.rename("c", "c")
    assert c.get("c") == b"new"


@redis_py_cluster_only
def test_cross_slot_rename_in_report_keeps_no_ttl(metrics: RecordingMetrics) -> None:
    c = _client("cluster", "report", metrics, decode_responses=False)
    c.set("a", "new")
    assert c.rename("a", "b")
    assert _server_ttl("cluster", "b") == -1
    assert _server_ttl("cluster", "a") == -2


def test_policies_with_no_metrics_backend() -> None:
    _flush("single")
    set_config(
        {"clusters": {"default": SINGLE}}, ttl_policy_overrides={"loose": "report"}
    )
    with pytest.raises(MissingTTLError):
        get_client("uc").set("k", "v")
    assert get_client("loose").set("k", "v")
