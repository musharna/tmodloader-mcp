"""Audit: what a caller sees when an external tool or an optional file is absent.

Three things outside Python are needed here, and none is installed by `pip`:

- tModLoader's OWN runtime, `<install>/dotnet/dotnet.exe`, which `build_mod`,
  `launch` and `join` spawn. `config.check` asks for the install directory and
  `tModLoader.dll`, never for this file.
- A .NET SDK plus the `tools/ApiIndex` project, for `api_search` only.
- Windows' process tools (`powershell.exe`, `taskkill.exe`, `tasklist.exe`).

A missing one should come back as a refusal the MCP layer passes through - a
`RuntimeError`/`ValueError` (see `server._REFUSALS`) naming the missing thing -
not as a raw `OSError`, which `_surfaces_refusals` deliberately leaves alone and
the SDK then reports as "Error executing tool <name>" with the reason dropped.

REAL EXECUTION THROUGHOUT. The stand-ins for the Windows executables are real
shell scripts run by the real `subprocess` calls, and the missing ones are
really missing, so `Popen` and `shutil.which` decide - not a monkeypatch of
either. The wheel test builds and installs the actual wheel.

Each known bug is a strict xfail whose `raises=` names the exact exception the
bug produces, so a positive control that breaks for another reason fails the
test outright instead of hiding inside the expected failure.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from tmodloader_mcp import api
from tmodloader_mcp import config as config_mod
from tmodloader_mcp import server as server_mod
from tmodloader_mcp import session as session_mod
from tmodloader_mcp.session import Session, SessionError

ROOT = Path(__file__).resolve().parent.parent

WORLD = r"C:\Worlds\Fake.wld"

#: `api._dotnet`'s refusal, verbatim: the message a caller with no SDK must get.
NO_SDK = (
    "no dotnet SDK on PATH, and the API index is built by a small C# tool "
    "(tools/ApiIndex). Install the .NET 8 SDK, or answer the question with "
    "a build instead - the compiler is exact about signatures."
)

#: `session._tml_pids`'s refusal, verbatim.
QUERY_FAILED = (
    "the tModLoader process query failed, so whether a game is "
    "running is unknown. Nothing was acted on. Check that "
    "powershell.exe is reachable from this environment and retry."
)


def _script(path: Path, body: str) -> Path:
    """A real executable: `#!/bin/sh` plus `body`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + textwrap.dedent(body))
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


@pytest.fixture
def install(tmp_path, monkeypatch):
    """An install `config.check` accepts, with every Windows tool a real script.

    The process query prints nothing (no game running) and exits 0. The
    bundled `dotnet.exe` is deliberately NOT created: each test adds it when
    its positive control needs it, so its absence is the default state.
    """
    for name in list(os.environ):
        if name.startswith("TMODLOADER_"):
            monkeypatch.delenv(name)

    tml = tmp_path / "tml"
    tml.mkdir()
    (tml / "tModLoader.dll").write_bytes(b"")
    save = tmp_path / "save"
    save.mkdir()
    mod = tmp_path / "Fakemod"
    mod.mkdir()
    (mod / "build.txt").write_text("version = 0.1\n")

    win = tmp_path / "win"
    ps = _script(win / "powershell.exe", "exit 0\n")
    taskkill = _script(win / "taskkill.exe", "exit 0\n")
    tasklist = _script(win / "tasklist.exe", "exit 0\n")

    env = {
        "TMODLOADER_DIR": str(tml),
        "TMODLOADER_SAVE_DIR": str(save),
        "TMODLOADER_MOD_SOURCE": str(mod),
        "TMODLOADER_MOD_SOURCE_WIN": r"C:\Mods\Fakemod",
        "TMODLOADER_WORLD_WIN": WORLD,
        "TMODLOADER_POWERSHELL": str(ps),
        "TMODLOADER_TASKKILL": str(taskkill),
        "TMODLOADER_TASKLIST": str(tasklist),
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    # Module-global server state; monkeypatch puts the originals back.
    monkeypatch.setattr(server_mod, "_session", None)
    monkeypatch.setattr(server_mod, "_last_world", None)

    cfg = config_mod.load()
    assert config_mod.check(cfg) == [], "the fixture itself must be a usable config"
    assert not cfg.dotnet.exists()
    return cfg


def _bundled_dotnet(cfg, body: str) -> Path:
    return _script(cfg.dotnet, body)


# ---- tModLoader's bundled runtime is absent ---------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=FileNotFoundError,
    reason="build.build() spawns <TMODLOADER_DIR>/dotnet/dotnet.exe unchecked, "
    "and config.check never asks for it, so build_mod leaks FileNotFoundError",
)
def test_build_mod_without_the_bundled_dotnet_refuses_by_name(install, tmp_path):
    """`build_mod` on an install that `config.check` accepts but that has no
    `dotnet/dotnet.exe` (a copy that has never been started, or a pruned one).

    The caller should get a refusal naming the file. It gets `FileNotFoundError`
    out of `subprocess.run`, which `_surfaces_refusals` does not convert, so
    over MCP the reason is replaced by "Error executing tool build_mod".
    """
    cfg = install
    calls = tmp_path / "dotnet-args.txt"

    # POSITIVE CONTROL: with the runtime present, the same call builds, and the
    # real subprocess was handed the documented argv in the install directory.
    _bundled_dotnet(
        cfg,
        f"""\
        printf '%s|' "$(pwd)" "$@" > '{calls}'
        echo 'Compilation finished with 0 errors and 2 warnings'
        """,
    )
    built = server_mod.build_mod(timeout=60.0)
    assert built == {
        "ok": True,
        "errors": 0,
        "warnings": 2,
        "game_was_open": False,
        "summary": "Compilation finished with 0 errors and 2 warnings",
    }
    assert calls.read_text() == (
        f"{cfg.tml_dir}|tModLoader.dll|-server|-build|C:\\Mods\\Fakemod|"
    )

    # THE BUG: the same install without the runtime.
    cfg.dotnet.unlink()
    with pytest.raises(ToolError) as refused:
        server_mod.build_mod(timeout=60.0)
    assert str(cfg.dotnet) in str(refused.value)


