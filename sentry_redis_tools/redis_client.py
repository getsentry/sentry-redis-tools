"""
The use case client: `get_client` and `RedisClient`.

`get_client(use_case)` returns a client for the cluster that the config
(`set_config`) routes the use case to:

- `StrictRedisClient` for a `single` cluster. It is backed by `FailoverRedis`.
- A `cluster` cluster is not supported yet.

Each command goes through one path, `RedisClient.execute_command`:

1. Look up the command in the command table (`commands.lookup_command`). An
   admin or unknown command raises `UnsupportedCommandError`.
2. Send the command to the backing client.

The command methods (`get`, `hset`, ...) come from the redis-py classes by
inheritance, and each one calls `self.execute_command`. The client does not
call the redis-py `__init__`, so it has no connection pool of its own. Other
attributes (`connection_pool`, ...) are read from the backing
client.

The backing client is built on the first command, not before, so start-up
opens no connection. Use cases on one cluster share one backing client.
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Mapping, NoReturn, Optional

from sentry_redis_tools import config as _config
from sentry_redis_tools.clients import StrictRedis
from sentry_redis_tools.commands import lookup_command
from sentry_redis_tools.config import RedisClusterConfig, SingleClusterConfig
from sentry_redis_tools.errors import (
    ConfigNotSetError,
    NoDefaultClusterError,
    UnknownUseCaseError,
    UnsupportedCommandError,
)
from sentry_redis_tools.failover_redis import FailoverRedis

__all__ = [
    "RedisClient",
    "StrictRedisClient",
    "get_client",
]

_DEFAULT_CLUSTER = "default"

# Base arguments of the backing clients. Values from `client_args` win.
_BASE_ARGS: Mapping[str, Any] = {"socket_timeout": 3.0}

_NOT_IMPLEMENTED = "{} is not supported by the use case client before INFRENG-1084"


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
_OWN_ATTRIBUTES: frozenset[str] = frozenset(["use_case", "cluster_name", "_backing"])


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

    def __init__(
        self,
        use_case: str,
        cluster_name: str,
        backing: _Backing,
    ) -> None:
        # The redis-py `__init__` is not called on purpose: it makes a
        # connection pool.
        self.use_case = use_case
        self.cluster_name = cluster_name
        self._backing = backing

    def __getattr__(self, name: str) -> Any:
        # Only names the class and the instance do not have come here, such
        # as `connection_pool`.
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
        Check the command and send it to the backing client.

        Raises `UnsupportedCommandError` for an admin or unknown command,
        before anything is sent.
        """
        lookup_command(args)
        return self._backing.get().execute_command(*args, **kwargs)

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


def _build_backing(cluster: SingleClusterConfig, decode_responses: bool) -> Any:
    """
    Build the backing client of a cluster. Base arguments are merged under
    `client_args`.
    """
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


_cache_lock = threading.Lock()
# The config state the caches were filled under. A new state drops them.
_cache_state: Optional[object] = None
_clients: dict[tuple[str, bool], RedisClient] = {}
_backings: dict[tuple[str, bool], _Backing] = {}


def _get_backing(
    cluster_name: str, cluster: SingleClusterConfig, decode_responses: bool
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
    if isinstance(cluster, RedisClusterConfig):
        raise NotImplementedError("the cluster kind is not supported yet")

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
        client = StrictRedisClient(name, cluster_name, backing)
        _clients[key] = client
        return client
