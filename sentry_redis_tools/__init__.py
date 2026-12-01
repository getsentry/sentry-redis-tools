from typing import TYPE_CHECKING, Any

from sentry_redis_tools.config import (
    load_config_file,
    override_config,
    set_config,
)
from sentry_redis_tools.errors import (
    ConfigNotSetError,
    InvalidConfigError,
    MissingTTLError,
    NoDefaultClusterError,
    SentryRedisToolsError,
    UnknownUseCaseError,
    UnsupportedCommandError,
)

if TYPE_CHECKING:
    from sentry_redis_tools.redis_client import (
        RedisClient,
        RedisClientPipeline,
        RedisClientScript,
        RedisClusterClient,
        StrictRedisClient,
        get_client,
    )

# The client names import `redis`. They load on first use, so
# `import sentry_redis_tools` does not import `redis`.
_CLIENT_NAMES = frozenset(
    [
        "RedisClient",
        "RedisClientPipeline",
        "RedisClientScript",
        "RedisClusterClient",
        "StrictRedisClient",
        "get_client",
    ]
)


def __getattr__(name: str) -> Any:
    if name in _CLIENT_NAMES:
        from sentry_redis_tools import redis_client

        return getattr(redis_client, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "ConfigNotSetError",
    "InvalidConfigError",
    "MissingTTLError",
    "NoDefaultClusterError",
    "RedisClient",
    "RedisClientPipeline",
    "RedisClientScript",
    "RedisClusterClient",
    "SentryRedisToolsError",
    "StrictRedisClient",
    "UnknownUseCaseError",
    "UnsupportedCommandError",
    "get_client",
    "load_config_file",
    "override_config",
    "set_config",
]