@pytest.mark.xfail(
    strict=True,
    raises=FileNotFoundError,
    reason="session.launch() Popen()s <TMODLOADER_DIR>/dotnet/dotnet.exe "
    "unchecked, so launch leaks FileNotFoundError instead of a SessionError",
)
def test_launch_without_the_bundled_dotnet_refuses_by_name(install, monkeypatch):
    """`launch` on an install with no `dotnet/dotnet.exe`.

    `Popen` raises, the unwind runs (and finds nothing to kill), and the raw
    `FileNotFoundError` is re-raised past `_surfaces_refusals`.
    """
    cfg = install
    # Readiness is not what is under test: the game never runs here.
    monkeypatch.setattr(session_mod, "_wait_ready", lambda *a, **k: None)

    # POSITIVE CONTROL: the runtime present, the spawn succeeds and the
    # session is recorded with the configured world.
    _bundled_dotnet(cfg, "exit 0\n")
    out = server_mod.launch(timeout=5.0)
    assert out == {
        "mode": "server_client",
        "port": 7810,
        "player": "n43n",
        "world": WORLD,
        "started_pids": [],
    }
    monkeypatch.setattr(server_mod, "_session", None)

    # THE BUG.
    cfg.dotnet.unlink()
    with pytest.raises(ToolError) as refused:
        server_mod.launch(timeout=5.0)
    assert str(cfg.dotnet) in str(refused.value)
    assert server_mod._session is None


@pytest.mark.xfail(
    strict=True,
    raises=FileNotFoundError,
    reason="session.join() Popen()s <TMODLOADER_DIR>/dotnet/dotnet.exe "
    "unchecked, so join leaks FileNotFoundError instead of a SessionError",
)
def test_join_without_the_bundled_dotnet_refuses_by_name(install, monkeypatch):
    """`join` into a running session after the runtime has gone (a tModLoader
    update or a Steam "verify files" mid-session rewrites that directory)."""
    cfg = install
    running = Session(
        cfg=cfg, mode="server_client", port=7810, player="n43n", world=WORLD
    )
    monkeypatch.setattr(server_mod, "_session", running)
    monkeypatch.setattr(session_mod, "_client_is_ready", lambda c, p: True)

    # POSITIVE CONTROL.
    _bundled_dotnet(cfg, "exit 0\n")
    assert server_mod.join("second", timeout=5.0) == {
        "player": "second",
        "joined": ["second"],
        "started_pids": [],
    }

    # THE BUG.
    cfg.dotnet.unlink()
    with pytest.raises(ToolError) as refused:
        server_mod.join("third", timeout=5.0)
    assert str(cfg.dotnet) in str(refused.value)
    assert running.joined == ["second"]


# ---- Windows' process tools are absent --------------------------------------


