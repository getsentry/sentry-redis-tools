import logging
import uuid
from typing import Any

import pytest

from sentry_redis_tools import (
    MissingTTLError,
    RedisClient,
    get_client,
    override_config,
    set_config,
)
from sentry_redis_tools import config as config_module
from sentry_redis_tools.commands import lookup_command
from sentry_redis_tools.config import TtlPolicy
from sentry_redis_tools.ttl import UnitCheck, Violation, check_unit
from tests.recording_metrics import RecordingMetrics
from tests.test_redis_client import (
    CLUSTER,
    PREFIX,
    SINGLE,
    _flush,
    _flush_scripts,
    _plain,
)

Command = tuple[Any, ...]


# The check of one unit, with no server.


def _check(*commands: Command) -> UnitCheck:
    return check_unit([(lookup_command(args), args) for args in commands])


def _commands(violations: list[Violation]) -> list[str]:
    return [violation.command for violation in violations]


@pytest.mark.parametrize(
    "commands,missing",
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
        # A later expiry that the server refuses covers nothing
        ([("HSET", "k", "f", "v"), ("EXPIRE", "k", 60.0)], ["HSET"]),
        ([("HSET", "k", "f", "v"), ("SET", "k", "v", "EX", "soon")], ["HSET"]),
        # A later expiry that the server skips covers nothing
        ([("HSET", "k", "f", "v"), ("EXPIRE", "k", 60, "XX")], ["HSET"]),
        ([("SET", "k", "v"), ("SET", "k", "v", "NX", "EX", 60)], ["SET"]),
        # The skipped expiry itself writes nothing with no TTL
        ([("SET", "k", "v", "NX", "EX", 60)], []),
        ([("EXPIRE", "k", 60, "GT")], []),
        # `RESTORE` with a TTL of 0 sets none
        (
            [("SET", "k", "v"), ("RESTORE", "k", 0, "data", "REPLACE")],
            ["SET", "RESTORE"],
        ),
        # One violation for each command, in order
        ([("SET", "a", "v"), ("GET", "a"), ("INCR", "b")], ["SET", "INCR"]),
        ([("SET", "a", "v"), ("PERSIST", "b")], ["SET"]),
    ],
)
def test_missing(commands: list[Command], missing: list[str]) -> None:
    assert _commands(_check(*commands).missing) == missing


@pytest.mark.parametrize(
    "command,removed",
    [
        (("PERSIST", "k"), ["PERSIST"]),
        (("GETEX", "k", "PERSIST"), ["GETEX"]),
        (("GETEX", "PERSIST", "EX", 60), []),
        (("SET", "k", "v"), []),
    ],
)
def test_removed(command: Command, removed: list[str]) -> None:
    assert _commands(_check(command).removed) == removed


def test_scripts_are_not_checked() -> None:
    names = ["EVAL", "EVALSHA", "FCALL", "EVAL_RO", "EVALSHA_RO", "FCALL_RO"]
    assert _check(*[(name, "x", 1, "k") for name in names]) == ([], [])


@pytest.mark.parametrize(
    "expiry,covers",
    [
        (("SET", "k", "v", "EX", 60), True),
        (("SET", "k", "v", "PX", 1500), True),
        (("SET", "k", "v", "EXAT", 2000000000), True),
        (("SET", "k", "v", "PXAT", 2000000000000), True),
        (("SETEX", "k", "60", "v"), True),
        (("PSETEX", "k", 1500, "v"), True),
        (("GETEX", "k", "EX", 60), True),
        (("EXPIRE", "k", 60), True),
        (("EXPIREAT", "k", 2000000000), True),
        (("PEXPIRE", "k", 1500), True),
        (("PEXPIREAT", "k", 2000000000000), True),
        (("RESTORE", "k", 1500, "data", "REPLACE"), True),
        (("RESTORE", "k", 2000000000000, "data", "REPLACE", "ABSTTL"), True),
        # No time left deletes the key
        (("EXPIRE", "k", 0), True),
        (("EXPIRE", "k", -1), True),
        (("PEXPIREAT", "k", 1), True),
        # Conditions that a key with no TTL meets
        (("EXPIRE", "k", 60, "NX"), True),
        (("EXPIRE", "k", 60, "LT"), True),
        (("SET", "k", "v", "XX", "EX", 60), True),
        # Conditions that a key with no TTL does not meet: the server skips these
        (("EXPIRE", "k", 60, "XX"), False),
        (("EXPIRE", "k", 60, "GT"), False),
        (("EXPIREAT", "k", 2000000000, "GT"), False),
        (("PEXPIRE", "k", 1500, b"gt"), False),
        (("PEXPIREAT", "k", 2000000000000, "XX"), False),
        (("SET", "k", "v", "NX", "EX", 60), False),
        (("SET", "k", "v", "EX", 60, "nx"), False),
        # The server refuses these
        (("EXPIRE", "k", "soon"), False),
        (("SET", "k", "v", "EX"), False),
        (("SET", "k", "v", "EX", 0), False),
        (("SET", "k", "v", "PX", -1), False),
        (("SET", "k", "v", "EXAT", 0), False),
        (("SETEX", "k", 0, "v"), False),
        (("PSETEX", "k", -5, "v"), False),
        (("GETEX", "k", "EX", 0), False),
        # The key exists, and there is no `REPLACE`
        (("RESTORE", "k", 1500, "data"), False),
    ],
)
def test_expiry_covers_an_earlier_write(expiry: Command, covers: bool) -> None:
    missing = _check(("HSET", "k", "f", "v"), expiry).missing
    assert _commands(missing) == ([] if covers else ["HSET"])


