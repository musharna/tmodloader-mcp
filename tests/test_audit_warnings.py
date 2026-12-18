"""Warnings hygiene: the public paths run with warnings treated as errors.

The suite already passes under `-W error`, which proves less than it seems. A
warning raised inside `__del__` (every ResourceWarning about an unwaited child
or an unclosed file) is unraisable, so `-W error` cannot turn it into a
failure. A SyntaxWarning about an escape sequence fires only when a module is
COMPILED, and a cached .pyc hides it. A module pytest has already imported
cannot warn at import time again. And PEP 597's EncodingWarning fires only
under `-X warn_default_encoding`, which no run here sets, so every text
decode that uses the host's locale codec instead of the one the bytes were
written in goes unflagged.

So each check here records warnings itself (`_recorded`, with a `gc.collect`
so `__del__` warnings land inside the window), compiles from source, imports
in a fresh interpreter, or runs a real child process. Each passing check pins
exact values as its positive control. Each strict xfail is a bug this audit
reproduced; its reason says what is wrong. The PR body has the details.

Stand-in executables are shell scripts in `tmp_path`. Nothing here starts the
MCP server's transport, tModLoader or `live_capture_check.py`.
"""

from __future__ import annotations

import asyncio
import gc
import json
import locale
import os
import signal
import subprocess
import sys
import textwrap
import time
import warnings
import zipfile
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from tmodloader_mcp import api, build, inventory, logs, saves
from tmodloader_mcp import server as server_mod
from tmodloader_mcp import session as session_mod
from tmodloader_mcp.config import Config


class Reproduced(AssertionError):
    """Raised ONLY by the check that reproduces a recorded bug.

    The strict xfails name it as `raises=`, so an ordinary assertion in the
    same test - a command line, a pid, a control - that breaks is a real
    failure, not one more sighting of the known bug.
    """


def _no_resource_warning(seen: list[str]) -> None:
    leaked = [w for w in seen if w.startswith("ResourceWarning")]
    if leaked:
        raise Reproduced(f"spawned children were dropped while running: {leaked}")


SRC = Path(session_mod.__file__).resolve().parent

#: Every module in the package. Written out rather than globbed so a module
#: added later is a deliberate change here, not one this file passes without
#: compiling.
MODULES = (
    "__init__",
    "api",
    "build",
    "captures",
    "commands",
    "config",
    "diag",
    "heartbeat",
    "inventory",
    "logs",
    "saves",
    "server",
    "session",
    "triggers",
)

#: What a cp850 console (the OEM code page of a Western European Windows)
#: writes for "Ungültiger Parameter". The 0x81 is `ü`, and it is not valid
#: UTF-8 at any position.
CP850_ERROR = "Ungültiger Parameter".encode("cp850")


def _recorded(action):
    """Run `action`; return (its result, every warning it raised, as text).

    "always" rather than "error": a warning raised as an exception inside
    `__del__` is swallowed as unraisable, so only a RECORDING filter sees it.
    The `gc.collect()` is inside the window so a finalizer that warns does so
    here and not in a later test.
    """
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        result = action()
        gc.collect()
    return result, [f"{w.category.__name__}: {w.message}" for w in seen]


