"""
The use case client: `get_client` and the `RedisClient` kinds.

`get_client(use_case)` returns a client for the cluster that the config
(`set_config`) routes the use case to:

- `StrictRedisClient` for a `single` cluster. It is backed by `FailoverRedis`.
- `RedisClusterClient` for a `cluster` cluster. It is backed by
  `RetryingRedisCluster`.

Each command goes through one path, `RedisClient.execute_command`:

1. Look up the command in the command table (`commands.lookup_command`). An
   admin or unknown command raises `UnsupportedCommandError`.
2. Add `key_prefix` to the key arguments (cluster kind, tests only).
3. Send the command to the backing client.
4. Remove `key_prefix` from replies that hold key names.

The command methods (`get`, `hset`, ...) come from the redis-py classes by
inheritance, and each one calls `self.execute_command`. The client does not
call the redis-py `__init__`, so it has no connection pool of its own. Other
attributes (`connection_pool`, `nodes_manager`, ...) are read from the backing
client.

The backing client is built on the first command, not before, so start-up
opens no connection. Use cases on one cluster share one backing client.
"""

from __future__ import annotations

import threading
from binascii import crc_hqx
from typing import Any, Callable, Iterator, Mapping, NoReturn, Optional, Sequence

from redis.exceptions import DataError, ResponseError

from sentry_redis_tools import config as _config
from sentry_redis_tools.clients import RedisCluster, StrictRedis
from sentry_redis_tools.commands import (
    CommandInfo,
    key_positions,
    lookup_command,
    normalize_args,
)
from sentry_redis_tools.config import (
    ClusterConfig,
    RedisClusterConfig,
    SingleClusterConfig,
)
from sentry_redis_tools.errors import (
    ConfigNotSetError,
    NoDefaultClusterError,
    UnknownUseCaseError,
    UnsupportedCommandError,
)
from sentry_redis_tools.failover_redis import FailoverRedis
from sentry_redis_tools.retrying_cluster import RetryingRedisCluster

__all__ = [
    "RedisClient",
    "RedisClusterClient",
    "StrictRedisClient",
    "get_client",
]

_DEFAULT_CLUSTER = "default"

# Base arguments of the backing clients. Values from `client_args` win.
_BASE_ARGS: Mapping[str, Any] = {"socket_timeout": 3.0}
_CLUSTER_BASE_ARGS: Mapping[str, Any] = {**_BASE_ARGS, "max_connections": 16}
# redis-py-cluster 2.x only. sentry's cluster factory sets these today.
_REDIS_PY_CLUSTER_BASE_ARGS: Mapping[str, Any] = {
    "max_connections_per_node": True,
    "skip_full_coverage_check": True,
}

# True when the cluster class is redis-py-cluster 2.x (redis-py 3.x), False
# when it is `redis.RedisCluster` (redis-py 4.x).
_REDIS_PY_CLUSTER: bool = RedisCluster.__module__.startswith("rediscluster")

# Commands that see the keys of every worker. They are refused when a
# `key_prefix` is set. `scan_iter` works.
_UNSUPPORTED_WITH_KEY_PREFIX: frozenset[str] = frozenset(["RANDOMKEY", "SCAN"])

# Commands whose reply holds key names, by where the names are.
_REPLY_KEY_LIST: frozenset[str] = frozenset(["KEYS"])
_REPLY_KEY_FIRST: frozenset[str] = frozenset(
    [
        "BLMPOP",
        "BLPOP",
        "BRPOP",
        "BZMPOP",
        "BZPOPMAX",
        "BZPOPMIN",
        "LMPOP",
        "ZMPOP",
    ]
)
_REPLY_STREAM_NAMES: frozenset[str] = frozenset(["XREAD", "XREADGROUP"])

_SLOTS = 16384

_NOT_IMPLEMENTED = "{} is not supported by the use case client before INFRENG-1084"


