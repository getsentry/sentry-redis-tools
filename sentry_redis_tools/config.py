"""
Maps use-case names to clusters and describes each cluster
"""

import json
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import (
    Any,
    Iterable,
    Iterator,
    Mapping,
    Optional,
    Union,
)

from sentry_redis_tools.errors import InvalidConfigError
from sentry_redis_tools.metrics import Metrics


class TtlPolicy(StrEnum):
    """
    What the client does with a write that can leave a key with no TTL
    """

    # raise `MissingTTLError` before anything is sent
    ENFORCE = "enforce"
    # send it, count it, and log once per use case and command
    REPORT = "report"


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
    client_args: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RedisClusterConfig:
    """
    A cluster of kind `cluster`, i.e. a Redis Cluster

    `client_args` holds only the arguments from the config. Base arguments are
    merged in when the client is built. `key_prefix` is for tests only.
    """

    hosts: tuple[HostConfig, ...]
    read_from_replicas: bool = False
    client_args: Mapping[str, Any] = field(default_factory=dict)
    key_prefix: Optional[str] = None


ClusterConfig = Union[SingleClusterConfig, RedisClusterConfig]


@dataclass(frozen=True)
class DelegatorMember:
    """
    One cluster of a `delegator`: the `name` of a `single` or `cluster` entry.
    Only secondaries have an `exposure`.
    """

    name: str
    primary: bool
    exposure: Optional[float] = None


@dataclass(frozen=True)
class DelegatorConfig:
    """
    A cluster of kind `delegator`, which moves a use case between clusters:
    commands go to the primary member, and writes are mirrored to the secondaries.
    """

    clusters: tuple[DelegatorMember, ...]


@dataclass(frozen=True)
class UseCaseConfig:
    routes: Mapping[str, str]
    clusters: Mapping[str, Union[ClusterConfig, DelegatorConfig]]


@dataclass(frozen=True)
class _State:
    config: UseCaseConfig
    use_cases: Optional[frozenset[str]] = None
    metrics: Optional[Metrics] = None
    ttl_policy: TtlPolicy = TtlPolicy.ENFORCE
    ttl_policy_overrides: Mapping[str, TtlPolicy] = field(default_factory=dict)


_state: Optional[_State] = None


def _get_state() -> Optional[_State]:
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
    ttl_policy: TtlPolicy = TtlPolicy.ENFORCE,
    ttl_policy_overrides: Optional[Mapping[str, TtlPolicy]] = None,
) -> None:
    """
    Validate `config` and store it for the process.

    - if `use_cases` is None, any name is allowed
    - `ttl_policy_overrides` maps a use case to its own TTL policy
    """
    global _state
    if isinstance(use_cases, str):
        raise TypeError("use_cases must be an iterable of names, not a str")
    problems: list[str] = []
    allowed = None if use_cases is None else frozenset(map(str, use_cases))
    overrides = {str(k): v for k, v in (ttl_policy_overrides or {}).items()}

    parsed = _parse_config(config, allowed, problems)
    _check_ttl_policy("ttl_policy", ttl_policy, problems)
    for name, policy in overrides.items():
        path = f"ttl_policy_overrides.{name}"
        if allowed is not None and name not in allowed:
            problems.append(f"{path}: use case is not in use_cases")
        _check_ttl_policy(path, policy, problems)
    if problems:
        raise InvalidConfigError(problems)

    _state = _State(parsed, allowed, metrics, ttl_policy, overrides)


@contextmanager
def override_config(
    config: Mapping[str, Any],
    *,
    ttl_policy: Optional[TtlPolicy] = None,
    ttl_policy_overrides: Optional[Mapping[str, TtlPolicy]] = None,
) -> Iterator[None]:
    """
    Replace the process-wide config, keeping current use cases.
    """
    global _state
    previous = _state
    base = previous or _State(UseCaseConfig({}, {}))
    set_config(
        config,
        metrics=base.metrics,
        use_cases=base.use_cases,
        ttl_policy=base.ttl_policy if ttl_policy is None else ttl_policy,
        ttl_policy_overrides=(
            base.ttl_policy_overrides
            if ttl_policy_overrides is None
            else ttl_policy_overrides
        ),
    )
    try:
        yield
    finally:
        _state = previous