def test_missing_process_tools_are_refused_by_name_before_anything_spawns(
    install, tmp_path, monkeypatch
):
    """`config.check` names every missing Windows tool in ONE problem, and the
    tool refuses through `_cfg` before any process is started."""
    cfg = install
    spawned = tmp_path / "spawned"
    _bundled_dotnet(cfg, f"touch '{spawned}'\n")
    monkeypatch.setattr(session_mod, "_wait_ready", lambda *a, **k: None)

    cfg.powershell.unlink()
    cfg.taskkill.unlink()
    with pytest.raises(ToolError) as refused:
        server_mod.launch(timeout=5.0)
    assert str(refused.value) == (
        "configuration is unusable:\n  - cannot reach Windows' own process "
        f"tools: TMODLOADER_TASKKILL ({cfg.taskkill}); TMODLOADER_POWERSHELL "
        f"({cfg.powershell}). This harness drives a WINDOWS tModLoader from "
        "WSL2 - it lists and kills game processes through tasklist.exe and "
        "taskkill.exe, and builds through a Windows path. A native Linux or "
        "macOS tModLoader cannot be driven by it as it stands. If this IS WSL "
        "and the tools are simply elsewhere, set the three variables named above."
    )
    assert not spawned.exists()
    assert server_mod._session is None

    # POSITIVE CONTROL: the tools back, the same call launches.
    _script(cfg.powershell, "exit 0\n")
    _script(cfg.taskkill, "exit 0\n")
    assert server_mod.launch(timeout=5.0)["started_pids"] == []
    assert server_mod._session is not None


def test_a_process_query_that_cannot_start_is_a_refusal_not_no_games(install):
    """A powershell path that vanished after `check` ran (or never ran) must
    read as "unknown", never as "no tModLoader running"."""
    cfg = install

    # POSITIVE CONTROL: the real script's output is what is parsed.
    _script(cfg.powershell, "printf '4242 133000000000000000\\r\\n7 \\r\\n'\n")
    assert session_mod._pid_table(cfg) == {4242: "133000000000000000", 7: ""}
    assert session_mod._tml_pids(cfg) == {4242, 7}

    cfg.powershell.unlink()
    assert session_mod._pid_table(cfg) is None
    with pytest.raises(SessionError) as refused:
        session_mod._tml_pids(cfg)
    assert str(refused.value) == QUERY_FAILED


def test_stop_with_taskkill_gone_keeps_the_survivor_owned(install, tmp_path):
    """A kill that cannot even be issued leaves the process up, and `stop` must
    say so and keep the pid owned rather than release the session."""
    cfg = install
    alive = tmp_path / "game-alive"
    _script(
        cfg.powershell,
        f"if [ -f '{alive}' ]; then printf '4242 1330\\r\\n'; fi\n",
    )

    def running_session() -> Session:
        alive.write_text("")
        return Session(
            cfg=cfg,
            mode="server_client",
            port=7810,
            player="n43n",
            world=WORLD,
            started={4242},
            stamps={4242: "1330"},
        )

    # POSITIVE CONTROL: a taskkill that really ends the "game".
    _script(cfg.taskkill, f"rm -f '{alive}'\n")
    session = running_session()
    assert session_mod.stop(cfg, session, settle=2.0) == [4242]
    assert session.started == set()

    cfg.taskkill.unlink()
    session = running_session()
    with pytest.raises(SessionError) as refused:
        session_mod.stop(cfg, session, settle=1.0)
    assert str(refused.value).startswith(
        "taskkill was issued for [4242], but [4242] is still running 1s later. "
        "Those pids remain owned by this session"
    )
    assert session.started == {4242}
    assert alive.exists()


# ---- the .NET SDK and the indexer project, for api_search -------------------


def _no_sdk_env(tmp_path, monkeypatch) -> Path:
    """PATH, HOME and the working directory with no dotnet anywhere in them."""
    empty_bin = tmp_path / "bin"
    empty_bin.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.chdir(work)
    return work


