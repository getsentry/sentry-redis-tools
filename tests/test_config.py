import json
from enum import StrEnum
from pathlib import Path
from typing import Any, Iterator

import pytest

import sentry_redis_tools
from sentry_redis_tools import (
    ConfigNotSetError,
    InvalidConfigError,
    MissingTTLError,
    NoDefaultClusterError,
    SentryRedisToolsError,
    UnknownUseCaseError,
    UnsupportedCommandError,
    load_config_file,
    override_config,
    set_config,
)
from sentry_redis_tools.config import (
    DelegatorConfig,
    DelegatorMember,
    HostConfig,
    RedisClusterConfig,
    SingleClusterConfig,
    TtlPolicy,
)
from sentry_redis_tools import config as config_module
from sentry_redis_tools.metrics import DummyMetricsBackend


@pytest.fixture(autouse=True)
def reset_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(config_module, "_state", None)
    yield


def _valid_config() -> dict[str, Any]:
    return {
        "routes": {"ratelimits": "default", "processing": "processing"},
        "clusters": {
            "default": {"kind": "single", "host": "redis-default-0.sentry."},
            "processing": {
                "kind": "cluster",
                "hosts": [{"host": "rc-processing.sentry.", "port": 6379}],
            },
        },
    }


def _delegator(members: Any) -> dict[str, Any]:
    """
    A config with a delegator `d` over `old` and `new`, listed before them.
    """
    return {
        "clusters": {
            "d": {"kind": "delegator", "clusters": members},
            "old": {"kind": "single", "host": "h"},
            "new": {"kind": "cluster", "hosts": [{"host": "h", "port": 7000}]},
            "prefixed": {
                "kind": "cluster",
                "hosts": [{"host": "h", "port": 7000}],
                "key_prefix": "p:",
            },
        }
    }


PRIMARY = {"name": "old", "primary": True}


def _problems(config: Any, **kwargs: Any) -> list[str]:
    with pytest.raises(InvalidConfigError) as excinfo:
        set_config(config, **kwargs)
    return excinfo.value.problems


def _state() -> config_module._State:
    state = config_module._get_state()
    assert state is not None
    return state


def test_errors_subclass_base() -> None:
    for error in (
        InvalidConfigError,
        ConfigNotSetError,
        UnknownUseCaseError,
        NoDefaultClusterError,
        MissingTTLError,
        UnsupportedCommandError,
    ):
        assert issubclass(error, SentryRedisToolsError)


def test_invalid_config_error_lists_each_problem() -> None:
    error = InvalidConfigError(["a: bad", "b: missing"])

    assert error.problems == ["a: bad", "b: missing"]
    assert "a: bad" in str(error)
    assert "b: missing" in str(error)


def test_load_config_file_does_not_validate(tmp_path: Path) -> None:
    raw = {"clusters": {"default": {"kind": "delegator"}}, "extra": 1}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(raw))

    assert load_config_file(str(path)) == raw


def test_model_defaults() -> None:
    single = SingleClusterConfig(host="localhost")
    assert (single.port, single.db, dict(single.client_args)) == (6379, 0, {})

    cluster = RedisClusterConfig(hosts=(HostConfig(host="localhost", port=7000),))
    assert cluster.read_from_replicas is False
    assert dict(cluster.client_args) == {}
    assert cluster.key_prefix is None

    assert DelegatorMember(name="old", primary=True).exposure is None


def test_model_is_frozen() -> None:
    single = SingleClusterConfig(host="localhost")
    with pytest.raises(AttributeError):
        single.host = "other"  # type: ignore[misc]


def test_set_config_builds_model_with_defaults() -> None:
    set_config(_valid_config())

    state = _state()
    assert dict(state.config.routes) == {
        "ratelimits": "default",
        "processing": "processing",
    }
    assert state.config.clusters["default"] == SingleClusterConfig(
        host="redis-default-0.sentry.", port=6379, db=0, client_args={}
    )
    assert state.config.clusters["processing"] == RedisClusterConfig(
        hosts=(HostConfig(host="rc-processing.sentry.", port=6379),),
        read_from_replicas=False,
        client_args={},
        key_prefix=None,
    )
    assert state.use_cases is None
    assert state.metrics is None
    assert state.ttl_policy == TtlPolicy.ENFORCE
    assert dict(state.ttl_policy_overrides) == {}


