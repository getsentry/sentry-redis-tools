"""
Maps use-case names to clusters and describes each cluster
"""

import json
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import (
    Any,
    Iterable,
    Iterator,
    Literal,
    Mapping,
    Optional,
    TypeGuard,
    Union,
)

from sentry_redis_tools.errors import InvalidConfigError
from sentry_redis_tools.metrics import Metrics

TtlPolicy = Literal["enforce", "report"]

_TTL_POLICIES: frozenset[str] = frozenset(["enforce", "report"])


def _is_ttl_policy(value: object) -> TypeGuard[TtlPolicy]:
    return isinstance(value, str) and value in _TTL_POLICIES


def _empty_mapping() -> Mapping[str, Any]:
    return MappingProxyType({})


@dataclass(frozen=True)
class HostConfig:
    """
    One startup node of a `cluster` kind cluster.
    """

    host: str
    port: int


@dataclass(frozen=True)
class SingleClusterConfig:
    """
    A cluster of kind `single`, i.e. a standalone Redis server

    `client_args` holds only the arguments from the config. Base arguments are
    merged in when the client is built.
    """

    host: str
    port: int = 6379
    db: int = 0
    client_args: Mapping[str, Any] = field(default_factory=_empty_mapping)


@dataclass(frozen=True)
class RedisClusterConfig:
    """
    A cluster of kind `cluster`, i.e. a Redis Cluster

    `client_args` holds only the arguments from the config. Base arguments are
    merged in when the client is built. `key_prefix` is for tests only.
    """

    hosts: tuple[HostConfig, ...]
    readonly_mode: bool = False
    client_args: Mapping[str, Any] = field(default_factory=_empty_mapping)
    key_prefix: Optional[str] = None


ClusterConfig = Union[SingleClusterConfig, RedisClusterConfig]


@dataclass(frozen=True)
class UseCaseConfig:
    routes: Mapping[str, str]
    clusters: Mapping[str, ClusterConfig]


@dataclass(frozen=True)
class _State:
    config: UseCaseConfig
    use_cases: Optional[frozenset[str]]
    metrics: Optional[Metrics]
    ttl_policy: TtlPolicy
    ttl_policy_overrides: Mapping[str, TtlPolicy]


_state: Optional[_State] = None


def _get_state() -> Optional[_State]:
    """
    Return the process-wide config state, or `None` before `set_config`.
    """
    return _state


def load_config_file(path: str) -> Any:
    """
    Read a JSON config file and return its parsed content (unvalidated)
    """
    with open(path) as f:
        return json.load(f)


def set_config(
    config: Mapping[str, Any],
    *,
    metrics: Optional[Metrics] = None,
    use_cases: Optional[Iterable[str]] = None,
    ttl_policy: TtlPolicy = "enforce",
    ttl_policy_overrides: Optional[Mapping[str, TtlPolicy]] = None,
) -> None:
    """
    Validate `config` and store it for the process.

    `use_cases` is an iterable of allowed use case names (a `StrEnum` class
    works). `None` allows any name. `ttl_policy_overrides` maps a use case to
    its own TTL policy.

    Raises `InvalidConfigError` that lists every problem. On an error the
    stored config does not change.
    """
    global _state
    _state = _build_state(
        config,
        metrics=metrics,
        use_cases=use_cases,
        ttl_policy=ttl_policy,
        ttl_policy_overrides=ttl_policy_overrides or {},
    )


@contextmanager
def override_config(
    config: Mapping[str, Any],
    *,
    ttl_policy: Optional[TtlPolicy] = None,
    ttl_policy_overrides: Optional[Mapping[str, TtlPolicy]] = None,
) -> Iterator[None]:
    """
    Replace the process-wide config inside a `with` block, for tests.

    The current `use_cases` and `metrics` stay. A `ttl_policy` or
    `ttl_policy_overrides` of `None` keeps the current value. Before any
    `set_config`, they take the `set_config` defaults. After the block, also
    on an exception, the previous state comes back.

    This is process-wide, not per thread.
    """
    global _state
    previous = _state

    if ttl_policy is None:
        ttl_policy = previous.ttl_policy if previous is not None else "enforce"
    if ttl_policy_overrides is None:
        ttl_policy_overrides = (
            previous.ttl_policy_overrides if previous is not None else {}
        )

    new_state = _build_state(
        config,
        metrics=previous.metrics if previous is not None else None,
        use_cases=previous.use_cases if previous is not None else None,
        ttl_policy=ttl_policy,
        ttl_policy_overrides=ttl_policy_overrides,
    )

    _state = new_state
    try:
        yield
    finally:
        _state = previous


