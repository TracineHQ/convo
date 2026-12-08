"""Usage errors: grep-style and invented flags, and how argparse rejections are reported.

argparse's default unknown-arg behavior is too terse and doesn't help
agents discover the right convo flag. We pre-scan argv and emit a helpful
error before argparse runs.

Every usage error, from the pre-scan or from argparse, is raised as
:class:`UsageError` so `convo.cli.main` can report it the same way on every
command: the JSON error envelope when argv asks for JSON, otherwise argparse's
usage text on stderr with exit 2.
"""

from __future__ import annotations

import argparse
import sys
from typing import TYPE_CHECKING, NoReturn, override

if TYPE_CHECKING:
    from collections.abc import Sequence

_GREP_FLAG_HINTS: dict[str, str] = {
    "-C": "use `convo inspect <session> --from-message P --to-message P` (P = the hit's position)",
    "-A": "use `convo inspect --timeline` for context after the match",
    "-B": "use `convo inspect --timeline` for context before the match",
    "-E": "regex is not supported; FTS5 trigram handles substrings",
    "-i": "case-sensitivity is not configurable; FTS5 trigram is case-insensitive by default",
}


_NO_CALLER_BREAKDOWN = (
    "convo has no per-caller breakdown. `convo stats tools` counts calls per tool; "
    "`convo stats commands` counts first user messages."
)

_INVENTED_FLAG_HINTS: dict[str, str] = {
    "--quiet": "did you mean to suppress the footer? convo always emits one. drop --quiet.",
    "--no-color": "convo does not emit ANSI by default in prose mode; drop --no-color.",
    "--no-index": (
        "reads never index; `convo index` does (the plugin's hooks run it for you). "
        "drop --no-index."
    ),
    "--by-caller": _NO_CALLER_BREAKDOWN,
    "--caller": _NO_CALLER_BREAKDOWN,
    "--last": "did you mean --since? use --since 24h for the last day.",
    "--has-newlines": (
        "this filter is not available; use the JSON `excerpt` field and check for `\\n`."
    ),
    "--tree": (
        "this is not yet a feature. `convo inspect --timeline` is the closest existing view."
    ),
    "--output": (
        "use --json. search, projects, tools and sessions also take "
        "--format=json or --format=prose."
    ),
}


class UsageError(Exception):
    """A command line convo rejects: an unknown flag, a missing argument or a bad value."""

    def __init__(self, message: str, parser: argparse.ArgumentParser | None = None) -> None:
        super().__init__(message)
        self.parser = parser

    def exit_as_text(self) -> NoReturn:
        """Print the error to stderr and exit 2, as argparse does."""
        if self.parser is None:
            sys.stderr.write(f"convo: error: {self}\n")
            sys.exit(2)
        # The stock handler prints the usage line and the message.
        argparse.ArgumentParser.error(self.parser, str(self))


class ConvoArgumentParser(argparse.ArgumentParser):
    """An ArgumentParser that raises :class:`UsageError` instead of exiting.

    Subparsers made by `add_subparsers` use the same class.
    """

    @override
    def error(self, message: str) -> NoReturn:
        raise UsageError(message, self)


def json_requested(argv: Sequence[str]) -> bool:
    """Return whether argv asks for JSON: `--json`, `--format json` or `--format=json`.

    It reads the raw arguments because a usage error stops argparse before it
    has parsed them. As in argparse, the last `--format` wins, nothing after a
    bare `--` is an option, and a prefix such as `--js`, `--f json` or
    `--form=json` counts on every command (see the `--f` comment below).
    """
    as_json = False
    fmt: str | None = None
    for i, arg in enumerate(argv):
        if arg == "--":
            break
        name, sep, value = arg.partition("=")
        # `--j` is the shortest prefix of --json and `--f` of --format. argparse reads
        # `--f` as --format on projects, tools and sessions. It is ambiguous on search
        # and inspect, --full on index and index-guard, and unknown elsewhere, so
        # `--f json` on those commands is a usage error anyway.
        if len(arg) >= len("--j") and "--json".startswith(arg):
            as_json = True
        elif len(name) >= len("--f") and "--format".startswith(name):
            if sep:
                fmt = value
            elif i + 1 < len(argv):
                fmt = argv[i + 1]
    return as_json or fmt == "json"


def precheck_argv(argv: Sequence[str]) -> None:
    """Reject grep-style and invented flags with a helpful suggestion.

    Called before argparse parses. Raises :class:`UsageError` on a match.
    """
    for arg in argv:
        for short, hint in _GREP_FLAG_HINTS.items():
            if arg == short or (arg.startswith(short) and arg[len(short) :].isdigit()):
                msg = f"unknown flag {arg!r} -- {hint}"
                raise UsageError(msg)
        if arg in _INVENTED_FLAG_HINTS:
            msg = f"unknown flag {arg!r} -- {_INVENTED_FLAG_HINTS[arg]}"
            raise UsageError(msg)
