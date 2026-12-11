import inspect
from typing import Any, Iterator

import pytest
import redis

from sentry_redis_tools import UnsupportedCommandError
from sentry_redis_tools.clients import RedisCluster
from sentry_redis_tools.commands import (
    COMMANDS,
    command_name,
    created_key_positions,
    key_positions,
    key_slot,
    lookup_command,
    normalize_args,
)
from sentry_redis_tools.redis_client import (
    RedisClusterClient,
    RedisClusterClientPipeline,
    StrictRedisClient,
    StrictRedisClientPipeline,
)

# The Valkey node from `make redis-cluster`. Its version is pinned in
# docker-compose.yml, so its `COMMAND INFO` answers do not change between runs.
SERVER_PORT = 16379


def _keys(*args: object) -> list[object]:
    words = normalize_args(args)
    return [words[i] for i in key_positions(lookup_command(args), args)]


# Key positions.


def test_mget_keys() -> None:
    assert _keys("MGET", "a", "b", "c") == ["a", "b", "c"]


def test_mset_keys() -> None:
    assert _keys("MSET", "a", 1, "b", 2) == ["a", "b"]


def test_eval_keys() -> None:
    assert _keys("EVAL", "script", 2, "a", "b", "x") == ["a", "b"]


def test_eval_with_no_keys() -> None:
    assert _keys("EVAL", "script", 0, "x") == []


def test_eval_with_more_numkeys_than_arguments() -> None:
    assert _keys("EVAL", "script", 3, "a") == []


def test_zunionstore_keys() -> None:
    assert _keys("ZUNIONSTORE", "d", 2, "a", "b", "WEIGHTS", 1, 2) == ["d", "a", "b"]


@pytest.mark.parametrize(
    "args",
    [
        ("XREAD", "STREAMS", "s1", "s2", 0, 0),
        ("XREAD", "COUNT", 1, "STREAMS", "s1", "s2", 0, 0),
        ("XREAD", "BLOCK", 100, "STREAMS", "s1", "s2", 0, 0),
        ("XREAD", "COUNT", 1, "BLOCK", 100, "STREAMS", "s1", "s2", 0, 0),
    ],
)
def test_xread_keys(args: tuple[object, ...]) -> None:
    assert _keys(*args) == ["s1", "s2"]


def test_xreadgroup_keys() -> None:
    args = ("XREADGROUP", "GROUP", "streams", "c", "NOACK", "STREAMS", "s1", ">")
    assert _keys(*args) == ["s1"]


def test_key_positions_count_the_subcommand() -> None:
    args = ("XGROUP CREATE", "k", "g", "$")
    assert key_positions(lookup_command(args), args) == [2]


# TTL flags.

SETS_TTL = [
    "SET",
    "RESTORE",
    "SETEX",
    "PSETEX",
    "EXPIRE",
    "EXPIREAT",
    "PEXPIRE",
    "PEXPIREAT",
    "GETEX",
]


@pytest.mark.parametrize(
    "kind, names",
    [
        (
            "first",
            "BITOP GEOSEARCHSTORE PFMERGE SDIFFSTORE SINTERSTORE SUNIONSTORE "
            "ZDIFFSTORE ZINTERSTORE ZRANGESTORE ZUNIONSTORE",
        ),
        ("last", "BLMOVE BRPOPLPUSH LMOVE RPOPLPUSH SMOVE"),
        ("option", "GEORADIUS GEORADIUSBYMEMBER SORT"),
    ],
)
def test_created_keys_kind(kind: str, names: str) -> None:
    assert {n for n, e in COMMANDS.items() if e.created_keys == kind} == set(
        names.split()
    )


def test_only_the_ttl_commands_set_a_ttl() -> None:
    assert {n for n, e in COMMANDS.items() if e.sets_ttl} == set(SETS_TTL)


def test_persist_and_getex_remove_a_ttl() -> None:
    assert {n for n, e in COMMANDS.items() if e.removes_ttl} == {"PERSIST", "GETEX"}


def test_scripts() -> None:
    assert {n for n, e in COMMANDS.items() if e.script} == {
        "EVAL",
        "EVALSHA",
        "EVAL_RO",
        "EVALSHA_RO",
        "FCALL",
        "FCALL_RO",
    }


# Created keys.


def _created(*args: object) -> list[object]:
    entry = lookup_command(args)
    return [args[i] for i in created_key_positions(entry, args)]


def test_zunionstore_creates_only_the_destination() -> None:
    assert _created("ZUNIONSTORE", "d", 2, "a", "b") == ["d"]


def test_rpoplpush_creates_only_the_destination() -> None:
    assert _created("RPOPLPUSH", "src", "dst") == ["dst"]


def test_lmove_creates_only_the_destination() -> None:
    assert _created("LMOVE", "src", "dst", "LEFT", "RIGHT") == ["dst"]