def test_no_dotnet_sdk_anywhere_is_refused_with_the_install_hint(tmp_path, monkeypatch):
    """Real `shutil.which` over a real PATH: nothing found is the install hint,
    and each place the code documents is found when something is there."""
    _no_sdk_env(tmp_path, monkeypatch)

    with pytest.raises(api.ApiError) as refused:
        api._dotnet()
    assert str(refused.value) == NO_SDK

    # POSITIVE CONTROLS: the per-user install, then PATH ahead of it.
    user_sdk = _script(tmp_path / "home" / ".dotnet" / "dotnet", "exit 0\n")
    assert api._dotnet() == str(user_sdk)
    on_path = _script(tmp_path / "bin" / "dotnet", "exit 0\n")
    assert api._dotnet() == str(on_path)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="api._dotnet() also tests Path('dotnet').is_file() against the "
    "working directory, so a stray file named dotnet there stands in for an SDK",
)
def test_a_file_named_dotnet_in_the_working_directory_is_not_an_sdk(
    tmp_path, monkeypatch
):
    """With no SDK anywhere, a plain file called `dotnet` in the server's
    working directory turns the install hint into "could not start".

    `_dotnet` returns the bare name "dotnet" because `Path("dotnet")` resolves
    against the cwd, and `subprocess` then looks the bare name up on PATH,
    where it is not - so the caller is told the indexer "could not start" and
    never that there is no SDK.
    """
    work = _no_sdk_env(tmp_path, monkeypatch)
    tml = tmp_path / "tml"
    tml.mkdir()
    (tml / "tModLoader.dll").write_bytes(b"dll")
    cfg = config_mod.Config(
        tml_dir=tml,
        save_dir=tmp_path,
        mod_source=tmp_path,
        mod_source_win=None,
        mod_name="Fakemod",
        world_win=None,
        taskkill=tmp_path,
        tasklist=tmp_path,
        powershell=tmp_path,
    )

    def refusal() -> str:
        try:
            api.ensure_index(cfg)
        except api.ApiError as refused:
            return str(refused)
        return "<no refusal>"

    # POSITIVE CONTROL: the clean working directory gets the install hint.
    assert refusal() == NO_SDK

    (work / "dotnet").write_text("not an SDK")
    assert refusal() == NO_SDK


_PROBE = textwrap.dedent(
    """\
    import sys
    from pathlib import Path

    if len(sys.argv) > 2:
        sys.path.insert(0, sys.argv[2])
    from tmodloader_mcp import api, config

    print(api.__file__)
    tml = Path(sys.argv[1])
    cfg = config.Config(
        tml_dir=tml, save_dir=tml, mod_source=tml, mod_source_win=None,
        mod_name="Fakemod", world_win=None, taskkill=tml, tasklist=tml,
        powershell=tml,
    )
    try:
        api.ensure_index(cfg)
    except api.ApiError as refused:
        print(refused)
    else:
        print("<no refusal>")
    """
)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="the wheel ships src/tmodloader_mcp only, so an installed "
    "api_search cannot find tools/ApiIndex even with a .NET SDK present",
)
def test_api_search_from_the_installed_wheel_can_find_its_indexer(tmp_path):
    """Build the real wheel, install it into a real venv, and ask
    `ensure_index` from there with no SDK reachable.

    From the source checkout that answer is `NO_SDK`: the indexer project was
    found, and the SDK is the only missing piece, which is what the README
    promises ("A .NET SDK, for `api_search` only"). From the wheel - how the
    README says to install (`uv tool install`, `pip install`, `uvx`) - the
    answer is "the indexer is missing from <venv>/lib/pythonX.Y/tools/ApiIndex",
    which installing an SDK cannot fix.
    """
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("needs uv to build and install the wheel")

    tml = tmp_path / "tml"
    tml.mkdir()
    (tml / "tModLoader.dll").write_bytes(b"dll")
    for name in ("bin", "home", "work"):
        (tmp_path / name).mkdir()
    probe_env = {
        "PATH": str(tmp_path / "bin"),
        "HOME": str(tmp_path / "home"),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
    }

    def probe(python: str, *extra: str) -> list[str]:
        done = subprocess.run(
            [python, "-I", "-c", _PROBE, str(tml), *extra],
            cwd=tmp_path / "work",
            env=probe_env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        return done.stdout.strip().split("\n", 1)

    # POSITIVE CONTROL: the source checkout finds its indexer.
    source_file, source_answer = probe(sys.executable, str(ROOT / "src"))
    assert Path(source_file) == ROOT / "src" / "tmodloader_mcp" / "api.py"
    assert source_answer == NO_SDK

    dist = tmp_path / "dist"
    venv = tmp_path / "venv"
    for step in (
        [uv, "build", str(ROOT), "--wheel", "--out-dir", str(dist)],
        [uv, "venv", "--python", sys.executable, str(venv)],
    ):
        subprocess.run(step, capture_output=True, timeout=600, check=True)
    (wheel,) = dist.glob("tmodloader_mcp-*.whl")
    python = str(venv / "bin" / "python")
    subprocess.run(
        [uv, "pip", "install", "--python", python, "--no-deps", str(wheel)],
        capture_output=True,
        timeout=600,
        check=True,
    )

    wheel_file, wheel_answer = probe(python)
    assert Path(wheel_file).is_relative_to(venv), "probed the checkout, not the wheel"
    assert not wheel_answer.startswith("the indexer is missing from"), wheel_answer
    assert wheel_answer == NO_SDK