def _encode_key(key: object) -> bytes:
    """
    Encode a key the way redis-py does with its default encoding.
    """
    if isinstance(key, bytes):
        return key
    if isinstance(key, memoryview):
        return key.tobytes()
    return str(key).encode("utf-8")


def _key_slot(key: bytes) -> int:
    """
    The cluster slot of an encoded key, with the hash tag rule: when the key
    has a `{...}` part that is not empty, only that part is hashed.
    """
    start = key.find(b"{")
    if start > -1:
        end = key.find(b"}", start + 1)
        if end > start + 1:
            key = key[start + 1 : end]
    return crc_hqx(key, 0) % _SLOTS


class _Backing:
    """
    Builds one backing client on its first use, and keeps it.

    `get_client` keeps one per `(cluster_name, decode_responses)`, so use
    cases on one cluster share it.
    """

    def __init__(self, factory: Callable[[], Any]) -> None:
        self._factory = factory
        self._lock = threading.Lock()
        self.client: Any = None

    def get(self) -> Any:
        client = self.client
        if client is None:
            with self._lock:
                client = self.client
                if client is None:
                    client = self._factory()
                    self.client = client
        return client


# Attributes that `RedisClient.__init__` sets. `__getattr__` never forwards
# them, so a client that was not initialized does not build a backing client.
_OWN_ATTRIBUTES: frozenset[str] = frozenset(
    ["use_case", "cluster_name", "key_prefix", "_backing", "_raw_backing"]
)


