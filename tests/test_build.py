"""Interpreting tModLoader's build output.

Pure, because the interesting cases are annoying to reproduce on demand: the
game being open, and warnings without errors.
"""

from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from tmodloader_mcp import build
from tmodloader_mcp import config as config_mod

_CFG = config_mod.Config(
    tml_dir=Path("/mnt/c/tModLoader"),
    save_dir=Path("/mnt/c/save"),
    mod_source=Path("/mnt/c/Mods/Yours"),
    mod_source_win=r"C:\Mods\Yours",
    mod_name="Yours",
    world_win=r"C:\Worlds\Test.wld",
    taskkill=Path("/mnt/c/Windows/System32/taskkill.exe"),
    tasklist=Path("/mnt/c/Windows/System32/tasklist.exe"),
    powershell=Path("/mnt/c/Windows/System32/powershell.exe"),
)

CLEAN = """\
Reading properties: Biomancy
Building: Biomancy
Compiling Biomancy.dll
Compilation finished with 0 errors and 0 warnings
Packaging: Biomancy
"""

WARNINGS = "Compilation finished with 0 errors and 3 warnings\n"
ERRORS = """\
Compiling Biomancy.dll
CSC : error CS2001: Source file 'Foo.cs' could not be found.
Compilation finished with 1 errors and 0 warnings
"""

GAME_OPEN = """\
Reading properties: Biomancy
tModLoader: Mod Build error TML003: Please close tModLoader or disable the mod in-game to build mods directly.
"""


def test_a_clean_build_is_ok():
    got = build.interpret(CLEAN)
    assert got.ok
    assert got.errors == 0
    assert got.warnings == 0
    assert not got.game_was_open


def test_warnings_do_not_fail_a_build():
    got = build.interpret(WARNINGS)
    assert got.ok
    assert got.warnings == 3


def test_errors_fail_it():
    got = build.interpret(ERRORS)
    assert not got.ok
    assert got.errors == 1


def test_the_game_being_open_is_reported_as_itself():
    """THE ONE THIS MODULE EXISTS FOR.

    TML003 is completely recoverable and arrives looking like a compile failure.
    Reading it as a broken build sends you hunting a syntax error that is not
    there — which is exactly what happened before this was surfaced.
    """
    got = build.interpret(GAME_OPEN)
    assert not got.ok
    assert got.game_was_open
    assert "close" in got.summary.lower()
    assert "not a compile failure" in got.summary


def test_a_refusal_wins_over_a_success_line():
    """A build can print the success line AND still have been refused.

    No .tmod is written in that case, so reporting success would be a lie about
    the artifact — the same shape as a harness passing while nothing drew.
    """
    got = build.interpret(CLEAN + GAME_OPEN)
    assert got.game_was_open
    assert not got.ok


def test_output_with_no_verdict_line_is_not_silently_ok():
    """Positive control against defaulting to success.

    A build killed partway prints neither an error nor the success line. If the
    absence of bad news read as good news, a truncated build would pass.
    """
    got = build.interpret("Reading properties: Biomancy\n")
    assert not got.ok
    assert not got.game_was_open


def test_output_that_never_reached_a_verdict_is_not_success():
    """Was called `test_a_timeout_is_not_success`, and never timed out.

    It passed an empty string to `interpret`, which is the no-output path, not
    the timeout path — `interpret` is never even called when a build times out.
    So the only test naming timeouts asserted nothing about them, and the wrong
    summary below sat under a green suite. A test's NAME is not its coverage.
    """
    got = build.interpret("")
    assert not got.ok


class _Timeout:
    """A `subprocess.run` that never comes back in time."""

    def __call__(self, *args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="tModLoader.dll -build", timeout=600.0)


def test_a_build_that_timed_out_says_so_instead_of_blaming_the_compiler(monkeypatch):
    """THE ONE THAT NAMED THE WRONG CAUSE.

    A timeout produced `ok=False, errors=0, warnings=0`, and `summary` — the
    field the MCP tool actually surfaces — rendered that as "build failed: 0
    error(s), 0 warning(s)". A ten-minute hang reported as a compile failure
    with nothing wrong in it, which is the confidently-wrong error this repo has
    now shipped twice: it gets believed, and it sends the reader to the code.
    """
    monkeypatch.setattr(build.subprocess, "run", _Timeout())

    got = build.build(_CFG, timeout=600.0)

    assert got.timed_out
    assert not got.ok
    assert "did not finish" in got.summary
    assert "error(s)" not in got.summary


