import json
from pathlib import Path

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
)
from sentry_redis_tools.config import (
    HostConfig,
    RedisClusterConfig,
    SingleClusterConfig,
)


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
    assert cluster.readonly_mode is False
    assert dict(cluster.client_args) == {}
    assert cluster.key_prefix is None


def test_model_is_frozen() -> None:
    single = SingleClusterConfig(host="localhost")
    with pytest.raises(AttributeError):
        single.host = "other"  # type: ignore[misc]


def test_package_exports() -> None:
    for name in sentry_redis_tools.__all__:
        assert hasattr(sentry_redis_tools, name)
