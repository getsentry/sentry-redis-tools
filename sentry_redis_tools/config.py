"""
Maps use-case names to clusters and describes each cluster
"""

import json
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal, Mapping, Optional, Union

TtlPolicy = Literal["enforce", "report"]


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


def load_config_file(path: str) -> Any:
    """
    Read a JSON config file and return its parsed content (unvalidated)
    """
    with open(path) as f:
        return json.load(f)