def _build_state(
    config: Mapping[str, Any],
    *,
    metrics: Optional[Metrics],
    use_cases: Optional[Iterable[str]],
    ttl_policy: str,
    ttl_policy_overrides: Mapping[str, str],
) -> _State:
    problems: list[str] = []

    allowed: Optional[frozenset[str]] = None
    if use_cases is not None:
        allowed_names = set()
        for name in use_cases:
            if isinstance(name, str):
                allowed_names.add(str(name))
            else:
                problems.append(
                    f"use_cases: expected str items, got {_type_name(name)} {name!r}"
                )
        allowed = frozenset(allowed_names)

    parsed_config = _parse_config(config, allowed, problems)

    if not _is_ttl_policy(ttl_policy):
        problems.append(
            f"ttl_policy: expected 'enforce' or 'report', got {ttl_policy!r}"
        )

    overrides: dict[str, TtlPolicy] = {}
    if not isinstance(ttl_policy_overrides, Mapping):
        problems.append(
            f"ttl_policy_overrides: expected mapping, got {_type_name(ttl_policy_overrides)}"
        )
    else:
        for name, policy in ttl_policy_overrides.items():
            if not isinstance(name, str):
                problems.append(
                    f"ttl_policy_overrides: expected str keys, got {_type_name(name)} {name!r}"
                )
                continue
            name = str(name)
            path = f"ttl_policy_overrides.{name}"
            if allowed is not None and name not in allowed:
                problems.append(f"{path}: use case is not in use_cases")
            if not _is_ttl_policy(policy):
                problems.append(
                    f"{path}: expected 'enforce' or 'report', got {policy!r}"
                )
            else:
                overrides[name] = policy

    if problems or parsed_config is None or not _is_ttl_policy(ttl_policy):
        raise InvalidConfigError(problems)

    return _State(
        config=parsed_config,
        use_cases=allowed,
        metrics=metrics,
        ttl_policy=ttl_policy,
        ttl_policy_overrides=MappingProxyType(overrides),
    )


def _type_name(value: object) -> str:
    return type(value).__name__


def _check_unknown_fields(
    path: str, raw: Mapping[Any, Any], allowed: Iterable[str], problems: list[str]
) -> None:
    allowed_set = set(allowed)
    for key in raw:
        if key not in allowed_set:
            problems.append(f"{path}.{key}: unknown field")


def _check_str(path: str, value: object, problems: list[str]) -> bool:
    if not isinstance(value, str):
        problems.append(f"{path}: expected str, got {_type_name(value)}")
        return False
    return True


def _check_host(path: str, value: object, problems: list[str]) -> bool:
    if not _check_str(path, value, problems):
        return False
    if value == "":
        problems.append(f"{path}: must not be empty")
        return False
    return True


def _check_int(path: str, value: object, problems: list[str]) -> bool:
    # bool is a subclass of int, but `true` is not a valid port or db.
    if not isinstance(value, int) or isinstance(value, bool):
        problems.append(f"{path}: expected int, got {_type_name(value)}")
        return False
    return True


def _check_bool(path: str, value: object, problems: list[str]) -> bool:
    if not isinstance(value, bool):
        problems.append(f"{path}: expected bool, got {_type_name(value)}")
        return False
    return True


def _parse_client_args(
    path: str, value: object, problems: list[str]
) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        problems.append(f"{path}: expected mapping, got {_type_name(value)}")
        return _empty_mapping()
    ok = True
    for key in value:
        if not isinstance(key, str):
            problems.append(f"{path}: expected str keys, got {_type_name(key)} {key!r}")
            ok = False
    if not ok:
        return _empty_mapping()
    # Values are not checked: they go to the redis client as they are.
    return MappingProxyType(dict(value))


def _parse_config(
    raw: object, use_cases: Optional[frozenset[str]], problems: list[str]
) -> Optional[UseCaseConfig]:
    if not isinstance(raw, Mapping):
        problems.append(f"config: expected mapping, got {_type_name(raw)}")
        return None

    _check_unknown_fields("config", raw, ("routes", "clusters"), problems)

    clusters: dict[str, ClusterConfig] = {}
    cluster_names: Optional[set[str]] = None
    if "clusters" not in raw:
        problems.append("clusters: missing required field")
    elif not isinstance(raw["clusters"], Mapping):
        problems.append(
            f"clusters: expected mapping, got {_type_name(raw['clusters'])}"
        )
    else:
        cluster_names = set()
        for name, entry in raw["clusters"].items():
            if not isinstance(name, str):
                problems.append(
                    f"clusters: expected str keys, got {_type_name(name)} {name!r}"
                )
                continue
            cluster_names.add(name)
            cluster = _parse_cluster(f"clusters.{name}", entry, problems)
            if cluster is not None:
                clusters[name] = cluster

    routes: dict[str, str] = {}
    raw_routes = raw.get("routes", {})
    if not isinstance(raw_routes, Mapping):
        problems.append(f"routes: expected mapping, got {_type_name(raw_routes)}")
    else:
        for use_case, cluster_name in raw_routes.items():
            if not isinstance(use_case, str):
                problems.append(
                    f"routes: expected str keys, got {_type_name(use_case)} {use_case!r}"
                )
                continue
            path = f"routes.{use_case}"
            if use_cases is not None and use_case not in use_cases:
                problems.append(f"{path}: use case is not in use_cases")
            if not _check_str(path, cluster_name, problems):
                continue
            # Only check the target when `clusters` itself is valid, so a bad
            # `clusters` does not also report every route.
            if cluster_names is not None and cluster_name not in cluster_names:
                problems.append(f"{path}: route to missing cluster {cluster_name!r}")
            routes[use_case] = cluster_name

    return UseCaseConfig(
        routes=MappingProxyType(routes), clusters=MappingProxyType(clusters)
    )