_REQUIRED = object()
# Field name -> (type, default). `_REQUIRED` marks a field with no default.
_Fields = Mapping[str, tuple[type, Any]]

_CONFIG_FIELDS: _Fields = {"clusters": (Mapping, _REQUIRED), "routes": (Mapping, {})}
_HOST_FIELDS: _Fields = {"host": (str, _REQUIRED), "port": (int, _REQUIRED)}
_SINGLE_FIELDS: _Fields = {
    "host": (str, _REQUIRED),
    "port": (int, 6379),
    "db": (int, 0),
    "client_args": (Mapping, {}),
}
_CLUSTER_FIELDS: _Fields = {
    "hosts": (list, _REQUIRED),
    "read_from_replicas": (bool, False),
    "client_args": (Mapping, {}),
    "key_prefix": (str, None),
}
_DELEGATOR_FIELDS: _Fields = {"clusters": (list, _REQUIRED)}
# `exposure` is checked on its own: an int or a float, from 0.0 to 1.0.
_MEMBER_FIELDS: _Fields = {
    "name": (str, _REQUIRED),
    "primary": (bool, _REQUIRED),
    "exposure": (object, None),
}


def _check_type(path: str, value: object, kind: type, problems: list[str]) -> bool:
    # bool is a subclass of int, but `true` is not a valid port or db.
    if isinstance(value, kind) and not (kind is int and isinstance(value, bool)):
        return True
    expected = "mapping" if kind is Mapping else kind.__name__
    problems.append(f"{path}: expected {expected}, got {type(value).__name__}")
    return False


def _check_ttl_policy(path: str, value: object, problems: list[str]) -> None:
    if value not in TtlPolicy:
        problems.append(f"{path}: expected 'enforce' or 'report', got {value!r}")


def _read_fields(
    path: str, raw: object, fields: _Fields, problems: list[str]
) -> dict[str, Any]:
    """
    The valid fields of `raw`, with defaults. A field with a problem is left out.
    """
    if not _check_type(path or "config", raw, Mapping, problems):
        return {}
    assert isinstance(raw, Mapping)
    prefix = f"{path}." if path else ""
    for key in raw:
        if key not in fields:
            problems.append(f"{prefix or 'config.'}{key}: unknown field")
    values: dict[str, Any] = {}
    for name, (kind, default) in fields.items():
        if name in raw:
            if _check_type(f"{prefix}{name}", raw[name], kind, problems):
                values[name] = raw[name]
        elif default is _REQUIRED:
            problems.append(f"{prefix}{name}: missing required field")
        else:
            values[name] = default
    if "client_args" in values:
        values["client_args"] = dict(values["client_args"])
    return values


def _parse_config(
    raw: object, use_cases: Optional[frozenset[str]], problems: list[str]
) -> UseCaseConfig:
    values = _read_fields("", raw, _CONFIG_FIELDS, problems)
    raw_clusters = values.get("clusters")
    routes = values.get("routes")

    clusters: dict[str, Union[ClusterConfig, DelegatorConfig]] = {}
    all_clusters = raw_clusters or {}
    for name, entry in all_clusters.items():
        cluster = _parse_cluster(f"clusters.{name}", entry, all_clusters, problems)
        if cluster is not None:
            clusters[name] = cluster

    for use_case, cluster_name in (routes or {}).items():
        path = f"routes.{use_case}"
        if use_cases is not None and use_case not in use_cases:
            problems.append(f"{path}: use case is not in use_cases")
        if _check_type(path, cluster_name, str, problems):
            if raw_clusters is not None and cluster_name not in raw_clusters:
                problems.append(f"{path}: route to missing cluster {cluster_name!r}")

    # With no `default` cluster, every known use case needs a route.
    if use_cases is not None and routes is not None and raw_clusters is not None:
        if "default" not in raw_clusters:
            for use_case in sorted(use_cases - set(routes)):
                problems.append(f"routes.{use_case}: no route and no 'default' cluster")

    return UseCaseConfig(routes=dict(routes or {}), clusters=clusters)