@pytest.mark.parametrize(
    "commands,missing,removed",
    [
        ([("SET", "k", "v")], [Violation("SET", "k")], []),
        ([("SET", b"k", "v")], [Violation("SET", "k")], []),
        # The first key with no TTL, not the first key
        (
            [("MSET", "a", "1", "b", "2"), ("EXPIRE", "a", 60)],
            [Violation("MSET", "b")],
            [],
        ),
        ([("PERSIST", "k")], [], [Violation("PERSIST", "k")]),
    ],
)
def test_violation_keys(
    commands: list[Command], missing: list[Violation], removed: list[Violation]
) -> None:
    assert _check(*commands) == UnitCheck(removed, missing)


# The policies, through the client.


@pytest.fixture(autouse=True)
def restore_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_module, "_state", config_module._get_state())


@pytest.fixture
def metrics() -> RecordingMetrics:
    return RecordingMetrics()


@pytest.fixture(params=["single", "cluster", "prefixed"])
def kind(request: pytest.FixtureRequest) -> str:
    kind = request.param
    assert isinstance(kind, str)
    return kind


def _client(
    kind: str,
    policy: TtlPolicy,
    metrics: RecordingMetrics,
    use_case: str = "uc",
) -> RedisClient:
    _flush("single" if kind == "single" else "cluster")
    cluster = {
        "single": SINGLE,
        "cluster": CLUSTER,
        "prefixed": {**CLUSTER, "key_prefix": PREFIX},
    }[kind]
    set_config({"clusters": {"default": cluster}}, metrics=metrics, ttl_policy=policy)
    return get_client(use_case)


def _server_ttl(kind: str, key: str) -> int:
    """
    The TTL of a key as the server sees it: -1 is no TTL, -2 is no key
    """
    name = f"{PREFIX}{key}" if kind == "prefixed" else key
    ttl = _plain("single" if kind == "single" else "cluster").ttl(name)
    assert isinstance(ttl, int)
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
    c = _client(kind, TtlPolicy.ENFORCE, metrics)
    with pytest.raises(MissingTTLError) as raised:
        c.set("secret", "v")
    # The key as sent, with the prefix of a prefixed client
    key = f"{PREFIX}secret" if kind == "prefixed" else "secret"
    assert str(raised.value) == (
        f"use case 'uc': SET (key {key!r}) would leave a key with no TTL"
    )
    assert _server_ttl(kind, "secret") == -2
    assert _ttl_calls(metrics) == [_violation("SET", TtlPolicy.ENFORCE)]
    assert _names(metrics) == ["redis.client.ttl.violation"]


def test_report_sends_counts_and_logs_once(
    kind: str, metrics: RecordingMetrics, caplog: pytest.LogCaptureFixture
) -> None:
    # The log is once per process, so each run needs its own use case.
    use_case = f"uc-{uuid.uuid4()}"
    with caplog.at_level(logging.WARNING, logger="sentry_redis_tools"):
        for _ in range(2):
            # A new config does not log again.
            c = _client(kind, TtlPolicy.REPORT, metrics, use_case)
            assert c.set("secret", "v")
            assert c.set("secret", "v")
        assert c.rpush("list", "v")
    assert _server_ttl(kind, "secret") == -1
    assert _ttl_calls(metrics) == [
        _violation("SET", TtlPolicy.REPORT, use_case)
    ] * 4 + [_violation("RPUSH", TtlPolicy.REPORT, use_case)]
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 2
    assert use_case in messages[0] and "SET" in messages[0]
    assert "secret'" in messages[0]
    assert "RPUSH" in messages[1]


def test_enforce_checks_a_pipeline_as_one_unit(
    kind: str, metrics: RecordingMetrics
) -> None:
    c = _client(kind, TtlPolicy.ENFORCE, metrics)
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
        == [
            _violation("HSET", TtlPolicy.ENFORCE),
            _violation("INCRBY", TtlPolicy.ENFORCE),
        ]
        * 2
    )
    assert len(metrics.calls) == 4


@pytest.mark.parametrize("policy", [TtlPolicy.ENFORCE, TtlPolicy.REPORT])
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


