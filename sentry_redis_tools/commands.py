"""
The Redis command table: one entry for each command the use case client
supports. The client refuses all other commands.

Each entry gives the key positions of a command and its flags. The client
checks, `key_prefix`, the metrics, the TTL check and the delegator read this
table, so none of them find keys on their own.

Positions use the Redis convention, the same as `COMMAND INFO`: an index into
the argument list where index 0 is the command name, a subcommand counts as an
argument (`XGROUP CREATE key` puts the key at index 2), and a negative last
key counts from the end.

Flags are "may" flags. They are fixed per command, not per call:

- `write`: the server flags the command `write` (copied from `COMMAND INFO`).
- `created_keys`: which keys the command can leave with no TTL. `None` is no
  key. `"all"` is every key, `"first"` is the first key only (the destination
  of a `*STORE` command), `"last"` is the last key only (the destination of a
  move), and `"option"` is the key after a `STORE` or `STOREDIST` option. Not
  set for `SETEX` and `PSETEX`, which always set a TTL, or for `RENAME`,
  `RENAMENX`, `MOVE` and `COPY`, which give the key the TTL of its source. If
  the source has no TTL, the key has none, also when it replaces a key with a
  TTL.
- `sets_ttl`: the command can set a TTL (`SET` with `EX`, the `EXPIRE`
  family). A check must read its options: `EXPIRE` with `XX` or `GT` sets no
  TTL on a key that has none.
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


_sort_keys = _option_store_keys(2, {"LIMIT": 2, "GET": 1, "BY": 1})
_georadius_keys = _option_store_keys(5, {})


class _Flags(TypedDict, total=False):
    write: bool
    created_keys: CreatedKeys
    sets_ttl: bool


_W: _Flags = {"write": True}
_ALL: _Flags = {"write": True, "created_keys": "all"}
_FIRST: _Flags = {"write": True, "created_keys": "first"}
_LAST: _Flags = {"write": True, "created_keys": "last"}
_OPTION: _Flags = {"write": True, "created_keys": "option"}
_TTL: _Flags = {"write": True, "sets_ttl": True}
_ALL_TTL: _Flags = {**_ALL, "sets_ttl": True}

_ENTRIES = [
    # Generic keyspace.
    CommandInfo("COPY", -3, 1, 2, 1, **_W),
    CommandInfo("DEL", -2, 1, -1, 1, **_W),
    CommandInfo("DUMP", 2, 1, 1, 1),
    CommandInfo("EXISTS", -2, 1, -1, 1),
    CommandInfo("EXPIRE", -3, 1, 1, 1, **_TTL),
    CommandInfo("EXPIREAT", -3, 1, 1, 1, **_TTL),
    CommandInfo("EXPIRETIME", 2, 1, 1, 1),
    CommandInfo("MOVE", 3, 1, 1, 1, **_W),
    CommandInfo("PERSIST", 2, 1, 1, 1, write=True, removes_ttl=True),
    CommandInfo("PEXPIRE", -3, 1, 1, 1, **_TTL),
    CommandInfo("PEXPIREAT", -3, 1, 1, 1, **_TTL),
    CommandInfo("PEXPIRETIME", 2, 1, 1, 1),
    CommandInfo("PTTL", 2, 1, 1, 1),
    CommandInfo("RENAME", 3, 1, 2, 1, **_W),
    CommandInfo("RENAMENX", 3, 1, 2, 1, **_W),
    CommandInfo("RESTORE", -4, 1, 1, 1, **_ALL_TTL),
    CommandInfo("SORT", -2, 1, 1, 1, key_function=_sort_keys, **_OPTION),
    CommandInfo("SORT_RO", -2, 1, 1, 1),
    CommandInfo("TOUCH", -2, 1, -1, 1),
    CommandInfo("TTL", 2, 1, 1, 1),
    CommandInfo("TYPE", 2, 1, 1, 1),
    CommandInfo("UNLINK", -2, 1, -1, 1, **_W),
    CommandInfo("OBJECT ENCODING", 3, 2, 2, 1),
    CommandInfo("OBJECT FREQ", 3, 2, 2, 1),
    CommandInfo("OBJECT IDLETIME", 3, 2, 2, 1),
    CommandInfo("OBJECT REFCOUNT", 3, 2, 2, 1),
    CommandInfo("MEMORY USAGE", -3, 2, 2, 1),
    # Keyspace scans: these see every use case on a shared server.
    CommandInfo("DBSIZE", 1),
    CommandInfo("KEYS", 2),
    CommandInfo("RANDOMKEY", 1),
    CommandInfo("SCAN", -2),
    # Strings.
    CommandInfo("APPEND", 3, 1, 1, 1, **_ALL),
    CommandInfo("DECR", 2, 1, 1, 1, **_ALL),
    CommandInfo("DECRBY", 3, 1, 1, 1, **_ALL),
    CommandInfo("GET", 2, 1, 1, 1),
    CommandInfo("GETDEL", 2, 1, 1, 1, **_W),
    CommandInfo("GETEX", -2, 1, 1, 1, removes_ttl=True, **_TTL),
    CommandInfo("GETRANGE", 4, 1, 1, 1),
    CommandInfo("GETSET", 3, 1, 1, 1, **_ALL),
    CommandInfo("INCR", 2, 1, 1, 1, **_ALL),
    CommandInfo("INCRBY", 3, 1, 1, 1, **_ALL),
    CommandInfo("INCRBYFLOAT", 3, 1, 1, 1, **_ALL),
    CommandInfo("LCS", -3, 1, 2, 1),
    CommandInfo("MGET", -2, 1, -1, 1),
    CommandInfo("MSET", -3, 1, -1, 2, **_ALL),
    CommandInfo("MSETNX", -3, 1, -1, 2, **_ALL),
    CommandInfo("PSETEX", 4, 1, 1, 1, **_TTL),
    CommandInfo("SET", -3, 1, 1, 1, **_ALL_TTL),
    CommandInfo("SETEX", 4, 1, 1, 1, **_TTL),
    CommandInfo("SETNX", 3, 1, 1, 1, **_ALL),
    CommandInfo("SETRANGE", 4, 1, 1, 1, **_ALL),
    CommandInfo("STRLEN", 2, 1, 1, 1),
    CommandInfo("SUBSTR", 4, 1, 1, 1),
    # Bitmaps.
    CommandInfo("BITCOUNT", -2, 1, 1, 1),
    CommandInfo("BITFIELD", -2, 1, 1, 1, **_ALL),
    CommandInfo("BITFIELD_RO", -2, 1, 1, 1),
    CommandInfo("BITOP", -4, 2, -1, 1, **_FIRST),
    CommandInfo("BITPOS", -3, 1, 1, 1),
    CommandInfo("GETBIT", 3, 1, 1, 1),
    CommandInfo("SETBIT", 4, 1, 1, 1, **_ALL),
    # Hashes.
    CommandInfo("HDEL", -3, 1, 1, 1, **_W),
    CommandInfo("HEXISTS", 3, 1, 1, 1),
    CommandInfo("HGET", 3, 1, 1, 1),
    CommandInfo("HGETALL", 2, 1, 1, 1),
    CommandInfo("HINCRBY", 4, 1, 1, 1, **_ALL),
    CommandInfo("HINCRBYFLOAT", 4, 1, 1, 1, **_ALL),
    CommandInfo("HKEYS", 2, 1, 1, 1),
    CommandInfo("HLEN", 2, 1, 1, 1),
    CommandInfo("HMGET", -3, 1, 1, 1),
    CommandInfo("HMSET", -4, 1, 1, 1, **_ALL),
    CommandInfo("HRANDFIELD", -2, 1, 1, 1),
    CommandInfo("HSCAN", -3, 1, 1, 1),
    CommandInfo("HSET", -4, 1, 1, 1, **_ALL),
    CommandInfo("HSETNX", 4, 1, 1, 1, **_ALL),
    CommandInfo("HSTRLEN", 3, 1, 1, 1),
    CommandInfo("HVALS", 2, 1, 1, 1),
    # Lists.
    CommandInfo("BLMOVE", 6, 1, 2, 1, blocking=True, **_LAST),
    CommandInfo("BLMPOP", -5, key_function=_numkeys_at(2), write=True, blocking=True),
    CommandInfo("BLPOP", -3, 1, -2, 1, write=True, blocking=True),
    CommandInfo("BRPOP", -3, 1, -2, 1, write=True, blocking=True),
    CommandInfo("BRPOPLPUSH", 4, 1, 2, 1, blocking=True, **_LAST),
    CommandInfo("LINDEX", 3, 1, 1, 1),
    CommandInfo("LINSERT", 5, 1, 1, 1, **_W),
    CommandInfo("LLEN", 2, 1, 1, 1),
    CommandInfo("LMOVE", 5, 1, 2, 1, **_LAST),
    CommandInfo("LMPOP", -4, key_function=_numkeys_at(1), **_W),
    CommandInfo("LPOP", -2, 1, 1, 1, **_W),
    CommandInfo("LPOS", -3, 1, 1, 1),
    CommandInfo("LPUSH", -3, 1, 1, 1, **_ALL),
    CommandInfo("LPUSHX", -3, 1, 1, 1, **_W),
    CommandInfo("LRANGE", 4, 1, 1, 1),
    CommandInfo("LREM", 4, 1, 1, 1, **_W),
    CommandInfo("LSET", 4, 1, 1, 1, **_W),
    CommandInfo("LTRIM", 4, 1, 1, 1, **_W),
    CommandInfo("RPOP", -2, 1, 1, 1, **_W),
    CommandInfo("RPOPLPUSH", 3, 1, 2, 1, **_LAST),
    CommandInfo("RPUSH", -3, 1, 1, 1, **_ALL),
    CommandInfo("RPUSHX", -3, 1, 1, 1, **_W),
    # Sets.
    CommandInfo("SADD", -3, 1, 1, 1, **_ALL),
    CommandInfo("SCARD", 2, 1, 1, 1),
    CommandInfo("SDIFF", -2, 1, -1, 1),
    CommandInfo("SDIFFSTORE", -3, 1, -1, 1, **_FIRST),
    CommandInfo("SINTER", -2, 1, -1, 1),
    CommandInfo("SINTERCARD", -3, key_function=_numkeys_at(1)),
    CommandInfo("SINTERSTORE", -3, 1, -1, 1, **_FIRST),
    CommandInfo("SISMEMBER", 3, 1, 1, 1),
    CommandInfo("SMEMBERS", 2, 1, 1, 1),
    CommandInfo("SMISMEMBER", -3, 1, 1, 1),
    CommandInfo("SMOVE", 4, 1, 2, 1, **_LAST),
    CommandInfo("SPOP", -2, 1, 1, 1, **_W),
    CommandInfo("SRANDMEMBER", -2, 1, 1, 1),
    CommandInfo("SREM", -3, 1, 1, 1, **_W),
    CommandInfo("SSCAN", -3, 1, 1, 1),
    CommandInfo("SUNION", -2, 1, -1, 1),
    CommandInfo("SUNIONSTORE", -3, 1, -1, 1, **_FIRST),
    # Sorted sets.
    CommandInfo("BZMPOP", -5, key_function=_numkeys_at(2), write=True, blocking=True),
    CommandInfo("BZPOPMAX", -3, 1, -2, 1, write=True, blocking=True),
    CommandInfo("BZPOPMIN", -3, 1, -2, 1, write=True, blocking=True),
    CommandInfo("ZADD", -4, 1, 1, 1, **_ALL),
    CommandInfo("ZCARD", 2, 1, 1, 1),
    CommandInfo("ZCOUNT", 4, 1, 1, 1),
    CommandInfo("ZDIFF", -3, key_function=_numkeys_at(1)),
    CommandInfo(
        "ZDIFFSTORE", -4, 1, 1, 1, key_function=_destination_and_numkeys, **_FIRST
    ),
    CommandInfo("ZINCRBY", 4, 1, 1, 1, **_ALL),
    CommandInfo("ZINTER", -3, key_function=_numkeys_at(1)),
    CommandInfo("ZINTERCARD", -3, key_function=_numkeys_at(1)),
    CommandInfo(
        "ZINTERSTORE", -4, 1, 1, 1, key_function=_destination_and_numkeys, **_FIRST
    ),
    CommandInfo("ZLEXCOUNT", 4, 1, 1, 1),
    CommandInfo("ZMPOP", -4, key_function=_numkeys_at(1), **_W),
    CommandInfo("ZMSCORE", -3, 1, 1, 1),
    CommandInfo("ZPOPMAX", -2, 1, 1, 1, **_W),
    CommandInfo("ZPOPMIN", -2, 1, 1, 1, **_W),
    CommandInfo("ZRANDMEMBER", -2, 1, 1, 1),
    CommandInfo("ZRANGE", -4, 1, 1, 1),
    CommandInfo("ZRANGEBYLEX", -4, 1, 1, 1),
    CommandInfo("ZRANGEBYSCORE", -4, 1, 1, 1),
    CommandInfo("ZRANGESTORE", -5, 1, 2, 1, **_FIRST),
    CommandInfo("ZRANK", -3, 1, 1, 1),
    CommandInfo("ZREM", -3, 1, 1, 1, **_W),
    CommandInfo("ZREMRANGEBYLEX", 4, 1, 1, 1, **_W),
    CommandInfo("ZREMRANGEBYRANK", 4, 1, 1, 1, **_W),
    CommandInfo("ZREMRANGEBYSCORE", 4, 1, 1, 1, **_W),
    CommandInfo("ZREVRANGE", -4, 1, 1, 1),
    CommandInfo("ZREVRANGEBYLEX", -4, 1, 1, 1),
    CommandInfo("ZREVRANGEBYSCORE", -4, 1, 1, 1),
    CommandInfo("ZREVRANK", -3, 1, 1, 1),
    CommandInfo("ZSCAN", -3, 1, 1, 1),
    CommandInfo("ZSCORE", 3, 1, 1, 1),
    CommandInfo("ZUNION", -3, key_function=_numkeys_at(1)),
    CommandInfo(
        "ZUNIONSTORE", -4, 1, 1, 1, key_function=_destination_and_numkeys, **_FIRST
    ),
    # HyperLogLog.
    CommandInfo("PFADD", -2, 1, 1, 1, **_ALL),
    CommandInfo("PFCOUNT", -2, 1, -1, 1),
    CommandInfo("PFMERGE", -2, 1, -1, 1, **_FIRST),
    # Geo.
    CommandInfo("GEOADD", -5, 1, 1, 1, **_ALL),
    CommandInfo("GEODIST", -4, 1, 1, 1),
    CommandInfo("GEOHASH", -2, 1, 1, 1),
    CommandInfo("GEOPOS", -2, 1, 1, 1),
    CommandInfo("GEORADIUS", -6, 1, 1, 1, key_function=_georadius_keys, **_OPTION),
    CommandInfo(
        "GEORADIUSBYMEMBER", -5, 1, 1, 1, key_function=_georadius_keys, **_OPTION
    ),
    CommandInfo("GEORADIUSBYMEMBER_RO", -5, 1, 1, 1),
    CommandInfo("GEORADIUS_RO", -6, 1, 1, 1),
    CommandInfo("GEOSEARCH", -7, 1, 1, 1),
    CommandInfo("GEOSEARCHSTORE", -8, 1, 2, 1, **_FIRST),
    # Streams.
    CommandInfo("XACK", -4, 1, 1, 1, **_W),
    CommandInfo("XADD", -5, 1, 1, 1, **_ALL),
    CommandInfo("XAUTOCLAIM", -6, 1, 1, 1, **_W),
    CommandInfo("XCLAIM", -6, 1, 1, 1, **_W),
    CommandInfo("XDEL", -3, 1, 1, 1, **_W),
    CommandInfo("XGROUP CREATE", -5, 2, 2, 1, **_ALL),
    CommandInfo("XGROUP CREATECONSUMER", 5, 2, 2, 1, **_W),
    CommandInfo("XGROUP DELCONSUMER", 5, 2, 2, 1, **_W),
    CommandInfo("XGROUP DESTROY", 4, 2, 2, 1, **_W),
    CommandInfo("XGROUP SETID", -5, 2, 2, 1, **_W),
    CommandInfo("XINFO CONSUMERS", 4, 2, 2, 1),
    CommandInfo("XINFO GROUPS", 3, 2, 2, 1),
    CommandInfo("XINFO STREAM", -3, 2, 2, 1),
    CommandInfo("XLEN", 2, 1, 1, 1),
    CommandInfo("XPENDING", -3, 1, 1, 1),
    CommandInfo("XRANGE", -4, 1, 1, 1),
    CommandInfo("XREAD", -4, key_function=_stream_keys, blocking=True),
    CommandInfo("XREADGROUP", -7, key_function=_stream_keys, write=True, blocking=True),
    CommandInfo("XREVRANGE", -4, 1, 1, 1),
    CommandInfo("XSETID", -3, 1, 1, 1, **_W),
    CommandInfo("XTRIM", -4, 1, 1, 1, **_W),
    # Scripts and functions.
    CommandInfo("EVAL", -3, key_function=_numkeys_at(2), script=True),
    CommandInfo("EVALSHA", -3, key_function=_numkeys_at(2), script=True),
    CommandInfo("EVALSHA_RO", -3, key_function=_numkeys_at(2), script=True),
    CommandInfo("EVAL_RO", -3, key_function=_numkeys_at(2), script=True),
    CommandInfo("FCALL", -3, key_function=_numkeys_at(2), script=True),
    CommandInfo("FCALL_RO", -3, key_function=_numkeys_at(2), script=True),
    CommandInfo("SCRIPT EXISTS", -3),
    CommandInfo("SCRIPT LOAD", 3),
    # Transactions.
    CommandInfo("DISCARD", 1),
    CommandInfo("EXEC", 1),
    CommandInfo("MULTI", 1),
    CommandInfo("UNWATCH", 1),
    CommandInfo("WATCH", -2, 1, -1, 1),
    # Pub/sub and connection checks.
    CommandInfo("ECHO", 2),
    CommandInfo("PING", -1),
    CommandInfo("PUBLISH", 3),
    CommandInfo("TIME", 1),
]

COMMANDS: Mapping[str, CommandInfo] = MappingProxyType({e.name: e for e in _ENTRIES})
"""
The supported commands, by upper case name. A subcommand is part of the name,
after one space: `"XGROUP CREATE"`.
"""

CONTAINER_COMMANDS = frozenset(n.split()[0] for n in COMMANDS if " " in n)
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
    if entry is None:
        raise UnsupportedCommandError(f"redis command {name!r} is not supported")
    return entry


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


def created_key_positions(entry: CommandInfo, args: Sequence[object]) -> list[int]:
    """
    The positions of the keys one call may create, as indexes into
    `normalize_args(args)`.

    Returns `[]` for a command that cannot create a key, and for `SORT`,
    `GEORADIUS` or `GEORADIUSBYMEMBER` with no `STORE` option. No other option
    is read: `XADD NOMKSTREAM`, `XGROUP CREATE` with no `MKSTREAM` and
    `BITFIELD GET` create no key, but their key is returned.
    """
    if entry.created_keys is None:
        return []
    positions = key_positions(entry, args)
    if entry.created_keys == "all":
        return positions
    if entry.created_keys == "first":
        return positions[:1]
    if entry.created_keys == "option":
        return positions[1:]
    return positions[-1:]