def test_mset_creates_each_key() -> None:
    assert _created("MSET", "a", 1, "b", 2) == ["a", "b"]


@pytest.mark.parametrize(
    "args",
    [
        ("SORT", "k", "STORE", "d"),
        ("GEORADIUS", "k", 1, 2, 3, "km", "STORE", "d"),
        ("GEORADIUSBYMEMBER", "k", "m", 3, "km", "STOREDIST", "d"),
    ],
)
def test_store_option_creates_only_the_destination(args: tuple[object, ...]) -> None:
    assert _created(*args) == ["d"]


@pytest.mark.parametrize("args", [("SORT", "k"), ("GEORADIUS", "k", 1, 2, 3, "km")])
def test_no_store_option_creates_no_key(args: tuple[object, ...]) -> None:
    assert _created(*args) == []


def test_del_creates_no_key() -> None:
    assert _created("DEL", "a", "b") == []


# Lookup.


@pytest.mark.parametrize(
    "args",
    [
        ("XGROUP CREATE", "k", "g", "$"),
        ("XGROUP", "CREATE", "k", "g", "$"),
        ("xgroup create", "k", "g", "$"),
        (b"XGROUP", b"create", b"k", b"g", b"$"),
        (b"xgroup CREATE", b"k", b"g", b"$"),
    ],
)
def test_lookup_forms_find_the_same_entry(args: tuple[object, ...]) -> None:
    assert lookup_command(args) is COMMANDS["XGROUP CREATE"]
    assert _keys(*args) in (["k"], [b"k"])


def test_lookup_ignores_case_and_type() -> None:
    assert lookup_command(("get", "k")) is COMMANDS["GET"]
    assert lookup_command((b"Get", b"k")) is COMMANDS["GET"]


def test_command_has_entries_with_and_without_a_subcommand() -> None:
    assert lookup_command(("COMMAND",)) is COMMANDS["COMMAND"]
    assert lookup_command(("COMMAND", "COUNT")) is COMMANDS["COMMAND COUNT"]
    assert lookup_command(("COMMAND COUNT",)) is COMMANDS["COMMAND COUNT"]


@pytest.mark.parametrize(
    "args",
    [
        ("FLUSHALL",),
        ("FLUSHDB",),
        ("CONFIG GET", "maxmemory"),
        ("CONFIG", "GET", "maxmemory"),
        ("SUBSCRIBE", "channel"),
        ("SCRIPT", "FLUSH"),
        ("MEMORY", "STATS"),
        ("NOSUCHCOMMAND", "k"),
        ("XGROUP", "NOSUCH"),
    ],
)
def test_unsupported_command_raises(args: tuple[object, ...]) -> None:
    with pytest.raises(UnsupportedCommandError, match="is not supported") as e:
        lookup_command(args)
    assert command_name(args) in str(e.value)


# The table against the server.


@pytest.fixture(scope="module")
def connection() -> Iterator[Any]:
    client = redis.Redis(port=SERVER_PORT)
    conn = client.connection_pool.get_connection("COMMAND")
    yield conn
    client.connection_pool.release(conn)


def _call(conn: Any, *args: object) -> Any:
    # Raw reply: redis-py 4.x parses `COMMAND` replies into a dict, 3.x does
    # not, so skip the response callbacks.
    conn.send_command(*args)
    return conn.read_response()


def _text(value: Any) -> Any:
    return value.decode() if isinstance(value, bytes) else value


# The server flag `denyoom` (the command can use more memory) matches
# "can create a key with no TTL", except here.
DENYOOM_EXCEPTIONS = {
    # These set or keep a TTL.
    "COPY",
    "PSETEX",
    "SETEX",
    # These grow or change an existing key only.
    "LINSERT",
    "LPUSHX",
    "LSET",
    "RPUSHX",
    "XGROUP CREATECONSUMER",
    "XSETID",
    # Creates its destination, but the server does not flag it.
    "SMOVE",
}


@pytest.mark.parametrize("name", sorted(COMMANDS))
def test_entry_matches_command_info(connection: Any, name: str) -> None:
    entry = COMMANDS[name]
    [info] = _call(connection, "COMMAND", "INFO", name.lower().replace(" ", "|"))
    assert info is not None, f"{name} is not a command on the server"

    flags, first_key, last_key, step = info[2:6]
    flags = {_text(f) for f in flags}
    assert entry.keys == (first_key, last_key, step)
    creates_key = ("denyoom" in flags) != (name in DENYOOM_EXCEPTIONS)
    assert (entry.created_keys is not None) == creates_key
    assert entry.write == ("write" in flags)
    assert entry.blocking == ("blocking" in flags)
    assert (name in KEY_FUNCTION_SAMPLES) == ("movablekeys" in flags)