def test_an_ordinary_failure_still_reads_as_one():
    """Positive control: the timeout wording must not swallow real failures."""
    got = build.interpret(ERRORS)
    assert not got.timed_out
    assert "1 error(s)" in got.summary


def test_a_source_windows_cannot_name_is_refused_before_launching_anything(
    monkeypatch,
):
    """`mod_source_win` is None when it could be neither derived nor given.

    Passing that to the command line would spell the word "None" as a path, and
    tModLoader would fail with an error about a directory nobody named.
    """
    ran = []
    monkeypatch.setattr(build.subprocess, "run", lambda *a, **k: ran.append(a))

    with pytest.raises(config_mod.ConfigError) as e:
        build.build(replace(_CFG, mod_source_win=None))

    assert "TMODLOADER_MOD_SOURCE_WIN" in str(e.value)
    assert ran == []  # refused before spawning, not after


@pytest.mark.parametrize(
    "count", ["1" * 4301, "\u00b2"], ids=["4301-digits", "superscript"]
)
def test_a_count_int_cannot_read_does_not_crash_the_verdict(count):
    """`str.isdigit()` is not a promise that `int()` will succeed: it is true
    for superscript digits and for runs past the 4300-digit cap (#61)."""
    got = build.interpret(f"Compilation finished with {count} errors and 2 warnings")
    # The count is not a number, so it takes the existing not-a-number path and
    # stays 0. Pinned, not endorsed: a garbage count reading as a clean build is
    # the pre-existing fallback flagged on PR #88. Changing it should break this.
    assert got.errors == 0
    assert got.warnings == 2
    # Positive control: a real count on the same line shape is still read.
    assert (
        build.interpret("Compilation finished with 1 errors and 2 warnings").errors == 1
    )


# --- The real subprocess boundary -------------------------------------------
#
# Everything above either never spawns or replaces `subprocess.run` with a
# fixture, so none of it can fail on how the module talks to a real process:
# what it decodes, what it does when the executable cannot start, what argv it
# hands over. These run a stand-in `dotnet.exe` - a shell script at the path the
# real one lives at - through the real `subprocess.run`.


def _install(root: Path, body: str) -> config_mod.Config:
    """A tModLoader directory whose `dotnet/dotnet.exe` runs `body` under sh."""
    exe = root / "dotnet" / "dotnet.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    exe.chmod(0o755)
    return replace(_CFG, tml_dir=root)


def test_output_that_is_not_utf8_is_read_rather_than_crashing_the_build(tmp_path):
    """THE ONE THAT REPORTED A GOOD BUILD AS A CRASH.

    tModLoader runs as a Windows process, whose console output is in the
    console's code page, not UTF-8: a mod or folder name with an accent arrives
    as a byte like 0xE9. `text=True` decoded with the strict locale codec and
    raised `UnicodeDecodeError` out of `build` - after a build that had
    succeeded - so the tool reported a codec error instead of the verdict.
    """
    cfg = _install(
        tmp_path,
        r"printf 'Building: Caf\351\r\n'"
        "\n"
        r"printf 'Compilation finished with 0 errors and 2 warnings\r\n'"
        "\n",
    )

    got = build.build(cfg)

    assert got.ok
    assert (got.errors, got.warnings) == (0, 2)
    assert "Caf\ufffd" in got.output  # the bad byte is replaced, not dropped

    # Positive control: through the same real path, a failed compile reported
    # on stdout and a refusal on stderr are both still read as what they are.
    cfg = _install(
        tmp_path / "failing",
        r"printf 'Compilation finished with 3 errors and 0 warnings\n'"
        "\n"
        r"printf 'Mod Build error TML003: close tModLoader\n' >&2"
        "\n"
        "exit 1\n",
    )
    got = build.build(cfg)
    assert not got.ok
    assert got.errors == 3
    assert got.game_was_open