def test_set_config_stores_metrics_and_policy() -> None:
    metrics = DummyMetricsBackend()
    set_config(
        _valid_config(),
        metrics=metrics,
        ttl_policy=TtlPolicy.REPORT,
        ttl_policy_overrides={"ratelimits": TtlPolicy.ENFORCE},
    )

    state = _state()
    assert state.metrics is metrics
    assert state.ttl_policy == TtlPolicy.REPORT
    assert dict(state.ttl_policy_overrides) == {"ratelimits": TtlPolicy.ENFORCE}


def test_set_config_keeps_given_fields() -> None:
    config = {
        "clusters": {
            "default": {
                "kind": "single",
                "host": "localhost",
                "port": 6380,
                "db": 3,
                "client_args": {"socket_timeout": 1.0, "password": "x"},
            },
            "cluster": {
                "kind": "cluster",
                "hosts": [{"host": "localhost", "port": 7000}],
                "read_from_replicas": True,
                "client_args": {"max_connections": 4},
            },
        },
    }
    set_config(config)

    clusters = _state().config.clusters
    assert clusters["default"] == SingleClusterConfig(
        host="localhost",
        port=6380,
        db=3,
        client_args={"socket_timeout": 1.0, "password": "x"},
    )
    assert clusters["cluster"] == RedisClusterConfig(
        hosts=(HostConfig(host="localhost", port=7000),),
        read_from_replicas=True,
        client_args={"max_connections": 4},
    )
    assert dict(_state().config.routes) == {}


def test_several_problems_raise_one_error() -> None:
    config = {
        "routes": {"ratelimits": "missing"},
        "clusters": {
            "default": {"kind": "single", "host": "localhost", "port": "6379"},
            "processing": {
                "kind": "cluster",
                "hosts": [{"host": "localhost", "port": 7000}],
                "key_prefix": "{test}:",
            },
        },
    }

    with pytest.raises(InvalidConfigError) as excinfo:
        set_config(config)

    expected = [
        "clusters.default.port: expected int, got str",
        "clusters.processing.key_prefix: must not contain '{'",
        "routes.ratelimits: route to missing cluster 'missing'",
    ]
    assert excinfo.value.problems == expected
    for problem in expected:
        assert problem in str(excinfo.value)