def _parse_cluster(
    path: str, raw: object, all_clusters: Mapping[str, Any], problems: list[str]
) -> Optional[Union[ClusterConfig, DelegatorConfig]]:
    before = len(problems)
    if not _check_type(path, raw, Mapping, problems):
        return None
    assert isinstance(raw, Mapping)
    rest = {key: value for key, value in raw.items() if key != "kind"}
    if "kind" not in raw:
        problems.append(f"{path}.kind: missing required field")
        return None
    kind = raw["kind"]
    if not _check_type(f"{path}.kind", kind, str, problems):
        return None

    if kind == "single":
        values = _read_fields(path, rest, _SINGLE_FIELDS, problems)
        return SingleClusterConfig(**values) if len(problems) == before else None
    if kind == "cluster":
        values = _read_fields(path, rest, _CLUSTER_FIELDS, problems)
        hosts = [
            _read_fields(f"{path}.hosts[{i}]", entry, _HOST_FIELDS, problems)
            for i, entry in enumerate(values.get("hosts", []))
        ]
        if values.get("hosts") == []:
            problems.append(f"{path}.hosts: must have at least 1 entry")
        if "{" in (values.get("key_prefix") or ""):
            problems.append(f"{path}.key_prefix: must not contain '{{'")
        if len(problems) > before:
            return None
        values["hosts"] = tuple(HostConfig(**host) for host in hosts)
        return RedisClusterConfig(**values)
    if kind == "delegator":
        return _parse_delegator(path, rest, all_clusters, problems)
    problems.append(f"{path}.kind: unknown kind {kind!r}")
    return None


def _parse_delegator(
    path: str,
    raw: Mapping[str, Any],
    all_clusters: Mapping[str, Any],
    problems: list[str],
) -> Optional[DelegatorConfig]:
    before = len(problems)
    values = _read_fields(path, raw, _DELEGATOR_FIELDS, problems)
    members: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, entry in enumerate(values.get("clusters", [])):
        member_path = f"{path}.clusters[{i}]"
        member = _read_fields(member_path, entry, _MEMBER_FIELDS, problems)
        members.append(member)

        name = member.get("name")
        if name is not None:
            target = all_clusters.get(name)
            if target is None:
                problems.append(f"{member_path}.name: missing cluster {name!r}")
            elif isinstance(target, Mapping) and target.get("kind") == "delegator":
                problems.append(
                    f"{member_path}.name: {name!r} is a delegator, "
                    "delegators cannot be nested"
                )
            elif isinstance(target, Mapping) and "key_prefix" in target:
                problems.append(
                    f"{member_path}.name: {name!r} has a key_prefix, "
                    "which a delegator member cannot have"
                )
            if name in seen:
                problems.append(f"{member_path}.name: {name!r} is listed twice")
            seen.add(name)

        exposure = member.get("exposure")
        if member.get("primary") is True and exposure is not None:
            problems.append(f"{member_path}.exposure: only secondaries have one")
        elif member.get("primary") is False:
            if exposure is None:
                problems.append(f"{member_path}.exposure: missing on a secondary")
            elif (
                not isinstance(exposure, (int, float))
                or isinstance(exposure, bool)
                or not 0.0 <= exposure <= 1.0
            ):
                problems.append(
                    f"{member_path}.exposure: expected a number from 0.0 to 1.0, "
                    f"got {exposure!r}"
                )

    if "clusters" in values:
        primaries = sum(1 for member in members if member.get("primary") is True)
        if primaries != 1:
            problems.append(
                f"{path}.clusters: expected exactly 1 primary, got {primaries}"
            )
    if len(problems) > before:
        return None
    return DelegatorConfig(
        clusters=tuple(
            DelegatorMember(
                name=member["name"],
                primary=member["primary"],
                exposure=(
                    None if member["exposure"] is None else float(member["exposure"])
                ),
            )
            for member in members
        )
    )
