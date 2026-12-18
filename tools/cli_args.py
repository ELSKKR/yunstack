"""One command-line rule for the tools that read their own arguments. Standard library only.

Accepted: long flags `--flag value` and `--flag=value`, `-h`/`--help` anywhere, flags and positionals in any order.
Every bad input is a CliError naming the flag (parse_or_exit prints `[FAIL] ...` and exits 2):
- a flag that needs a value got none: last argument, followed by an argument starting with `--`, `--flag=`, or blank;
- a flag this tool does not know, a short flag other than `-h`, or an abbreviation (`--proj` is not `--project`);
- a flag that takes no value written as `--flag=value`;
- more positionals than the tool takes.
shortcut: a single-value flag given twice keeps the last value; which one should win is not decided yet.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import Iterable, Mapping

HELP_FLAGS = ("-h", "--help")


class CliError(ValueError):
    """A bad command line; the message names the flag and what is wrong."""


@dataclass
class Parsed:
    positionals: list[str] = field(default_factory=list)
    help: bool = False
    _values: dict[str, list[str]] = field(default_factory=dict)
    _switches: set[str] = field(default_factory=set)

    def value(self, flag: str) -> str | None:
        """The value given to `flag` (the last one if given twice); None when the flag is absent."""
        given = self._values.get(flag)
        return given[-1] if given else None

    def values_of(self, flag: str) -> list[str]:
        """Every value of a repeatable flag, in order."""
        return list(self._values.get(flag, []))

    def has(self, flag: str) -> bool:
        return flag in self._switches


def _is_flag(token: str) -> bool:
    return token.startswith("-") and len(token) > 1


def _missing(token: str) -> bool:
    return not token.strip() or token.startswith("--")


def parse(
    argv: Iterable[str],
    *,
    values: Mapping[str, str] | None = None,
    multi: Mapping[str, str] | None = None,
    lists: Mapping[str, str] | None = None,
    switches: Iterable[str] = (),
    max_positionals: int | None = None,
) -> Parsed:
    """Parse argv. `values`, `multi` and `lists` map each flag to what its value is (used in the error):
    `values` take one value, `multi` may repeat, `lists` take one or more following items that join the positionals
    (lint_context's `--files a b`). `switches` take no value."""
    values, multi, lists = dict(values or {}), dict(multi or {}), dict(lists or {})
    takes_value = values | multi
    switch_set = set(switches)
    known = sorted(set(takes_value) | set(lists) | switch_set | set(HELP_FLAGS))
    args = list(argv)
    parsed = Parsed()
    index = 0
    while index < len(args):
        token = args[index]
        index += 1
        if not _is_flag(token):
            parsed.positionals.append(token)
            continue
        name, has_equals, inline = token.partition("=")
        if name in HELP_FLAGS or name in switch_set:
            if has_equals:
                raise CliError(f"{name} 不收值，收到：{token}")
            if name in HELP_FLAGS:
                parsed.help = True
            else:
                parsed._switches.add(name)
            continue
        if name in takes_value or name in lists:
            what = takes_value.get(name) or lists[name]
            if has_equals:
                value = inline
            elif index < len(args):
                value = args[index]
                index += 1
            else:
                value = ""
            if _missing(value):
                raise CliError(f"{name} 沒給值：後面要接{what}")
            if name in lists:
                parsed.positionals.append(value)
                while index < len(args) and not _is_flag(args[index]):
                    parsed.positionals.append(args[index])
                    index += 1
            else:
                parsed._values.setdefault(name, []).append(value)
            continue
        raise CliError(f"不認識的旗標：{name}（這支工具認得：{'、'.join(known)}）")
    if max_positionals is not None and len(parsed.positionals) > max_positionals:
        extra = parsed.positionals[max_positionals:]
        raise CliError(f"多了參數：{' '.join(extra)}（最多 {max_positionals} 個位置參數）")
    return parsed


def parse_or_exit(argv: Iterable[str], **kwargs) -> Parsed:
    """parse(), but a bad command line prints `[FAIL] <reason>` and exits 2 before the tool does any work."""
    try:
        return parse(argv, **kwargs)
    except CliError as exc:
        print(f"[FAIL] {exc}")
        sys.exit(2)
