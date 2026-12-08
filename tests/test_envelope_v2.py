"""All commands emit `{schema_version: 2, <command>: {...}}` shape."""

from __future__ import annotations

import argparse
import json
import subprocess
from typing import TYPE_CHECKING

import pytest

from convo.cli import _build_parser, main
from convo.cli_errors import json_requested

if TYPE_CHECKING:
    from pathlib import Path


def _commands_with(option: str) -> list[str]:
    parser = _build_parser()
    commands = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    return sorted(
        name for name, sub in commands.choices.items() if option in sub._option_string_actions
    )


@pytest.mark.parametrize(
    ("argv", "command_key"),
    [
        (["info", "--json"], "info"),
        (["search", "kafka", "--format=json"], "search"),
        (["inspect", "<sid>", "--json"], "inspect"),
        (["summary", "--since", "31d", "--json"], "summary"),
        (["diff", "--since", "31d", "--json"], "diff"),
        (["stats", "tools", "--json"], "stats"),
        (["projects", "--format=json"], "projects"),
        (["tools", "--format=json"], "tools"),
        (["sessions", "--format=json"], "sessions"),
        (["snapshots", "--json"], "snapshots"),
    ],
)
def test_envelope_shape(
    seeded_db_path: str,
    seeded_session_id: str,
    argv: list[str],
    command_key: str,
) -> None:
    """Verify schema_version=2 and the command-named wrapper key."""
    argv_filled = [s.replace("<sid>", seeded_session_id) for s in argv]
    out = subprocess.check_output(  # noqa: S603
        ["uv", "run", "convo", "--db", seeded_db_path, *argv_filled],  # noqa: S607
        text=True,
    )
    data = json.loads(out)
    assert data["schema_version"] == 2
    assert command_key in data


def _error_envelope(out: str) -> str:
    """Return the message of the single error envelope in `out`."""
    lines = out.splitlines()
    assert len(lines) == 1, out
    data = json.loads(lines[0])
    assert set(data) == {"schema_version", "error"}
    assert data["schema_version"] == 2
    message = data["error"]["message"]
    assert isinstance(message, str)
    assert message
    return message


