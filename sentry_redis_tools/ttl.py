"""
Checks that a unit of commands leaves no key without a TTL.

A unit is one command sent alone, or all commands of one pipeline or
transaction.

The check reads only the commands, not the server, so the order of
the commands matters: a write that can create a key needs an expiry in the same
command, or in a later command of the unit.
"""

from __future__ import annotations

import time
from typing import Iterator, Mapping, NamedTuple, Optional, Sequence

from sentry_redis_tools.commands import (
    CommandInfo,
    _int,
    _token,
    created_key_positions,
    normalize_args,
)

# Expiry options of `SET` and `GETEX`: units in one second, and whether the
# value is a Unix time.
_EXPIRY_OPTIONS: Mapping[str, tuple[int, bool]] = {
    "EX": (1, False),
    "PX": (1000, False),
    "EXAT": (1, True),
    "PXAT": (1000, True),
}

# The commands with the expiry in the argument after the key, as the option
# with the same meaning.
_EXPIRY_ARGUMENT: Mapping[str, str] = {
    "EXPIRE": "EX",
    "EXPIREAT": "EXAT",
    "PEXPIRE": "PX",
    "PEXPIREAT": "PXAT",
    "PSETEX": "PX",
    "RESTORE": "PX",
    "SETEX": "EX",
}

# Where the options start. `SETEX` and `PSETEX` have none.
_OPTIONS_START: Mapping[str, int] = {
    "EXPIRE": 3,
    "EXPIREAT": 3,
    "GETEX": 2,
    "PEXPIRE": 3,
    "PEXPIREAT": 3,
    "RESTORE": 4,
    "SET": 3,
}


class UnitCheck(NamedTuple):
    """
    The result for one unit, in command order.

    - `violations`: names of the commands that break the rule
    - `refused`: the violations that no policy lets through
    - `unchecked`: names of the script commands, whose writes are not visible
    - `ttls`: the TTLs that the unit sets, in seconds
    """

    violations: list[str]
    refused: list[str]
    unchecked: list[str]
    ttls: list[float]


def check_unit(commands: Sequence[tuple[CommandInfo, Sequence[object]]]) -> UnitCheck:
    check = UnitCheck([], [], [], [])
    # Keys that a later command gives a TTL, so go from the last command back.
    expired_later: set[str] = set()
    for entry, args in reversed(commands):
        if entry.script and not entry.name.endswith("_RO"):
            check.unchecked.append(entry.name)
        if not entry.write:
            continue
        words = normalize_args(args)
        options = _options(entry, words)
        if entry.removes_ttl and (not entry.sets_ttl or "PERSIST" in options):
            check.violations.append(entry.name)
            check.refused.append(entry.name)
            continue
        expiry = _expiry(entry, words, options) if entry.sets_ttl else None
        if expiry is not None:
            seconds = _seconds(*expiry)
            # A value that is not an integer: the server refuses the command.
            if seconds is not None:
                if seconds > 0:
                    check.ttls.append(seconds)
                expired_later.add(_key(words[1]))
            continue
        created = {_key(words[i]) for i in created_key_positions(entry, args)}
        if not created <= expired_later:
            check.violations.append(entry.name)
    for names in check:
        names.reverse()
    return check


def _options(entry: CommandInfo, words: Sequence[object]) -> dict[str, object]:
    """
    The options of a command that can set a TTL, with the value of each expiry option
    """
    start = _OPTIONS_START.get(entry.name)
    if start is None:
        return {}
    options: dict[str, object] = {}
    rest: Iterator[object] = iter(words[start:])
    for word in rest:
        token = _token(word)
        options[token] = next(rest, None) if token in _EXPIRY_OPTIONS else None
    return options


def _expiry(
    entry: CommandInfo, words: Sequence[object], options: Mapping[str, object]
) -> Optional[tuple[str, object]]:
    """
    The expiry option and value that a command gives its key
    """
    name = entry.name
    if name in _EXPIRY_ARGUMENT:
        if len(words) < 3:
            return None
        option, value = _EXPIRY_ARGUMENT[name], words[2]
    else:
        given = [option for option in options if option in _EXPIRY_OPTIONS]
        if not given:
            return None
        option, value = given[0], options[given[0]]
    if name == "RESTORE":
        amount = _int(value)
        if amount is not None and amount <= 0:
            # A `RESTORE` with a TTL of 0 sets no TTL.
            return None
        if "ABSTTL" in options:
            option = "PXAT"
    return option, value


def _seconds(option: str, value: object) -> Optional[float]:
    """
    The TTL in seconds from now
    """
    amount = _int(value)
    if amount is None:
        return None
    per_second, absolute = _EXPIRY_OPTIONS[option]
    seconds = amount / per_second
    if absolute:
        seconds -= time.time()
    return seconds


def _key(key: object) -> str:
    """
    One form for a key given as `str`, as `bytes` or as a number
    """
    if isinstance(key, (bytes, memoryview)):
        return bytes(key).decode("utf-8", "surrogateescape")
    return str(key)
