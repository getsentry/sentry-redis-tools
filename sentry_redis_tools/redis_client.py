"""
Use-case based Redis client.

`get_client(use_case)` returns a client for the cluster that the config routes the use case to:

- `StrictRedisClient` for single node
- `RedisClusterClient` for a cluster

Each command through this client basically does the same thing:
1. Look up the command in the command table
2. Send the command to the backing client

For pipelines, queued commands go through the same checks as single commands.

A write that can leave a key with no TTL breaks the TTL rule. Each use case is designated
a level of TTL enforcement:
- `enforce`: raise `MissingTTLError` before anything is sent
- `report`: send it and log once per use case and command in each process

Commands that remove a TTL raise under both policies. Scripts are not checked.
"""

from __future__ import annotations

import binascii
import functools
import hashlib
import logging
import queue
import threading
import time
from collections import Counter
from itertools import islice
from typing import (
    TYPE_CHECKING,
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
from redis.connection import Encoder
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import NoScriptError
from redis.exceptions import TimeoutError as RedisTimeoutError
from redis.lock import Lock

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
    DelegatorConfig,
    RedisClusterConfig,
    SingleClusterConfig,
    TtlPolicy,
)
from sentry_redis_tools.errors import (
    ConfigNotSetError,
    MissingTTLError,
    NoDefaultClusterError,
    UnknownUseCaseError,
    UnsupportedCommandError,
)
from sentry_redis_tools.failover_redis import FailoverRedis
from sentry_redis_tools.metrics import Metrics
from sentry_redis_tools.retrying_cluster import ClusterError, RetryingRedisCluster
from sentry_redis_tools.ttl import Violation, check_unit

try:
    from redis.exceptions import RedisClusterException
except ImportError:
    from rediscluster.exceptions import RedisClusterException

__all__ = [
    "ClusterDelegatorClient",
    "ClusterDelegatorClientPipeline",
    "DelegatorClient",
    "DelegatorClientPipeline",
    "QueuedCommand",
    "RedisClient",
    "RedisClientPipeline",
    "RedisClientScript",
    "RedisClusterClient",
    "RedisClusterClientPipeline",
    "StrictDelegatorClient",
    "StrictDelegatorClientPipeline",
    "StrictRedisClient",
    "StrictRedisClientPipeline",
    "get_client",
]

logger = logging.getLogger(__name__)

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
    ["use_case", "cluster_name", "_backing", "_metrics", "_ttl_policy", "_secondaries"]
)

# Tag for metrics associated with a pipeline
_PIPELINE_COMMAND = "PIPELINE"


# (use case, command) pairs already logged
_logged_ttl_violations: set[tuple[str, str]] = set()
_logged_ttl_violations_lock = threading.Lock()


def _log_ttl_violation_once(use_case: str, violation: Violation) -> None:
    """
    Log a TTL violation once per use case and command in each process, with the
    first key seen
    """
    with _logged_ttl_violations_lock:
        seen = (use_case, violation.command)
        if seen in _logged_ttl_violations:
            return
        _logged_ttl_violations.add(seen)
    logger.warning(
        "redis use case %r: %s can leave a key with no TTL (key %r)",
        use_case,
        violation.command,
        violation.key,
    )