def test_the_build_command_line_is_the_one_tmodloader_expects(tmp_path):
    """The argv and working directory, as a real process receives them.

    `tModLoader.dll` is named relative to the install, so the cwd is part of
    the command; the Windows source path goes over as ONE argument, spaces and
    all, never through a shell.
    """
    seen = tmp_path / "seen.txt"
    cfg = _install(
        tmp_path / "tml",
        f'pwd > "{seen}"\n'
        f'for a in "$@"; do printf "[%s]\\n" "$a" >> "{seen}"; done\n'
        "echo 'Compilation finished with 0 errors and 0 warnings'\n",
    )
    cfg = replace(cfg, mod_source_win=r"C:\My Mods\Yours; echo pwned")

    assert build.build(cfg).ok
    assert seen.read_text(encoding="utf-8").splitlines() == [
        str(tmp_path / "tml"),
        "[tModLoader.dll]",
        "[-server]",
        "[-build]",
        r"[C:\My Mods\Yours; echo pwned]",
    ]


@pytest.mark.parametrize("make", ["missing", "not-executable", "not-a-program"])
def test_a_dotnet_that_cannot_start_is_a_refusal_naming_it(tmp_path, make):
    """THE ONE MCP SWALLOWED.

    A tModLoader install that has never been launched has no `dotnet/` yet,
    and `config.check` only looks for `tModLoader.dll`. `subprocess.run` then
    raised `FileNotFoundError` (or `PermissionError`, or `OSError: Exec format
    error` with WSL interop off) - none of which the server surfaces as a
    refusal, so the caller read "Error executing tool build_mod" and nothing
    about which file was missing.
    """
    exe = tmp_path / "dotnet" / "dotnet.exe"
    if make != "missing":
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"\x00\x01 not an executable format\n")
        exe.chmod(0o644 if make == "not-executable" else 0o755)
    cfg = replace(_CFG, tml_dir=tmp_path)

    with pytest.raises(config_mod.ConfigError) as e:
        build.build(cfg)

    assert str(exe) in str(e.value)
    assert isinstance(e.value.__cause__, OSError)

    # Positive control: the same install with a runnable dotnet builds.
    if exe.exists():
        exe.unlink()
    assert build.build(
        _install(tmp_path / "good", "echo 'Compilation finished with 0 errors'\n")
    ).ok


@pytest.mark.parametrize(
    "timeout", [float("inf"), float("-inf"), float("nan")], ids=str
)
def test_a_timeout_that_is_not_a_number_of_seconds_is_refused_before_spawning(
    monkeypatch, timeout
):
    """`subprocess.run` cannot honour these, and found out after spawning.

    Infinity raised `OverflowError` and NaN `ValueError("cannot convert float
    NaN to integer")` from inside `communicate`, with the build already started
    and then killed - an `OverflowError` the server does not surface at all,
    and in both cases a message about integer conversion, not the timeout.
    """
    ran = []
    monkeypatch.setattr(
        build.subprocess,
        "run",
        lambda *a, **k: (
            ran.append(k["timeout"])
            or subprocess.CompletedProcess(
                a[0], 0, "Compilation finished with 0 errors and 0 warnings\n", ""
            )
        ),
    )

    with pytest.raises(ValueError, match="timeout"):
        build.build(_CFG, timeout=timeout)
    assert ran == []

    # Positive control: a finite timeout reaches the process unchanged.
    assert build.build(_CFG, timeout=12.5).ok
    assert ran == [12.5]


# --- Invariants, table-driven ------------------------------------------------
#
# hypothesis is not a dev dependency here, so these are tables: every verdict
# rule `interpret` promises, checked over every output in one corpus, so a
# rule that holds for the hand-picked fixtures above but not for a neighbour
# of them fails here.

_COUNTS = [0, 1, 2, 9, 10, 99, 1000, 2**31 - 1, 9_999_999_999]

_LINE_SHAPES = [
    "Compilation finished with {e} errors and {w} warnings",
    "Compilation finished with {e} error and {w} warning",
    "Compilation finished with {e} errors, {w} warnings.",
    "Compilation finished with {e} errors,{w} warnings",
    "[12:00:01] [Info]: Compilation finished with {e} errors and {w} warnings",
]