@pytest.mark.parametrize(
    "config, expected",
    [
        pytest.param(
            ["not", "a", "mapping"],
            "config: expected mapping, got list",
            id="config not a mapping",
        ),
        pytest.param({}, "clusters: missing required field", id="missing clusters"),
        pytest.param(
            {"clusters": {}, "extra": 1},
            "config.extra: unknown field",
            id="unknown top level field",
        ),
        pytest.param(
            {"clusters": []},
            "clusters: expected mapping, got list",
            id="clusters not a mapping",
        ),
        pytest.param(
            {"clusters": {}, "routes": []},
            "routes: expected mapping, got list",
            id="routes not a mapping",
        ),
        pytest.param(
            {"clusters": {"a": "localhost"}},
            "clusters.a: expected mapping, got str",
            id="cluster not a mapping",
        ),
        pytest.param(
            {"clusters": {"a": {"host": "localhost"}}},
            "clusters.a.kind: missing required field",
            id="missing kind",
        ),
        pytest.param(
            {"clusters": {"a": {"kind": 1}}},
            "clusters.a.kind: expected str, got int",
            id="kind not a str",
        ),
        pytest.param(
            {"clusters": {"a": {"kind": "sentinel"}}},
            "clusters.a.kind: unknown kind 'sentinel'",
            id="unknown kind",
        ),
        pytest.param(
            {"clusters": {"a": {"kind": "single", "host": "h", "hosts": []}}},
            "clusters.a.hosts: unknown field",
            id="single unknown field",
        ),
        pytest.param(
            {"clusters": {"a": {"kind": "single", "host": "h", "key_prefix": "p:"}}},
            "clusters.a.key_prefix: unknown field",
            id="single key_prefix",
        ),
        pytest.param(
            {"clusters": {"a": {"kind": "single"}}},
            "clusters.a.host: missing required field",
            id="single missing host",
        ),
        pytest.param(
            {"clusters": {"a": {"kind": "single", "host": 1}}},
            "clusters.a.host: expected str, got int",
            id="single host not a str",
        ),
        pytest.param(
            {"clusters": {"a": {"kind": "single", "host": "h", "port": True}}},
            "clusters.a.port: expected int, got bool",
            id="single port bool",
        ),
        pytest.param(
            {"clusters": {"a": {"kind": "single", "host": "h", "db": "0"}}},
            "clusters.a.db: expected int, got str",
            id="single db not an int",
        ),
        pytest.param(
            {"clusters": {"a": {"kind": "single", "host": "h", "client_args": []}}},
            "clusters.a.client_args: expected mapping, got list",
            id="client_args not a mapping",
        ),
        pytest.param(
            {"clusters": {"a": {"kind": "cluster"}}},
            "clusters.a.hosts: missing required field",
            id="cluster missing hosts",
        ),
        pytest.param(
            {"clusters": {"a": {"kind": "cluster", "hosts": "localhost:7000"}}},
            "clusters.a.hosts: expected list, got str",
            id="cluster hosts not a list",
        ),
        pytest.param(
            {"clusters": {"a": {"kind": "cluster", "hosts": []}}},
            "clusters.a.hosts: must have at least 1 entry",
            id="cluster hosts empty",
        ),
        pytest.param(
            {"clusters": {"a": {"kind": "cluster", "hosts": ["localhost"]}}},
            "clusters.a.hosts[0]: expected mapping, got str",
            id="cluster host entry not a mapping",
        ),
        pytest.param(
            {"clusters": {"a": {"kind": "cluster", "hosts": [{"host": "h"}]}}},
            "clusters.a.hosts[0].port: missing required field",
            id="cluster host entry missing port",
        ),
        pytest.param(
            {"clusters": {"a": {"kind": "cluster", "hosts": [{"port": 7000}]}}},
            "clusters.a.hosts[0].host: missing required field",
            id="cluster host entry missing host",
        ),
        pytest.param(
            {
                "clusters": {
                    "a": {
                        "kind": "cluster",
                        "hosts": [{"host": "h", "port": 7000, "db": 0}],
                    }
                }
            },
            "clusters.a.hosts[0].db: unknown field",
            id="cluster host entry unknown field",
        ),
        pytest.param(
            {
                "clusters": {
                    "a": {"kind": "cluster", "hosts": [{"host": "h", "port": "7000"}]}
                }
            },
            "clusters.a.hosts[0].port: expected int, got str",
            id="cluster host entry port not an int",
        ),
        pytest.param(
            {
                "clusters": {
                    "a": {
                        "kind": "cluster",
                        "hosts": [{"host": "h", "port": 7000}],
                        "read_from_replicas": "yes",
                    }
                }
            },
            "clusters.a.read_from_replicas: expected bool, got str",
            id="cluster read_from_replicas not a bool",
        ),
        pytest.param(
            {
                "clusters": {
                    "a": {
                        "kind": "cluster",
                        "hosts": [{"host": "h", "port": 7000}],
                        "key_prefix": 1,
                    }
                }
            },
            "clusters.a.key_prefix: expected str, got int",
            id="cluster key_prefix not a str",
        ),
        pytest.param(
            {
                "clusters": {
                    "a": {
                        "kind": "cluster",
                        "hosts": [{"host": "h", "port": 7000}],
                        "key_prefix": "test-{gw0}:",
                    }
                }
            },
            "clusters.a.key_prefix: must not contain '{'",
            id="cluster key_prefix with brace",
        ),
        pytest.param(
            {
                "clusters": {
                    "a": {
                        "kind": "cluster",
                        "hosts": [{"host": "h", "port": 7000}],
                        "slaves": [],
                    }
                }
            },
            "clusters.a.slaves: unknown field",
            id="cluster unknown field",
        ),
        pytest.param(
            {"clusters": {"a": {"kind": "single", "host": "h"}}, "routes": {"x": 1}},
            "routes.x: expected str, got int",
            id="route value not a str",
        ),
        pytest.param(
            {"clusters": {"a": {"kind": "single", "host": "h"}}, "routes": {"x": "b"}},
            "routes.x: route to missing cluster 'b'",
            id="route to missing cluster",
        ),
    ],
)
def test_validation_rule(config: Any, expected: str) -> None:
    assert _problems(config) == [expected]