class RedisClient:
    """
    A Redis client for one use case

    # TODO: with redis-py 4+ only (no redis-py-cluster), take the command methods
    # from the `redis.commands` mixins and remove the `__getattr__` forwarding.
    """

    use_case: str
    cluster_name: str
    _pipeline_class: type[RedisClientPipeline]
    _kind: str  # for metrics only

    def __init__(
        self,
        use_case: str,
        cluster_name: str,
        backing: _Backing,
        *,
        metrics: Optional[Metrics] = None,
        ttl_policy: TtlPolicy = TtlPolicy.ENFORCE,
    ) -> None:
        # redis-py `__init__` not called on purpose: it makes a connection
        # pool, and the 4.x `RedisCluster` connects
        self.use_case = use_case
        self.cluster_name = cluster_name
        self._backing = backing
        self._metrics = metrics  # None means nothing gets recorded
        self._ttl_policy = TtlPolicy(ttl_policy)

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
        Do nothing because backing client is shared, a single use case
        should not close it
        """

    def execute_command(self, *args: Any, **kwargs: Any) -> Any:
        """
        Check the command and send it to the backing client.
        """
        entry, args = self._prepare(args)
        self._check_ttl([(entry, args)])
        reply = self._send(entry, args, kwargs)
        return self._strip_reply(entry, reply)

    def _check_ttl(self, commands: Sequence[tuple[CommandInfo, Sequence[Any]]]) -> None:
        """
        Apply the TTL policy to one unit (either a single command, or whole pipeline)
        """
        check = check_unit(commands)
        violations = check.removed + check.missing
        metrics = self._metrics
        if metrics is not None:
            for violation in violations:
                metrics.increment(
                    "redis.client.ttl.violation",
                    tags={
                        "use_case": self.use_case,
                        "command": violation.command,
                        "policy": self._ttl_policy.value,
                    },
                )
        rejected = (
            violations if self._ttl_policy is TtlPolicy.ENFORCE else check.removed
        )
        if rejected:
            found = ", ".join(
                f"{violation.command} (key {violation.key!r})"
                for violation in dict.fromkeys(rejected)
            )
            raise MissingTTLError(
                f"use case {self.use_case!r}: {found} would leave a key with no TTL"
            )
        for violation in check.missing:
            _log_ttl_violation_once(self.use_case, violation)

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
            self._record_command(metrics, entry.name, time.monotonic() - start, e)
            raise
        self._record_command(metrics, entry.name, time.monotonic() - start, None)
        return reply

    def _record_command(
        self,
        metrics: Metrics,
        name: str,
        duration: float,
        error: Optional[Exception],
    ) -> None:
        """
        Record one command (not in a pipeline queue)
        """
        metrics.increment(
            "redis.client.command", tags=self._command_tags(name, pipeline=False)
        )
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

    def _prepare(self, args: Sequence[Any]) -> tuple[CommandInfo, tuple[Any, ...]]:
        """
        Check the command and return its table entry and the arguments to send
        """
        return lookup_command(args), tuple(args)

    def _strip_reply(self, entry: CommandInfo, reply: Any) -> Any:
        """
        The reply as the caller sees it
        """
        return reply

    def pipeline(
        self, transaction: Optional[bool] = True, shard_hint: Any = None
    ) -> RedisClientPipeline:
        """
        A pipeline that queues commands until executed
        """
        pipe = self._backing.get().pipeline(transaction, shard_hint)
        return self._pipeline_class._adopt(pipe, self, bool(transaction))

    def _send_pipeline(
        self,
        commands: Sequence[QueuedCommand],
        transaction: bool,
        send: Callable[[], list[Any]],
    ) -> list[Any]:
        """
        Hook called when a pipeline is executed
        """
        metrics = self._metrics
        if metrics is None:
            return send()
        unit = "MULTI" if transaction else _PIPELINE_COMMAND
        # one call per command name; helps with pipelines with tons of commands in them
        counts = Counter(command.entry.name for command in commands)
        for name, count in counts.items():
            metrics.increment(
                "redis.client.command",
                count,
                tags=self._command_tags(name, pipeline=True),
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
                self._record_error(metrics, command.entry.name, reply)
        metrics.timing("redis.client.duration", duration, tags=self._unit_tags(unit))
        return replies

    def register_script(self, script: Union[str, bytes]) -> RedisClientScript:
        """
        A Lua script that runs through this client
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
        A redis-py lock on the key `name`
        """
        lock_class = _client_lock_class(lock_class or Lock)  # type: ignore[arg-type]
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

    `entry` is its command table entry, `args` the arguments as the caller
    gave them, and `sent_args` the arguments sent to the server, with the
    `key_prefix`.
    """

    entry: CommandInfo
    args: tuple[Any, ...]
    sent_args: tuple[Any, ...]