class RedisClient:
    """
    A Redis client for one use case. Get it from `get_client`.

    `use_case` is the use case name and `cluster_name` is the cluster that
    the config routes it to.

    `pipeline`, `transaction`, `lock` and `register_script` raise
    `NotImplementedError` until INFRENG-1084. `pubsub` and `monitor` raise
    `UnsupportedCommandError`.
    """

    use_case: str
    cluster_name: str
    key_prefix: Optional[str]

    def __init__(
        self,
        use_case: str,
        cluster_name: str,
        backing: _Backing,
        *,
        key_prefix: Optional[str] = None,
        raw_backing: Optional[_Backing] = None,
    ) -> None:
        # The redis-py `__init__` is not called on purpose: it makes a
        # connection pool, and the 4.x `RedisCluster` connects.
        self.use_case = use_case
        self.cluster_name = cluster_name
        self.key_prefix = key_prefix
        self._backing = backing
        self._raw_backing = raw_backing if raw_backing is not None else backing

    def __getattr__(self, name: str) -> Any:
        # Only names the class and the instance do not have come here, such
        # as `connection_pool` or `nodes_manager`.
        if name.startswith("__") or name in _OWN_ATTRIBUTES:
            raise AttributeError(name)
        return getattr(self._backing.get(), name)

    def __repr__(self) -> str:
        return (
            f"<{type(self).__name__} use_case={self.use_case!r} "
            f"cluster_name={self.cluster_name!r}>"
        )

    def __del__(self) -> None:
        # The redis-py `__del__` closes the connection pool. The backing
        # client is shared, so this client has nothing to close.
        pass

    def close(self) -> None:
        """
        Do nothing. The backing client is shared by the use cases of its
        cluster, so one use case does not close it.
        """

    def execute_command(self, *args: Any, **kwargs: Any) -> Any:
        """
        Check the command, add the key prefix, send the command to the
        backing client, and remove the key prefix from the reply.

        Raises `UnsupportedCommandError` for an admin or unknown command,
        before anything is sent.
        """
        entry, args = self._prepare(args)
        reply = self._backing.get().execute_command(*args, **kwargs)
        return self._strip_reply(entry, reply)

    def _prepare(self, args: Sequence[Any]) -> tuple[CommandInfo, tuple[Any, ...]]:
        """
        Check the command and add the key prefix to its keys.
        """
        entry = lookup_command(args)
        if self.key_prefix is None:
            return entry, tuple(args)
        if entry.name in _UNSUPPORTED_WITH_KEY_PREFIX:
            raise UnsupportedCommandError(
                f"redis command {entry.name!r} is not supported with a key_prefix"
            )
        new_args = list(args)
        # Positions index into the normalized arguments, where a command name
        # given as one string ("XGROUP CREATE") is two words.
        offset = len(normalize_args(args)) - len(args)
        for position in key_positions(entry, args):
            new_args[position - offset] = self._prefix_key(new_args[position - offset])
        if entry.name == "KEYS" and len(new_args) > 1:
            new_args[1] = self._prefix_key(new_args[1])
        return entry, tuple(new_args)

    def _prefix_key(self, key: Any) -> Any:
        prefix = self.key_prefix
        if prefix is None:
            return key
        if isinstance(key, (bytes, memoryview)):
            return prefix.encode("utf-8") + bytes(key)
        return f"{prefix}{key}"

    def _strip_key(self, key: Any) -> Any:
        prefix = self.key_prefix
        if prefix is None:
            return key
        if isinstance(key, bytes):
            encoded = prefix.encode("utf-8")
            return key[len(encoded) :] if key.startswith(encoded) else key
        if isinstance(key, str) and key.startswith(prefix):
            return key[len(prefix) :]
        return key

    def _strip_reply(self, entry: CommandInfo, reply: Any) -> Any:
        if self.key_prefix is None or reply is None:
            return reply
        name = entry.name
        if name in _REPLY_KEY_LIST and isinstance(reply, (list, tuple, set)):
            return type(reply)(self._strip_key(key) for key in reply)
        if name in _REPLY_KEY_FIRST and isinstance(reply, (list, tuple)) and reply:
            return type(reply)([self._strip_key(reply[0]), *reply[1:]])
        if name in _REPLY_STREAM_NAMES:
            if isinstance(reply, dict):
                return {self._strip_key(k): v for k, v in reply.items()}
            if isinstance(reply, list):
                return [
                    type(item)([self._strip_key(item[0]), *item[1:]]) for item in reply
                ]
        return reply

    # Helpers that send commands outside of `execute_command` in redis-py.

    def pipeline(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise NotImplementedError(_NOT_IMPLEMENTED.format("pipeline"))

    def transaction(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise NotImplementedError(_NOT_IMPLEMENTED.format("transaction"))

    def lock(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise NotImplementedError(_NOT_IMPLEMENTED.format("lock"))

    def register_script(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise NotImplementedError(_NOT_IMPLEMENTED.format("register_script"))

    def pubsub(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise UnsupportedCommandError("pubsub is not supported")

    def monitor(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise UnsupportedCommandError("monitor is not supported")


class StrictRedisClient(RedisClient, StrictRedis):  # type: ignore
    """
    The use case client for a `single` cluster. The command methods are the
    ones of `redis.StrictRedis`. The backing client is a `FailoverRedis`.
    """


class RedisClusterClient(RedisClient, RedisCluster):  # type: ignore
    """
    The use case client for a `cluster` cluster. The command methods are the
    ones of the cluster class (redis-py-cluster 2.x on redis-py 3.x,
    `redis.RedisCluster` on 4.x). The backing client is a
    `RetryingRedisCluster`.

    The multi-key methods below send one command per slot through
    `execute_command`, so keys can be in different slots on both redis-py
    versions. They are not atomic across slots.
    """

    def _group_by_slot(self, keys: Sequence[Any]) -> dict[int, list[int]]:
        """
        Map each slot to the indexes of its keys. The slot is the one of the
        prefixed key, which is the key on the server.
        """
        groups: dict[int, list[int]] = {}
        for index, key in enumerate(keys):
            slot = _key_slot(_encode_key(self._prefix_key(key)))
            groups.setdefault(slot, []).append(index)
        return groups

    def mget(self, keys: Any, *args: Any) -> list[Any]:
        names = _list_or_args(keys, args)
        if not names:
            return []
        values: list[Any] = [None] * len(names)
        for indexes in self._group_by_slot(names).values():
            reply = self.execute_command("MGET", *[names[i] for i in indexes])
            for index, value in zip(indexes, reply):
                values[index] = value
        return values

    def mget_nonatomic(self, keys: Any, *args: Any) -> list[Any]:
        return self.mget(keys, *args)

    def mset(self, *args: Any, **kwargs: Any) -> bool:
        # One mapping, keyword pairs, or both, as redis-py-cluster 2.x takes
        # them. Its `msetnx` calls `self.mset(**kwargs)`.
        if args:
            if len(args) != 1 or not isinstance(args[0], Mapping):
                raise DataError("MSET requires **kwargs or a single dict arg")
            kwargs.update(args[0])
        items = list(kwargs.items())
        for indexes in self._group_by_slot([key for key, _ in items]).values():
            pieces: list[Any] = []
            for index in indexes:
                pieces.extend(items[index])
            self.execute_command("MSET", *pieces)
        return True

    def mset_nonatomic(self, mapping: Mapping[Any, Any]) -> bool:
        return self.mset(mapping)

    def _sum_by_slot(self, command: str, keys: Sequence[Any]) -> int:
        if not keys:
            # Let the server or the backing client report the error.
            return int(self.execute_command(command))
        total = 0
        for indexes in self._group_by_slot(keys).values():
            total += int(self.execute_command(command, *[keys[i] for i in indexes]))
        return total

    def delete(self, *names: Any) -> int:
        return self._sum_by_slot("DEL", names)

    def unlink(self, *names: Any) -> int:
        return self._sum_by_slot("UNLINK", names)

    def exists(self, *names: Any) -> int:
        return self._sum_by_slot("EXISTS", names)

    def touch(self, *names: Any) -> int:
        return self._sum_by_slot("TOUCH", names)

    def pfcount(self, *sources: Any) -> int:
        # The keys must be in one slot, as for redis-py. redis-py-cluster
        # 2.x's own `pfcount` recurses in a subclass.
        return int(self.execute_command("PFCOUNT", *sources))

    def rename(self, src: Any, dst: Any) -> bool:
        """
        Rename `src` to `dst`. Keys in different slots are moved with `DUMP`,
        `RESTORE` and `DEL`, which is not atomic. The value and the TTL stay.

        Raises `ResponseError` when `src` does not exist.
        """
        if len(self._group_by_slot([src, dst])) == 1:
            return bool(self.execute_command("RENAME", src, dst))

        # `DUMP` gives binary data, so it goes through the backing client
        # that does not decode replies.
        raw = self._raw_backing.get()
        _, dump_args = self._prepare(("DUMP", src))
        payload = raw.execute_command(*dump_args)
        if payload is None:
            raise ResponseError("no such key")
        ttl = int(self.execute_command("PTTL", src))
        _, restore_args = self._prepare(
            ("RESTORE", dst, max(ttl, 0), payload, "REPLACE")
        )
        raw.execute_command(*restore_args)
        self.execute_command("DEL", src)
        return True

    def scan_iter(
        self,
        match: Any = None,
        count: Optional[int] = None,
        _type: Optional[str] = None,
        **kwargs: Any,
    ) -> Iterator[Any]:
        """
        Iterate over the keys of every primary with `SCAN`. With a
        `key_prefix`, only keys with the prefix are returned, without it.
        """
        lookup_command(("SCAN", 0))
        if self.key_prefix is not None:
            match = self._prefix_key(match if match is not None else "*")
        backing = self._backing.get()
        for key in backing.scan_iter(match=match, count=count, _type=_type, **kwargs):
            yield self._strip_key(key)


def _list_or_args(keys: Any, args: Sequence[Any]) -> list[Any]:
    """
    The same as redis-py `list_or_args`: `keys` is one key or an iterable of
    keys, and `args` are more keys.
    """
    if isinstance(keys, (bytes, str, memoryview)):
        names = [keys]
    else:
        try:
            names = list(keys)
        except TypeError:
            names = [keys]
    names.extend(args)
    return names


def _build_backing(cluster: ClusterConfig, decode_responses: bool) -> Any:
    """
    Build the backing client of a cluster. Base arguments are merged under
    `client_args`.
    """
    if isinstance(cluster, SingleClusterConfig):
        return FailoverRedis(
            **{
                **_BASE_ARGS,
                **cluster.client_args,
                "host": cluster.host,
                "port": cluster.port,
                "db": cluster.db,
                "decode_responses": decode_responses,
            }
        )

    if _REDIS_PY_CLUSTER:
        return RetryingRedisCluster(
            **{
                **_CLUSTER_BASE_ARGS,
                **_REDIS_PY_CLUSTER_BASE_ARGS,
                **cluster.client_args,
                # A new list each time: redis-py-cluster changes the dicts.
                "startup_nodes": [
                    {"host": host.host, "port": host.port} for host in cluster.hosts
                ],
                "readonly_mode": cluster.readonly_mode,
                "decode_responses": decode_responses,
            }
        )

    from redis.cluster import ClusterNode

    return RetryingRedisCluster(
        **{
            **_CLUSTER_BASE_ARGS,
            **cluster.client_args,
            "startup_nodes": [
                ClusterNode(host.host, host.port) for host in cluster.hosts
            ],
            "read_from_replicas": cluster.readonly_mode,
            "decode_responses": decode_responses,
        }
    )


_cache_lock = threading.Lock()
# The config state the caches were filled under. A new state drops them.
_cache_state: Optional[object] = None
_clients: dict[tuple[str, bool], RedisClient] = {}
_backings: dict[tuple[str, bool], _Backing] = {}


def _get_backing(
    cluster_name: str, cluster: ClusterConfig, decode_responses: bool
) -> _Backing:
    key = (cluster_name, decode_responses)
    backing = _backings.get(key)
    if backing is None:
        backing = _Backing(lambda: _build_backing(cluster, decode_responses))
        _backings[key] = backing
    return backing


def get_client(use_case: str, *, decode_responses: bool = True) -> RedisClient:
    """
    The client for `use_case`, on the cluster that the config routes it to:
    `routes[use_case]`, else the `default` cluster.

    The same `(use_case, decode_responses)` gives the same client. Use cases
    on one cluster share one backing client. No connection opens before the
    first command. `set_config` and `override_config` drop the cached
    clients; a client got before keeps its cluster.

    Raises `ConfigNotSetError` before `set_config`, `UnknownUseCaseError` for
    a name not in the `use_cases` given to `set_config`, and
    `NoDefaultClusterError` when the use case has no route and the config has
    no `default` cluster.
    """
    global _cache_state

    state = _config._get_state()
    if state is None:
        raise ConfigNotSetError("call set_config before get_client")

    name = str(use_case)
    if state.use_cases is not None and name not in state.use_cases:
        raise UnknownUseCaseError(f"use case {name!r} is not in use_cases")

    cluster_name = state.config.routes.get(name)
    if cluster_name is None:
        if _DEFAULT_CLUSTER not in state.config.clusters:
            raise NoDefaultClusterError(
                f"use case {name!r} has no route and there is no "
                f"{_DEFAULT_CLUSTER!r} cluster"
            )
        cluster_name = _DEFAULT_CLUSTER
    cluster = state.config.clusters[cluster_name]

    with _cache_lock:
        if _cache_state is not state:
            _clients.clear()
            _backings.clear()
            _cache_state = state

        key = (name, decode_responses)
        client = _clients.get(key)
        if client is not None:
            return client

        backing = _get_backing(cluster_name, cluster, decode_responses)
        if isinstance(cluster, RedisClusterConfig):
            client = RedisClusterClient(
                name,
                cluster_name,
                backing,
                key_prefix=cluster.key_prefix,
                raw_backing=_get_backing(cluster_name, cluster, False),
            )
        else:
            client = StrictRedisClient(name, cluster_name, backing)
        _clients[key] = client
        return client