def test_set_config_builds_delegator() -> None:
    set_config(_delegator([PRIMARY, {"name": "new", "primary": False, "exposure": 1}]))

    assert _state().config.clusters["d"] == DelegatorConfig(
        clusters=(
            DelegatorMember(name="old", primary=True),
            DelegatorMember(name="new", primary=False, exposure=1.0),
        )
    )


@pytest.mark.parametrize(
    "members, expected",
    [
        pytest.param(
            None,
            "clusters.d.clusters: expected list, got NoneType",
            id="clusters not a list",
        ),
        pytest.param(
            [PRIMARY, "new"],
            "clusters.d.clusters[1]: expected mapping, got str",
            id="member not a mapping",
        ),
        pytest.param(
            [{**PRIMARY, "weight": 1}],
            "clusters.d.clusters[0].weight: unknown field",
            id="member unknown field",
        ),
        pytest.param(
            [PRIMARY, {"primary": False, "exposure": 0.5}],
            "clusters.d.clusters[1].name: missing required field",
            id="member missing name",
        ),
        pytest.param(
            [PRIMARY, {"name": "new", "exposure": 0.5}],
            "clusters.d.clusters[1].primary: missing required field",
            id="member missing primary",
        ),
        pytest.param(
            [PRIMARY, {"name": "gone", "primary": False, "exposure": 0.5}],
            "clusters.d.clusters[1].name: missing cluster 'gone'",
            id="member missing",
        ),
        pytest.param(
            [PRIMARY, {"name": "d", "primary": False, "exposure": 0.5}],
            "clusters.d.clusters[1].name: 'd' is a delegator, "
            "delegators cannot be nested",
            id="member nested",
        ),
        pytest.param(
            [PRIMARY, {"name": "old", "primary": False, "exposure": 0.5}],
            "clusters.d.clusters[1].name: 'old' is listed twice",
            id="member listed twice",
        ),
        pytest.param(
            [PRIMARY, {"name": "prefixed", "primary": False, "exposure": 0.5}],
            "clusters.d.clusters[1].name: 'prefixed' has a key_prefix, "
            "which a delegator member cannot have",
            id="member with key_prefix",
        ),
        pytest.param(
            [],
            "clusters.d.clusters: expected exactly 1 primary, got 0",
            id="no members",
        ),
        pytest.param(
            [{"name": "old", "primary": False, "exposure": 0.5}],
            "clusters.d.clusters: expected exactly 1 primary, got 0",
            id="zero primaries",
        ),
        pytest.param(
            [PRIMARY, {"name": "new", "primary": True}],
            "clusters.d.clusters: expected exactly 1 primary, got 2",
            id="several primaries",
        ),
        pytest.param(
            [{**PRIMARY, "exposure": 1.0}],
            "clusters.d.clusters[0].exposure: only secondaries have an exposure",
            id="exposure on the primary",
        ),
        pytest.param(
            [PRIMARY, {"name": "new", "primary": False}],
            "clusters.d.clusters[1].exposure: missing on a secondary",
            id="exposure missing",
        ),
        *[
            pytest.param(
                [PRIMARY, {"name": "new", "primary": False, "exposure": exposure}],
                "clusters.d.clusters[1].exposure: expected a number "
                f"from 0.0 to 1.0, got {exposure!r}",
                id=f"exposure {exposure!r}",
            )
            for exposure in (1.5, -0.1, True, "0.5", float("nan"))
        ],
    ],
)
def test_delegator_validation_rule(members: Any, expected: str) -> None:
    assert _problems(_delegator(members)) == [expected]