class RedisClientPipeline:
    """
    A pipeline of a `RedisClient`. Get it from `RedisClient.pipeline`.

    Some jankiness here: the object is the pipeline that the backing client returns,
    with its class changed to a subclass of its own class. Need this because the individual
    commands save state on their "self", so they have to run on the object holding the queue
    and the connection. We can't use a separate wrapper because it doesn't hold that stuff,
    hence the class swap.

    # TODO: with redis-py 4+ only (no redis-py-cluster), make the pipelines real
    # subclasses built with their own constructor, and remove `_adopt`.

    The effect is that the redis-py state and command methods stay as they are,
    and only the methods below change.
    """

    # pipeline class returned by the backing client
    _backing_class: type[Any]

    _use_case_client: RedisClient
    _use_case_transaction: bool
    _use_case_queue: list[QueuedCommand]

    if TYPE_CHECKING:

        def __getattr__(self, name: str) -> Any: ...
        def __len__(self) -> int: ...
        def __enter__(self) -> RedisClientPipeline: ...
        def __exit__(self, *args: Any) -> None: ...

    @classmethod
    def _adopt(
        cls, pipe: Any, client: RedisClient, transaction: bool
    ) -> RedisClientPipeline:
        """
        Turn the backing client's pipeline into the pipeline of `client`.

        The redis-py constructors differ between versions, so we let the
        backing client build the pipeline and then change its class.
        """
        if type(pipe) is not cls._backing_class:
            raise TypeError(
                f"the backing client returned a {type(pipe).__name__}, "
                f"expected a {cls._backing_class.__name__}"
            )
        # Set the fields before the class changes
        pipe._use_case_client = client
        pipe._use_case_transaction = transaction
        pipe._use_case_queue = []
        pipe.__class__ = cls
        result: RedisClientPipeline = pipe
        return result

    def execute_command(self, *args: Any, **kwargs: Any) -> Any:
        """
        Check the command, add the key prefix, and queue the command.
        """
        client = self._use_case_client
        entry, sent_args = client._prepare(args)

        if getattr(self, "watching", False) and not getattr(
            self, "explicit_transaction", False
        ):
            client._check_ttl([(entry, sent_args)])
        metrics = client._metrics
        start = time.monotonic()
        try:
            result = super().execute_command(*sent_args, **kwargs)  # type: ignore[misc]
        except Exception as e:
            if metrics is not None:
                client._record_command(metrics, entry.name, time.monotonic() - start, e)
            raise
        if result is self:
            self._use_case_queue.append(QueuedCommand(entry, tuple(args), sent_args))
            return self
        if metrics is not None:
            client._record_command(metrics, entry.name, time.monotonic() - start, None)
        return client._strip_reply(entry, result)

    def _send_queue(self, raise_on_error: bool) -> list[Any]:
        return list(super().execute(raise_on_error))  # type: ignore[misc]

    def execute(self, raise_on_error: bool = True) -> list[Any]:
        """
        Send the queue and return the replies, in queue order. With
        `raise_on_error=False`, a failed command gives its exception as its
        reply.
        """
        queue = self._use_case_queue
        if not queue and not getattr(self, "watching", False):
            # don't send metrics for empty pipelines
            return self._send_queue(raise_on_error)
        transaction = self._use_case_transaction or bool(
            getattr(self, "explicit_transaction", False)
        )

        client = self._use_case_client
        client._check_ttl([(command.entry, command.args) for command in queue])
        replies = client._send_pipeline(
            tuple(queue), transaction, lambda: self._send_queue(raise_on_error)
        )
        return [
            (
                reply
                if isinstance(reply, Exception)
                else client._strip_reply(command.entry, reply)
            )
            for command, reply in zip(queue, replies, strict=True)
        ]

    def reset(self) -> None:
        """
        Drop the queue and the `WATCH` state
        """
        self._use_case_queue = []
        super().reset()  # type: ignore[misc]

    def close(self) -> None:
        """
        The same as `reset`. The connection pool is shared, so it stays open
        """
        self.reset()

    # Helpers that would send commands outside of `execute_command`.

    def pipeline(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise UnsupportedCommandError("pipeline is not supported in a pipeline")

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

    _backing_class = Pipeline


class RedisClusterClientPipeline(RedisClientPipeline, ClusterPipeline):  # type: ignore
    """
    The pipeline of a `RedisClusterClient`. The command methods are the ones
    of the cluster pipeline class (redis-py-cluster 2.x on redis-py 3.x,
    `redis.cluster.ClusterPipeline` on 4.x), so the commands that it blocks
    (`mget`, `mset`, `pfcount`, `evalsha`, `keys`, ...) stay blocked, and
    `delete` and `unlink` take one key.

    There are no transactions: `watch`, `multi`, `unwatch` and `transaction`
    raise `UnsupportedCommandError`.
    """

    _backing_class = ClusterPipeline

    def watch(self, *names: Any) -> NoReturn:
        raise UnsupportedCommandError("watch is not supported on a cluster")

    def multi(self) -> NoReturn:
        raise UnsupportedCommandError("multi is not supported on a cluster")

    def unwatch(self) -> NoReturn:
        raise UnsupportedCommandError("unwatch is not supported on a cluster")

    def transaction(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise UnsupportedCommandError("transaction is not supported in a pipeline")

    def touch(self, *names: Any) -> RedisClientPipeline:
        # redis-py 4.x splits `TOUCH` by slot with a pipeline of its own.
        result: RedisClientPipeline = self.execute_command("TOUCH", *names)
        return result

    def scan_iter(self, *args: Any, **kwargs: Any) -> NoReturn:
        # redis-py-cluster 2.x sends `SCAN` to the nodes at once.
        raise UnsupportedCommandError("scan_iter is not supported in a pipeline")


class DelegatorClientPipeline(RedisClientPipeline):
    """
    The pipeline of a `DelegatorClient`
    """

    _use_case_client: DelegatorClient

    def execute(self, raise_on_error: bool = True) -> list[Any]:
        """
        Send the queued commands to the primary and return its replies. The
        commands that succeeded are copied to the secondaries, even when another
        one failed.
        """
        queue = self._use_case_queue  # `reset` replaces the list, so this keeps it
        replies = super().execute(False)
        if raise_on_error:
            for number, (command, reply) in enumerate(zip(queue, replies), 1):
                if isinstance(reply, Exception):
                    self.annotate_exception(reply, number, command.sent_args)
                    raise reply
        return replies


class StrictDelegatorClientPipeline(DelegatorClientPipeline, StrictRedisClientPipeline):
    """
    The pipeline of a `StrictDelegatorClient`
    """

    def execute_command(self, *args: Any, **kwargs: Any) -> Any:
        try:
            result = super().execute_command(*args, **kwargs)
        except _UNCONFIRMED:
            self._use_case_client._mirror(
                [(lookup_command(args), tuple(args))], dropped="unconfirmed"
            )
            raise
        if result is not self:
            # Sent at once after WATCH, on the connection redis-py keeps for it.
            self._use_case_client._mirror([(lookup_command(args), tuple(args))])
        return result


class ClusterDelegatorClientPipeline(
    DelegatorClientPipeline, RedisClusterClientPipeline
):
    """
    The pipeline of a `ClusterDelegatorClient`
    """


class RedisClientScript:
    """
    A Lua script that runs through a `RedisClient`
    """

    def __init__(self, registered_client: RedisClient, script: Union[str, bytes]):
        self.registered_client = registered_client
        self.script = script
        body = script.encode("utf-8") if isinstance(script, str) else script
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


@functools.cache
def _client_lock_class(lock_class: type[Any]) -> type[Any]:
    """
    A subclass of `lock_class` with its own Lua scripts.

    redis-py saves the scripts of a lock on its class the first time
    a lock is made, so a `RedisClientScript` saved on a class that
    plain redis-py clients also use breaks their locks.
    """
    return type(
        f"_Client{lock_class.__name__}",
        (lock_class,),
        {"lua_release": None, "lua_extend": None, "lua_reacquire": None},
    )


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
        return super().pipeline(None, None)

    def transaction(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise UnsupportedCommandError("transactions are not supported on a cluster")

    def _prepare(self, args: Sequence[Any]) -> tuple[CommandInfo, tuple[Any, ...]]:
        entry = lookup_command(args)
        self._check_slots(entry, args)
        return entry, tuple(args)

    def _check_slots(self, entry: CommandInfo, args: Sequence[Any]) -> None:
        """
        Raise if the keys of the command are in different slots
        """
        positions = key_positions(entry, args)
        if len(positions) > 1:
            words = normalize_args(args)
            if len({self._slot(words[i]) for i in positions}) > 1:
                raise RedisClusterException(
                    f"{entry.name} - all keys must map to the same key slot"
                )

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


# Mirrored besides the writes
_MIRRORED_SCRIPTS = frozenset(["EVAL", "EVALSHA"])
# Errors after which the primary may or may not have run the command: its writes
# are counted as dropped, since the secondary may now differ.
_UNCONFIRMED = (RedisConnectionError, RedisTimeoutError)
# Units each secondary's queue holds
_QUEUE_SIZE = 10_000
# Commands the worker sends in one pipeline, unless one unit is larger
_BATCH_SIZE = 100


def _unconfirmed(reply: object) -> bool:
    # redis-py-cluster gives up on a command that keeps timing out with a plain
    # ClusterError. Not its subclass ClusterDownError: there the command did not run.
    return isinstance(reply, _UNCONFIRMED) or type(reply) is ClusterError


class _Unit(NamedTuple):
    """
    The mirrored writes of one call, queued and dropped together
    """

    use_case: str
    commands: list[tuple[Any, ...]]
    enqueued_at: float


# Encodes keys as redis-py sends them, so that their slot is the one Redis computes.
# ponytail: assumes the default utf-8; a member with another `encoding` in its
# `client_args` would need its own client's encoder.
_KEY_ENCODER = Encoder("utf-8", "strict", False)


def _key_slot(key: Any) -> int:
    """
    The Redis Cluster hash slot of `key`
    """
    data = bytes(_KEY_ENCODER.encode(key))
    start = data.find(b"{")
    if start != -1:
        end = data.find(b"}", start + 1)
        if end > start + 1:
            data = data[start + 1 : end]
    return binascii.crc_hqx(data, 0) % 16384


def _key_slots(entry: CommandInfo, args: Sequence[Any]) -> list[int]:
    words = normalize_args(args)
    return [_key_slot(words[i]) for i in key_positions(entry, args)]


def _selected(slot: int, exposure: float) -> bool:
    # Fibonacci hashing (10127 ≈ 16384/φ, odd) spreads the mirrored slots over every
    # node of the secondary, so a low exposure does not make one node hot.
    return (slot * 10127) % 16384 < exposure * 16384


class _Worker:
    """
    Sends the units queued for one secondary, in queue order
    """

    def __init__(
        self, name: str, backing: _Backing, is_cluster: bool, metrics: Optional[Metrics]
    ) -> None:
        self.name = name
        self.is_cluster = is_cluster
        self.queue: queue.Queue[_Unit] = queue.Queue(_QUEUE_SIZE)
        self._backing = backing
        self._metrics = metrics
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    def put(self, unit: _Unit) -> bool:
        """
        Queue `unit`, or return False when the queue is full
        """
        if self._thread is None:
            with self._lock:
                if self._thread is None:
                    self._thread = threading.Thread(
                        target=self._run, name=f"delegator-{self.name}", daemon=True
                    )
                    self._thread.start()
        try:
            self.queue.put_nowait(unit)
        except queue.Full:
            return False
        return True

    def _run(self) -> None:
        while True:
            units = [self.queue.get()]
            size = len(units[0].commands)
            while size < _BATCH_SIZE:
                try:
                    unit = self.queue.get_nowait()
                except queue.Empty:
                    break
                units.append(unit)
                size += len(unit.commands)
            try:
                self._send(units)
            except Exception:
                logger.exception("redis delegator: secondary %r", self.name)
            finally:
                for _ in units:
                    self.queue.task_done()

    def _send(self, units: list[_Unit]) -> None:
        try:
            pipe = self._backing.get().pipeline(transaction=False)
            for unit in units:
                for args in unit.commands:
                    pipe.execute_command(*args)
            replies = iter(pipe.execute(raise_on_error=False))
        except Exception as e:
            for unit in units:
                self.count(
                    unit.use_case,
                    "dropped",
                    len(unit.commands),
                    "error",
                    type(e).__name__,
                )
        else:
            for unit in units:
                errors = Counter(
                    type(reply).__name__
                    for reply in islice(replies, len(unit.commands))
                    if isinstance(reply, Exception)
                )
                failed = sum(errors.values())
                self.count(unit.use_case, "written", len(unit.commands) - failed)
                for error, number in errors.items():
                    self.count(unit.use_case, "dropped", number, "error", error)
            if self._metrics is not None:
                self._metrics.timing(
                    "redis.delegator.secondary.lag",
                    time.monotonic() - units[0].enqueued_at,
                    tags={"secondary": self.name},
                )
        # Also when the batch failed: a slow secondary is when the queue grows
        if self._metrics is not None:
            self._metrics.gauge(
                "redis.delegator.secondary.queue_depth",
                self.queue.qsize(),
                tags={"secondary": self.name},
            )

    def count(
        self,
        use_case: str,
        name: str,
        value: int,
        reason: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        """
        Count writes for this secondary, including those that were never queued
        """
        if not value or self._metrics is None:
            return
        tags = {"use_case": use_case, "secondary": self.name}
        if reason is not None:
            tags["reason"] = reason
        if error is not None:
            tags["error"] = error
        self._metrics.increment(f"redis.delegator.secondary.{name}", value, tags=tags)


class _Secondary(NamedTuple):
    worker: _Worker
    exposure: float


class DelegatorClient(RedisClient):
    """
    The use case client for a `delegator` cluster. Every command goes to the
    primary; writes that succeed there are mirrored to each secondary that
    selects them, by a background worker.

    Behaves as the client of the primary's kind, so the concrete classes are
    `StrictDelegatorClient` and `ClusterDelegatorClient`.
    """

    _kind = "delegator"
    _secondaries: tuple[_Secondary, ...]

    def __init__(
        self, *args: Any, secondaries: Sequence[_Secondary], **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self._secondaries = tuple(secondaries)

    def _prepare(self, args: Sequence[Any]) -> tuple[CommandInfo, tuple[Any, ...]]:
        entry, sent_args = super()._prepare(args)
        if entry.blocking:
            raise UnsupportedCommandError(
                f"{entry.name} is not supported on a delegator"
            )
        return entry, sent_args

    def _send(
        self, entry: CommandInfo, args: tuple[Any, ...], kwargs: Mapping[str, Any]
    ) -> Any:
        try:
            reply = super()._send(entry, args, kwargs)
        except Exception as e:
            if _unconfirmed(e):
                self._mirror([(entry, args)], dropped="unconfirmed")
            raise
        self._mirror([(entry, args)])
        return reply

    def _send_pipeline(
        self,
        commands: Sequence[QueuedCommand],
        transaction: bool,
        send: Callable[[], list[Any]],
    ) -> list[Any]:
        try:
            replies = super()._send_pipeline(commands, transaction, send)
        except Exception as e:
            if _unconfirmed(e):
                self._mirror(
                    [(command.entry, command.sent_args) for command in commands],
                    dropped="unconfirmed",
                )
            raise
        self._mirror(
            [
                (command.entry, command.sent_args)
                for command, reply in zip(commands, replies)
                if not isinstance(reply, Exception)
            ]
        )
        # A cluster pipeline gives these errors as replies instead of raising them
        self._mirror(
            [
                (command.entry, command.sent_args)
                for command, reply in zip(commands, replies)
                if _unconfirmed(reply)
            ],
            dropped="unconfirmed",
        )
        return replies

    def _mirror(
        self,
        commands: Sequence[tuple[CommandInfo, tuple[Any, ...]]],
        dropped: Optional[str] = None,
    ) -> None:
        """
        Queue the writes of one unit for each secondary whose exposure selects them,
        or with `dropped`, count them as dropped for that reason
        """
        writes = [
            (args, _key_slots(entry, args))
            for entry, args in commands
            if entry.write or entry.name in _MIRRORED_SCRIPTS
        ]
        if not writes:
            return
        for worker, exposure in self._secondaries:
            # Keyless writes count as slot 0.
            selected = [
                (args, slots)
                for args, slots in writes
                if _selected(slots[0] if slots else 0, exposure)
            ]
            worker.count(self.use_case, "skipped", len(writes) - len(selected))
            if not selected:
                continue
            if worker.is_cluster and any(len(set(slots)) != 1 for _, slots in selected):
                # A cluster rejects these, and on some redis-py versions fails
                # the whole batch.
                worker.count(self.use_case, "dropped", len(selected), "crossslot")
                continue
            if dropped is not None:
                worker.count(self.use_case, "dropped", len(selected), dropped)
                continue
            unit = _Unit(
                self.use_case, [args for args, _ in selected], time.monotonic()
            )
            if worker.put(unit):
                worker.count(self.use_case, "enqueued", len(selected))
            else:
                worker.count(self.use_case, "dropped", len(selected), "queue_full")


class StrictDelegatorClient(DelegatorClient, StrictRedisClient):
    """
    The delegator client when the primary is a `single` cluster
    """

    _pipeline_class = StrictDelegatorClientPipeline


class ClusterDelegatorClient(DelegatorClient, RedisClusterClient):
    """
    The delegator client when the primary is a `cluster` cluster
    """

    _pipeline_class = ClusterDelegatorClientPipeline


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
# One worker for each secondary cluster
_workers: dict[str, _Worker] = {}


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

    with _cache_lock:
        if _cache_state is not state:
            _clients.clear()
            _backings.clear()
            _workers.clear()
            _cache_state = state

        key = (name, decode_responses)
        client = _clients.get(key)
        if client is not None:
            return client
        client = _build_client(state, name, cluster_name, decode_responses)
        _clients[key] = client

    # Outside the lock, so that a slow metrics backend does not block other callers
    cluster = state.config.clusters[cluster_name]
    if state.metrics is not None and isinstance(cluster, DelegatorConfig):
        _record_exposures(state.metrics, name, cluster)
    return client


def _build_client(
    state: _config._State, use_case: str, cluster_name: str, decode_responses: bool
) -> RedisClient:
    """
    Build the client of a use case. Call with `_cache_lock` held.
    """
    cluster = state.config.clusters[cluster_name]
    options: dict[str, Any] = {
        "metrics": state.metrics,
        "ttl_policy": state.ttl_policy_overrides.get(use_case, state.ttl_policy),
    }
    if isinstance(cluster, DelegatorConfig):
        [primary] = [member for member in cluster.clusters if member.primary]
        primary_config = _member(state, primary.name)
        client_class: type[DelegatorClient] = (
            ClusterDelegatorClient
            if isinstance(primary_config, RedisClusterConfig)
            else StrictDelegatorClient
        )
        return client_class(
            use_case,
            cluster_name,
            _get_backing(primary.name, primary_config, decode_responses),
            secondaries=_build_secondaries(state, cluster),
            **options,
        )

    args = (
        use_case,
        cluster_name,
        _get_backing(cluster_name, cluster, decode_responses),
    )
    if isinstance(cluster, RedisClusterConfig):
        if cluster.key_prefix is None:
            return RedisClusterClient(*args, **options)
        # only tests set a key_prefix
        from sentry_redis_tools.prefixed_client import PrefixedRedisClusterClient

        return PrefixedRedisClusterClient(
            *args, key_prefix=cluster.key_prefix, **options
        )
    return StrictRedisClient(*args, **options)


def _member(state: _config._State, name: str) -> ClusterConfig:
    cluster = state.config.clusters[name]
    # `set_config` refuses a delegator as a member of another
    assert not isinstance(cluster, DelegatorConfig)
    return cluster


def _build_secondaries(
    state: _config._State, delegator: DelegatorConfig
) -> list[_Secondary]:
    """
    Build the secondaries of a delegator. Call with `_cache_lock` held.
    """
    secondaries = []
    for member in delegator.clusters:
        if member.primary:
            continue
        # `set_config` requires an exposure on each secondary
        assert member.exposure is not None
        worker = _workers.get(member.name)
        if worker is None:
            config = _member(state, member.name)
            worker = _Worker(
                member.name,
                # Replies are only counted, so bytes save the decoding
                _get_backing(member.name, config, False),
                isinstance(config, RedisClusterConfig),
                state.metrics,
            )
            _workers[member.name] = worker
        secondaries.append(_Secondary(worker, member.exposure))
    return secondaries


def _record_exposures(
    metrics: Metrics, use_case: str, delegator: DelegatorConfig
) -> None:
    [primary] = [member for member in delegator.clusters if member.primary]
    for member in delegator.clusters:
        if member.exposure is not None:
            metrics.gauge(
                "redis.delegator.config",
                member.exposure,
                tags={
                    "use_case": use_case,
                    "primary": primary.name,
                    "secondary": member.name,
                },
            )
