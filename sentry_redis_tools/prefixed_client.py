"""
The client for a cluster with a key prefix, for tests only.

Adds the prefix to the key arguments of each command and
removes it from replies that hold key names, for parallel
test workers that share one cluster
"""

from __future__ import annotations

from typing import Any, Iterable, Iterator, Optional, Sequence, override

from sentry_redis_tools.metrics import Metrics

from sentry_redis_tools import redis_client as _redis_client
from sentry_redis_tools.commands import (
    CommandInfo,
    key_positions,
    lookup_command,
    normalize_args,
)
from sentry_redis_tools.config import TtlPolicy
from sentry_redis_tools.errors import UnsupportedCommandError

__all__ = ["PrefixedRedisClusterClient"]

# Commands that see the keys of every worker and are therefore refused
_UNSUPPORTED: frozenset[str] = frozenset(["DBSIZE", "RANDOMKEY", "SCAN"])

# Commands whose reply holds key names, by where the names are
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


def _rebuilt(reply: object, items: Iterable[object]) -> object:
    """
    `items` in a new collection of the type of `reply`: a tuple, a set, or
    else a list
    """
    if isinstance(reply, tuple):
        return tuple(items)
    if isinstance(reply, set):
        return set(items)
    return list(items)


class PrefixedRedisClusterClient(_redis_client.RedisClusterClient):
    key_prefix: str

    def __init__(
        self,
        use_case: str,
        cluster_name: str,
        backing: _redis_client._Backing,
        *,
        key_prefix: str,
        metrics: Optional[Metrics] = None,
        ttl_policy: TtlPolicy = TtlPolicy.ENFORCE,
    ) -> None:
        super().__init__(
            use_case, cluster_name, backing, metrics=metrics, ttl_policy=ttl_policy
        )
        self.key_prefix = key_prefix

    @override
    def __getattr__(self, name: str) -> Any:
        if name == "key_prefix":
            raise AttributeError(name)
        return super().__getattr__(name)

    @override
    def __repr__(self) -> str:
        return (
            f"<{type(self).__name__} use_case={self.use_case!r} "
            f"cluster_name={self.cluster_name!r} key_prefix={self.key_prefix!r}>"
        )

    @override
    def _prepare(
        self, args: Sequence[object]
    ) -> tuple[CommandInfo, tuple[object, ...]]:
        """
        Check the command and add the key prefix to its keys. Pipelines
        call this for each queued command
        """
        entry = lookup_command(args)
        if entry.name in _UNSUPPORTED:
            raise UnsupportedCommandError(
                f"redis command {entry.name!r} is not supported with a key_prefix"
            )
        prefixed = self._prefix_args(entry, args)
        self._check_slots(entry, prefixed)
        return entry, prefixed

    @override
    def _group_by_slot(self, keys: Sequence[object]) -> list[list[int]]:
        """
        The indexes of keys, grouped by the slot of the prefixed key
        """
        return super()._group_by_slot([self._prefix_key(key) for key in keys])

    @override
    def scan_iter(
        self,
        match: object = None,
        count: Optional[int] = None,
        _type: Optional[str] = None,
        **kwargs: object,
    ) -> Iterator[object]:
        """
        Iterate over the keys with the prefix, returned without it
        """
        match = self._prefix_key(match if match is not None else "*")
        backing = self._backing.get()
        for key in backing.scan_iter(match=match, count=count, _type=_type, **kwargs):
            yield self._strip_key(key)

    def _prefix_args(
        self, entry: CommandInfo, args: Sequence[object]
    ) -> tuple[object, ...]:
        new_args = list(args)
        # Some commands are two words ("XGROUP CREATE"), so we need to
        # index their position into normalized arguments
        offset = len(normalize_args(args)) - len(args)
        for position in key_positions(entry, args):
            new_args[position - offset] = self._prefix_key(new_args[position - offset])
        if entry.name == "KEYS" and len(new_args) > 1:
            new_args[1] = self._prefix_key(new_args[1])
        return tuple(new_args)

    def _prefix_key(self, key: object) -> str | bytes:
        if isinstance(key, (bytes, memoryview)):
            return self.key_prefix.encode("utf-8") + bytes(key)
        return f"{self.key_prefix}{key}"

    def _strip_key(self, key: object) -> object:
        prefix = self.key_prefix
        if isinstance(key, bytes):
            encoded = prefix.encode("utf-8")
            return key[len(encoded) :] if key.startswith(encoded) else key
        if isinstance(key, str) and key.startswith(prefix):
            return key[len(prefix) :]
        return key

    @override
    def _strip_reply(self, entry: CommandInfo, reply: object) -> object:
        if reply is None:
            return reply
        name = entry.name
        if name in _REPLY_KEY_LIST and isinstance(reply, (list, tuple, set)):
            return _rebuilt(reply, (self._strip_key(key) for key in reply))
        if name in _REPLY_KEY_FIRST and isinstance(reply, (list, tuple)) and reply:
            return self._strip_first(reply)
        if name in _REPLY_STREAM_NAMES:
            if isinstance(reply, dict):
                return {self._strip_key(k): v for k, v in reply.items()}
            if isinstance(reply, list):
                return [self._strip_first(item) for item in reply]
        if entry.script:
            return self._strip_script_reply(reply)
        return reply

    def _strip_first(self, reply: object) -> object:
        """
        The list or tuple `reply`, with the prefix removed from its first item
        """
        assert isinstance(reply, (list, tuple))
        return _rebuilt(reply, [self._strip_key(reply[0]), *reply[1:]])

    def _strip_script_reply(self, reply: object) -> object:
        """
        A script can return key names anywhere in its reply, so remove the
        prefix from each string that starts with it, in nested lists too
        """
        if isinstance(reply, (list, tuple)):
            return _rebuilt(reply, (self._strip_script_reply(item) for item in reply))
        return self._strip_key(reply)