def test_no_default_cluster_is_valid() -> None:
    config = {
        "routes": {"processing": "processing"},
        "clusters": {
            "processing": {"kind": "single", "host": "localhost"},
        },
    }
    set_config(config)

    assert set(_state().config.clusters) == {"processing"}


def test_no_default_cluster_valid_when_every_use_case_routed() -> None:
    config = {
        "routes": {"processing": "processing"},
        "clusters": {"processing": {"kind": "single", "host": "localhost"}},
    }
    set_config(config, use_cases=["processing"])

    assert dict(_state().config.routes) == {"processing": "processing"}


def test_unrouted_use_case_needs_default_cluster() -> None:
    config = {
        "routes": {"processing": "processing"},
        "clusters": {"processing": {"kind": "single", "host": "localhost"}},
    }
    problems = _problems(config, use_cases=["ratelimits", "processing"])
    assert problems == ["routes.ratelimits: no route and no 'default' cluster"]


def test_route_for_unknown_use_case() -> None:
    problems = _problems(_valid_config(), use_cases=["ratelimits"])
    assert problems == ["routes.processing: use case is not in use_cases"]


def test_policy_override_for_unknown_use_case() -> None:
    problems = _problems(
        _valid_config(),
        use_cases=["ratelimits", "processing"],
        ttl_policy_overrides={"unknown": TtlPolicy.REPORT},
    )
    assert problems == ["ttl_policy_overrides.unknown: use case is not in use_cases"]


@pytest.mark.parametrize("policy", ["drop", None, ["enforce"]])
def test_bad_ttl_policy_values(policy: Any) -> None:
    problems = _problems(
        _valid_config(),
        ttl_policy=policy,
        ttl_policy_overrides={"ratelimits": policy},
    )
    assert problems == [
        f"ttl_policy: expected 'enforce' or 'report', got {policy!r}",
        f"ttl_policy_overrides.ratelimits: expected 'enforce' or 'report', got {policy!r}",
    ]


def test_override_config_rejects_bad_ttl_policy() -> None:
    set_config(_valid_config())
    before = config_module._get_state()
    bad: Any = "drop"

    with pytest.raises(InvalidConfigError) as excinfo:
        with override_config(_valid_config(), ttl_policy=bad):
            pass  # pragma: no cover

    assert excinfo.value.problems == [
        "ttl_policy: expected 'enforce' or 'report', got 'drop'"
    ]
    assert config_module._get_state() is before


def test_use_cases_rejects_str() -> None:
    before = config_module._get_state()

    with pytest.raises(TypeError):
        set_config(_valid_config(), use_cases="ratelimits")

    assert config_module._get_state() is before


def test_use_cases_as_str_enum() -> None:
    class UseCase(StrEnum):
        RATELIMITS = "ratelimits"
        PROCESSING = "processing"

    set_config(
        _valid_config(),
        use_cases=UseCase,
        ttl_policy=TtlPolicy.REPORT,
        ttl_policy_overrides={UseCase.RATELIMITS: TtlPolicy.ENFORCE},
    )

    state = _state()
    assert state.use_cases == frozenset(["ratelimits", "processing"])
    assert dict(state.ttl_policy_overrides) == {"ratelimits": TtlPolicy.ENFORCE}
    assert all(type(name) is str for name in state.use_cases)
    assert all(type(name) is str for name in state.ttl_policy_overrides)


def test_failed_set_config_keeps_previous_state() -> None:
    set_config(_valid_config(), ttl_policy=TtlPolicy.REPORT)
    before = config_module._get_state()

    with pytest.raises(InvalidConfigError):
        set_config({"clusters": {"a": {"kind": "delegator"}}})

    assert config_module._get_state() is before


