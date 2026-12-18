"""Audit: what a caller is TOLD, on success and on failure.

This package does not use Python's `logging`. Its observability surface is
what a tool hands back: the game's own logs (`logs`, `log_since`,
`log_watch`), and the text of every failure - a refusal converted to a
ToolError at the MCP boundary, a build summary, a failed subprocess step.
The question asked of each is the same one a log line has to answer: when
this fails, does the reader get enough to act on, or a confident sentence
with the evidence stripped out?

Each test asserts exact values and carries its own positive control. The
strict xfails are defects found by this audit; each reason names the bug,
and `raises=` is set wherever the defect shows up as one specific exception,
so the xfail cannot be satisfied by an unrelated breakage.

Real files and real zip archives throughout. The build and the API indexer
are driven through a faked `subprocess.run`, because the real ones need a
Windows tModLoader install and a .NET SDK - that boundary is NOT exercised
here.
"""

from __future__ import annotations

import os
import subprocess
import zipfile
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from tmodloader_mcp import api as api_mod
from tmodloader_mcp import build as build_mod
from tmodloader_mcp import config as config_mod
from tmodloader_mcp import logs as logs_mod
from tmodloader_mcp import server as server_mod


class Reproduced(AssertionError):
    """Raised ONLY by the check that reproduces a recorded defect.

    Each strict xfail below names it as `raises=`, so a positive control that
    breaks (a plain `assert`, an `AssertionError`) fails the test outright
    instead of being absorbed as the known defect.
    """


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

CLEAN_BUILD = """\
Reading properties: Yours
Compiling Yours.dll
Compilation finished with 0 errors and 0 warnings
Packaging: Yours
"""

#: The line a developer needs, and the one thing the summary must carry.
COMPILER_ERROR = (
    "Yours/Content/Foo.cs(12,5): error CS0246: The type or namespace name "
    "'Bar' could not be found"
)

FAILED_BUILD = f"""\
Reading properties: Yours
Compiling Yours.dll
{COMPILER_ERROR}
Compilation finished with 1 errors and 0 warnings
"""

#: tModLoader stopping before the compiler ever ran: no success line, so no
#: counts, and the only evidence is this sentence.
NO_VERDICT = r"""Reading properties: Yours
Error: Could not find mod source directory C:\Mods\Yours
"""


class _FakeCfg:
    """Only the field the log tools touch."""

    def __init__(self, root: Path):
        self.tml_dir = root


def _install(tmp_path: Path, monkeypatch) -> Path:
    """A tModLoader dir with a log directory, wired in as the server's config."""
    logs_mod.directory(tmp_path).mkdir(parents=True)
    monkeypatch.setattr(server_mod, "_cfg", lambda: _FakeCfg(tmp_path))
    return logs_mod.directory(tmp_path)


