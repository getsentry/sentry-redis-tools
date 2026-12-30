"""
Builds the clients.

`get_client(use_case)` returns a client for the cluster that the config routes the use case to:

- `StrictRedisClient` for single node
- `RedisClusterClient` for a cluster
- a `DelegatorClient` of the primary's kind for a delegator, see `delegator.py`
"""

from __future__ import annotations

import os
import threading
from typing import Any, Mapping, Optional

from sentry_redis_tools import config as _config
from sentry_redis_tools.config import (
    ClusterConfig,
    DelegatorConfig,
    RedisClusterConfig,
    SingleClusterConfig,
)
from sentry_redis_tools.delegator import (
    ClusterDelegatorClient,
    DelegatorClient,
    StrictDelegatorClient,
    _Secondary,
    _Worker,
)
from sentry_redis_tools.errors import (
    ConfigNotSetError,
    NoDefaultClusterError,
    UnknownUseCaseError,
)
from sentry_redis_tools.failover_redis import FailoverRedis
from sentry_redis_tools.metrics import Metrics
from sentry_redis_tools.prefixed_client import PrefixedRedisClusterClient
from sentry_redis_tools.redis_client import (
    _REDIS_PY_CLUSTER,
    RedisClient,
    RedisClusterClient,
    StrictRedisClient,
    _Backing,
)
from sentry_redis_tools.retrying_cluster import RetryingRedisCluster

__all__ = ["get_client"]

_DEFAULT_CLUSTER = "default"

# Base arguments of the backing clients. Values from `client_args` will override these.
_BASE_ARGS: Mapping[str, Any] = {"socket_timeout": 3.0}
_CLUSTER_BASE_ARGS: Mapping[str, Any] = {**_BASE_ARGS, "max_connections": 16}

# redis-py-cluster 2.x only
_REDIS_PY_CLUSTER_BASE_ARGS: Mapping[str, Any] = {
    "max_connections_per_node": True,
    "skip_full_coverage_check": True,
}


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
_workers: dict[str, _Worker] = {}


def _reset_after_fork() -> None:
    global _cache_lock
    # Another thread of the parent may have held it
    _cache_lock = threading.Lock()


os.register_at_fork(after_in_child=_reset_after_fork)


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
