"""
The Redis command table: one entry for each command the use case client
supports, and the set of commands it refuses.

Each entry gives the key positions of a command and its flags. The client
checks, `key_prefix`, the metrics, the TTL check and the delegator read this
table, so none of them find keys on their own.

Positions use the Redis convention, the same as `COMMAND INFO`: an index into
the argument list where index 0 is the command name, a subcommand counts as an
argument (`XGROUP CREATE key` puts the key at index 2), and a negative last
key counts from the end.

Flags are "may" flags. They are fixed per command, not per call:

- `write`: the server flags the command `write` (copied from `COMMAND INFO`).
- `creates_key`: the command can leave a new key with no TTL. Not set for
  `SETEX` and `PSETEX`, which always set a TTL, or for `RENAME`, `RENAMENX`,
  `MOVE` and `COPY`, which give the key the TTL of its source. If the source
  has no TTL, the key has none, also when it replaces a key with a TTL.
- `created_keys`: which keys a `creates_key` command can create. `"all"` is
  every key, `"first"` is the first key only (the destination of a `*STORE`
  command), `"last"` is the last key only (the destination of a move), and
  `"option"` is the key after a `STORE` or `STOREDIST` option.
- `sets_ttl`: the command can set a TTL (`SET` with `EX`, the `EXPIRE`
  family).
- `removes_ttl`: the command can remove a TTL and keep the value (`PERSIST`,
  `GETEX` with `PERSIST`). Not set for commands that overwrite the key, such
  as `SET` or a `*STORE` command, although these also remove its TTL. `GETEX`
  can also set a TTL, so a check must read its options.
- `script`: the command runs a script or a function.
- `blocking`: the server flags the command `blocking` (copied from
  `COMMAND INFO`).

This module does not import `redis`.
"""

from dataclasses import dataclass
from types import MappingProxyType
from typing import Callable, Literal, Mapping, Optional, Sequence, TypedDict

from sentry_redis_tools.errors import UnsupportedCommandError

CreatedKeys = Literal["all", "first", "last", "option"]

KeyFunction = Callable[[Sequence[object]], list[int]]
"""
Takes the normalized arguments (see `normalize_args`) and returns the key
positions.
"""


@dataclass(frozen=True)
class CommandInfo:
    """
    One command of the table.

    `arity`, `first_key`, `last_key` and `step` are the values of
    `COMMAND INFO`. A command whose keys move with its arguments has a
    `key_function` that finds them.
    """

    name: str
    arity: int
    first_key: int = 0
    last_key: int = 0
    step: int = 0
    key_function: Optional[KeyFunction] = None
    write: bool = False
    creates_key: bool = False
    created_keys: Optional[CreatedKeys] = None
    sets_ttl: bool = False
    removes_ttl: bool = False
    script: bool = False
    blocking: bool = False


def _token(arg: object) -> str:
    if isinstance(arg, bytes):
        return arg.decode("utf-8", "replace").upper()
    return str(arg).upper()


def _int(arg: object) -> Optional[int]:
    try:
        return int(_token(arg))
    except ValueError:
        return None


def _numkeys_at(index: int) -> KeyFunction:
    """
    Keys follow a `numkeys` argument at `index`: `EVAL script numkeys key...`.
    """

    def key_function(args: Sequence[object]) -> list[int]:
        if index >= len(args):
            return []
        count = _int(args[index])
        if count is None or count < 0 or index + count >= len(args):
            return []
        return list(range(index + 1, index + 1 + count))

    return key_function


def _destination_and_numkeys(args: Sequence[object]) -> list[int]:
    """
    `ZUNIONSTORE destination numkeys key...`.
    """
    if len(args) < 3:
        return []
    return [1] + _numkeys_at(2)(args)