# Sample calls for each command with a key function.
KEY_FUNCTION_SAMPLES: dict[str, list[tuple[object, ...]]] = {
    "BLMPOP": [("BLMPOP", 0, 2, "a", "b", "LEFT")],
    "BZMPOP": [("BZMPOP", 0, 2, "a", "b", "MIN")],
    "EVAL": [("EVAL", "s", 2, "a", "b", "x"), ("EVAL", "s", 0)],
    "EVALSHA": [("EVALSHA", "s", 1, "a")],
    "EVALSHA_RO": [("EVALSHA_RO", "s", 1, "a")],
    "EVAL_RO": [("EVAL_RO", "s", 2, "a", "b")],
    "FCALL": [("FCALL", "f", 1, "a", "x")],
    "FCALL_RO": [("FCALL_RO", "f", 1, "a")],
    "GEORADIUS": [
        ("GEORADIUS", "k", 1, 2, 3, "km"),
        ("GEORADIUS", "k", 1, 2, 3, "km", "STORE", "d"),
        ("GEORADIUS", "k", 1, 2, 3, "km", "STOREDIST", "d"),
    ],
    "GEORADIUSBYMEMBER": [
        ("GEORADIUSBYMEMBER", "k", "m", 3, "km"),
        ("GEORADIUSBYMEMBER", "k", "m", 3, "km", "STORE", "d"),
    ],
    "LMPOP": [("LMPOP", 2, "a", "b", "LEFT", "COUNT", 2)],
    "SINTERCARD": [("SINTERCARD", 2, "a", "b", "LIMIT", 1)],
    "SORT": [
        ("SORT", "k"),
        ("SORT", "k", "BY", "p", "LIMIT", 0, 1, "GET", "g", "STORE", "d"),
    ],
    "SORT_RO": [("SORT_RO", "k", "BY", "p", "GET", "g")],
    "XREAD": [
        ("XREAD", "STREAMS", "s1", "s2", 0, 0),
        ("XREAD", "COUNT", 1, "BLOCK", 100, "STREAMS", "s1", 0),
    ],
    "XREADGROUP": [
        ("XREADGROUP", "GROUP", "g", "c", "COUNT", 1, "STREAMS", "s1", "s2", 0, 0),
    ],
    "ZDIFF": [("ZDIFF", 2, "a", "b")],
    "ZDIFFSTORE": [("ZDIFFSTORE", "d", 2, "a", "b")],
    "ZINTER": [("ZINTER", 2, "a", "b", "WITHSCORES")],
    "ZINTERCARD": [("ZINTERCARD", 2, "a", "b")],
    "ZINTERSTORE": [("ZINTERSTORE", "d", 2, "a", "b", "AGGREGATE", "MAX")],
    "ZMPOP": [("ZMPOP", 1, "a", "MAX")],
    "ZUNION": [("ZUNION", 2, "a", "b")],
    "ZUNIONSTORE": [("ZUNIONSTORE", "d", 2, "a", "b", "WEIGHTS", 1, 2)],
}


@pytest.mark.parametrize(
    "args",
    [args for samples in KEY_FUNCTION_SAMPLES.values() for args in samples],
)
def test_key_function_matches_command_getkeys(
    connection: Any, args: tuple[object, ...]
) -> None:
    try:
        expected = [_text(k) for k in _call(connection, "COMMAND", "GETKEYS", *args)]
    except redis.ResponseError as e:
        # The server answers a call with no keys with an error.
        assert "no key arguments" in str(e), e
        expected = []
    assert _keys(*args) == expected


# Every command method of the client classes has an entry or is unsupported.

# Methods that do not send one command, or whose command is not in the name.
HELPERS = {
    "client",
    "close",
    "execute_command",
    "from_url",
    "get_connection_kwargs",
    "get_encoder",
    "get_retry",
    "hscan_iter",
    "load_external_module",
    "lock",
    "mget_nonatomic",
    "monitor",
    "mset_nonatomic",
    "object",
    "parse_response",
    "pipeline",
    "pubsub",
    "register_script",
    "scan_iter",
    "set_response_callback",
    "set_retry",
    "sscan_iter",
    "transaction",
    "zscan_iter",
    # redis-py-cluster 2.x.
    "determine_node",
    "set_result_callback",
    # redis-py 4.x RedisCluster.
    "determine_slot",
    "disconnect_connection_pools",
    "get_default_node",
    "get_node",
    "get_node_from_key",
    "get_nodes",
    "get_primaries",
    "get_random_node",
    "get_redis_connection",
    "get_replicas",
    "keyslot",
    "on_connect",
    "replace_default_node",
    "set_default_node",
    # Pipelines.
    "annotate_exception",
    "execute",
    "immediate_execute_command",
    "load_scripts",
    "pipeline_execute_command",
    "raise_first_error",
    "script_load_for_pipeline",
    "send_cluster_commands",
    # redis-py 4.x cluster pipeline: blocks `SCRIPT`.
    "script",
    # redis-py 4.x module accessors. Module commands are unknown to the table.
    "bf",
    "cf",
    "cms",
    "ft",
    "graph",
    "json",
    "tdigest",
    "topk",
    "ts",
}

