"""
The client for a cluster with a key prefix, for tests only.

Adds the prefix to the key arguments of each command and
removes it from replies that hold key names, for parallel
test workers that share one cluster
"""

from __future__ import annotations

from typing import Any, Iterator, Optional, Sequence

from sentry_redis_tools.metrics import Metrics

from sentry_redis_tools import redis_client as _redis_client
from sentry_redis_tools.commands import (
    CommandInfo,
    key_positions,
    lookup_command,
    normalize_args,
)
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


class PrefixedRedisClusterClient(_redis_client.RedisClusterClient):
    key_prefix: str

    def __init__(
        self,
        use_case: str,
        cluster_name: str,
        backing: Any,
        *,
        key_prefix: str,
        metrics: Optional[Metrics] = None,
    ) -> None:
        super().__init__(use_case, cluster_name, backing, metrics=metrics)
        self.key_prefix = key_prefix

    def __getattr__(self, name: str) -> Any:
        if name == "key_prefix":
            raise AttributeError(name)
        return super().__getattr__(name)

    def __repr__(self) -> str:
        return (
            f"<{type(self).__name__} use_case={self.use_case!r} "
            f"cluster_name={self.cluster_name!r} key_prefix={self.key_prefix!r}>"
        )

    def execute_command(self, *args: Any, **kwargs: Any) -> Any:
        """
        Add the key prefix, send the command, and remove the key prefix from the reply
        """
        entry, args = self._prepare(args)
        reply = super().execute_command(*args, **kwargs)
        return self._strip_reply(entry, reply)

    def _prepare(self, args: Sequence[Any]) -> tuple[CommandInfo, tuple[Any, ...]]:
        """
        Check the command and add the key prefix to its keys. Pipelines
        call this for each queued command
        """
        entry = lookup_command(args)
        if entry.name in _UNSUPPORTED:
            raise UnsupportedCommandError(
                f"redis command {entry.name!r} is not supported with a key_prefix"
            )
        return entry, self._prefix_args(entry, args)

    def _group_by_slot(self, keys: Sequence[Any]) -> list[list[int]]:
        """
        The indexes of keys, grouped by the slot of the prefixed key
        """
        groups: dict[int, list[int]] = {}
        for index, key in enumerate(keys):
            groups.setdefault(self._slot(self._prefix_key(key)), []).append(index)
        return list(groups.values())

    def scan_iter(
        self,
        match: Any = None,
        count: Optional[int] = None,
        _type: Optional[str] = None,
        **kwargs: Any,
    ) -> Iterator[Any]:
        """
        Iterate over the keys with the prefix, returned without it
        """
        match = self._prefix_key(match if match is not None else "*")
        backing = self._backing.get()
        for key in backing.scan_iter(match=match, count=count, _type=_type, **kwargs):
            yield self._strip_key(key)

    def _prefix_args(self, entry: CommandInfo, args: Sequence[Any]) -> tuple[Any, ...]:
        new_args = list(args)
        # Some commands are two words ("XGROUP CREATE"), so we need to
        # index their position into normalized arguments
        offset = len(normalize_args(args)) - len(args)
        for position in key_positions(entry, args):
            new_args[position - offset] = self._prefix_key(new_args[position - offset])
        if entry.name == "KEYS" and len(new_args) > 1:
            new_args[1] = self._prefix_key(new_args[1])
        return tuple(new_args)

    def _prefix_key(self, key: Any) -> Any:
        if isinstance(key, (bytes, memoryview)):
            return self.key_prefix.encode("utf-8") + bytes(key)
        return f"{self.key_prefix}{key}"

    def _strip_key(self, key: Any) -> Any:
        prefix = self.key_prefix
        if isinstance(key, bytes):
            encoded = prefix.encode("utf-8")
            return key[len(encoded) :] if key.startswith(encoded) else key
        if isinstance(key, str) and key.startswith(prefix):
            return key[len(prefix) :]
        return key

    def _strip_reply(self, entry: CommandInfo, reply: Any) -> Any:
        if reply is None:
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
        prefix from each string that starts with it, in nested lists too
        """
        if isinstance(reply, (list, tuple)):
            return type(reply)(self._strip_script_reply(item) for item in reply)
        return self._strip_key(reply)
