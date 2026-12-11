"""
Table of Redis commands, one entry for supported commands. All other commands refused.

Entries provide the following:
    - key positions
    - flags

Flags are "may" flags. They are fixed per command, not per call:
- `write`: the server flags the command `write`
- `created_keys`: which keys the command can leave with no TTL.
   - `None` is no key
   - `"all"` is every key
   - `"first"` is the first key only (the destination of a `*STORE` command)
   - `"last"` is the last key only (the destination of a move)
   - `"option"` is the key after a `STORE` or `STOREDIST` option.
- `sets_ttl`: the command can set a TTL
- `removes_ttl`: the command can remove a TTL and keep the value
- `script`: the command runs a script or a function.
- `blocking`: the server flags the command `blocking`
"""

import binascii
from dataclasses import dataclass
from types import MappingProxyType
from typing import Callable, Literal, Mapping, NamedTuple, Optional, Sequence, TypedDict

from sentry_redis_tools.errors import UnsupportedCommandError

CreatedKeys = Literal["all", "first", "last", "option"]

# Takes the normalized arguments and returns the key positions
KeyFunction = Callable[[Sequence[object]], list[int]]


class KeySpec(NamedTuple):
    """
    Key positions as `COMMAND INFO` gives them. Index 0 is the command name, a
    subcommand counts as an argument, and a negative `last` counts from the end.
    """

    first: int
    last: int
    step: int


NO_FIXED_KEYS = KeySpec(0, 0, 0)  # PING, or keys found by a `key_function`
ONE_KEY = KeySpec(1, 1, 1)  # GET key
TWO_KEYS = KeySpec(1, 2, 1)  # RENAME key newkey
ALL_KEYS = KeySpec(1, -1, 1)  # MGET key...
KEYS_THEN_TIMEOUT = KeySpec(1, -2, 1)  # BLPOP key... timeout
KEY_VALUE_PAIRS = KeySpec(1, -1, 2)  # MSET key value...
SUBCOMMAND_KEY = KeySpec(2, 2, 1)  # XGROUP CREATE key
OPERATION_THEN_KEYS = KeySpec(2, -1, 1)  # BITOP operation key...


@dataclass(frozen=True)
class CommandInfo:
    """
    One command of the table.

    A command whose keys move with its arguments has a `key_function` that finds them.
    """

    name: str
    keys: KeySpec = NO_FIXED_KEYS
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
    Keys follow a `numkeys` argument at `index`, e.g. `EVAL script numkeys key...`.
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


_WRITES: _Flags = {"write": True}
_CREATES_ALL: _Flags = {"write": True, "created_keys": "all"}
_CREATES_FIRST: _Flags = {"write": True, "created_keys": "first"}
_CREATES_LAST: _Flags = {"write": True, "created_keys": "last"}
_CREATES_OPTION: _Flags = {"write": True, "created_keys": "option"}
_SETS_TTL: _Flags = {"write": True, "sets_ttl": True}
_CREATES_ALL_SETS_TTL: _Flags = {**_CREATES_ALL, "sets_ttl": True}

