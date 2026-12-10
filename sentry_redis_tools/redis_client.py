"""
Use-case based Redis client.

`get_client(use_case)` returns a client for the cluster that the config routes the use case to:

- `StrictRedisClient` for single node
- `RedisClusterClient` for a cluster

Each command through this client basically does the same thing:
1. Look up the command in the command table
2. Add `key_prefix` to the key arguments (cluster kind, tests only)
3. Send the command to the backing client
4. Remove `key_prefix` from replies that hold key names
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Iterator, Mapping, NoReturn, Optional, Sequence

from redis.client import list_or_args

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

try:
    from redis.exceptions import RedisClusterException
except ImportError:
    from rediscluster.exceptions import RedisClusterException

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

# redis-py-cluster 2.x only
_REDIS_PY_CLUSTER_BASE_ARGS: Mapping[str, Any] = {
    "max_connections_per_node": True,
    "skip_full_coverage_check": True,
}

# True when the cluster class is redis-py-cluster 2.x (redis-py 3.x), False
# when it is `redis.RedisCluster` (redis-py 4.x).
_REDIS_PY_CLUSTER: bool = RedisCluster.__module__.startswith("rediscluster")

# Commands that see the keys of every worker. They are refused when a
# `key_prefix` is set. `scan_iter` works.
_UNSUPPORTED_WITH_KEY_PREFIX: frozenset[str] = frozenset(
    ["DBSIZE", "RANDOMKEY", "SCAN"]
)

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

_NOT_IMPLEMENTED = "{} is not supported yet: see INFRENG-1084"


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
        with self._lock:
            if self.client is None:
                self.client = self._factory()
            return self.client


# Attributes that `RedisClient.__init__` sets. `__getattr__` never forwards
# them, so a client that was not initialized does not build a backing client.
_OWN_ATTRIBUTES: frozenset[str] = frozenset(
    ["use_case", "cluster_name", "key_prefix", "_backing"]
)


class RedisClient:
    """
    A Redis client for one use case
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
    ) -> None:
        # redis-py `__init__` not called on purpose: it makes a connection
        # pool, and the 4.x `RedisCluster` connects
        self.use_case = use_case
        self.cluster_name = cluster_name
        self.key_prefix = key_prefix
        self._backing = backing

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
        Check the command, add the key prefix, send the command to the
        backing client, and remove the key prefix from the reply.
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
        if entry.script:
            return self._strip_script_reply(reply)
        return reply

    def _strip_script_reply(self, reply: Any) -> Any:
        """
        A script can return key names anywhere in its reply, so remove the
        prefix from each string that starts with it
        """
        if isinstance(reply, (list, tuple)):
            return type(reply)(self._strip_script_reply(item) for item in reply)
        return self._strip_key(reply)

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


class RedisClusterClient(RedisClient, RedisCluster):  # type: ignore
    """
    The use case client for a `cluster` cluster.

    Multi-key methods behave as the cluster class of the installed redis-py:
    - redis-py 4.x: keys in different slots raise `RedisClusterException`
    - redis-py 3.x: redis-py-cluster 2.x runs most of them as single-key
      commands, so keys in different slots work without atomicity
    """

    # redis-py-cluster's `pfcount` calls `super(self.__class__, self)`, which
    # loops forever in a subclass. On 4.x this is the same method.
    pfcount = StrictRedis.pfcount

    def execute_command(self, *args: Any, **kwargs: Any) -> Any:
        """
        Check the command, add the key prefix, send the command to the
        backing client, and remove the key prefix from the reply. The slot
        check uses the prefixed keys, which are the keys on the server.
        """
        entry, args = self._prepare(args)
        positions = key_positions(entry, args)
        if len(positions) > 1:
            words = normalize_args(args)
            if len({self._slot(words[i]) for i in positions}) > 1:
                raise RedisClusterException(
                    f"{entry.name} - all keys must map to the same key slot"
                )
        reply = self._backing.get().execute_command(*args, **kwargs)
        return self._strip_reply(entry, reply)

    def _slot(self, key: Any) -> int:
        backing = self._backing.get()
        if _REDIS_PY_CLUSTER:
            return int(backing.connection_pool.nodes.keyslot(key))
        return int(backing.keyslot(key))

    def _group_by_slot(self, keys: Sequence[Any]) -> list[list[int]]:
        """
        The indexes of `keys`, grouped by the slot of the prefixed key.
        """
        groups: dict[int, list[int]] = {}
        for index, key in enumerate(keys):
            groups.setdefault(self._slot(self._prefix_key(key)), []).append(index)
        return list(groups.values())

    def _sum_by_slot(self, command: str, keys: Sequence[Any]) -> int:
        return sum(
            int(self.execute_command(command, *[keys[i] for i in indexes]))
            for indexes in self._group_by_slot(keys)
        )

    def delete(self, *keys: Any) -> int:
        return self._sum_by_slot("DEL", keys)

    def exists(self, *keys: Any) -> int:
        return self._sum_by_slot("EXISTS", keys)

    def touch(self, *keys: Any) -> int:
        return self._sum_by_slot("TOUCH", keys)

    def unlink(self, *keys: Any) -> int:
        return self._sum_by_slot("UNLINK", keys)

    def mget_nonatomic(self, keys: Any, *args: Any) -> list[Any]:
        names = list_or_args(keys, args)
        values: list[Any] = [None] * len(names)
        for indexes in self._group_by_slot(names):
            reply = self.execute_command("MGET", *[names[i] for i in indexes])
            for index, value in zip(indexes, reply):
                values[index] = value
        return values

    def mset_nonatomic(self, mapping: Mapping[Any, Any]) -> list[Any]:
        items = list(mapping.items())
        return [
            self.execute_command("MSET", *[part for i in indexes for part in items[i]])
            for indexes in self._group_by_slot([key for key, _ in items])
        ]

    def scan_iter(
        self,
        match: Any = None,
        count: Optional[int] = None,
        _type: Optional[str] = None,
        **kwargs: Any,
    ) -> Iterator[Any]:
        """
        With a `key_prefix`, iterate over the keys with the prefix, returned
        without it. `SCAN` is refused with a prefix, so this goes to the
        backing client.
        """
        if self.key_prefix is None:
            yield from super().scan_iter(
                match=match, count=count, _type=_type, **kwargs
            )
            return
        match = self._prefix_key(match if match is not None else "*")
        backing = self._backing.get()
        for key in backing.scan_iter(match=match, count=count, _type=_type, **kwargs):
            yield self._strip_key(key)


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
                "read_from_replicas": cluster.read_from_replicas,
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
            "read_from_replicas": cluster.read_from_replicas,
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
            client = RedisClusterClient(
                name, cluster_name, backing, key_prefix=cluster.key_prefix
            )
        else:
            client = StrictRedisClient(name, cluster_name, backing)
        _clients[key] = client
        return client