def _archive(path: Path, members: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in members.items():
            archive.writestr(name, text)


def _completed(stdout: str, stderr: str = "", returncode: int = 0):
    """A `subprocess.run` that returns this output whatever it is asked."""

    def run(command, *args, **kwargs):
        return subprocess.CompletedProcess(command, returncode, stdout, stderr)

    return run


# ---- the game's logs: what absence and refusal say --------------------------


def test_a_missing_log_says_where_it_looked_and_what_is_there(tmp_path, monkeypatch):
    """Absence is reported, not raised - and the note is the whole diagnosis,
    so it must name the directory searched and the logs that DO exist."""
    root = _install(tmp_path, monkeypatch)
    (root / "client.log").write_text("hello\n", encoding="utf-8")

    absent = server_mod.logs(name="server.log")

    assert absent == {
        "name": "server.log",
        "previous": False,
        "found": False,
        "lines": [],
        "note": f"there is no 'server.log' in {root}. Present: ['client.log']",
    }
    # Positive control: the log that is there is served, from the same call.
    assert server_mod.logs(name="client.log") == {
        "name": "client.log",
        "previous": False,
        "found": True,
        "lines": ["hello"],
    }


def test_a_path_for_a_log_name_reaches_the_caller_with_the_rule(tmp_path, monkeypatch):
    """A bad NAME stays loud, and it has to stay loud across the MCP boundary:
    a ToolError carrying the rule, not a masked `Error executing tool`."""
    root = _install(tmp_path, monkeypatch)
    (root / "client.log").write_text("fine\n", encoding="utf-8")

    with pytest.raises(ToolError) as refused:
        server_mod.logs(name="../client.log")

    assert str(refused.value) == (
        "'../client.log' is not a log filename. Pass a name from `available`, "
        "such as client.log - never a path."
    )
    assert isinstance(refused.value.__cause__, logs_mod.LogError)
    # Positive control: the bare name is read.
    assert server_mod.logs(name="client.log")["lines"] == ["fine"]


def test_log_since_on_a_missing_log_refuses_with_where_it_looked(tmp_path, monkeypatch):
    """`log_since` does not soften absence the way `logs` does - it raises.
    The raise has to arrive with its text, because "which logs exist" is the
    caller's next question and the message answers it."""
    root = _install(tmp_path, monkeypatch)
    (root / "client.log").write_text("one\ntwo\n", encoding="utf-8")

    with pytest.raises(ToolError) as refused:
        server_mod.log_since(name="server.log")

    assert str(refused.value) == (
        f"there is no 'server.log' in {root}. Present: ['client.log']"
    )
    assert isinstance(refused.value.__cause__, logs_mod.LogMissing)
    # Positive control.
    got = server_mod.log_since(name="client.log")
    assert got["lines"] == ["one", "two"]
    assert got["next_offset"] == len(b"one\ntwo\n")


def test_an_archive_without_that_side_lists_what_it_does_hold(tmp_path, monkeypatch):
    """ "Not in this archive" is a different finding from "no such log", and
    the note must carry the archive's name and contents so the reader can see
    that the previous run simply had no server."""
    root = _install(tmp_path, monkeypatch)
    _archive(root / "Old" / "run1.zip", {"client.log": "prior\n", "Launch.log": "x\n"})

    absent = server_mod.logs(name="server.log", previous=True)

    assert absent["found"] is False
    assert absent["note"] == (
        "'server.log' is not in the newest archive run1.zip, which holds "
        "['Launch.log', 'client.log']. That run may not have had this side."
    )
    # Positive control: a side the archive does hold is served from it.
    assert server_mod.logs(name="client.log", previous=True)["lines"] == ["prior"]


def test_no_archive_at_all_names_the_directory_it_checked(tmp_path, monkeypatch):
    root = _install(tmp_path, monkeypatch)
    (root / "client.log").write_text("live\n", encoding="utf-8")

    absent = server_mod.logs(name="client.log", previous=True)

    assert absent["note"] == (
        f"no archived runs in {root / 'Old'}, so there is no previous run to "
        "read. This is the first run since the logs were last cleared."
    )
    # Positive control: the current run is unaffected.
    assert server_mod.logs(name="client.log")["lines"] == ["live"]


def test_undecodable_bytes_are_replaced_not_refused(tmp_path, monkeypatch):
    """A crash log with one bad byte is still the crash log. Replacement keeps
    every line around the bad byte readable; a strict decode would refuse the
    file the caller most needs."""
    root = _install(tmp_path, monkeypatch)
    (root / "client.log").write_bytes(b"before\nbad \xff byte\nafter\n")

    got = server_mod.logs(name="client.log")

    assert got["lines"] == ["before", "bad \ufffd byte", "after"]
    # Positive control: the filter still sees the clean lines either side.
    assert server_mod.logs(name="client.log", contains="AFTER")["lines"] == ["after"]


def test_a_torn_archive_is_refused_with_its_name(tmp_path, monkeypatch):
    """tModLoader writes `Old/<run>.zip` while a new run starts. Asked for
    `previous` in that window - which is exactly when it is asked for, right
    after a relaunch - a half-written zip must come back as a refusal that
    names the archive, not as an anonymous crash."""
    root = _install(tmp_path, monkeypatch)
    old = root / "Old"
    good = old / "run1.zip"
    _archive(good, {"client.log": "the failure\n"})

    # Positive control first: a well-formed archive is read.
    assert server_mod.logs(name="client.log", previous=True)["lines"] == ["the failure"]

    torn = old / "run2.zip"
    torn.write_bytes(b"PK\x03\x04 half written")
    stamp = good.stat().st_mtime + 10
    os.utime(torn, (stamp, stamp))

    with pytest.raises(ToolError) as refused:
        server_mod.logs(name="client.log", previous=True)

    assert "run2.zip" in str(refused.value)


# ---- log_watch: the resume point must not swallow what was never reported --


@pytest.mark.xfail(
    strict=True,
    raises=Reproduced,
    reason=(
        "logs.py:watch_for returns next_offset at the END of the chunk it read, "
        "not after the matched line, so a chained watch from that offset never "
        "sees lines that followed the match and times out on a line on disk"
    ),
)
def test_a_chained_watch_still_sees_the_line_after_the_first_match(tmp_path):
    """The documented chain: watch for one line, then pass `next_offset` to
    watch for the next. When both are already in the log - the usual case for
    a boot sequence, since `offset=0` deliberately includes history - the
    first watch reads both, reports only its own, and hands back an offset
    past the second. The second watch then reports `matched: false` about a
    line that is sitting in the file."""
    tml = tmp_path
    logs_mod.directory(tml).mkdir(parents=True)
    (logs_mod.directory(tml) / "client.log").write_text(
        "mod loaded\nworld loaded\n", encoding="utf-8"
    )

    first = logs_mod.watch_for(tml, "client.log", contains="mod loaded", timeout=0)
    # Positive control: the first watch reports exactly its own line.
    assert first.matched
    assert first.lines == ["mod loaded"]

    second = logs_mod.watch_for(
        tml, "client.log", contains="world loaded", offset=first.next_offset, timeout=0
    )

    if not second.matched or second.lines != ["world loaded"]:
        raise Reproduced(
            f"'world loaded' is on disk but a watch resumed at "
            f"{first.next_offset} could not see it: {second.lines!r}"
        )


# ---- build_mod: a failure must carry its evidence ---------------------------


def test_a_timed_out_build_says_how_long_it_waited_not_what_failed(monkeypatch):
    """Through the TOOL, because `summary` is the only text `build_mod`
    returns. A timeout has no counts, and the summary must not invent any."""
    monkeypatch.setattr(server_mod, "_cfg", lambda: _CFG)

    def hang(command, *args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=command, timeout=kwargs["timeout"])

    monkeypatch.setattr(build_mod.subprocess, "run", hang)
    got = server_mod.build_mod(timeout=42.0)

    assert got == {
        "ok": False,
        "errors": 0,
        "warnings": 0,
        "game_was_open": False,
        "summary": (
            "the build did not finish within 42s, so nothing is known about "
            "whether the code compiles"
        ),
    }

    # Positive control: a clean build reports its verdict.
    monkeypatch.setattr(build_mod.subprocess, "run", _completed(CLEAN_BUILD))
    assert server_mod.build_mod()["summary"] == (
        "Compilation finished with 0 errors and 0 warnings"
    )


@pytest.mark.xfail(
    strict=True,
    raises=Reproduced,
    reason=(
        "build.py:BuildResult.summary renders a failed build as counts only, and "
        "server.py:BuildOut carries no output field, so build_mod (and restart's "
        "'build failed' refusal) never shows the compiler's error line"
    ),
)
def test_a_failed_compile_shows_the_caller_the_error_line(monkeypatch):
    """`build failed: 1 error(s), 0 warning(s)` says that something is wrong
    and nothing about what. The file, line and CS code were in the output the
    tool had in hand; the caller is left to rebuild by some other route to
    read them."""
    monkeypatch.setattr(server_mod, "_cfg", lambda: _CFG)
    monkeypatch.setattr(build_mod.subprocess, "run", _completed(CLEAN_BUILD))

    # Positive control: success reads as success, with no leftover noise.
    ok = server_mod.build_mod()
    assert ok["ok"] is True
    assert ok["summary"] == "Compilation finished with 0 errors and 0 warnings"

    monkeypatch.setattr(build_mod.subprocess, "run", _completed(FAILED_BUILD))
    failed = server_mod.build_mod()

    assert failed["ok"] is False
    assert failed["errors"] == 1
    if COMPILER_ERROR not in failed["summary"]:
        raise Reproduced(f"no compiler error line in {failed['summary']!r}")


@pytest.mark.xfail(
    strict=True,
    raises=Reproduced,
    reason=(
        "build.py:BuildResult.summary turns output with no compiler verdict into "
        "'build failed: 0 error(s), 0 warning(s)', dropping tModLoader's own "
        "reason - the zero-error compile failure the timeout fix removed, "
        "still reachable by every other no-verdict output"
    ),
)
def test_a_build_that_never_reached_the_compiler_says_why(monkeypatch):
    """No success line means the compiler never reported - a missing source
    directory, a launcher error. Reporting that as zero compile errors is
    the confidently-wrong sentence this repo already removed once, for
    timeouts; the reason tModLoader printed is the only evidence and must
    survive into the summary."""
    monkeypatch.setattr(server_mod, "_cfg", lambda: _CFG)

    # Positive control: a build that DOES reach the compiler reports the
    # compiler's own verdict.
    monkeypatch.setattr(build_mod.subprocess, "run", _completed(CLEAN_BUILD))
    assert server_mod.build_mod()["summary"] == (
        "Compilation finished with 0 errors and 0 warnings"
    )

    monkeypatch.setattr(build_mod.subprocess, "run", _completed("", NO_VERDICT))
    got = server_mod.build_mod()

    # The verdict itself is right - this is not success - and the game was
    # not open; neither is the defect.
    assert got["ok"] is False
    assert got["game_was_open"] is False
    summary = got["summary"]
    if "Could not find mod source directory" not in summary or "0 error(s)" in summary:
        raise Reproduced(f"tModLoader's reason is not in {summary!r}")


# ---- the API indexer's steps: failing LOUD with what was said ---------------


def test_a_failed_indexer_step_carries_its_code_and_the_end_of_its_output(
    monkeypatch,
):
    """The output is the only part anyone can act on. It is capped at the LAST
    2000 characters - the end is where a build says why it stopped - and
    stdout comes before stderr, as the process wrote them."""
    head = "H" * 3000
    tail_ = "T" * 1990
    monkeypatch.setattr(
        api_mod.subprocess,
        "run",
        _completed(stdout=head, stderr=tail_ + " CS1002\n\n", returncode=3),
    )

    with pytest.raises(api_mod.ApiError) as failed:
        api_mod._run(["dotnet", "build"], timeout=5.0, what="building the indexer")

    shown = ("H" * 3000 + "T" * 1990 + " CS1002")[-2000:]
    assert str(failed.value) == f"building the indexer failed (3):\n{shown}"
    assert shown.endswith("T CS1002") and shown.startswith("HHH")

    # Positive control: exit 0 is silent success.
    monkeypatch.setattr(api_mod.subprocess, "run", _completed("all good"))
    assert api_mod._run(["dotnet", "build"], timeout=5.0, what="x") is None


def test_an_indexer_step_that_cannot_start_or_finish_says_which(monkeypatch):
    def missing(command, *args, **kwargs):
        raise FileNotFoundError(2, "No such file or directory", command[0])

    monkeypatch.setattr(api_mod.subprocess, "run", missing)
    with pytest.raises(api_mod.ApiError) as no_start:
        api_mod._run(["/no/dotnet", "x"], timeout=5.0, what="indexing the API")
    assert str(no_start.value) == (
        "indexing the API could not start: [Errno 2] No such file or "
        "directory: '/no/dotnet'"
    )

    def hang(command, *args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=command, timeout=kwargs["timeout"])

    monkeypatch.setattr(api_mod.subprocess, "run", hang)
    with pytest.raises(api_mod.ApiError) as timed_out:
        api_mod._run(["dotnet", "x"], timeout=7.4, what="indexing the API")
    assert str(timed_out.value) == "indexing the API did not finish within 7s"

    # Positive control.
    monkeypatch.setattr(api_mod.subprocess, "run", _completed(""))
    assert api_mod._run(["dotnet", "x"], timeout=5.0, what="indexing the API") is None