_CORPUS = [
    "",
    "\n",
    "\r\n\r\n",
    "\x00",
    "﻿",
    "\ud800 a lone surrogate",
    "Reading properties: Café ☃ \U0001f600\n",
    CLEAN,
    WARNINGS,
    ERRORS,
    GAME_OPEN,
    CLEAN + GAME_OPEN,
    GAME_OPEN + CLEAN,
    CLEAN.replace("\n", "\r\n"),
    CLEAN.replace("\n", "\r"),
    "noise\n" * 50_000 + WARNINGS,
    "Compilation finished with\n",
    "Compilation finished with errors and warnings\n",
    "Compilation finished with -1 errors and -2 warnings\n",
    "Compilation finished with 12345678901 errors and 0 warnings\n",
    "error 5 warning 7 Compilation finished with\n",
    "TML003",
]


def _verdict_rules(output: str) -> None:
    got = build.interpret(output)
    has_line = any(build.SUCCESS_MARKER in line for line in output.splitlines())

    assert got.output == output  # the verdict travels with what it read
    assert not got.timed_out  # only `build` can know that
    assert got.game_was_open == (build.GAME_OPEN_MARKER in output)
    assert got.errors >= 0 and got.warnings >= 0
    if got.ok:
        assert has_line and got.errors == 0 and not got.game_was_open
    if got.game_was_open:
        assert not got.ok
        assert "not a compile failure" in got.summary
    if not has_line:
        assert (got.ok, got.errors, got.warnings) == (False, 0, 0)
    if not got.ok and not got.game_was_open and has_line:
        assert f"{got.errors} error(s), {got.warnings} warning(s)" in got.summary
    if not got.ok and not got.game_was_open and not has_line:
        # No verdict, so no counts to claim - only what tModLoader said.
        assert got.summary.startswith("the build stopped before the compiler")
        assert "error(s)" not in got.summary.splitlines()[0]
        assert got.output.strip()[-2000:] in got.summary


@pytest.mark.parametrize("output", _CORPUS, ids=range(len(_CORPUS)))
def test_every_verdict_rule_holds_on_every_output(output):
    _verdict_rules(output)


@pytest.mark.parametrize("shape", _LINE_SHAPES)
@pytest.mark.parametrize("errors", _COUNTS)
def test_any_count_the_compiler_can_print_is_read_exactly(shape, errors):
    for warnings in _COUNTS:
        line = shape.format(e=errors, w=warnings)
        for output in (line, line + "\n", "Building\r\n" + line + "\r\n"):
            got = build.interpret(output)
            assert (got.errors, got.warnings) == (errors, warnings), output
            assert got.ok == (errors == 0)
            _verdict_rules(output)


@pytest.mark.parametrize("errors", _COUNTS)
def test_a_successful_summary_reads_back_as_the_same_verdict(errors):
    """`summary` is what the tool shows; read back, it must not change the
    verdict - a success summary that parsed as a failure, or as other counts,
    would be the tool contradicting its own `ok`."""
    for warnings in _COUNTS:
        got = build.interpret(
            f"Compilation finished with 0 errors and {warnings} warnings"
        )
        again = build.interpret(got.summary)
        assert (again.ok, again.errors, again.warnings) == (True, 0, warnings)

        failed = build.interpret(
            f"Compilation finished with {errors} errors and {warnings} warnings"
        )
        assert failed.ok == (errors == 0)


def _name(value):
    """A test name without a backslash (tests/test_mutmut_copy.py says why)."""
    return ascii(value).replace("\\", "/")


@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"], ids=_name)
def test_line_endings_do_not_change_the_verdict(ending):
    """Windows prints CRLF, and a bare CR is a line break to `splitlines`."""
    for output in (CLEAN, WARNINGS, ERRORS, GAME_OPEN, CLEAN + GAME_OPEN):
        want = build.interpret(output)
        got = build.interpret(output.replace("\n", ending))
        assert (got.ok, got.errors, got.warnings, got.game_was_open) == (
            want.ok,
            want.errors,
            want.warnings,
            want.game_was_open,
        )


def test_the_first_success_line_is_the_verdict():
    """Pinned: the compiler prints its counts once, before its diagnostics, so
    a later line that happens to contain the marker is not a second verdict."""
    got = build.interpret(ERRORS + "Compilation finished with 0 errors\n")
    assert (got.ok, got.errors) == (False, 1)
    got = build.interpret(WARNINGS + ERRORS)
    assert (got.ok, got.warnings) == (True, 3)


