"""Tests for grep-style and invented flag rejection."""

from __future__ import annotations

import argparse
import re
import subprocess

import pytest

from convo.cli import _build_parser, main
from convo.cli_errors import _GREP_FLAG_HINTS, _INVENTED_FLAG_HINTS


def _run_convo(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["uv", "run", "convo", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("flag", "expected_hint"),
    [
        ("-C5", "--from-message P --to-message P"),
        ("-A3", "inspect --timeline"),
        ("-B3", "inspect --timeline"),
        ("-E", "regex"),
        ("-i", "case"),
    ],
)
def test_grep_flags_rejected_with_hint(flag: str, expected_hint: str) -> None:
    proc = _run_convo("search", "kafka", flag)
    assert proc.returncode != 0
    assert expected_hint in proc.stderr


def test_grep_flag_without_json_keeps_text_and_exit_2(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["search", "kafka", "-i"])
    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"convo: error: unknown flag '-i' -- {_GREP_FLAG_HINTS['-i']}\n"


@pytest.mark.parametrize(
    "flag",
    ["--quiet", "--no-color", "--by-caller", "--has-newlines", "--tree"],
)
def test_invented_flags_rejected_with_hint(flag: str) -> None:
    proc = _run_convo("search", "kafka", flag)
    assert proc.returncode != 0
    err_lower = proc.stderr.lower()
    assert "unknown flag" in err_lower


def _options_by_command() -> dict[str, set[str]]:
    parser = _build_parser()
    commands = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    return {name: set(sub._option_string_actions) for name, sub in commands.choices.items()}


_ALL_HINTS = {**_GREP_FLAG_HINTS, **_INVENTED_FLAG_HINTS}
_COMMAND_IN_HINT = re.compile(r"`convo ([a-z-]+)([^`]*)`")
_FLAG_IN_HINT = re.compile(r"--[a-z][a-z-]*")


@pytest.mark.parametrize("flag", list(_ALL_HINTS))
def test_hints_name_only_commands_and_flags_that_exist(flag: str) -> None:
    hint = _ALL_HINTS[flag]
    options = _options_by_command()
    for command, rest in _COMMAND_IN_HINT.findall(hint):
        assert command in options, hint
        for named in _FLAG_IN_HINT.findall(rest):
            assert named in options[command], hint
    every_option = set().union(*options.values())
    for named in _FLAG_IN_HINT.findall(hint):
        assert named == flag or named in every_option, hint


def test_output_hint_matches_which_commands_take_json_and_format() -> None:
    options = _options_by_command()
    assert all("--json" in opts for opts in options.values())
    with_format = {command for command, opts in options.items() if "--format" in opts}
    assert with_format == {"search", "projects", "tools", "sessions"}
    assert "search, projects, tools and sessions" in _INVENTED_FLAG_HINTS["--output"]
