from typing import TYPE_CHECKING

try:
    # redis-py 4.x only; the type check runs on redis-py 3.x
    from redis import RedisCluster  # ty: ignore[missing-module-member]
except ImportError:
    from rediscluster import RedisCluster

if TYPE_CHECKING:
    from rb import Cluster as BlasterClient
else:
    try:
        from rb import Cluster as BlasterClient
    except ImportError:

        class BlasterClient:
            """
            Stands in for `rb.Cluster` when rb is not installed, so that
            `isinstance` checks against it are false instead of raising
            """


from redis import StrictRedis

__all__ = ["BlasterClient", "RedisCluster", "StrictRedis"]