def test_each_summary_branch_has_its_own_wording():
    """One result per branch of `summary`, so a branch that returned another's
    text - or nothing - fails here rather than only in the tool's output."""
    shapes = {
        "open": build.BuildResult(True, 0, 0, True, "x"),
        "timed out": build.BuildResult(False, 0, 0, False, "ran out", True),
        "failed": build.BuildResult(False, 2, 1, False, "x"),
        "ok": build.BuildResult(True, 0, 4, False, "x"),
    }
    assert "game is open" in shapes["open"].summary
    assert shapes["timed out"].summary == "ran out"
    assert shapes["failed"].summary == "build failed: 2 error(s), 1 warning(s)"
    assert shapes["ok"].summary == "Compilation finished with 0 errors and 4 warnings"
    assert len({r.summary for r in shapes.values()}) == len(shapes)


def test_a_result_cannot_be_edited_after_the_verdict():
    got = build.interpret(ERRORS)
    with pytest.raises(AttributeError, match="cannot assign"):
        got.ok = True  # type: ignore[misc]
    assert not got.ok  # positive control: the verdict is unchanged


def test_a_finished_build_is_read_from_stdout_and_stderr_together(monkeypatch):
    """`build` hands `interpret` both streams: a refusal on stderr must count
    even when stdout alone looks like success."""
    monkeypatch.setattr(
        build.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 1, CLEAN, GAME_OPEN),
    )
    got = build.build(_CFG)
    assert got.game_was_open and not got.ok

    # Positive control: stdout alone, no refusal, is a clean build.
    monkeypatch.setattr(
        build.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, CLEAN, ""),
    )
    assert build.build(_CFG).ok


def test_only_a_signal_overrules_the_output_not_an_exit_code(monkeypatch):
    """A negative returncode is a signal, set by `subprocess`, not the exit
    code tModLoader uses unreliably - so it alone turns clean output into a
    failure, and names the signal rather than inventing counts."""
    for code, name in ((-9, "SIGKILL"), (-200, "signal 200")):
        monkeypatch.setattr(
            build.subprocess,
            "run",
            lambda *a, code=code, **k: subprocess.CompletedProcess(
                a[0], code, CLEAN, ""
            ),
        )
        got = build.build(_CFG)
        assert (got.ok, got.killed_by) == (False, -code)
        assert got.summary == (
            f"the build was killed by {name} before it finished, so no .tmod "
            "from it can be trusted - build again"
        )

    # Positive control: a non-zero EXIT code still defers to the output.
    for code in (0, 1, 255):
        monkeypatch.setattr(
            build.subprocess,
            "run",
            lambda *a, code=code, **k: subprocess.CompletedProcess(
                a[0], code, CLEAN, ""
            ),
        )
        got = build.build(_CFG)
        assert (got.ok, got.killed_by) == (True, None)


def test_a_failed_summary_carries_the_diagnostics_up_to_a_cap():
    lines = [
        f"Foo.cs({n},1): error CS0103: The name 'x{n}' does not exist"
        for n in range(25)
    ]
    got = build.interpret(
        "\n".join(["Compiling Biomancy.dll", "warning: not a diagnostic", *lines])
        + "\nCompilation finished with 25 errors and 0 warnings\n"
    )
    assert got.summary.splitlines() == [
        "build failed: 25 error(s), 0 warning(s)",
        *lines[:20],
        "... and 5 more",
    ]

    # Positive control: under the cap, every diagnostic and no "more" line.
    got = build.interpret(ERRORS)
    assert got.summary.splitlines() == [
        "build failed: 1 error(s), 0 warning(s)",
        "CSC : error CS2001: Source file 'Foo.cs' could not be found.",
    ]


def test_a_timeout_names_the_limit_it_ran_out_of(monkeypatch):
    monkeypatch.setattr(build.subprocess, "run", _Timeout())
    got = build.build(_CFG, timeout=42.0)
    assert "42s" in got.summary
    assert (got.ok, got.errors, got.warnings, got.game_was_open) == (
        False,
        0,
        0,
        False,
    )