def _parse_cluster(
    path: str, raw: object, problems: list[str]
) -> Optional[ClusterConfig]:
    if not isinstance(raw, Mapping):
        problems.append(f"{path}: expected mapping, got {_type_name(raw)}")
        return None

    if "kind" not in raw:
        problems.append(f"{path}.kind: missing required field")
        return None
    kind = raw["kind"]
    if not _check_str(f"{path}.kind", kind, problems):
        return None
    if kind == "single":
        return _parse_single(path, raw, problems)
    if kind == "cluster":
        return _parse_redis_cluster(path, raw, problems)
    problems.append(f"{path}.kind: unknown kind {kind!r}")
    return None


def _parse_single(
    path: str, raw: Mapping[Any, Any], problems: list[str]
) -> Optional[SingleClusterConfig]:
    before = len(problems)
    _check_unknown_fields(
        path, raw, ("kind", "host", "port", "db", "client_args"), problems
    )

    host: Any = raw.get("host")
    if "host" not in raw:
        problems.append(f"{path}.host: missing required field")
    else:
        _check_host(f"{path}.host", host, problems)

    port = raw.get("port", 6379)
    _check_int(f"{path}.port", port, problems)
    db = raw.get("db", 0)
    _check_int(f"{path}.db", db, problems)
    client_args = _parse_client_args(
        f"{path}.client_args", raw.get("client_args", {}), problems
    )

    if len(problems) > before:
        return None
    return SingleClusterConfig(host=host, port=port, db=db, client_args=client_args)


def _parse_redis_cluster(
    path: str, raw: Mapping[Any, Any], problems: list[str]
) -> Optional[RedisClusterConfig]:
    before = len(problems)
    _check_unknown_fields(
        path,
        raw,
        ("kind", "hosts", "readonly_mode", "client_args", "key_prefix"),
        problems,
    )

    hosts: list[HostConfig] = []
    if "hosts" not in raw:
        problems.append(f"{path}.hosts: missing required field")
    elif not isinstance(raw["hosts"], list):
        problems.append(f"{path}.hosts: expected list, got {_type_name(raw['hosts'])}")
    elif not raw["hosts"]:
        problems.append(f"{path}.hosts: must have at least 1 entry")
    else:
        for i, entry in enumerate(raw["hosts"]):
            host = _parse_host_entry(f"{path}.hosts[{i}]", entry, problems)
            if host is not None:
                hosts.append(host)

    readonly_mode = raw.get("readonly_mode", False)
    _check_bool(f"{path}.readonly_mode", readonly_mode, problems)
    client_args = _parse_client_args(
        f"{path}.client_args", raw.get("client_args", {}), problems
    )

    key_prefix: Any = raw.get("key_prefix")
    if "key_prefix" in raw and _check_str(f"{path}.key_prefix", key_prefix, problems):
        # A `{` would start a hash tag and change the slot of every key.
        if "{" in key_prefix:
            problems.append(f"{path}.key_prefix: must not contain '{{'")

    if len(problems) > before:
        return None
    return RedisClusterConfig(
        hosts=tuple(hosts),
        readonly_mode=readonly_mode,
        client_args=client_args,
        key_prefix=key_prefix,
    )


def _parse_host_entry(
    path: str, raw: object, problems: list[str]
) -> Optional[HostConfig]:
    if not isinstance(raw, Mapping):
        problems.append(f"{path}: expected mapping, got {_type_name(raw)}")
        return None
    before = len(problems)
    _check_unknown_fields(path, raw, ("host", "port"), problems)
    for name in ("host", "port"):
        if name not in raw:
            problems.append(f"{path}.{name}: missing required field")
    if "host" in raw:
        _check_host(f"{path}.host", raw["host"], problems)
    if "port" in raw:
        _check_int(f"{path}.port", raw["port"], problems)
    if len(problems) > before:
        return None
    return HostConfig(host=raw["host"], port=raw["port"])
