"""
Use-case based Redis client.

`get_client(use_case)` returns a client for the cluster that the config routes the use case to:

- `StrictRedisClient` for single node
- `RedisClusterClient` for a cluster

Each command through this client basically does the same thing:
1. Look up the command in the command table
2. Send the command to the backing client

`pipeline()` returns a `RedisClientPipeline`. Each queued command goes
through the same check as a single command, and `execute()` gives the whole
queue to `RedisClient._send_pipeline`. `register_script()` returns a
`RedisClientScript`, and `lock()` returns a redis-py lock that sends its
commands through the client.

With a metrics backend in `set_config`, each command sent records
`redis.client.command` and `redis.client.duration`, tagged by use case,
cluster, kind and command. Errors from the backing client record
`redis.client.error`. On the single kind, a command or transaction whose keys
are in more than one hash slot records `redis.client.crossslot`.
"""

from __future__ import annotations

import hashlib
import threading
import time
from typing import (
    Any,
    Callable,
    Iterable,
    Mapping,
    NamedTuple,
    NoReturn,
    Optional,
    Sequence,
    Union,
)

from redis.client import Pipeline, list_or_args
from redis.exceptions import NoScriptError
from redis.lock import Lock

from sentry_redis_tools import config as _config
from sentry_redis_tools.clients import RedisCluster, StrictRedis
from sentry_redis_tools.commands import (
    CommandInfo,
    key_positions,
    key_slot,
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
from sentry_redis_tools.metrics import Metrics
from sentry_redis_tools.retrying_cluster import RetryingRedisCluster

try:
    from redis.exceptions import RedisClusterException
except ImportError:
    from rediscluster.exceptions import RedisClusterException

__all__ = [
    "QueuedCommand",
    "RedisClient",
    "RedisClientPipeline",
    "RedisClientScript",
    "RedisClusterClient",
    "RedisClusterClientPipeline",
    "StrictRedisClient",
    "StrictRedisClientPipeline",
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

if _REDIS_PY_CLUSTER:
    from rediscluster.pipeline import ClusterPipeline
else:
    from redis.cluster import ClusterPipeline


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
    ["use_case", "cluster_name", "_backing", "_metrics"]
)

# The `command` tag of a pipeline `execute()` that is not a transaction. A
# transaction uses `MULTI`.
_PIPELINE_COMMAND = "PIPELINE"


class RedisClient:
    """
    A Redis client for one use case

    `pipeline` returns a `RedisClientPipeline`, `register_script` a
    `RedisClientScript` and `lock` a redis-py lock. `pubsub`, `monitor` and
    `client` raise `UnsupportedCommandError`.
    """

    use_case: str
    cluster_name: str
    # The pipeline class of the kind.
    _pipeline_class: type[RedisClientPipeline]
    # The `kind` metric tag: the config kind name.
    _kind: str

    def __init__(
        self,
        use_case: str,
        cluster_name: str,
        backing: _Backing,
        *,
        metrics: Optional[Metrics] = None,
    ) -> None:
        # redis-py `__init__` not called on purpose: it makes a connection
        # pool, and the 4.x `RedisCluster` connects
        self.use_case = use_case
        self.cluster_name = cluster_name
        self._backing = backing
        # None records nothing
        self._metrics = metrics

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
        entry, args = self._prepare(args)
        reply = self._send(entry, args, kwargs)
        return self._strip_reply(entry, reply)

    def _send(
        self, entry: CommandInfo, args: tuple[Any, ...], kwargs: Mapping[str, Any]
    ) -> Any:
        """
        Send one command to the backing client and record its metrics.
        """
        metrics = self._metrics
        if metrics is None:
            return self._backing.get().execute_command(*args, **kwargs)
        start = time.monotonic()
        try:
            reply = self._backing.get().execute_command(*args, **kwargs)
        except Exception as e:
            self._record_command(metrics, entry, args, time.monotonic() - start, e)
            raise
        self._record_command(metrics, entry, args, time.monotonic() - start, None)
        return reply

    # Metrics.

    def _record_command(
        self,
        metrics: Metrics,
        entry: CommandInfo,
        args: Sequence[Any],
        duration: float,
        error: Optional[Exception],
    ) -> None:
        """
        Record one command that was sent at once, not in a pipeline queue.
        `args` are the arguments as the caller gave them.
        """
        name = entry.name
        metrics.increment(
            "redis.client.command", tags=self._command_tags(name, pipeline=False)
        )
        if self._kind == "single":
            self._record_crossslot(metrics, name, [(entry, args)])
        if error is not None:
            self._record_error(metrics, name, error)
        metrics.timing("redis.client.duration", duration, tags=self._unit_tags(name))

    def _unit_tags(self, command: str) -> dict[str, str]:
        return {
            "use_case": self.use_case,
            "cluster": self.cluster_name,
            "kind": self._kind,
            "command": command,
        }

    def _command_tags(self, command: str, pipeline: bool) -> dict[str, str]:
        return {
            **self._unit_tags(command),
            "pipeline": "true" if pipeline else "false",
        }

    def _record_error(self, metrics: Metrics, command: str, error: Exception) -> None:
        metrics.increment(
            "redis.client.error",
            tags={
                "use_case": self.use_case,
                "cluster": self.cluster_name,
                "command": command,
                "error": type(error).__name__,
            },
        )

    def _record_crossslot(
        self,
        metrics: Metrics,
        command: str,
        calls: Iterable[tuple[CommandInfo, Sequence[Any]]],
    ) -> None:
        """
        Count one `redis.client.crossslot` when the keys of `calls` together
        are in more than one hash slot.
        """
        slots: set[int] = set()
        for entry, args in calls:
            positions = key_positions(entry, args)
            if not positions:
                continue
            words = normalize_args(args)
            slots.update(key_slot(words[i]) for i in positions)
        if len(slots) > 1:
            metrics.increment(
                "redis.client.crossslot",
                tags={
                    "use_case": self.use_case,
                    "cluster": self.cluster_name,
                    "command": command,
                },
            )

    def _prepare(self, args: Sequence[Any]) -> tuple[CommandInfo, tuple[Any, ...]]:
        """
        Check the command and return its table entry and the arguments to
        send. `PrefixedRedisClusterClient` adds its key prefix here.
        """
        return lookup_command(args), tuple(args)

    def _strip_reply(self, entry: CommandInfo, reply: Any) -> Any:
        """
        The reply as the caller sees it. `PrefixedRedisClusterClient`
        removes its key prefix here.
        """
        return reply

    # Pipelines, scripts and locks.

    def pipeline(
        self, transaction: Optional[bool] = True, shard_hint: Any = None
    ) -> RedisClientPipeline:
        """
        A pipeline that queues commands until `execute()`. Each queued
        command goes through the same check and `key_prefix` as a single
        command. No connection opens before the first queued command.
        """
        return self._pipeline_class(self, transaction, shard_hint)

    def _send_pipeline(
        self,
        commands: Sequence[QueuedCommand],
        transaction: bool,
        send: Callable[[], list[Any]],
    ) -> list[Any]:
        """
        The hook that `RedisClientPipeline.execute` calls with the whole
        queue. Checks and metrics that need every command of one `execute()`
        (INFRENG-899, INFRENG-900) go here.

        `commands` holds the queued commands in order. `transaction` is True
        when the queue runs in `MULTI` / `EXEC`. `send` sends the queue to the
        server and returns the replies, one per command, before the key
        prefix is removed.

        The default records the metrics of the queue and of `send`, and
        returns the replies of `send` unchanged.
        """
        metrics = self._metrics
        if metrics is None:
            return send()
        unit = "MULTI" if transaction else _PIPELINE_COMMAND
        for command in commands:
            metrics.increment(
                "redis.client.command",
                tags=self._command_tags(command.info.name, pipeline=True),
            )
        if self._kind == "single":
            if transaction:
                # All keys of a transaction must be in one slot on a cluster.
                self._record_crossslot(
                    metrics, unit, [(c.info, c.args) for c in commands]
                )
            else:
                # Each command of a pipeline goes to the node of its own keys.
                for command in commands:
                    self._record_crossslot(
                        metrics, command.info.name, [(command.info, command.args)]
                    )
        start = time.monotonic()
        try:
            replies = send()
        except Exception as e:
            self._record_error(metrics, unit, e)
            metrics.timing(
                "redis.client.duration",
                time.monotonic() - start,
                tags=self._unit_tags(unit),
            )
            raise
        duration = time.monotonic() - start
        # With `raise_on_error=False`, a failed command gives its exception
        # as its reply.
        for command, reply in zip(commands, replies):
            if isinstance(reply, Exception):
                self._record_error(metrics, command.info.name, reply)
        metrics.timing("redis.client.duration", duration, tags=self._unit_tags(unit))
        return replies

    def register_script(self, script: Union[str, bytes]) -> RedisClientScript:
        """
        A Lua script that runs through this client. No connection opens
        before the first call.
        """
        return RedisClientScript(self, script)

    def lock(
        self,
        name: Any,
        timeout: Optional[float] = None,
        sleep: float = 0.1,
        *,
        lock_class: Optional[type[Any]] = None,
        **kwargs: Any,
    ) -> Any:
        """
        A redis-py lock on the key `name`. The lock sends its commands and
        scripts through this client, so they get the command check and the
        `key_prefix`. Other keyword arguments (`blocking_timeout`,
        `thread_local`, and `blocking` on redis-py 4.x) go to the lock class.
        """
        if lock_class is None:
            lock_class = _ClientLock
        return lock_class(self, name, timeout=timeout, sleep=sleep, **kwargs)

    def pubsub(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise UnsupportedCommandError("pubsub is not supported")

    def monitor(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise UnsupportedCommandError("monitor is not supported")

    def client(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise UnsupportedCommandError("client is not supported")


class QueuedCommand(NamedTuple):
    """
    One command in the queue of a `RedisClientPipeline`.

    `info` is its command table entry, `args` the arguments as the caller
    gave them, and `sent_args` the arguments sent to the server, with the
    `key_prefix`.
    """

    info: CommandInfo
    args: tuple[Any, ...]
    sent_args: tuple[Any, ...]


# Attributes that `RedisClientPipeline.__init__` sets. Other attributes are
# read from and written to the backing pipeline.
_PIPELINE_OWN_ATTRIBUTES: frozenset[str] = frozenset(
    ["_client", "_transaction", "_shard_hint", "_pipe", "_queue"]
)


class RedisClientPipeline:
    """
    A pipeline of a `RedisClient`. Get it from `RedisClient.pipeline`.

    Each command goes through `execute_command`: the command check and the
    `key_prefix` of the client, then the queue of the backing pipeline (the
    pipeline of the backing client). An admin or unknown command raises
    `UnsupportedCommandError` when it is queued, and the commands queued
    before it stay in the queue.

    `execute()` gives the whole queue to `RedisClient._send_pipeline`, then
    removes the `key_prefix` from the replies.

    The command methods come from the redis-py pipeline class of the kind.
    The redis-py `__init__` is not called. The backing pipeline is made on
    first need, and other attributes (`command_stack`, `watching`,
    `scripts`, ...) are read from and written to it.
    """

    _client: RedisClient
    _transaction: Optional[bool]
    _shard_hint: Any
    _pipe: Any
    _queue: list[QueuedCommand]

    def __init__(
        self, client: RedisClient, transaction: Optional[bool], shard_hint: Any
    ) -> None:
        object.__setattr__(self, "_client", client)
        object.__setattr__(self, "_transaction", transaction)
        object.__setattr__(self, "_shard_hint", shard_hint)
        object.__setattr__(self, "_pipe", None)
        object.__setattr__(self, "_queue", [])

    def _get_pipe(self) -> Any:
        pipe = self._pipe
        if pipe is None:
            backing = self._client._backing.get()
            pipe = backing.pipeline(self._transaction, self._shard_hint)
            object.__setattr__(self, "_pipe", pipe)
        return pipe

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") or name in _PIPELINE_OWN_ATTRIBUTES:
            raise AttributeError(name)
        return getattr(self._get_pipe(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        # The inherited redis-py methods (for example `multi`) set pipeline
        # state on `self`. It must land on the backing pipeline, which runs
        # the commands.
        if name in _PIPELINE_OWN_ATTRIBUTES:
            object.__setattr__(self, name, value)
        else:
            setattr(self._get_pipe(), name, value)

    def __repr__(self) -> str:
        client = self._client
        return (
            f"<{type(self).__name__} use_case={client.use_case!r} "
            f"cluster_name={client.cluster_name!r}>"
        )

    def __del__(self) -> None:
        # The backing pipeline resets itself when it is collected.
        pass

    def __enter__(self) -> RedisClientPipeline:
        return self

    def __exit__(self, *args: Any) -> None:
        self.reset()

    def __len__(self) -> int:
        return len(self._queue)

    def __bool__(self) -> bool:
        return True

    def execute_command(self, *args: Any, **kwargs: Any) -> Any:
        """
        Check the command, add the key prefix, and queue the command on the
        backing pipeline. Returns the pipeline.

        On the single kind after `watch()` and before `multi()`, the backing
        pipeline sends the command at once: the reply is returned, without
        the key prefix.

        Raises `UnsupportedCommandError` for an admin or unknown command,
        before anything is queued or sent.

        A queued command records its metrics at `execute()`. A command sent
        at once records them here, as a single command.
        """
        client = self._client
        info, sent_args = client._prepare(args)
        pipe = self._get_pipe()
        metrics = client._metrics
        if metrics is None:
            result = pipe.execute_command(*sent_args, **kwargs)
        else:
            start = time.monotonic()
            try:
                result = pipe.execute_command(*sent_args, **kwargs)
            except Exception as e:
                client._record_command(metrics, info, args, time.monotonic() - start, e)
                raise
            if result is not pipe:
                client._record_command(
                    metrics, info, args, time.monotonic() - start, None
                )
        if result is pipe:
            self._queue.append(QueuedCommand(info, tuple(args), sent_args))
            return self
        return self._client._strip_reply(info, result)

    def execute(self, raise_on_error: bool = True) -> list[Any]:
        """
        Send the queue and return the replies, in queue order. With
        `raise_on_error=False`, a failed command gives its exception as its
        reply.
        """
        queue = self._queue
        object.__setattr__(self, "_queue", [])
        pipe = self._pipe
        if not queue and not getattr(pipe, "watching", False):
            # The backing pipeline sends nothing, so the hook does not run.
            return [] if pipe is None else list(pipe.execute(raise_on_error))
        transaction = bool(self._transaction) or bool(
            getattr(pipe, "explicit_transaction", False)
        )

        def send() -> list[Any]:
            if pipe is None:
                return []
            return list(pipe.execute(raise_on_error))

        replies = self._client._send_pipeline(tuple(queue), transaction, send)
        client = self._client
        return [
            (
                client._strip_reply(queue[index].info, reply)
                if index < len(queue) and not isinstance(reply, Exception)
                else reply
            )
            for index, reply in enumerate(replies)
        ]

    def reset(self) -> None:
        """
        Drop the queue and the `WATCH` state.
        """
        object.__setattr__(self, "_queue", [])
        if self._pipe is not None:
            self._pipe.reset()

    def close(self) -> None:
        """
        The same as `reset`. The connection pool is shared, so it stays open.
        """
        self.reset()

    # Helpers that would send commands outside of `execute_command`.

    def pipeline(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise UnsupportedCommandError("pipeline is not supported in a pipeline")

    def transaction(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise UnsupportedCommandError("transaction is not supported in a pipeline")

    def pubsub(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise UnsupportedCommandError("pubsub is not supported")

    def monitor(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise UnsupportedCommandError("monitor is not supported")

    def client(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise UnsupportedCommandError("client is not supported")


class StrictRedisClientPipeline(RedisClientPipeline, Pipeline):  # type: ignore
    """
    The pipeline of a `StrictRedisClient`. The command methods are the ones
    of `redis.client.Pipeline`, so `watch`, `multi`, `unwatch` and `discard`
    work as there, and redis-py `Script` objects can run in it.
    """


class RedisClusterClientPipeline(RedisClientPipeline, ClusterPipeline):  # type: ignore
    """
    The pipeline of a `RedisClusterClient`. The command methods are the ones
    of the cluster pipeline class (redis-py-cluster 2.x on redis-py 3.x,
    `redis.cluster.ClusterPipeline` on 4.x), so the commands that it blocks
    (`mget`, `mset`, `pfcount`, `evalsha`, `keys`, ...) stay blocked, and
    `delete` and `unlink` take one key.

    There are no transactions: `watch`, `multi` and `unwatch` raise
    `UnsupportedCommandError`.
    """

    def watch(self, *names: Any) -> NoReturn:
        raise UnsupportedCommandError("watch is not supported on a cluster")

    def multi(self) -> NoReturn:
        raise UnsupportedCommandError("multi is not supported on a cluster")

    def unwatch(self) -> NoReturn:
        raise UnsupportedCommandError("unwatch is not supported on a cluster")

    def touch(self, *names: Any) -> RedisClientPipeline:
        # redis-py 4.x splits `TOUCH` by slot with a pipeline of its own.
        result: RedisClientPipeline = self.execute_command("TOUCH", *names)
        return result

    def scan_iter(self, *args: Any, **kwargs: Any) -> NoReturn:
        # redis-py-cluster 2.x sends `SCAN` to the nodes at once.
        raise UnsupportedCommandError("scan_iter is not supported in a pipeline")


class RedisClientScript:
    """
    A Lua script that runs through a `RedisClient`. Get it from
    `RedisClient.register_script`.

    Call it as a redis-py `Script`: `script(keys=[...], args=[...])`. On a
    client it sends `EVALSHA`, and `EVAL` when the server does not have the
    script (`NOSCRIPT`). With `client=<RedisClientPipeline>` it queues `EVAL`,
    because a `NOSCRIPT` error shows only at `execute()`.

    The commands go through the client, so the keys get the command check
    and the `key_prefix`, and the prefix is removed from the reply.
    """

    def __init__(self, registered_client: RedisClient, script: Union[str, bytes]):
        self.registered_client = registered_client
        self.script = script
        body = script.encode("utf-8") if isinstance(script, str) else bytes(script)
        self.sha = hashlib.sha1(body).hexdigest()

    def __repr__(self) -> str:
        return f"<{type(self).__name__} sha={self.sha!r}>"

    def __call__(
        self,
        keys: Optional[Sequence[Any]] = None,
        args: Optional[Iterable[Any]] = None,
        client: Union[RedisClient, RedisClientPipeline, None] = None,
    ) -> Any:
        if client is None:
            client = self.registered_client
        keys = list(keys or ())
        values = [*keys, *(args or ())]
        if isinstance(client, RedisClientPipeline):
            return client.execute_command("EVAL", self.script, len(keys), *values)
        if not isinstance(client, RedisClient):
            raise TypeError(
                "client must be a RedisClient or a RedisClientPipeline, "
                f"not {type(client).__name__}"
            )
        try:
            return client.execute_command("EVALSHA", self.sha, len(keys), *values)
        except NoScriptError:
            # `EVAL` also caches the script on the server.
            return client.execute_command("EVAL", self.script, len(keys), *values)


class _ClientLock(Lock):  # type: ignore
    """
    The redis-py lock of `RedisClient.lock`.

    redis-py keeps the scripts of a lock class on the class. This subclass
    has its own, so its `RedisClientScript` objects do not replace the
    scripts that `redis.lock.Lock` uses for plain redis-py clients.
    """

    lua_release = None
    lua_extend = None
    lua_reacquire = None


class StrictRedisClient(RedisClient, StrictRedis):  # type: ignore
    """
    The use case client for a `single` cluster.
    """

    _pipeline_class = StrictRedisClientPipeline
    _kind = "single"


class RedisClusterClient(RedisClient, RedisCluster):  # type: ignore
    """
    The use case client for a `cluster` cluster.

    Multi-key methods behave as the cluster class of the installed redis-py:
    - redis-py 4.x: keys in different slots raise `RedisClusterException`
    - redis-py 3.x: redis-py-cluster 2.x runs most of them as single-key
      commands, so keys in different slots work without atomicity

    No transactions: `pipeline(transaction=True)`, `pipeline(shard_hint=...)`
    and `transaction()` raise `UnsupportedCommandError`
    """

    _pipeline_class = RedisClusterClientPipeline
    _kind = "cluster"

    # redis-py-cluster's `pfcount` calls `super(self.__class__, self)`, which
    # loops forever in a subclass. On 4.x this is the same method.
    pfcount = StrictRedis.pfcount

    def pipeline(
        self, transaction: Optional[bool] = None, shard_hint: Any = None
    ) -> RedisClientPipeline:
        if transaction:
            raise UnsupportedCommandError("transactions are not supported on a cluster")
        if shard_hint:
            raise UnsupportedCommandError("shard_hint is not supported on a cluster")
        return self._pipeline_class(self, transaction, None)

    def transaction(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise UnsupportedCommandError("transactions are not supported on a cluster")

    def execute_command(self, *args: Any, **kwargs: Any) -> Any:
        """
        Check the command and send it to the backing client
        """
        entry = lookup_command(args)
        positions = key_positions(entry, args)
        if len(positions) > 1:
            words = normalize_args(args)
            if len({self._slot(words[i]) for i in positions}) > 1:
                raise RedisClusterException(
                    f"{entry.name} - all keys must map to the same key slot"
                )
        return self._send(entry, tuple(args), kwargs)

    def _slot(self, key: Any) -> int:
        backing = self._backing.get()
        if _REDIS_PY_CLUSTER:
            return int(backing.connection_pool.nodes.keyslot(key))
        return int(backing.keyslot(key))

    def _group_by_slot(self, keys: Sequence[Any]) -> list[list[int]]:
        """
        The indexes of `keys`, grouped by slot.
        """
        groups: dict[int, list[int]] = {}
        for index, key in enumerate(keys):
            groups.setdefault(self._slot(key), []).append(index)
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
            if cluster.key_prefix is None:
                client = RedisClusterClient(
                    name, cluster_name, backing, metrics=state.metrics
                )
            else:
                # only tests set a key_prefix
                from sentry_redis_tools.prefixed_client import (
                    PrefixedRedisClusterClient,
                )

                client = PrefixedRedisClusterClient(
                    name,
                    cluster_name,
                    backing,
                    key_prefix=cluster.key_prefix,
                    metrics=state.metrics,
                )
        else:
            client = StrictRedisClient(
                name, cluster_name, backing, metrics=state.metrics
            )
        _clients[key] = client
        return client