def test_scripts_pass_unchecked(kind: str, metrics: RecordingMetrics) -> None:
    c = _client(kind, TtlPolicy.ENFORCE, metrics)
    _flush_scripts("single" if kind == "single" else "cluster")
    script = c.register_script("return redis.call('set', KEYS[1], 'v')")
    assert script(keys=["k"])
    assert script(keys=["k"])
    assert _ttl_calls(metrics) == []


def test_lock_needs_a_timeout(kind: str, metrics: RecordingMetrics) -> None:
    c = _client(kind, TtlPolicy.ENFORCE, metrics)
    with c.lock("lk", timeout=10):
        pass
    with pytest.raises(MissingTTLError):
        c.lock("lk").acquire(blocking=False)
    assert _server_ttl(kind, "lk") == -2


def test_uptime_ranking_pattern_is_a_violation(metrics: RecordingMetrics) -> None:
    # sentry `src/sentry/uptime/autodetect/ranking.py` sets the expiry in a
    # second pipeline.
    c = _client("cluster", TtlPolicy.REPORT, metrics)
    pipe = c.pipeline()
    pipe.zincrby("projects", 1, "p1")
    pipe.zincrby("urls", 1, "https://sentry.io")
    pipe.execute()
    pipe = c.pipeline()
    pipe.expire("projects", 60)
    pipe.expire("urls", 60)
    pipe.execute()
    assert _ttl_calls(metrics) == [
        _violation("ZINCRBY", TtlPolicy.REPORT),
        _violation("ZINCRBY", TtlPolicy.REPORT),
    ]


@pytest.mark.parametrize(
    "policy,other",
    [(TtlPolicy.ENFORCE, TtlPolicy.REPORT), (TtlPolicy.REPORT, TtlPolicy.ENFORCE)],
)
def test_policy_override_of_one_use_case(policy: TtlPolicy, other: TtlPolicy) -> None:
    _flush("single")
    set_config(
        {"clusters": {"default": SINGLE}},
        ttl_policy=policy,
        ttl_policy_overrides={"special": other},
    )
    refused, passes = "special", "plain"
    if policy == TtlPolicy.ENFORCE:
        refused, passes = passes, refused
    with pytest.raises(MissingTTLError):
        get_client(refused).set("k", "v")
    assert get_client(passes).set("k", "v")


def test_override_config_changes_the_policy_in_the_block() -> None:
    _flush("single")
    config = {"clusters": {"default": SINGLE}}
    set_config(config)
    with override_config(
        config,
        ttl_policy=TtlPolicy.REPORT,
        ttl_policy_overrides={"strict": TtlPolicy.ENFORCE},
    ):
        assert get_client("uc").set("k", "v")
        with pytest.raises(MissingTTLError):
            get_client("strict").set("k", "v")
    with pytest.raises(MissingTTLError):
        get_client("uc").set("k", "v")


def test_enforce_refuses_a_write_before_a_bad_expiry(
    kind: str, metrics: RecordingMetrics
) -> None:
    c = _client(kind, TtlPolicy.ENFORCE, metrics)
    pipe = c.pipeline()
    pipe.hset("h", "f", "v")
    pipe.execute_command("EXPIRE", "h", 60.0)
    with pytest.raises(MissingTTLError):
        pipe.execute()
    assert _server_ttl(kind, "h") == -2
    assert _ttl_calls(metrics) == [_violation("HSET", TtlPolicy.ENFORCE)]


@pytest.mark.parametrize(
    "expiry",
    [
        ("EXPIRE", "h", 60, "XX"),
        ("EXPIRE", "h", 60, "GT"),
        ("SET", "h", "v", "NX", "EX", 60),
        ("SET", "h", "v", "EX", 0),
        ("RESTORE", "h", 60, b"data"),
    ],
)
def test_report_a_write_before_a_skipped_expiry(
    expiry: Command, metrics: RecordingMetrics
) -> None:
    # The server leaves the hash with no TTL, so the check must count it.
    c = _client("single", TtlPolicy.REPORT, metrics)
    pipe = c.pipeline(transaction=False)
    pipe.hset("h", "f", "v")
    pipe.execute_command(*expiry)
    pipe.execute(raise_on_error=False)
    assert _server_ttl("single", "h") == -1
    assert _ttl_calls(metrics) == [_violation("HSET", TtlPolicy.REPORT)]


def test_enforce_after_watch(metrics: RecordingMetrics) -> None:
    c = _client("single", TtlPolicy.ENFORCE, metrics)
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


def test_policies_with_no_metrics_backend() -> None:
    _flush("single")
    set_config(
        {"clusters": {"default": SINGLE}},
        ttl_policy_overrides={"loose": TtlPolicy.REPORT},
    )
    with pytest.raises(MissingTTLError):
        get_client("uc").set("k", "v")
    assert get_client("loose").set("k", "v")
