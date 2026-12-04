"""
Use-case based Redis clent.

`get_client(use_case)` returns a client for the cluster that the config routes the use case to:

- `StrictRedisClient` for a `single` cluster
- TODO: more backing clients to be added in subsequent PRs

Each command through this client basically does the same thing:
1. Look up the command in the command table
2. Send the command to the backing client
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Mapping, NoReturn, Optional, Sequence

from redis.exceptions import ConnectionError, ReadOnlyError, TimeoutError

from sentry_redis_tools import config as _config
from sentry_redis_tools.clients import StrictRedis
from sentry_redis_tools.commands import COMMANDS, command_name, lookup_command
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

# Base arguments of the backing clients. Values from `client_args` will override these.
_BASE_ARGS: Mapping[str, Any] = {"socket_timeout": 3.0}

# Commands that are not flagged `write` but are not safe to send twice:
# - PUBLISH: can deliver the message to subscribers again
_NO_RETRY: frozenset[str] = frozenset(["PUBLISH"])

_NOT_IMPLEMENTED = "{} is not supported yet: see INFRENG-1084"

# for errors raised before the command was sent
_NOT_SENT = "_sentry_redis_tools_not_sent"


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
_OWN_ATTRIBUTES: frozenset[str] = frozenset(["use_case", "cluster_name", "_backing"])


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
    ) -> None:
        # redis-py `__init__` not called on purpose: it makes a connection pool
        self.use_case = use_case
        self.cluster_name = cluster_name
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

    A command is always safe to retry when it was not sent.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        pool = self.connection_pool
        get_connection = pool.get_connection

        def get_connection_or_mark(*args: Any, **kwargs: Any) -> Any:
            try:
                return get_connection(*args, **kwargs)
            except (ConnectionError, TimeoutError) as e:
                setattr(e, _NOT_SENT, True)
                raise

        pool.get_connection = get_connection_or_mark

    def _should_retry(self, error: Exception, args: Sequence[Any]) -> bool:
        if isinstance(error, ReadOnlyError) or getattr(error, _NOT_SENT, False):
            return True
        name = command_name(args)
        if name in _NO_RETRY:
            return False
        entry = COMMANDS.get(name)
        if entry is None:
            return False
        return not (entry.write or entry.script or entry.blocking)


def _build_backing(cluster: SingleClusterConfig, decode_responses: bool) -> Any:
    """
    Build the backing client of a cluster. Base arguments are merged under
    `client_args`.
    """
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


_cache_lock = threading.Lock()
# The state of the config when the caches were filled - new state will drop them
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