# Methods whose command is not the method name in upper case with `_` as a
# space.
METHOD_COMMANDS = {
    "bitfield_ro": "BITFIELD_RO",
    "client_kill_filter": "CLIENT KILL",
    "delete": "DEL",
    "eval_ro": "EVAL_RO",
    "evalsha_ro": "EVALSHA_RO",
    "fcall_ro": "FCALL_RO",
    "memory_malloc_stats": "MEMORY MALLOC-STATS",
    "sort_ro": "SORT_RO",
    "xpending_range": "XPENDING",
}

# Commands of client methods that the use case client refuses.
UNSUPPORTED_COMMANDS = frozenset(
    [
        # A container name refuses each of its subcommands.
        "ACL",
        "CLIENT",
        "CLUSTER",
        "CONFIG",
        "FUNCTION",
        "LATENCY",
        "MODULE",
        "PUBSUB",
        "SENTINEL",
        "SLOWLOG",
        # Subcommands of containers that also have supported subcommands.
        "MEMORY DOCTOR",
        "MEMORY HELP",
        "MEMORY MALLOC-STATS",
        "MEMORY PURGE",
        "MEMORY STATS",
        "SCRIPT DEBUG",
        "SCRIPT FLUSH",
        "SCRIPT KILL",
        # Server admin, persistence and replication.
        "BGREWRITEAOF",
        "BGSAVE",
        "DEBUG",
        "FAILOVER",
        "FLUSHALL",
        "FLUSHDB",
        "LASTSAVE",
        "LOLWUT",
        "MIGRATE",
        "PSYNC",
        "REPLICAOF",
        "ROLE",
        "SAVE",
        "SHUTDOWN",
        "SLAVEOF",
        "SWAPDB",
        "SYNC",
        "WAIT",
        "WAITAOF",
        # Connection state.
        "AUTH",
        "HELLO",
        "QUIT",
        "READONLY",
        "READWRITE",
        "RESET",
        "SELECT",
        # Removed from the server in Redis 7.
        "STRALGO",
    ]
)

CLIENT_CLASSES = [
    redis.Redis,
    RedisCluster,
    StrictRedisClient,
    RedisClusterClient,
    StrictRedisClientPipeline,
    RedisClusterClientPipeline,
]


def _method_command(method: str) -> str:
    return METHOD_COMMANDS.get(method, method.upper().replace("_", " "))


@pytest.mark.parametrize("cls", CLIENT_CLASSES)
def test_each_client_method_has_an_entry(cls: type) -> None:
    missing = []
    for method, _ in inspect.getmembers(cls, callable):
        if method.startswith("_") or method in HELPERS:
            continue
        # The whole command must match, so `get_foo` does not pass as `GET`.
        command = _method_command(method)
        if command in COMMANDS or command in UNSUPPORTED_COMMANDS:
            continue
        # A container name refuses each of its subcommands.
        container = command.split()[0]
        if container not in COMMANDS and container in UNSUPPORTED_COMMANDS:
            continue
        missing.append(f"{method} ({command})")
    assert missing == []


# Hash slots.


def test_key_slot_reference_value() -> None:
    # The CRC16 check value of the Redis Cluster spec is 0x31C3.
    assert key_slot("123456789") == 0x31C3 % 16384 == 12739


def test_key_slot_hash_tag() -> None:
    assert key_slot("{a}x") == key_slot("{a}y") == key_slot("a")
    assert key_slot(b"{a}x") == key_slot("a")
    # An empty tag hashes the whole key.
    assert key_slot("{}x") != key_slot("x")
    # Only the first tag counts.
    assert key_slot("{x}{y}") == key_slot("x")


@pytest.mark.parametrize(
    "key", ["a", "{a}x", b"{a}y", "a{}{b}", "{}x", "\u00e9", b"\xff", 7, 1.5]
)
def test_key_slot_matches_the_cluster_client(key: object) -> None:
    if redis.VERSION >= (4,):
        cluster = RedisCluster.from_url(f"redis://127.0.0.1:{SERVER_PORT}")
        expected = cluster.keyslot(key)
    else:
        cluster = RedisCluster(
            startup_nodes=[{"host": "127.0.0.1", "port": SERVER_PORT}]
        )
        expected = cluster.connection_pool.nodes.keyslot(key)
    assert key_slot(key) == expected


def test_key_slot_of_a_memoryview() -> None:
    assert key_slot(memoryview(b"{a}x")) == key_slot(b"{a}x")
