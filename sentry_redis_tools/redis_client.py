"""
Use-case based Redis client.

`get_client(use_case)` returns a client for the cluster that the config routes the use case to:

- `StrictRedisClient` for a `single` cluster
- `RedisClusterClient` for a `cluster` cluster

Each command through this client basically does the same thing:
1. Look up the command in the command table
2. Send the command to the backing client
"""

from __future__ import annotations

import threading
from binascii import crc_hqx
from typing import Any, Callable, Iterator, Mapping, NoReturn, Optional, Sequence

from redis.exceptions import DataError, ReadOnlyError, ResponseError

from sentry_redis_tools import config as _config
from sentry_redis_tools.clients import RedisCluster, StrictRedis
from sentry_redis_tools.commands import COMMANDS, command_name, lookup_command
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

# Base arguments of the backing clients. Values from `client_args` will override these.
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

_SLOTS = 16384

# Commands that are not flagged `write` but are not safe to send twice:
# - PUBLISH: can deliver the message to subscribers again
_NO_RETRY: frozenset[str] = frozenset(["PUBLISH"])

_NOT_IMPLEMENTED = "{} is not supported yet: see INFRENG-1084"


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
    Builds one backing client on its first use.

    `get_client` keeps one client per `(cluster_name, decode_responses)`,
    so use cases on one cluster share it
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
    ["use_case", "cluster_name", "_backing", "_raw_backing"]
)


class RedisClient:
    """
    A Redis client for one use case
    """

    use_case: str
    cluster_name: str

    def __init__(
        self,
        use_case: str,
        cluster_name: str,
        backing: _Backing,
        *,
        raw_backing: Optional[_Backing] = None,
    ) -> None:
        # redis-py `__init__` not called on purpose: it makes a connection
        # pool, and the 4.x `RedisCluster` connects
        self.use_case = use_case
        self.cluster_name = cluster_name
        self._backing = backing
        self._raw_backing = raw_backing if raw_backing is not None else backing

    def __getattr__(self, name: str) -> Any:
        # Disable attribute forwarding so we don't end up doing stuff like copying
        # the backing client (in which case we'd open a new connection).
        #
        # Also disable forwarding of attributes that only live on RedisClient,
        # so that we don't end up in situations where uninitialized backing clients
        # do recursive attribute checking.
        if name.startswith("__") or name in _OWN_ATTRIBUTES:
            raise AttributeError(name)
        return getattr(self._backing.get(), name)

    def __repr__(self) -> str:
        return (
            f"<{type(self).__name__} use_case={self.use_case!r} "
            f"cluster_name={self.cluster_name!r}>"
        )

    def __del__(self) -> None:
        # The backing client is shared, so this client has nothing to close
        pass

    def close(self) -> None:
        """
        Do nothing - backing client is shared by the use cases of its
        cluster, so one use case does not close it.
        """

    def execute_command(self, *args: Any, **kwargs: Any) -> Any:
        """
        Check the command and send it to the backing client.
        """
        lookup_command(args)
        return self._backing.get().execute_command(*args, **kwargs)

    # Helpers that send commands outside of `execute_command` in redis-py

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

    def client(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise UnsupportedCommandError("client is not supported")


class StrictRedisClient(RedisClient, StrictRedis):  # type: ignore
    """
    The use case client for a `single` cluster.
    """


class _UseCaseFailoverRedis(FailoverRedis):
    """
    There are some circumstances where it's not safe to retry, e.g.
    when retrying a write that would double-increment. This identifies
    those specific commands and prevents retries for them.
    """

    def _should_retry(self, error: Exception, args: Sequence[Any]) -> bool:
        if isinstance(error, ReadOnlyError):
            return True
        name = command_name(args)
        if name in _NO_RETRY:
            return False
        entry = COMMANDS.get(name)
        if entry is None:
            return False
        return not (entry.write or entry.script or entry.blocking)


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
        Map each slot to the indexes of its keys.
        """
        groups: dict[int, list[int]] = {}
        for index, key in enumerate(keys):
            slot = _key_slot(_encode_key(key))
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
        lookup_command(("DUMP", src))
        payload = raw.execute_command("DUMP", src)
        if payload is None:
            raise ResponseError("no such key")
        ttl = int(self.execute_command("PTTL", src))
        restore_args = ("RESTORE", dst, max(ttl, 0), payload, "REPLACE")
        lookup_command(restore_args)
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
        Iterate over the keys of every primary with `SCAN`.
        """
        lookup_command(("SCAN", 0))
        yield from self._backing.get().scan_iter(
            match=match, count=count, _type=_type, **kwargs
        )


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
        return _UseCaseFailoverRedis(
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
# The state of the config when the caches were filled - new state will drop them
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
    The client for `use_case`.

    Asking for the same `(use_case, decode_responses)` will get the same client.
    Use cases on the same cluster share one backing client.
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
            if cluster.key_prefix is not None:
                raise NotImplementedError("key_prefix is not supported yet")
            client = RedisClusterClient(
                name,
                cluster_name,
                backing,
                raw_backing=_get_backing(cluster_name, cluster, False),
            )
        else:
            client = StrictRedisClient(name, cluster_name, backing)
        _clients[key] = client
        return client
