"""
Use case config: the model and the loader.

A config maps use case names to clusters (`routes`) and describes each
cluster (`clusters`)::

    {
        "routes": {"ratelimits": "default"},
        "clusters": {
            "default": {"kind": "single", "host": "127.0.0.1"},
            "processing": {
                "kind": "cluster",
                "hosts": [{"host": "127.0.0.1", "port": 7000}],
            },
        },
    }

`load_config_file` reads such a config from a JSON file.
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
    A cluster of kind `single`: one Redis server.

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
    A cluster of kind `cluster`: a Redis Cluster.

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
    """
    A validated config: use case routes and the clusters they name.
    """

    routes: Mapping[str, str]
    clusters: Mapping[str, ClusterConfig]


def load_config_file(path: str) -> Any:
    """
    Read a JSON config file and return its parsed content.

    This does no validation. `set_config` validates the config.
    """
    with open(path) as f:
        return json.load(f)