@pytest.mark.parametrize("command", _commands_with("--json"))
def test_usage_error_under_json_is_the_error_envelope(
    command: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A bad flag gets the same contract on every command: envelope and exit 1 under --json."""
    db = str(tmp_path / "convo.db")
    assert main(["--db", db, command, "--no-such-flag", "--json"]) == 1
    captured = capsys.readouterr()
    _error_envelope(captured.out)
    assert captured.err == ""


@pytest.mark.parametrize("command", _commands_with("--json"))
def test_usage_error_without_json_is_argparse_text_and_exit_2(
    command: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db = str(tmp_path / "convo.db")
    with pytest.raises(SystemExit) as excinfo:
        main(["--db", db, command, "--no-such-flag"])
    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage: convo" in captured.err
    assert "error: " in captured.err


@pytest.mark.parametrize("command", _commands_with("--format"))
@pytest.mark.parametrize("json_flag", [["--format", "json"], ["--format=json"]], ids=" ".join)
def test_usage_error_under_format_json_is_the_error_envelope(
    command: str,
    json_flag: list[str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db = str(tmp_path / "convo.db")
    assert main(["--db", db, command, "--limit", "0", *json_flag]) == 1
    _error_envelope(capsys.readouterr().out)


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["diff", "--since", "7x", "--json"], "argument --since: invalid --since span: '7x'"),
        (["sessions", "--since", "7x", "--format", "json"], "invalid --since span: '7x'"),
        (["search", "kafka", "--limit", "0", "--json"], "--limit must be a positive integer"),
        (["search", "kafka", "--fields", "bogus", "--json"], "unknown --fields name 'bogus'"),
        (["projects", "--format", "xml", "--json"], "invalid choice: 'xml'"),
        (["search", "--json"], "the following arguments are required: query"),
        (["--json"], "the following arguments are required: cmd"),
        (["search", "kafka", "-i", "--json"], "unknown flag '-i'"),
        (["search", "kafka", "--quiet", "--json"], "unknown flag '--quiet'"),
        # Abbreviations argparse accepts on success get the envelope too.
        (["search", "kafka", "--js", "--limit", "0"], "--limit must be a positive integer"),
        (["search", "kafka", "--form", "json", "--limit", "0"], "--limit must be a positive"),
        (["search", "kafka", "--forma=json", "--limit", "0"], "--limit must be a positive"),
        (["sessions", "--form=json", "--limit", "0"], "--limit must be a positive integer"),
        (["sessions", "--f", "json", "--limit", "0"], "--limit must be a positive integer"),
        (["projects", "--f=json", "--bogus"], "unrecognized arguments: --bogus"),
    ],
)
def test_usage_error_envelope_carries_the_argparse_message(
    argv: list[str],
    expected: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["--db", str(tmp_path / "convo.db"), *argv]) == 1
    assert expected in _error_envelope(capsys.readouterr().out)


def test_usage_error_exit_codes_at_the_entry_point(tmp_path: Path) -> None:
    """The installed `convo` script exits 1 with the envelope, or 2 with text."""
    base = ["uv", "run", "convo", "--db", str(tmp_path / "convo.db"), "diff", "--since", "7x"]
    as_json = subprocess.run([*base, "--json"], capture_output=True, text=True, check=False)  # noqa: S603
    assert as_json.returncode == 1
    assert "invalid --since span" in _error_envelope(as_json.stdout)
    as_text = subprocess.run(base, capture_output=True, text=True, check=False)  # noqa: S603
    assert as_text.returncode == 2
    assert as_text.stdout == ""
    assert "convo diff: error: argument --since: invalid --since span: '7x'" in as_text.stderr


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["search", "kafka", "--json"], True),
        (["search", "kafka", "--format", "json"], True),
        (["search", "kafka", "--format=json"], True),
        (["search", "kafka"], False),
        (["search", "kafka", "--format", "prose"], False),
        (["search", "kafka", "--format"], False),
        # Nothing after a bare `--` is an option.
        (["search", "--", "--json"], False),
        # The last --format wins, as in argparse.
        (["projects", "--format", "json", "--format", "prose"], False),
        (["projects", "--format=prose", "--format", "json"], True),
        # --format with no value does not swallow a following --json.
        (["projects", "--format", "--json"], True),
        # A flag's value that only looks like --json is not the flag.
        (["search", "kafka", "--tool=--json"], False),
        # argparse accepts unambiguous abbreviations, so they count.
        (["search", "kafka", "--js"], True),
        (["search", "kafka", "--j"], True),
        (["search", "kafka", "--forma=json"], True),
        (["search", "kafka", "--fo", "json"], True),
        (["search", "kafka", "--form", "prose"], False),
        # `--f` counts on every command, since it is --format on projects, tools and sessions.
        (["search", "kafka", "--f", "json"], True),
        # `--jsonx` is not --json.
        (["search", "kafka", "--jsonx"], False),
    ],
)
def test_json_requested(argv: list[str], *, expected: bool) -> None:
    assert json_requested(argv) is expected


def test_json_requested_prefixes_match_no_other_option() -> None:
    """`--j...` is always --json, and `--f json` is --format or a usage error on every command."""
    parser = _build_parser()
    commands = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    assert not [o for o in parser._option_string_actions if o.startswith(("--j", "--f"))]
    for name, sub in commands.choices.items():
        options = sub._option_string_actions
        assert {o for o in options if o.startswith("--j")} <= {"--json"}, name
        assert {o for o in options if o.startswith("--fo")} <= {"--format"}, name
        f_options = {o for o in options if o.startswith("--f")}
        if len(f_options) == 1 and f_options != {"--format"}:
            # A lone --f option that is not --format takes no value and the command takes
            # no positional, so the `json` in `--f json` is always an unrecognized argument.
            assert options[next(iter(f_options))].nargs == 0, name
            assert not sub._get_positional_actions(), name
