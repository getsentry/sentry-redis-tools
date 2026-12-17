"""
Checks that a unit of commands leaves no key without a TTL.

A unit is one command sent alone, or all commands of one pipeline or
transaction.

The check reads only the commands, not the server, so the order of
the commands matters: a write that can create a key needs an expiry in the same
command, or in a later command of the unit.
"""

from __future__ import annotations

from typing import Iterator, Mapping, NamedTuple, Optional, Sequence

from sentry_redis_tools.commands import (
    CommandInfo,
    _int,
    _token,
    created_key_positions,
    normalize_args,
)

# Expiry options of `SET` and `GETEX`. The value follows the option.
_EXPIRY_OPTIONS = frozenset(["EX", "PX", "EXAT", "PXAT"])

# The commands with the expiry in the argument after the key
_EXPIRY_ARGUMENT = frozenset(
    ["EXPIRE", "EXPIREAT", "PEXPIRE", "PEXPIREAT", "PSETEX", "RESTORE", "SETEX"]
)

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

# options that skip the expiry when an earlier write of the unit made the key
_SKIPS_A_NEW_KEY: Mapping[str, frozenset[str]] = {
    "EXPIRE": frozenset(["XX", "GT"]),
    "EXPIREAT": frozenset(["XX", "GT"]),
    "PEXPIRE": frozenset(["XX", "GT"]),
    "PEXPIREAT": frozenset(["XX", "GT"]),
    "SET": frozenset(["NX"]),
}

# commands that the server refuses when the expiry is 0 or less
_NEEDS_A_POSITIVE_EXPIRY = frozenset(["GETEX", "PSETEX", "SET", "SETEX"])


class Violation(NamedTuple):
    """
    One command that breaks the rule, and the first key it leaves with no TTL
    """

    command: str
    key: str


class UnitCheck(NamedTuple):
    """
    The commands of one unit that break the rule, in command order.

    - `removed`: commands that remove a TTL. No policy lets them through.
    - `missing`: writes that can leave a key with no TTL
    """

    removed: list[Violation]
    missing: list[Violation]


def check_unit(commands: Sequence[tuple[CommandInfo, Sequence[object]]]) -> UnitCheck:
    check = UnitCheck([], [])
    # Keys that a later command gives a TTL, so go from the last command back.
    expired_later: set[str] = set()
    for entry, args in reversed(commands):
        if not entry.write:
            continue
        words = normalize_args(args)
        options = _options(entry, words)
        if entry.removes_ttl and (not entry.sets_ttl or "PERSIST" in options):
            check.removed.append(Violation(entry.name, _key(words[1])))
            continue
        expiry = _expiry(entry, words, options) if entry.sets_ttl else None
        if expiry is not None:
            if _covers_an_earlier_write(entry, expiry, options):
                expired_later.add(_key(words[1]))
            continue
        created = [_key(words[i]) for i in created_key_positions(entry, args)]
        uncovered = [key for key in created if key not in expired_later]
        if uncovered:
            check.missing.append(Violation(entry.name, uncovered[0]))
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
        # A missing value is "", which is not an integer.
        options[token] = next(rest, "") if token in _EXPIRY_OPTIONS else None
    return options


def _expiry(
    entry: CommandInfo, words: Sequence[object], options: Mapping[str, object]
) -> Optional[object]:
    """
    The expiry value that a command gives its key
    """
    if entry.name in _EXPIRY_ARGUMENT:
        if len(words) < 3:
            return None
        value = words[2]
    else:
        given = [option for option in options if option in _EXPIRY_OPTIONS]
        if not given:
            return None
        value = options[given[0]]
    if entry.name == "RESTORE":
        amount = _int(value)
        if amount is not None and amount <= 0:
            # A `RESTORE` with a TTL of 0 sets no TTL.
            return None
    return value


def _covers_an_earlier_write(
    entry: CommandInfo, expiry: object, options: Mapping[str, object]
) -> bool:
    """
    True if the expiry definitely applies to a key that an earlier write made.
    """
    amount = _int(expiry)
    if amount is None:
        return False
    if amount <= 0 and entry.name in _NEEDS_A_POSITIVE_EXPIRY:
        return False
    if entry.name == "RESTORE" and "REPLACE" not in options:
        return False
    return not _SKIPS_A_NEW_KEY.get(entry.name, frozenset()) & options.keys()


def _key(key: object) -> str:
    """
    One form for a key given as `str`, as `bytes` or as a number
    """
    if isinstance(key, (bytes, memoryview)):
        return bytes(key).decode("utf-8", "surrogateescape")
    return str(key)
