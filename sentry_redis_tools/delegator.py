"""
The client for a cluster of kind `delegator`.

Every command goes to the primary. The writes that succeed there are mirrored to
each secondary whose exposure selects them, by one background worker for each use
case and secondary.
"""

from __future__ import annotations

import atexit
import binascii
import contextlib
import contextvars
import logging
import os
import queue
import threading
import time
import weakref
from collections import Counter
from typing import Any, Callable, Mapping, NamedTuple, Optional, Sequence

from redis.connection import Encoder
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from sentry_redis_tools.commands import (
    CommandInfo,
    key_positions,
    lookup_command,
    normalize_args,
)
from sentry_redis_tools.errors import UnsupportedCommandError
from sentry_redis_tools.metrics import Metrics
from sentry_redis_tools.redis_client import (
    QueuedCommand,
    RedisClient,
    RedisClientPipeline,
    RedisClusterClient,
    RedisClusterClientPipeline,
    StrictRedisClient,
    StrictRedisClientPipeline,
    _Backing,
    _remember_script,
    _script_bodies,
)
from sentry_redis_tools.retrying_cluster import ClusterError

__all__ = [
    "ClusterDelegatorClient",
    "ClusterDelegatorClientPipeline",
    "DelegatorClient",
    "DelegatorClientPipeline",
    "StrictDelegatorClient",
    "StrictDelegatorClientPipeline",
]

logger = logging.getLogger(__name__)

_MIRRORED_SCRIPTS = frozenset(["EVAL", "EVALSHA"])
# Commands that carry a script body, and its index in `normalize_args(args)`
_SCRIPT_BODY_INDEX = {"EVAL": 1, "SCRIPT LOAD": 2}
# Units each worker's queue holds
_QUEUE_SIZE = 10_000
# Commands the worker sends in one pipeline, unless one unit is larger
_BATCH_SIZE = 100
# A worker's thread stops after this long with nothing to send. This also ends the
# threads of workers that a config change replaced.
_IDLE_SECONDS = 5.0
# How long the process waits at exit for all workers together
_EXIT_SECONDS = 2.0


class _Unit(NamedTuple):
    """
    The mirrored writes of one call, queued and dropped together
    """

    commands: list[tuple[Any, ...]]
    enqueued_at: float


