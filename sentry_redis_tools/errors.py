"""
Errors raised by the use case config and client API.
"""

from typing import Sequence


class SentryRedisToolsError(Exception):
    """
    Base class for every error of the use case config and client API.
    """


class InvalidConfigError(SentryRedisToolsError):
    """
    The config given to `set_config` or `override_config` is not valid.

    `problems` lists every problem found, one string each.
    """

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = list(problems)
        lines = "\n".join(f"- {problem}" for problem in self.problems)
        super().__init__(
            f"invalid redis config ({len(self.problems)} problems):\n{lines}"
        )


class ConfigNotSetError(SentryRedisToolsError):
    """
    A client was requested before `set_config` was called.
    """


class UnknownUseCaseError(SentryRedisToolsError):
    """
    A use case name is not in the `use_cases` given to `set_config`.
    """


class NoDefaultClusterError(SentryRedisToolsError):
    """
    A use case has no route and the config has no `default` cluster.
    """


class MissingTTLError(SentryRedisToolsError):
    """
    A write command did not set a TTL on its key.
    """


class UnsupportedCommandError(SentryRedisToolsError):
    """
    A command is not supported by the use case client.
    """