def _stream_keys(args: Sequence[object]) -> list[int]:
    """
    `XREAD [COUNT n] [BLOCK ms] STREAMS key... id...` and `XREADGROUP`: the
    keys are the first half of the arguments after `STREAMS`.
    """
    skip = {"COUNT": 1, "BLOCK": 1, "GROUP": 2, "NOACK": 0}
    index = 1
    while index < len(args):
        token = _token(args[index])
        if token == "STREAMS":
            rest = len(args) - index - 1
            if rest == 0 or rest % 2 != 0:
                return []
            return list(range(index + 1, index + 1 + rest // 2))
        if token not in skip:
            return []
        index += skip[token] + 1
    return []


def _option_store_keys(start: int, options: dict[str, int]) -> KeyFunction:
    """
    The key at 1, plus the key after the last `STORE` (or `STOREDIST`) option.
    `options` maps the other options to the number of arguments they take.
    """

    def key_function(args: Sequence[object]) -> list[int]:
        if len(args) < 2:
            return []
        store: Optional[int] = None
        index = start
        while index < len(args):
            token = _token(args[index])
            if token in ("STORE", "STOREDIST") and index + 1 < len(args):
                store = index + 1
                index += 1
            elif token in options:
                index += options[token]
            index += 1
        return [1] if store is None else [1, store]

    return key_function


def _first_key_only(args: Sequence[object]) -> list[int]:
    """
    `SORT_RO key [BY pattern] [GET pattern...]`: patterns are not keys.
    """
    return [1] if len(args) >= 2 else []


_sort_keys = _option_store_keys(2, {"LIMIT": 2, "GET": 1, "BY": 1})
_georadius_keys = _option_store_keys(5, {})


class _Flags(TypedDict, total=False):
    write: bool
    creates_key: bool
    created_keys: CreatedKeys
    sets_ttl: bool
    script: bool


_W: _Flags = {"write": True}
_ALL: _Flags = {"write": True, "creates_key": True, "created_keys": "all"}
_FIRST: _Flags = {"write": True, "creates_key": True, "created_keys": "first"}
_LAST: _Flags = {"write": True, "creates_key": True, "created_keys": "last"}
_OPTION: _Flags = {"write": True, "creates_key": True, "created_keys": "option"}
_TTL: _Flags = {"write": True, "sets_ttl": True}
_ALL_TTL: _Flags = {**_ALL, "sets_ttl": True}
_SCRIPT: _Flags = {"script": True}
_entry = CommandInfo

_ENTRIES = [
    # Generic keyspace.
    _entry("COPY", -3, 1, 2, 1, **_W),
    _entry("DEL", -2, 1, -1, 1, **_W),
    _entry("DUMP", 2, 1, 1, 1),
    _entry("EXISTS", -2, 1, -1, 1),
    _entry("EXPIRE", -3, 1, 1, 1, **_TTL),
    _entry("EXPIREAT", -3, 1, 1, 1, **_TTL),
    _entry("EXPIRETIME", 2, 1, 1, 1),
    _entry("MOVE", 3, 1, 1, 1, **_W),
    _entry("PERSIST", 2, 1, 1, 1, write=True, removes_ttl=True),
    _entry("PEXPIRE", -3, 1, 1, 1, **_TTL),
    _entry("PEXPIREAT", -3, 1, 1, 1, **_TTL),
    _entry("PEXPIRETIME", 2, 1, 1, 1),
    _entry("PTTL", 2, 1, 1, 1),
    _entry("RENAME", 3, 1, 2, 1, **_W),
    _entry("RENAMENX", 3, 1, 2, 1, **_W),
    _entry("RESTORE", -4, 1, 1, 1, **_ALL_TTL),
    _entry("SORT", -2, 1, 1, 1, key_function=_sort_keys, **_OPTION),
    _entry("SORT_RO", -2, 1, 1, 1, key_function=_first_key_only),
    _entry("TOUCH", -2, 1, -1, 1),
    _entry("TTL", 2, 1, 1, 1),
    _entry("TYPE", 2, 1, 1, 1),
    _entry("UNLINK", -2, 1, -1, 1, **_W),
    _entry("OBJECT ENCODING", 3, 2, 2, 1),
    _entry("OBJECT FREQ", 3, 2, 2, 1),
    _entry("OBJECT IDLETIME", 3, 2, 2, 1),
    _entry("OBJECT REFCOUNT", 3, 2, 2, 1),
    _entry("MEMORY USAGE", -3, 2, 2, 1),
    # Keyspace scans: these see every use case on a shared server.
    _entry("DBSIZE", 1),
    _entry("KEYS", 2),
    _entry("RANDOMKEY", 1),
    _entry("SCAN", -2),
    # Strings.
    _entry("APPEND", 3, 1, 1, 1, **_ALL),
    _entry("DECR", 2, 1, 1, 1, **_ALL),
    _entry("DECRBY", 3, 1, 1, 1, **_ALL),
    _entry("GET", 2, 1, 1, 1),
    _entry("GETDEL", 2, 1, 1, 1, **_W),
    _entry("GETEX", -2, 1, 1, 1, removes_ttl=True, **_TTL),
    _entry("GETRANGE", 4, 1, 1, 1),
    _entry("GETSET", 3, 1, 1, 1, **_ALL),
    _entry("INCR", 2, 1, 1, 1, **_ALL),
    _entry("INCRBY", 3, 1, 1, 1, **_ALL),
    _entry("INCRBYFLOAT", 3, 1, 1, 1, **_ALL),
    _entry("LCS", -3, 1, 2, 1),
    _entry("MGET", -2, 1, -1, 1),
    _entry("MSET", -3, 1, -1, 2, **_ALL),
    _entry("MSETNX", -3, 1, -1, 2, **_ALL),
    _entry("PSETEX", 4, 1, 1, 1, **_TTL),
    _entry("SET", -3, 1, 1, 1, **_ALL_TTL),
    _entry("SETEX", 4, 1, 1, 1, **_TTL),
    _entry("SETNX", 3, 1, 1, 1, **_ALL),
    _entry("SETRANGE", 4, 1, 1, 1, **_ALL),
    _entry("STRLEN", 2, 1, 1, 1),
    _entry("SUBSTR", 4, 1, 1, 1),
    # Bitmaps.
    _entry("BITCOUNT", -2, 1, 1, 1),
    _entry("BITFIELD", -2, 1, 1, 1, **_ALL),
    _entry("BITFIELD_RO", -2, 1, 1, 1),
    _entry("BITOP", -4, 2, -1, 1, **_FIRST),
    _entry("BITPOS", -3, 1, 1, 1),
    _entry("GETBIT", 3, 1, 1, 1),
    _entry("SETBIT", 4, 1, 1, 1, **_ALL),
    # Hashes.
    _entry("HDEL", -3, 1, 1, 1, **_W),
    _entry("HEXISTS", 3, 1, 1, 1),
    _entry("HGET", 3, 1, 1, 1),
    _entry("HGETALL", 2, 1, 1, 1),
    _entry("HINCRBY", 4, 1, 1, 1, **_ALL),
    _entry("HINCRBYFLOAT", 4, 1, 1, 1, **_ALL),
    _entry("HKEYS", 2, 1, 1, 1),
    _entry("HLEN", 2, 1, 1, 1),
    _entry("HMGET", -3, 1, 1, 1),
    _entry("HMSET", -4, 1, 1, 1, **_ALL),
    _entry("HRANDFIELD", -2, 1, 1, 1),
    _entry("HSCAN", -3, 1, 1, 1),
    _entry("HSET", -4, 1, 1, 1, **_ALL),
    _entry("HSETNX", 4, 1, 1, 1, **_ALL),
    _entry("HSTRLEN", 3, 1, 1, 1),
    _entry("HVALS", 2, 1, 1, 1),
    # Lists.
    _entry("BLMOVE", 6, 1, 2, 1, blocking=True, **_LAST),
    _entry("BLMPOP", -5, key_function=_numkeys_at(2), write=True, blocking=True),
    _entry("BLPOP", -3, 1, -2, 1, write=True, blocking=True),
    _entry("BRPOP", -3, 1, -2, 1, write=True, blocking=True),
    _entry("BRPOPLPUSH", 4, 1, 2, 1, blocking=True, **_LAST),
    _entry("LINDEX", 3, 1, 1, 1),
    _entry("LINSERT", 5, 1, 1, 1, **_W),
    _entry("LLEN", 2, 1, 1, 1),
    _entry("LMOVE", 5, 1, 2, 1, **_LAST),
    _entry("LMPOP", -4, key_function=_numkeys_at(1), **_W),
    _entry("LPOP", -2, 1, 1, 1, **_W),
    _entry("LPOS", -3, 1, 1, 1),
    _entry("LPUSH", -3, 1, 1, 1, **_ALL),
    _entry("LPUSHX", -3, 1, 1, 1, **_W),
    _entry("LRANGE", 4, 1, 1, 1),
    _entry("LREM", 4, 1, 1, 1, **_W),
    _entry("LSET", 4, 1, 1, 1, **_W),
    _entry("LTRIM", 4, 1, 1, 1, **_W),
    _entry("RPOP", -2, 1, 1, 1, **_W),
    _entry("RPOPLPUSH", 3, 1, 2, 1, **_LAST),
    _entry("RPUSH", -3, 1, 1, 1, **_ALL),
    _entry("RPUSHX", -3, 1, 1, 1, **_W),
    # Sets.
    _entry("SADD", -3, 1, 1, 1, **_ALL),
    _entry("SCARD", 2, 1, 1, 1),
    _entry("SDIFF", -2, 1, -1, 1),
    _entry("SDIFFSTORE", -3, 1, -1, 1, **_FIRST),
    _entry("SINTER", -2, 1, -1, 1),
    _entry("SINTERCARD", -3, key_function=_numkeys_at(1)),
    _entry("SINTERSTORE", -3, 1, -1, 1, **_FIRST),
    _entry("SISMEMBER", 3, 1, 1, 1),
    _entry("SMEMBERS", 2, 1, 1, 1),
    _entry("SMISMEMBER", -3, 1, 1, 1),
    _entry("SMOVE", 4, 1, 2, 1, **_LAST),
    _entry("SPOP", -2, 1, 1, 1, **_W),
    _entry("SRANDMEMBER", -2, 1, 1, 1),
    _entry("SREM", -3, 1, 1, 1, **_W),
    _entry("SSCAN", -3, 1, 1, 1),
    _entry("SUNION", -2, 1, -1, 1),
    _entry("SUNIONSTORE", -3, 1, -1, 1, **_FIRST),
    # Sorted sets.
    _entry("BZMPOP", -5, key_function=_numkeys_at(2), write=True, blocking=True),
    _entry("BZPOPMAX", -3, 1, -2, 1, write=True, blocking=True),
    _entry("BZPOPMIN", -3, 1, -2, 1, write=True, blocking=True),
    _entry("ZADD", -4, 1, 1, 1, **_ALL),
    _entry("ZCARD", 2, 1, 1, 1),
    _entry("ZCOUNT", 4, 1, 1, 1),
    _entry("ZDIFF", -3, key_function=_numkeys_at(1)),
    _entry("ZDIFFSTORE", -4, 1, 1, 1, key_function=_destination_and_numkeys, **_FIRST),
    _entry("ZINCRBY", 4, 1, 1, 1, **_ALL),
    _entry("ZINTER", -3, key_function=_numkeys_at(1)),
    _entry("ZINTERCARD", -3, key_function=_numkeys_at(1)),
    _entry("ZINTERSTORE", -4, 1, 1, 1, key_function=_destination_and_numkeys, **_FIRST),
    _entry("ZLEXCOUNT", 4, 1, 1, 1),
    _entry("ZMPOP", -4, key_function=_numkeys_at(1), **_W),
    _entry("ZMSCORE", -3, 1, 1, 1),
    _entry("ZPOPMAX", -2, 1, 1, 1, **_W),
    _entry("ZPOPMIN", -2, 1, 1, 1, **_W),
    _entry("ZRANDMEMBER", -2, 1, 1, 1),
    _entry("ZRANGE", -4, 1, 1, 1),
    _entry("ZRANGEBYLEX", -4, 1, 1, 1),
    _entry("ZRANGEBYSCORE", -4, 1, 1, 1),
    _entry("ZRANGESTORE", -5, 1, 2, 1, **_FIRST),
    _entry("ZRANK", -3, 1, 1, 1),
    _entry("ZREM", -3, 1, 1, 1, **_W),
    _entry("ZREMRANGEBYLEX", 4, 1, 1, 1, **_W),
    _entry("ZREMRANGEBYRANK", 4, 1, 1, 1, **_W),
    _entry("ZREMRANGEBYSCORE", 4, 1, 1, 1, **_W),
    _entry("ZREVRANGE", -4, 1, 1, 1),
    _entry("ZREVRANGEBYLEX", -4, 1, 1, 1),
    _entry("ZREVRANGEBYSCORE", -4, 1, 1, 1),
    _entry("ZREVRANK", -3, 1, 1, 1),
    _entry("ZSCAN", -3, 1, 1, 1),
    _entry("ZSCORE", 3, 1, 1, 1),
    _entry("ZUNION", -3, key_function=_numkeys_at(1)),
    _entry("ZUNIONSTORE", -4, 1, 1, 1, key_function=_destination_and_numkeys, **_FIRST),
    # HyperLogLog.
    _entry("PFADD", -2, 1, 1, 1, **_ALL),
    _entry("PFCOUNT", -2, 1, -1, 1),
    _entry("PFMERGE", -2, 1, -1, 1, **_FIRST),
    # Geo.
    _entry("GEOADD", -5, 1, 1, 1, **_ALL),
    _entry("GEODIST", -4, 1, 1, 1),
    _entry("GEOHASH", -2, 1, 1, 1),
    _entry("GEOPOS", -2, 1, 1, 1),
    _entry("GEORADIUS", -6, 1, 1, 1, key_function=_georadius_keys, **_OPTION),
    _entry("GEORADIUSBYMEMBER", -5, 1, 1, 1, key_function=_georadius_keys, **_OPTION),
    _entry("GEORADIUSBYMEMBER_RO", -5, 1, 1, 1),
    _entry("GEORADIUS_RO", -6, 1, 1, 1),
    _entry("GEOSEARCH", -7, 1, 1, 1),
    _entry("GEOSEARCHSTORE", -8, 1, 2, 1, **_FIRST),
    # Streams.
    _entry("XACK", -4, 1, 1, 1, **_W),
    _entry("XADD", -5, 1, 1, 1, **_ALL),
    _entry("XAUTOCLAIM", -6, 1, 1, 1, **_W),
    _entry("XCLAIM", -6, 1, 1, 1, **_W),
    _entry("XDEL", -3, 1, 1, 1, **_W),
    _entry("XGROUP CREATE", -5, 2, 2, 1, **_ALL),
    _entry("XGROUP CREATECONSUMER", 5, 2, 2, 1, **_W),
    _entry("XGROUP DELCONSUMER", 5, 2, 2, 1, **_W),
    _entry("XGROUP DESTROY", 4, 2, 2, 1, **_W),
    _entry("XGROUP SETID", -5, 2, 2, 1, **_W),
    _entry("XINFO CONSUMERS", 4, 2, 2, 1),
    _entry("XINFO GROUPS", 3, 2, 2, 1),
    _entry("XINFO STREAM", -3, 2, 2, 1),
    _entry("XLEN", 2, 1, 1, 1),
    _entry("XPENDING", -3, 1, 1, 1),
    _entry("XRANGE", -4, 1, 1, 1),
    _entry("XREAD", -4, key_function=_stream_keys, blocking=True),
    _entry("XREADGROUP", -7, key_function=_stream_keys, write=True, blocking=True),
    _entry("XREVRANGE", -4, 1, 1, 1),
    _entry("XSETID", -3, 1, 1, 1, **_W),
    _entry("XTRIM", -4, 1, 1, 1, **_W),
    # Scripts and functions.
    _entry("EVAL", -3, key_function=_numkeys_at(2), **_SCRIPT),
    _entry("EVALSHA", -3, key_function=_numkeys_at(2), **_SCRIPT),
    _entry("EVALSHA_RO", -3, key_function=_numkeys_at(2), **_SCRIPT),
    _entry("EVAL_RO", -3, key_function=_numkeys_at(2), **_SCRIPT),
    _entry("FCALL", -3, key_function=_numkeys_at(2), **_SCRIPT),
    _entry("FCALL_RO", -3, key_function=_numkeys_at(2), **_SCRIPT),
    _entry("SCRIPT EXISTS", -3),
    _entry("SCRIPT LOAD", 3),
    # Transactions.
    _entry("DISCARD", 1),
    _entry("EXEC", 1),
    _entry("MULTI", 1),
    _entry("UNWATCH", 1),
    _entry("WATCH", -2, 1, -1, 1),
    # Pub/sub and connection checks.
    _entry("ECHO", 2),
    _entry("PING", -1),
    _entry("PUBLISH", 3),
    _entry("TIME", 1),
]

COMMANDS: Mapping[str, CommandInfo] = MappingProxyType({e.name: e for e in _ENTRIES})
"""
The supported commands, by upper case name. A subcommand is part of the name,
after one space: `"XGROUP CREATE"`.
"""

UNSUPPORTED_COMMANDS: frozenset[str] = frozenset(
    [
        # A container name refuses each of its subcommands.
        "ACL",
        "CLIENT",
        "CLUSTER",
        "COMMAND",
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
        "OBJECT HELP",
        "SCRIPT DEBUG",
        "SCRIPT FLUSH",
        "SCRIPT HELP",
        "SCRIPT KILL",
        "SCRIPT SHOW",
        "XGROUP HELP",
        "XINFO HELP",
        # Server admin, persistence and replication.
        "BGREWRITEAOF",
        "BGSAVE",
        "DEBUG",
        "FAILOVER",
        "FLUSHALL",
        "FLUSHDB",
        "INFO",
        "LASTSAVE",
        "LOLWUT",
        "MIGRATE",
        "MONITOR",
        "PFDEBUG",
        "PFSELFTEST",
        "PSYNC",
        "REPLCONF",
        "REPLICAOF",
        "RESTORE-ASKING",
        "ROLE",
        "SAVE",
        "SHUTDOWN",
        "SLAVEOF",
        "SWAPDB",
        "SYNC",
        "WAIT",
        "WAITAOF",
        # Connection state.
        "ASKING",
        "AUTH",
        "HELLO",
        "QUIT",
        "READONLY",
        "READWRITE",
        "RESET",
        "SELECT",
        # Subscriptions.
        "PSUBSCRIBE",
        "PUNSUBSCRIBE",
        "SPUBLISH",
        "SSUBSCRIBE",
        "SUBSCRIBE",
        "SUNSUBSCRIBE",
        "UNSUBSCRIBE",
        # Removed from the server in Redis 7.
        "STRALGO",
    ]
)
"""
Admin and other commands the use case client refuses, by upper case name.
"""

CONTAINER_COMMANDS: frozenset[str] = frozenset(
    [
        "ACL",
        "CLIENT",
        "CLUSTER",
        "COMMAND",
        "CONFIG",
        "FUNCTION",
        "LATENCY",
        "MEMORY",
        "MODULE",
        "OBJECT",
        "PUBSUB",
        "SCRIPT",
        "SENTINEL",
        "SLOWLOG",
        "XGROUP",
        "XINFO",
    ]
)
"""
Commands whose second argument is a subcommand.
"""


def normalize_args(args: Sequence[object]) -> list[object]:
    """
    Split a command name given as one string (`"XGROUP CREATE"`) into its
    words, as redis-py does when it sends the command. Positions from
    `key_positions` index into the returned list.
    """
    if not args:
        return []
    first = args[0]
    if isinstance(first, (str, bytes)):
        return [*first.split(), *args[1:]]
    return list(args)


def command_name(args: Sequence[object]) -> str:
    """
    The upper case table name of a command: `("xgroup", b"create", "k")` and
    `("XGROUP CREATE", "k")` both give `"XGROUP CREATE"`.
    """
    words = normalize_args(args)
    if not words:
        return ""
    name = _token(words[0])
    if name in CONTAINER_COMMANDS and len(words) > 1:
        name = f"{name} {_token(words[1])}"
    return name


def lookup_command(args: Sequence[object]) -> CommandInfo:
    """
    The table entry for a command, from the arguments as given to
    `execute_command`.

    Raises `UnsupportedCommandError` for an unsupported or an unknown command.
    """
    name = command_name(args)
    entry = COMMANDS.get(name)
    if entry is not None:
        return entry
    if name in UNSUPPORTED_COMMANDS or name.split(" ")[0] in UNSUPPORTED_COMMANDS:
        raise UnsupportedCommandError(f"redis command {name!r} is not supported")
    raise UnsupportedCommandError(f"redis command {name!r} is unknown")


def key_positions(entry: CommandInfo, args: Sequence[object]) -> list[int]:
    """
    The key positions of one call, as indexes into `normalize_args(args)`.
    """
    words = normalize_args(args)
    if entry.key_function is not None:
        return entry.key_function(words)
    if entry.first_key == 0:
        return []
    last = entry.last_key if entry.last_key >= 0 else len(words) + entry.last_key
    last = min(last, len(words) - 1)
    return list(range(entry.first_key, last + 1, entry.step))


def get_keys(entry: CommandInfo, args: Sequence[object]) -> list[object]:
    """
    The keys of one call.
    """
    words = normalize_args(args)
    return [words[i] for i in key_positions(entry, args)]


def created_key_positions(entry: CommandInfo, args: Sequence[object]) -> list[int]:
    """
    The positions of the keys one call may create, as indexes into
    `normalize_args(args)`.

    Returns `[]` for a command that cannot create a key, and for `SORT`,
    `GEORADIUS` or `GEORADIUSBYMEMBER` with no `STORE` option. No other option
    is read: `XADD NOMKSTREAM`, `XGROUP CREATE` with no `MKSTREAM` and
    `BITFIELD GET` create no key, but their key is returned.
    """
    if not entry.creates_key:
        return []
    positions = key_positions(entry, args)
    if entry.created_keys == "all":
        return positions
    if entry.created_keys == "first":
        return positions[:1]
    if entry.created_keys == "option":
        return positions[1:]
    return positions[-1:]