class _Worker:
    """
    Sends the units that one use case queued for one secondary, in queue order. The
    thread starts when a unit is queued and stops after `_IDLE_SECONDS` without one.
    """

    def __init__(
        self,
        use_case: str,
        secondary: str,
        backing: _Backing,
        is_cluster: bool,
        metrics: Optional[Metrics],
    ) -> None:
        self.use_case = use_case
        self.secondary = secondary
        self.is_cluster = is_cluster
        self._backing = backing
        self._metrics = metrics
        self._reset()
        _all_workers.add(self)

    def _reset(self) -> None:
        self.queue: queue.Queue[_Unit] = queue.Queue(_QUEUE_SIZE)
        self._sending: list[_Unit] = []
        self._thread: Optional[threading.Thread] = None
        self._closed = False
        # Held to queue a unit and to stop the thread, so that no unit is queued just
        # as the thread stops
        self._lock = threading.Lock()

    def put(self, unit: _Unit) -> Optional[str]:
        """
        Queue `unit`, or return the reason why it is dropped
        """
        global _exit_hook_set
        with self._lock:
            if self._closed:
                return "shutdown"
            try:
                self.queue.put_nowait(unit)
            except queue.Full:
                return "queue_full"
            if self._thread is None:
                thread = threading.Thread(
                    target=self._run,
                    name=f"delegator-{self.use_case}-{self.secondary}",
                    daemon=True,
                )
                # In an empty context, so that the Sentry SDK does not record every
                # mirrored write in the trace of the call that got here first
                contextvars.Context().run(thread.start)
                self._thread = thread
                if not _exit_hook_set:
                    _exit_hook_set = True
                    # Not at import: a multiprocessing child clears the hooks it
                    # inherits. A plain os.fork child keeps them, so remove the
                    # inherited one first.
                    atexit.unregister(_close_workers)
                    atexit.register(_close_workers)
        return None

    def drain(self, timeout: float) -> bool:
        """
        Wait until every queued unit is sent, or return False after `timeout` seconds
        """
        with self.queue.all_tasks_done:
            return self.queue.all_tasks_done.wait_for(
                lambda: not self.queue.unfinished_tasks, timeout
            )

    def close(self, timeout: float) -> None:
        """
        Refuse new units, and count those not sent within `timeout` seconds as dropped
        """
        with self._lock:
            self._closed = True
        if self.drain(timeout):
            return
        units = list(self._sending)
        with contextlib.suppress(queue.Empty):
            while True:
                units.append(self.queue.get_nowait())
        self.count("dropped", sum(len(unit.commands) for unit in units), "shutdown")

    def reset_after_fork(self) -> None:
        """
        Start again in a forked child. The parent still sends what it has queued.
        """
        self._reset()
        # The parent's thread may have been using or building the client
        self._backing.reset()

    def _run(self) -> None:
        while True:
            try:
                units = [self.queue.get(timeout=_IDLE_SECONDS)]
            except queue.Empty:
                with self._lock:
                    if self.queue.empty():
                        self._thread = None
                        return
                continue
            self._sending = units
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
                logger.exception(
                    "redis delegator: worker failed for use case %r, secondary %r",
                    self.use_case,
                    self.secondary,
                )
            finally:
                self._sending = []
                for _ in units:
                    self.queue.task_done()

    def _send(self, units: list[_Unit]) -> None:
        commands = [args for unit in units for args in unit.commands]
        try:
            pipe = self._backing.get().pipeline(transaction=False)
            for args in commands:
                pipe.execute_command(*args)
            replies = pipe.execute(raise_on_error=False)
        except Exception as e:
            self.count("dropped", len(commands), "error", type(e).__name__)
        else:
            errors = Counter(
                type(reply).__name__
                for reply in replies
                if isinstance(reply, Exception)
            )
            self.count("written", len(commands) - sum(errors.values()))
            for error, number in errors.items():
                self.count("dropped", number, "error", error)
            if self._metrics is not None:
                self._metrics.timing(
                    "redis.delegator.secondary.lag",
                    time.monotonic() - units[0].enqueued_at,
                    tags={"use_case": self.use_case, "secondary": self.secondary},
                )
        # Also when the batch failed: a slow secondary is when the queue grows
        if self._metrics is not None:
            self._metrics.gauge(
                "redis.delegator.secondary.queue_depth",
                self.queue.qsize(),
                tags={"use_case": self.use_case, "secondary": self.secondary},
            )

    def count(
        self,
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
        tags = {"use_case": self.use_case, "secondary": self.secondary}
        if reason is not None:
            tags["reason"] = reason
        if error is not None:
            tags["error"] = error
        self._metrics.increment(f"redis.delegator.secondary.{name}", value, tags=tags)


# Every worker in the process, also those that a config change replaced
_all_workers: weakref.WeakSet[_Worker] = weakref.WeakSet()
_exit_hook_set = False


def _close_workers() -> None:
    deadline = time.monotonic() + _EXIT_SECONDS
    for worker in list(_all_workers):
        try:
            worker.close(deadline - time.monotonic())
        except Exception:
            logger.exception(
                "redis delegator: closing failed for use case %r, secondary %r",
                worker.use_case,
                worker.secondary,
            )


def _reset_after_fork() -> None:
    global _exit_hook_set
    _exit_hook_set = False
    for worker in list(_all_workers):
        worker.reset_after_fork()


os.register_at_fork(after_in_child=_reset_after_fork)


class _Secondary(NamedTuple):
    worker: _Worker
    exposure: float


def _unconfirmed(error: object) -> bool:
    """
    Whether the primary may or may not have run the command that got `error`. Its
    writes are counted as dropped, since the secondary may now differ.
    """
    # redis-py-cluster gives up on a command that keeps timing out with a plain
    # ClusterError. Not its subclass ClusterDownError: there the command did not run.
    return (
        isinstance(error, (RedisConnectionError, RedisTimeoutError))
        or type(error) is ClusterError
    )


# Encodes keys as redis-py sends them, so that their slot is the one Redis computes.
# Assumes the default utf-8; a member with another `encoding` in its `client_args`
# would need its own client's encoder.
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


# (use case, sha) pairs already logged
_logged_unknown_scripts: set[tuple[str, str]] = set()


def _secondary_args(
    use_case: str, entry: CommandInfo, args: tuple[Any, ...]
) -> Optional[tuple[Any, ...]]:
    """
    The arguments to send to a secondary: `EVALSHA` becomes `EVAL`, since the
    secondary may not have the script. None when the script's body is not known.
    """
    if entry.name != "EVALSHA":
        return args
    _, sha, *rest = normalize_args(args)
    sha = (sha.decode() if isinstance(sha, bytes) else str(sha)).lower()
    body = _script_bodies.get(sha)
    if body is not None:
        return ("EVAL", body, *rest)
    if (use_case, sha) not in _logged_unknown_scripts:
        _logged_unknown_scripts.add((use_case, sha))
        logger.warning(
            "redis use case %r: script %s is not mirrored, its body is not known. "
            "Run it with `register_script`.",
            use_case,
            sha,
        )
    return None


def _selected(slot: int, exposure: float) -> bool:
    # Fibonacci hashing (10127 ≈ 16384/φ, odd) spreads the mirrored slots over every
    # node of the secondary, so a low exposure does not make one node hot.
    return (slot * 10127) % 16384 < exposure * 16384


class DelegatorClient(RedisClient):
    """
    The use case client for a `delegator` cluster. Every command goes to the
    primary; writes that succeed there are mirrored to each secondary that
    selects them, by a background worker.

    Not instantiated directly. Behaves as the client of the primary's kind, so the
    concrete classes are `StrictDelegatorClient` and `ClusterDelegatorClient`.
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
        index = _SCRIPT_BODY_INDEX.get(entry.name)
        if index is not None:
            words = normalize_args(sent_args)
            body = words[index] if len(words) > index else None
            if isinstance(body, (str, bytes)):
                _remember_script(body)
        return entry, sent_args

    def _send(
        self, entry: CommandInfo, args: tuple[Any, ...], kwargs: Mapping[str, Any]
    ) -> Any:
        send = super()._send
        [reply] = self._send_mirrored(
            [(entry, args)], lambda: [send(entry, args, kwargs)]
        )
        return reply

    def _send_pipeline(
        self,
        commands: Sequence[QueuedCommand],
        transaction: bool,
        send: Callable[[], list[Any]],
    ) -> list[Any]:
        send_pipeline = super()._send_pipeline
        return self._send_mirrored(
            [(command.entry, command.sent_args) for command in commands],
            lambda: send_pipeline(commands, transaction, send),
        )

    def _send_mirrored(
        self,
        commands: Sequence[tuple[CommandInfo, tuple[Any, ...]]],
        send: Callable[[], list[Any]],
    ) -> list[Any]:
        """
        Call `send`, which returns one reply for each command, and mirror the
        writes that succeeded
        """
        try:
            replies = send()
        except Exception as e:
            if _unconfirmed(e):
                self._mirror(commands, dropped="unconfirmed")
            raise
        ran = [
            c for c, reply in zip(commands, replies) if not isinstance(reply, Exception)
        ]
        # A cluster pipeline gives these errors as replies instead of raising them
        unconfirmed = [c for c, reply in zip(commands, replies) if _unconfirmed(reply)]
        self._mirror(ran)
        self._mirror(unconfirmed, dropped="unconfirmed")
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
        # Nothing here may fail a command that the primary has already answered
        try:
            writes = [
                (_secondary_args(self.use_case, entry, args), _key_slots(entry, args))
                for entry, args in commands
                if entry.write or entry.name in _MIRRORED_SCRIPTS
            ]
            if not writes:
                return
            for worker, exposure in self._secondaries:
                selected = [
                    (args, slots)
                    for args, slots in writes
                    if _selected(slots[0] if slots else 0, exposure)
                ]
                worker.count("skipped", len(writes) - len(selected))
                if not selected:
                    continue
                if worker.is_cluster and any(
                    len(set(slots)) != 1 for _, slots in selected
                ):
                    # A cluster rejects these, and on some redis-py versions fails
                    # the whole batch.
                    worker.count("dropped", len(selected), "crossslot")
                    continue
                if dropped is not None:
                    worker.count("dropped", len(selected), dropped)
                    continue
                known = [args for args, _ in selected if args is not None]
                worker.count("dropped", len(selected) - len(known), "noscript")
                if not known:
                    continue
                reason = worker.put(_Unit(known, time.monotonic()))
                if reason is None:
                    worker.count("enqueued", len(known))
                else:
                    worker.count("dropped", len(known), reason)
        except Exception:
            logger.exception(
                "redis delegator: mirroring failed for use case %r", self.use_case
            )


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
        queued = self._use_case_queue  # `reset` replaces the list, so this keeps it
        replies = super().execute(False)
        if raise_on_error:
            for number, (command, reply) in enumerate(zip(queued, replies), 1):
                if isinstance(reply, Exception):
                    self.annotate_exception(reply, number, command.sent_args)
                    raise reply
        return replies


class StrictDelegatorClientPipeline(DelegatorClientPipeline, StrictRedisClientPipeline):
    """
    The pipeline of a `StrictDelegatorClient`
    """

    def execute_command(self, *args: Any, **kwargs: Any) -> Any:
        send = super().execute_command
        if not self.watching or self.explicit_transaction:
            return send(*args, **kwargs)  # only queued: `execute` mirrors it
        # After WATCH, redis-py sends at once, on the connection it keeps for it.
        [reply] = self._use_case_client._send_mirrored(
            [(lookup_command(args), tuple(args))], lambda: [send(*args, **kwargs)]
        )
        return reply


class ClusterDelegatorClientPipeline(
    DelegatorClientPipeline, RedisClusterClientPipeline
):
    """
    The pipeline of a `ClusterDelegatorClient`
    """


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