def _script(path: Path, body: str) -> Path:
    """An executable POSIX shell script: a real process for a real spawn."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + textwrap.dedent(body), encoding="utf-8")
    path.chmod(0o755)
    return path


def _config(tmp_path: Path) -> Config:
    tml = tmp_path / "tml"
    save = tmp_path / "save"
    source = tmp_path / "src" / "Biomancy"
    for folder in (tml, save, source):
        folder.mkdir(parents=True, exist_ok=True)
    return Config(
        tml_dir=tml,
        save_dir=save,
        mod_source=source,
        mod_source_win=r"C:\src\Biomancy",
        mod_name="Biomancy",
        world_win=None,
        taskkill=tmp_path / "taskkill.exe",
        tasklist=tmp_path / "tasklist.exe",
        powershell=tmp_path / "powershell.exe",
    )


def _env_for_server(tmp_path: Path, monkeypatch) -> Config:
    """An environment `server._cfg()` accepts, every path under `tmp_path`."""
    cfg = _config(tmp_path)
    (cfg.tml_dir / "tModLoader.dll").write_bytes(b"MZ not really")
    (cfg.mod_source / "build.txt").write_text("version = 0.1\n", encoding="utf-8")
    for tool in (cfg.taskkill, cfg.tasklist, cfg.powershell):
        tool.write_bytes(b"")
    env = {
        "TMODLOADER_DIR": str(cfg.tml_dir),
        "TMODLOADER_SAVE_DIR": str(cfg.save_dir),
        "TMODLOADER_MOD_SOURCE": str(cfg.mod_source),
        "TMODLOADER_MOD_SOURCE_WIN": cfg.mod_source_win,
        "TMODLOADER_TASKKILL": str(cfg.taskkill),
        "TMODLOADER_TASKLIST": str(cfg.tasklist),
        "TMODLOADER_POWERSHELL": str(cfg.powershell),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
    }
    for name in [n for n in os.environ if n.startswith("TMODLOADER_")]:
        monkeypatch.delenv(name)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return cfg


def _reap(pid: int) -> None:
    """Kill and reap a stand-in game process this test spawned."""
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        os.waitpid(pid, 0)
    except ChildProcessError:
        pass


def _await_file(path: Path, budget: float = 10.0) -> str:
    """The text of a file a child process writes, once it has written it."""
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        if path.is_file() and path.read_text(encoding="utf-8").strip():
            return path.read_text(encoding="utf-8").strip()
        time.sleep(0.05)
    raise AssertionError(f"{path} was never written")


def _utf8_host() -> None:
    """The decode bugs below are about a UTF-8 host reading non-UTF-8 bytes."""
    if locale.getencoding().lower().replace("-", "") != "utf8" and not (
        sys.flags.utf8_mode
    ):
        pytest.skip("the decode bugs reproduce on a UTF-8 host only")


# ---- the trap itself -------------------------------------------------------


def test_the_recorder_sees_finalizer_and_ordinary_warnings(tmp_path):
    """Seen to fail: the recorder catches what `-W error` cannot.

    An unclosed file warns from `__del__`, which `-W error` cannot raise. If
    `_recorded` missed it, every "no warnings" assertion below would be
    vacuous.
    """
    leaked = tmp_path / "leaked.txt"
    leaked.write_text("x", encoding="utf-8")

    def leak_a_handle():
        handle = open(leaked, encoding="utf-8")  # noqa: SIM115 - the point
        return handle.read()

    def deprecated():
        warnings.warn("old", DeprecationWarning, stacklevel=1)
        return 7

    value, seen = _recorded(leak_a_handle)
    assert value == "x"
    assert len(seen) == 1
    assert seen[0].startswith("ResourceWarning: unclosed file <_io.TextIOWrapper")

    assert _recorded(deprecated) == (7, ["DeprecationWarning: old"])
    # Positive control: a clean action records nothing.
    assert _recorded(lambda: leaked.read_text(encoding="utf-8")) == ("x", [])


# ---- compile and import time -----------------------------------------------


def test_every_module_compiles_from_source_with_no_warning():
    """SyntaxWarning and DeprecationWarning at COMPILE time, which a cached .pyc
    hides from every import-based check.

    The bad snippet is the positive control: it shows this call does raise on
    an invalid escape, so a clean pass over the package means something.
    """
    present = sorted(p.stem for p in SRC.glob("*.py"))
    assert present == sorted(MODULES)

    compiled = []
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        for name in MODULES:
            path = SRC / f"{name}.py"
            compile(path.read_text(encoding="utf-8"), str(path), "exec")
            compiled.append(name)

        # compile() reports a SyntaxWarning promoted to an error as SyntaxError.
        # 3.12 and 3.13 word it "invalid escape sequence '\d'"; 3.14 says
        # '"\d" is an invalid escape sequence'.
        with pytest.raises(
            SyntaxError,
            match=r"""invalid escape sequence '\\d'|"\\d" is an invalid escape sequence""",
        ):
            compile('pattern = "\\d+"\n', "<control>", "exec")

    assert compiled == list(MODULES)


def test_every_module_imports_clean_in_a_fresh_dev_mode_interpreter():
    """Import-time warnings, which this pytest process has already lived past.

    `-X dev` turns on ResourceWarning and the default-hidden deprecations; `-W
    error` makes any of them fatal. `-B` keeps the run from writing a .pyc.
    The second run is the control: one deprecated call under the same flags
    must exit non-zero, or this check could not fail.
    """
    imports = "; ".join(f"import tmodloader_mcp.{m}" for m in MODULES[1:])
    flags = [sys.executable, "-B", "-X", "dev", "-W", "error"]

    clean = subprocess.run(
        [*flags, "-c", f"{imports}; print('imported')"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert (clean.returncode, clean.stdout, clean.stderr) == (0, "imported\n", "")

    control = subprocess.run(
        [
            *flags,
            "-c",
            "import warnings; warnings.warn('control', DeprecationWarning)",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert control.returncode == 1
    assert "DeprecationWarning: control" in control.stderr


# ---- the MCP surface, in process -------------------------------------------


def test_the_mcp_dispatcher_lists_and_calls_tools_without_a_warning(
    tmp_path, monkeypatch
):
    """The SDK's own paths (schema build, argument validation, result
    conversion, the ToolError wrap) are where a library DeprecationWarning or
    FutureWarning would come from. They run in process here through
    `MCPServer.list_tools` and `call_tool`. No transport is started.

    Exact tool names and an exact answer are the positive control. The empty
    query is the refusal path, and it has to come back as a ToolError carrying
    the module's own text.
    """
    cfg = _env_for_server(tmp_path, monkeypatch)
    index = api.index_path_for(cfg)
    index.parent.mkdir(parents=True)
    index.write_text(
        "Terraria.Main.raining\tfield\tSystem.Boolean\n"
        "Terraria.Main.maxRaining\tfield\tSystem.Single\n",
        encoding="utf-8",
    )

    async def drive():
        names = sorted(t.name for t in await server_mod.mcp.list_tools())
        answer = await server_mod.mcp.call_tool(
            "api_search", {"query": "raining", "limit": 5}
        )
        try:
            await server_mod.mcp.call_tool("api_search", {"query": "  "})
        except ToolError as refused:
            refusal = str(refused)
        else:  # pragma: no cover - the assertion below reports it
            refusal = None
        return names, answer, refusal

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        (names, answer, refusal), seen = _recorded(lambda: asyncio.run(drive()))

    assert seen == []
    assert names == [
        "api_search", "build_mod", "captures", "commands", "diag", "heartbeat",
        "inventory", "join", "launch", "log_files", "log_since", "log_watch",
        "logs", "prune_captures", "read_capture", "restart", "save_restore",
        "save_snapshot", "save_snapshots", "shot", "status", "stop", "trigger",
        "wait_until",
    ]  # fmt: skip
    assert answer.is_error is False
    assert answer.structured_content == {
        "matches": [
            {"path": "Terraria.Main.raining", "kind": "field", "type": "System.Boolean"},
            {"path": "Terraria.Main.maxRaining", "kind": "field", "type": "System.Single"},
        ],
        "indexed": 2,
        "truncated": False,
    }  # fmt: skip
    assert refusal == (
        "Error executing tool api_search: search needs something to look for. "
        "An empty query matches all 36,000 members, which is the index rather "
        "than an answer"
    )


# ---- file-handling readers -------------------------------------------------


def test_the_file_readers_close_what_they_open(tmp_path):
    """The readers that open files and archives (logs current and previous,
    snapshot take/list/restore, the world listing), each with a `gc.collect`
    in the window so an unclosed handle would show up as a ResourceWarning.
    """
    cfg = _config(tmp_path)
    log_dir = logs.directory(cfg.tml_dir)
    (log_dir / logs.ARCHIVE_DIR).mkdir(parents=True)
    (log_dir / "client.log").write_text("now: ready\n", encoding="utf-8")
    with zipfile.ZipFile(log_dir / logs.ARCHIVE_DIR / "run-1.zip", "w") as old:
        old.writestr("client.log", "then: ready\n")

    worlds = cfg.save_dir / "Worlds"
    worlds.mkdir()
    (worlds / "Alpha.wld").write_bytes(b"world-v1")

    def round_trip():
        current = logs.read(cfg.tml_dir, "client.log")
        previous = logs.read(cfg.tml_dir, "client.log", previous=True)
        taken = saves.take(cfg, "before", pids=lambda c: set(), world="Alpha")
        (worlds / "Alpha.wld").write_bytes(b"world-v2")
        restored = saves.restore(cfg, "before", pids=lambda c: set())
        listed = [s.label for s in saves.listing(cfg)]
        found = [w.name for w in inventory.worlds(cfg.save_dir)]
        return current, previous, taken.files, restored.files, listed, found

    result, seen = _recorded(round_trip)

    assert seen == []
    current, previous, taken, restored, listed, found = result
    assert (current, previous) == ("now: ready\n", "then: ready\n")
    assert taken == ("Worlds/Alpha.wld",)
    assert restored == ("Worlds/Alpha.wld",)
    assert (worlds / "Alpha.wld").read_bytes() == b"world-v1"
    assert sorted(listed) == ["auto-before-restore", "before"]
    assert found == ["Alpha"]


# ---- bugs: spawned children dropped while running --------------------------


def _stand_in_game(cfg: Config, pid_dir: Path) -> None:
    """`cfg.dotnet` as a script that records its pid and argv, then stays up
    the way a game does. `exec` keeps the pid the one Popen spawned."""
    pid_dir.mkdir()
    _script(
        cfg.dotnet,
        f"""\
        echo "$*" > "{pid_dir}/$$"
        exec sleep 60
        """,
    )


def _spawned(pid_dir: Path, expected: int) -> dict[int, str]:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and len(list(pid_dir.iterdir())) < expected:
        time.sleep(0.05)
    return {int(p.name): _await_file(p) for p in pid_dir.iterdir()}


@pytest.mark.xfail(
    strict=True,
    raises=Reproduced,
    reason=(
        "session.launch drops both Popen objects while the game runs: a "
        "ResourceWarning per spawn, and under -W error the child is never "
        "queued for reaping"
    ),
)
def test_launch_keeps_hold_of_the_processes_it_spawns(tmp_path, monkeypatch):
    """`launch` spawns the server and the client with `subprocess.Popen(...)`
    as a bare statement (session.py:2235 and :2245). The Popen is freed while
    the game is still running, so CPython's `Popen.__del__` warns "subprocess
    N is still running". Under `-W error::ResourceWarning` that warning is
    raised inside `__del__` before the object is put on `subprocess._active`,
    so the child is never reaped and stays a zombie for the life of the
    server.

    Real children, so the warning is the interpreter's own. The positive
    control is the launch itself: both commands ran and the session owns the
    pid the process query reported.
    """
    cfg = _config(tmp_path)
    pid_dir = tmp_path / "spawned"
    _stand_in_game(cfg, pid_dir)

    queries = iter([{}, {4808: "133"}])
    monkeypatch.setattr(session_mod, "_pid_table", lambda c: next(queries))
    monkeypatch.setattr(session_mod, "_wait_ready", lambda *a, **k: None)

    try:
        started, seen = _recorded(
            lambda: session_mod.launch(
                cfg, "server_client", player="n43n", world=r"C:\W\Alpha.wld"
            )
        )
        children = _spawned(pid_dir, expected=2)
    finally:
        for pid in [int(p.name) for p in pid_dir.iterdir()]:
            _reap(pid)

    assert started.started == {4808}
    assert started.stamps == {4808: "133"}
    assert sorted(children.values()) == [
        "tModLoader.dll -join 127.0.0.1 -port 7810 -player n43n",
        (
            r"tModLoader.dll -server -world C:\W\Alpha.wld -players 4 -port 7810 "
            "-noupnp -lang en-US"
        ),
    ]
    _no_resource_warning(seen)


@pytest.mark.xfail(
    strict=True,
    raises=Reproduced,
    reason=(
        "session.join drops its Popen while the client runs: a ResourceWarning, "
        "and under -W error the child is never queued for reaping"
    ),
)
def test_join_keeps_hold_of_the_client_it_spawns(tmp_path, monkeypatch):
    """The same bare `subprocess.Popen(...)` at session.py:2378, for a second
    client. The control: the join succeeded, the joined client ran with the
    expected command, and the session recorded its pid and name.
    """
    cfg = _config(tmp_path)
    pid_dir = tmp_path / "spawned"
    _stand_in_game(cfg, pid_dir)
    running = session_mod.Session(
        cfg=cfg, mode="server_client", port=7810, player="n43n", world="Alpha"
    )

    queries = iter([{}, {4900: "140"}])
    monkeypatch.setattr(session_mod, "_pid_table", lambda c: next(queries))
    monkeypatch.setattr(session_mod, "_client_is_ready", lambda c, p: True)

    try:
        joined, seen = _recorded(
            lambda: session_mod.join(cfg, running, "tst2", timeout=5)
        )
        children = _spawned(pid_dir, expected=1)
    finally:
        for pid in [int(p.name) for p in pid_dir.iterdir()]:
            _reap(pid)

    assert joined.started == {4900}
    assert joined.joined == ["tst2"]
    assert list(children.values()) == [
        "tModLoader.dll -join 127.0.0.1 -port 7810 -player tst2"
    ]
    _no_resource_warning(seen)


# ---- bugs: text decoded with the locale codec, strictly --------------------


@pytest.mark.xfail(
    strict=True,
    raises=UnicodeDecodeError,
    reason=(
        "session._pid_table decodes PowerShell output strictly in the locale "
        "codec: one OEM-code-page byte raises UnicodeDecodeError instead of "
        "returning None"
    ),
)
def test_a_pid_query_with_undecodable_output_reads_as_a_broken_query(tmp_path):
    """`_pid_table` (session.py:248) runs PowerShell with `text=True` and no
    `encoding`/`errors`, the call `-X warn_default_encoding` flags. Its
    contract is None for a query that did not work, and every caller relies on
    it. Windows PowerShell writes redirected errors in the console's OEM code
    page, so a localized error such as cp850 "Ungültiger Parameter" is not
    UTF-8. The decode then raises UnicodeDecodeError, which is a ValueError,
    not the OSError/SubprocessError the function catches. The error escapes,
    including from `launch`'s unwind, where it replaces the original failure
    before `stop` can run.

    Positive control first: a working query parses to its exact table.
    """
    _utf8_host()
    cfg = _config(tmp_path)

    _script(cfg.powershell, 'printf "4808 133\\n42224 134\\n"\n')
    assert session_mod._pid_table(cfg) == {4808: "133", 42224: "134"}

    octal = "".join(f"\\{b:03o}" for b in CP850_ERROR)
    _script(cfg.powershell, f'printf "{octal}\\n" >&2\nexit 1\n')
    assert session_mod._pid_table(cfg) is None


def test_a_build_whose_output_is_not_utf8_still_reports_its_counts(tmp_path):
    """`build` (build.py:118) runs tModLoader's Windows dotnet with
    `text=True` and no `encoding`/`errors`. It catches only TimeoutExpired, so
    one byte of OEM-code-page output (a path under a non-ASCII user name, a
    localized message) raises UnicodeDecodeError. At the tool layer that is a
    ValueError, so `build_mod` answers with the codec's message instead of the
    compile result.

    Positive control first: the same stand-in with ASCII output gives the
    exact counts.
    """
    _utf8_host()
    cfg = _config(tmp_path)
    success = "Compilation finished with 0 errors and 2 warnings"

    _script(cfg.dotnet, f'printf "Building Biomancy\\n{success}\\n"\n')
    assert build.build(cfg, timeout=30) == build.BuildResult(
        ok=True,
        errors=0,
        warnings=2,
        game_was_open=False,
        output=f"Building Biomancy\n{success}\n",
    )

    octal = "".join(f"\\{b:03o}" for b in "C:\\Users\\Jürgen".encode("cp850"))
    _script(cfg.dotnet, f'printf "Building {octal}\\n{success}\\n"\n')
    result = build.build(cfg, timeout=30)
    assert (result.ok, result.errors, result.warnings) == (True, 0, 2)


_API_SEARCH_PROBE = """\
import json, sys
from tmodloader_mcp import server
try:
    out = server.api_search(json.loads(sys.argv[1]))
    print(json.dumps({"ok": [m["path"] for m in out["matches"]]}))