def test_ci_cluster_config_passes() -> None:
    # The sentry CI "cluster" entry (INFRENG-623), in the new schema.
    hosts = [{"host": "0.0.0.0", "port": port} for port in range(7000, 7003)]
    config = {
        "clusters": {
            "cluster": {"kind": "cluster", "hosts": hosts, "key_prefix": "test-gw0:"},
        },
    }
    set_config(config)

    cluster = _state().config.clusters["cluster"]
    assert isinstance(cluster, RedisClusterConfig)
    assert cluster.hosts == tuple(
        HostConfig(host="0.0.0.0", port=port) for port in range(7000, 7003)
    )
    assert cluster.key_prefix == "test-gw0:"


def test_override_config_replaces_and_restores() -> None:
    metrics = DummyMetricsBackend()
    set_config(
        _valid_config(),
        metrics=metrics,
        use_cases=["ratelimits", "processing"],
        ttl_policy=TtlPolicy.REPORT,
        ttl_policy_overrides={"ratelimits": TtlPolicy.ENFORCE},
    )
    before = config_module._get_state()
    override = {"clusters": {"default": {"kind": "single", "host": "other"}}}

    with override_config(override):
        state = _state()
        assert dict(state.config.clusters) == {
            "default": SingleClusterConfig(host="other")
        }
        assert state.metrics is metrics
        assert state.use_cases == frozenset(["ratelimits", "processing"])
        assert state.ttl_policy == TtlPolicy.REPORT
        assert dict(state.ttl_policy_overrides) == {"ratelimits": TtlPolicy.ENFORCE}

    assert config_module._get_state() is before


def test_override_config_sets_policy() -> None:
    set_config(_valid_config(), ttl_policy=TtlPolicy.ENFORCE)

    with override_config(
        _valid_config(),
        ttl_policy=TtlPolicy.REPORT,
        ttl_policy_overrides={"processing": TtlPolicy.ENFORCE},
    ):
        state = _state()
        assert state.ttl_policy == TtlPolicy.REPORT
        assert dict(state.ttl_policy_overrides) == {"processing": TtlPolicy.ENFORCE}

    state = _state()
    assert state.ttl_policy == TtlPolicy.ENFORCE
    assert dict(state.ttl_policy_overrides) == {}


def test_override_config_restores_on_exception() -> None:
    set_config(_valid_config())
    before = config_module._get_state()
    override = {"clusters": {"default": {"kind": "single", "host": "other"}}}

    with pytest.raises(RuntimeError):
        with override_config(override):
            assert _state() is not before
            raise RuntimeError("boom")

    assert config_module._get_state() is before


def test_override_config_validates_against_current_use_cases() -> None:
    set_config(_valid_config(), use_cases=["ratelimits", "processing"])
    before = config_module._get_state()
    override = {
        "routes": {"unknown": "default"},
        "clusters": {"default": {"kind": "single", "host": "other"}},
    }

    with pytest.raises(InvalidConfigError) as excinfo:
        with override_config(override):
            pass  # pragma: no cover

    assert excinfo.value.problems == ["routes.unknown: use case is not in use_cases"]
    assert config_module._get_state() is before


def test_override_config_before_set_config() -> None:
    override = {"clusters": {"default": {"kind": "single", "host": "other"}}}

    with override_config(override):
        state = _state()
        assert dict(state.config.clusters) == {
            "default": SingleClusterConfig(host="other")
        }
        assert state.ttl_policy == TtlPolicy.ENFORCE
        assert dict(state.ttl_policy_overrides) == {}
        assert state.use_cases is None
        assert state.metrics is None

    assert config_module._get_state() is None


def test_override_config_nested() -> None:
    set_config(_valid_config())
    outer_config = {"clusters": {"default": {"kind": "single", "host": "outer"}}}
    inner_config = {"clusters": {"default": {"kind": "single", "host": "inner"}}}

    with override_config(outer_config):
        outer = config_module._get_state()
        with override_config(inner_config):
            assert _state().config.clusters["default"] == SingleClusterConfig(
                host="inner"
            )
        assert config_module._get_state() is outer


def test_package_exports() -> None:
    for name in sentry_redis_tools.__all__:
        assert hasattr(sentry_redis_tools, name)