_ENTRIES = [
    # Generic keyspace
    CommandInfo("COPY", keys=TWO_KEYS, **_WRITES),
    CommandInfo("DEL", keys=ALL_KEYS, **_WRITES),
    CommandInfo("DUMP", keys=ONE_KEY),
    CommandInfo("EXISTS", keys=ALL_KEYS),
    CommandInfo("EXPIRE", keys=ONE_KEY, **_SETS_TTL),
    CommandInfo("EXPIREAT", keys=ONE_KEY, **_SETS_TTL),
    CommandInfo("EXPIRETIME", keys=ONE_KEY),
    CommandInfo("MOVE", keys=ONE_KEY, **_WRITES),
    CommandInfo("PERSIST", keys=ONE_KEY, write=True, removes_ttl=True),
    CommandInfo("PEXPIRE", keys=ONE_KEY, **_SETS_TTL),
    CommandInfo("PEXPIREAT", keys=ONE_KEY, **_SETS_TTL),
    CommandInfo("PEXPIRETIME", keys=ONE_KEY),
    CommandInfo("PTTL", keys=ONE_KEY),
    CommandInfo("RENAME", keys=TWO_KEYS, **_WRITES),
    CommandInfo("RENAMENX", keys=TWO_KEYS, **_WRITES),
    CommandInfo("RESTORE", keys=ONE_KEY, **_CREATES_ALL_SETS_TTL),
    CommandInfo("SORT", keys=ONE_KEY, key_function=_sort_keys, **_CREATES_OPTION),
    CommandInfo("SORT_RO", keys=ONE_KEY),
    CommandInfo("TOUCH", keys=ALL_KEYS),
    CommandInfo("TTL", keys=ONE_KEY),
    CommandInfo("TYPE", keys=ONE_KEY),
    CommandInfo("UNLINK", keys=ALL_KEYS, **_WRITES),
    CommandInfo("OBJECT ENCODING", keys=SUBCOMMAND_KEY),
    CommandInfo("OBJECT FREQ", keys=SUBCOMMAND_KEY),
    CommandInfo("OBJECT IDLETIME", keys=SUBCOMMAND_KEY),
    CommandInfo("OBJECT REFCOUNT", keys=SUBCOMMAND_KEY),
    CommandInfo("MEMORY USAGE", keys=SUBCOMMAND_KEY),
    # Keyspace scans: these see every use case on a shared server
    CommandInfo("DBSIZE"),
    CommandInfo("KEYS"),
    CommandInfo("RANDOMKEY"),
    CommandInfo("SCAN"),
    # Strings
    CommandInfo("APPEND", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("DECR", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("DECRBY", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("GET", keys=ONE_KEY),
    CommandInfo("GETDEL", keys=ONE_KEY, **_WRITES),
    CommandInfo("GETEX", keys=ONE_KEY, removes_ttl=True, **_SETS_TTL),
    CommandInfo("GETRANGE", keys=ONE_KEY),
    CommandInfo("GETSET", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("INCR", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("INCRBY", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("INCRBYFLOAT", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("LCS", keys=TWO_KEYS),
    CommandInfo("MGET", keys=ALL_KEYS),
    CommandInfo("MSET", keys=KEY_VALUE_PAIRS, **_CREATES_ALL),
    CommandInfo("MSETNX", keys=KEY_VALUE_PAIRS, **_CREATES_ALL),
    CommandInfo("PSETEX", keys=ONE_KEY, **_SETS_TTL),
    CommandInfo("SET", keys=ONE_KEY, **_CREATES_ALL_SETS_TTL),
    CommandInfo("SETEX", keys=ONE_KEY, **_SETS_TTL),
    CommandInfo("SETNX", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("SETRANGE", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("STRLEN", keys=ONE_KEY),
    CommandInfo("SUBSTR", keys=ONE_KEY),
    # Bitmaps
    CommandInfo("BITCOUNT", keys=ONE_KEY),
    CommandInfo("BITFIELD", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("BITFIELD_RO", keys=ONE_KEY),
    CommandInfo("BITOP", keys=OPERATION_THEN_KEYS, **_CREATES_FIRST),
    CommandInfo("BITPOS", keys=ONE_KEY),
    CommandInfo("GETBIT", keys=ONE_KEY),
    CommandInfo("SETBIT", keys=ONE_KEY, **_CREATES_ALL),
    # Hashes
    CommandInfo("HDEL", keys=ONE_KEY, **_WRITES),
    CommandInfo("HEXISTS", keys=ONE_KEY),
    CommandInfo("HGET", keys=ONE_KEY),
    CommandInfo("HGETALL", keys=ONE_KEY),
    CommandInfo("HINCRBY", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("HINCRBYFLOAT", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("HKEYS", keys=ONE_KEY),
    CommandInfo("HLEN", keys=ONE_KEY),
    CommandInfo("HMGET", keys=ONE_KEY),
    CommandInfo("HMSET", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("HRANDFIELD", keys=ONE_KEY),
    CommandInfo("HSCAN", keys=ONE_KEY),
    CommandInfo("HSET", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("HSETNX", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("HSTRLEN", keys=ONE_KEY),
    CommandInfo("HVALS", keys=ONE_KEY),
    # Lists
    CommandInfo("BLMOVE", keys=TWO_KEYS, blocking=True, **_CREATES_LAST),
    CommandInfo("BLMPOP", key_function=_numkeys_at(2), write=True, blocking=True),
    CommandInfo("BLPOP", keys=KEYS_THEN_TIMEOUT, write=True, blocking=True),
    CommandInfo("BRPOP", keys=KEYS_THEN_TIMEOUT, write=True, blocking=True),
    CommandInfo("BRPOPLPUSH", keys=TWO_KEYS, blocking=True, **_CREATES_LAST),
    CommandInfo("LINDEX", keys=ONE_KEY),
    CommandInfo("LINSERT", keys=ONE_KEY, **_WRITES),
    CommandInfo("LLEN", keys=ONE_KEY),
    CommandInfo("LMOVE", keys=TWO_KEYS, **_CREATES_LAST),
    CommandInfo("LMPOP", key_function=_numkeys_at(1), **_WRITES),
    CommandInfo("LPOP", keys=ONE_KEY, **_WRITES),
    CommandInfo("LPOS", keys=ONE_KEY),
    CommandInfo("LPUSH", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("LPUSHX", keys=ONE_KEY, **_WRITES),
    CommandInfo("LRANGE", keys=ONE_KEY),
    CommandInfo("LREM", keys=ONE_KEY, **_WRITES),
    CommandInfo("LSET", keys=ONE_KEY, **_WRITES),
    CommandInfo("LTRIM", keys=ONE_KEY, **_WRITES),
    CommandInfo("RPOP", keys=ONE_KEY, **_WRITES),
    CommandInfo("RPOPLPUSH", keys=TWO_KEYS, **_CREATES_LAST),
    CommandInfo("RPUSH", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("RPUSHX", keys=ONE_KEY, **_WRITES),
    # Sets
    CommandInfo("SADD", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("SCARD", keys=ONE_KEY),
    CommandInfo("SDIFF", keys=ALL_KEYS),
    CommandInfo("SDIFFSTORE", keys=ALL_KEYS, **_CREATES_FIRST),
    CommandInfo("SINTER", keys=ALL_KEYS),
    CommandInfo("SINTERCARD", key_function=_numkeys_at(1)),
    CommandInfo("SINTERSTORE", keys=ALL_KEYS, **_CREATES_FIRST),
    CommandInfo("SISMEMBER", keys=ONE_KEY),
    CommandInfo("SMEMBERS", keys=ONE_KEY),
    CommandInfo("SMISMEMBER", keys=ONE_KEY),
    CommandInfo("SMOVE", keys=TWO_KEYS, **_CREATES_LAST),
    CommandInfo("SPOP", keys=ONE_KEY, **_WRITES),
    CommandInfo("SRANDMEMBER", keys=ONE_KEY),
    CommandInfo("SREM", keys=ONE_KEY, **_WRITES),
    CommandInfo("SSCAN", keys=ONE_KEY),
    CommandInfo("SUNION", keys=ALL_KEYS),
    CommandInfo("SUNIONSTORE", keys=ALL_KEYS, **_CREATES_FIRST),
    # Sorted sets
    CommandInfo("BZMPOP", key_function=_numkeys_at(2), write=True, blocking=True),
    CommandInfo("BZPOPMAX", keys=KEYS_THEN_TIMEOUT, write=True, blocking=True),
    CommandInfo("BZPOPMIN", keys=KEYS_THEN_TIMEOUT, write=True, blocking=True),
    CommandInfo("ZADD", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("ZCARD", keys=ONE_KEY),
    CommandInfo("ZCOUNT", keys=ONE_KEY),
    CommandInfo("ZDIFF", key_function=_numkeys_at(1)),
    CommandInfo(
        "ZDIFFSTORE",
        keys=ONE_KEY,
        key_function=_destination_and_numkeys,
        **_CREATES_FIRST,
    ),
    CommandInfo("ZINCRBY", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("ZINTER", key_function=_numkeys_at(1)),
    CommandInfo("ZINTERCARD", key_function=_numkeys_at(1)),
    CommandInfo(
        "ZINTERSTORE",
        keys=ONE_KEY,
        key_function=_destination_and_numkeys,
        **_CREATES_FIRST,
    ),
    CommandInfo("ZLEXCOUNT", keys=ONE_KEY),
    CommandInfo("ZMPOP", key_function=_numkeys_at(1), **_WRITES),
    CommandInfo("ZMSCORE", keys=ONE_KEY),
    CommandInfo("ZPOPMAX", keys=ONE_KEY, **_WRITES),
    CommandInfo("ZPOPMIN", keys=ONE_KEY, **_WRITES),
    CommandInfo("ZRANDMEMBER", keys=ONE_KEY),
    CommandInfo("ZRANGE", keys=ONE_KEY),
    CommandInfo("ZRANGEBYLEX", keys=ONE_KEY),
    CommandInfo("ZRANGEBYSCORE", keys=ONE_KEY),
    CommandInfo("ZRANGESTORE", keys=TWO_KEYS, **_CREATES_FIRST),
    CommandInfo("ZRANK", keys=ONE_KEY),
    CommandInfo("ZREM", keys=ONE_KEY, **_WRITES),
    CommandInfo("ZREMRANGEBYLEX", keys=ONE_KEY, **_WRITES),
    CommandInfo("ZREMRANGEBYRANK", keys=ONE_KEY, **_WRITES),
    CommandInfo("ZREMRANGEBYSCORE", keys=ONE_KEY, **_WRITES),
    CommandInfo("ZREVRANGE", keys=ONE_KEY),
    CommandInfo("ZREVRANGEBYLEX", keys=ONE_KEY),
    CommandInfo("ZREVRANGEBYSCORE", keys=ONE_KEY),
    CommandInfo("ZREVRANK", keys=ONE_KEY),
    CommandInfo("ZSCAN", keys=ONE_KEY),
    CommandInfo("ZSCORE", keys=ONE_KEY),
    CommandInfo("ZUNION", key_function=_numkeys_at(1)),
    CommandInfo(
        "ZUNIONSTORE",
        keys=ONE_KEY,
        key_function=_destination_and_numkeys,
        **_CREATES_FIRST,
    ),
    # HyperLogLog
    CommandInfo("PFADD", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("PFCOUNT", keys=ALL_KEYS),
    CommandInfo("PFMERGE", keys=ALL_KEYS, **_CREATES_FIRST),
    # Geo
    CommandInfo("GEOADD", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("GEODIST", keys=ONE_KEY),
    CommandInfo("GEOHASH", keys=ONE_KEY),
    CommandInfo("GEOPOS", keys=ONE_KEY),
    CommandInfo(
        "GEORADIUS",
        keys=ONE_KEY,
        key_function=_georadius_keys,
        **_CREATES_OPTION,
    ),
    CommandInfo(
        "GEORADIUSBYMEMBER",
        keys=ONE_KEY,
        key_function=_georadius_keys,
        **_CREATES_OPTION,
    ),
    CommandInfo("GEORADIUSBYMEMBER_RO", keys=ONE_KEY),
    CommandInfo("GEORADIUS_RO", keys=ONE_KEY),
    CommandInfo("GEOSEARCH", keys=ONE_KEY),
    CommandInfo("GEOSEARCHSTORE", keys=TWO_KEYS, **_CREATES_FIRST),
    # Streams
    CommandInfo("XACK", keys=ONE_KEY, **_WRITES),
    CommandInfo("XADD", keys=ONE_KEY, **_CREATES_ALL),
    CommandInfo("XAUTOCLAIM", keys=ONE_KEY, **_WRITES),
    CommandInfo("XCLAIM", keys=ONE_KEY, **_WRITES),
    CommandInfo("XDEL", keys=ONE_KEY, **_WRITES),
    CommandInfo("XGROUP CREATE", keys=SUBCOMMAND_KEY, **_CREATES_ALL),
    CommandInfo("XGROUP CREATECONSUMER", keys=SUBCOMMAND_KEY, **_WRITES),
    CommandInfo("XGROUP DELCONSUMER", keys=SUBCOMMAND_KEY, **_WRITES),
    CommandInfo("XGROUP DESTROY", keys=SUBCOMMAND_KEY, **_WRITES),
    CommandInfo("XGROUP SETID", keys=SUBCOMMAND_KEY, **_WRITES),
    CommandInfo("XINFO CONSUMERS", keys=SUBCOMMAND_KEY),
    CommandInfo("XINFO GROUPS", keys=SUBCOMMAND_KEY),
    CommandInfo("XINFO STREAM", keys=SUBCOMMAND_KEY),
    CommandInfo("XLEN", keys=ONE_KEY),
    CommandInfo("XPENDING", keys=ONE_KEY),
    CommandInfo("XRANGE", keys=ONE_KEY),
    CommandInfo("XREAD", key_function=_stream_keys, blocking=True),
    CommandInfo("XREADGROUP", key_function=_stream_keys, write=True, blocking=True),
    CommandInfo("XREVRANGE", keys=ONE_KEY),
    CommandInfo("XSETID", keys=ONE_KEY, **_WRITES),
    CommandInfo("XTRIM", keys=ONE_KEY, **_WRITES),
    # Scripts and functions
    CommandInfo("EVAL", key_function=_numkeys_at(2), script=True),
    CommandInfo("EVALSHA", key_function=_numkeys_at(2), script=True),
    CommandInfo("EVALSHA_RO", key_function=_numkeys_at(2), script=True),
    CommandInfo("EVAL_RO", key_function=_numkeys_at(2), script=True),
    CommandInfo("FCALL", key_function=_numkeys_at(2), script=True),
    CommandInfo("FCALL_RO", key_function=_numkeys_at(2), script=True),
    CommandInfo("SCRIPT EXISTS"),
    CommandInfo("SCRIPT LOAD"),
    # Transactions
    CommandInfo("DISCARD"),
    CommandInfo("EXEC"),
    CommandInfo("MULTI"),
    CommandInfo("UNWATCH"),
    CommandInfo("WATCH", keys=ALL_KEYS),
    # Pub/sub and connection checks
    CommandInfo("ECHO"),
    CommandInfo("PING"),
    CommandInfo("PUBLISH"),
    CommandInfo("TIME"),
    # Server information
    CommandInfo("COMMAND"),
    CommandInfo("COMMAND COUNT"),
    CommandInfo("COMMAND DOCS"),
    CommandInfo("COMMAND GETKEYS"),
    CommandInfo("COMMAND GETKEYSANDFLAGS"),
    CommandInfo("COMMAND INFO"),
    CommandInfo("COMMAND LIST"),
    CommandInfo("INFO"),
]

# The supported commands, by upper case name
COMMANDS: Mapping[str, CommandInfo] = MappingProxyType({e.name: e for e in _ENTRIES})

# Commands whose second argument is a subcommand.
CONTAINER_COMMANDS = frozenset(n.split()[0] for n in COMMANDS if " " in n)


def normalize_args(args: Sequence[object]) -> list[object]:
    """
    Split a command name given as one string (`"XGROUP CREATE"`) into its words
    """
    if not args:
        return []
    first = args[0]
    if isinstance(first, (str, bytes)):
        return [*first.split(), *args[1:]]
    return list(args)


def command_name(args: Sequence[object]) -> str:
    """
    The upper case table name of a command

    example: `("xgroup", b"create", "k")` and `("XGROUP CREATE", "k")` both give `"XGROUP CREATE"`.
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
    The table entry for a command, from the arguments as given to `execute_command`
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
    first, last, step = entry.keys
    if first == 0:
        return []
    if last < 0:
        last += len(words)
    return list(range(first, min(last, len(words) - 1) + 1, step))


def created_key_positions(entry: CommandInfo, args: Sequence[object]) -> list[int]:
    """
    The positions of the keys one call may create, as indexes into `normalize_args(args)`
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


# The number of hash slots of a Redis Cluster
HASH_SLOTS = 16384


def _key_bytes(key: object) -> bytes:
    """
    A key as the redis-py default encoder sends it (UTF-8 for `str`)
    """
    if isinstance(key, bytes):
        return key
    if isinstance(key, memoryview):
        return key.tobytes()
    if isinstance(key, float):
        return repr(key).encode("utf-8")
    return str(key).encode("utf-8")


def key_slot(key: object) -> int:
    """
    The Redis Cluster hash slot of a key: CRC16 of the key, or of its hash tag
    (the part between the first `{` and the next `}`, when not empty), modulo 16384
    """
    data = _key_bytes(key)
    start = data.find(b"{")
    if start != -1:
        end = data.find(b"}", start + 1)
        if end > start + 1:
            data = data[start + 1 : end]
    return binascii.crc_hqx(data, 0) % HASH_SLOTS