except Exception as exc:
    print(json.dumps({"error": type(exc).__name__ + ": " + str(exc)}))
"""


def test_api_search_reads_the_index_in_the_encoding_it_was_written_in(
    tmp_path, monkeypatch
):
    """The indexer (tools/ApiIndex, `File.WriteAllText`) writes UTF-8.
    `api_search` read it with a bare `read_text()`, which is the locale's codec
    and the EncodingWarning this audit is about (fixed on master; this pins it). `logs.read`
    already names the rule this breaks: "the default is the locale's, and a log
    read differently on two machines is a diff nobody can explain".

    Run in a fresh interpreter under LC_ALL=C with UTF-8 mode off, the one
    non-UTF-8 locale this host has. Under it the whole index fails to decode,
    so the search errors on the ASCII member too.

    Positive control: the same locale and an ASCII-only index give the exact
    match.
    """
    cfg = _env_for_server(tmp_path, monkeypatch)
    index = api.index_path_for(cfg)
    index.parent.mkdir(parents=True)
    probe = tmp_path / "probe.py"
    probe.write_text(_API_SEARCH_PROBE, encoding="utf-8")

    def search(query: str) -> dict:
        env = {**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0"}
        env.pop("LANG", None)
        # The query travels as ASCII JSON: under this locale a non-ASCII
        # argv is decoded with surrogateescape, which would change the QUERY
        # and make the search miss for a reason that is not the index.
        done = subprocess.run(
            [sys.executable, "-X", "utf8=0", str(probe), json.dumps(query)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=120,
            check=True,
        )
        return json.loads(done.stdout)

    ascii_only = "Terraria.Main.raining\tfield\tSystem.Boolean\n"
    index.write_text(ascii_only, encoding="utf-8")
    assert search("raining") == {"ok": ["Terraria.Main.raining"]}

    index.write_text(
        ascii_only + "Terraria.Localization.Überschrift\tfield\tSystem.String\n",
        encoding="utf-8",
    )
    assert search("raining") == {"ok": ["Terraria.Main.raining"]}
    assert search("Überschrift") == {"ok": ["Terraria.Localization.Überschrift"]}
