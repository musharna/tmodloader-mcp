"""Golden outputs: the exact text and shapes the tools hand back.

Every expected string below was written from the source that renders it, not
copied from a run: a golden test that pins whatever the code printed would
pass on every bug it was meant to catch. Each test carries its positive
control, so a refusal pinned here sits beside the legitimate call that still
succeeds.

A test marked `xfail(strict=True)` reproduces a real defect in the current
code. Its reason names the defect; when the source is fixed the test starts
passing, strict xfail turns that into a failure, and the marker comes off.

Unit tests only: nothing here starts a game, a server process or dotnet.
"""

from __future__ import annotations

import json
import os
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from plr_fixture import plr_bytes

from tmodloader_mcp import build as build_mod
from tmodloader_mcp import captures as captures_mod
from tmodloader_mcp import commands as commands_mod
from tmodloader_mcp import config as config_mod
from tmodloader_mcp import heartbeat as heartbeat_mod
from tmodloader_mcp import inventory as inventory_mod
from tmodloader_mcp import logs as logs_mod
from tmodloader_mcp import saves as saves_mod
from tmodloader_mcp import server as server_mod
from tmodloader_mcp import session as session_mod
from tmodloader_mcp.diag import Diag
from tmodloader_mcp.session import Session, SessionError
from tmodloader_mcp.triggers import TriggerError, compose

#: A fixed "now" for every age this file renders. Ages are `now - mtime`, and
#: both sides are whole seconds, so the arithmetic is exact.
NOW = 1_700_000_000.0

#: What an unset required variable says, once per variable.
_UNSET = (
    "is not set, and has no default because every plausible value names "
    "somebody's own install"
)


# ---- fixtures ---------------------------------------------------------------


def _clear_env(monkeypatch) -> None:
    for name in list(os.environ):
        if name.startswith("TMODLOADER_"):
            monkeypatch.delenv(name)


@pytest.fixture
def install(tmp_path, monkeypatch):
    """A complete install that the REAL `config.load` + `check` accept.

    Built in the environment rather than handed to `_cfg` as an object, so the
    tools below are driven through the same path the server takes.
    """
    _clear_env(monkeypatch)
    tml = tmp_path / "tml"
    (tml / logs_mod.LOG_DIR).mkdir(parents=True)
    (tml / "tModLoader.dll").write_bytes(b"MZ")
    save = tmp_path / "save"
    save.mkdir()
    source = tmp_path / "Biomancy"
    source.mkdir()
    (source / "build.txt").write_text("displayName = Biomancy\n")
    tools = tmp_path / "win"
    tools.mkdir()
    for exe in ("tasklist.exe", "taskkill.exe", "powershell.exe"):
        (tools / exe).write_bytes(b"MZ")

    env = {
        "TMODLOADER_DIR": str(tml),
        "TMODLOADER_SAVE_DIR": str(save),
        "TMODLOADER_MOD_SOURCE": str(source),
        "TMODLOADER_MOD_SOURCE_WIN": r"C:\src\Biomancy",
        "TMODLOADER_TASKLIST": str(tools / "tasklist.exe"),
        "TMODLOADER_TASKKILL": str(tools / "taskkill.exe"),
        "TMODLOADER_POWERSHELL": str(tools / "powershell.exe"),
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(server_mod, "_session", None)
    monkeypatch.setattr(server_mod, "_last_world", None)
    assert config_mod.check(config_mod.load()) == [], "the fixture is not usable"
    return SimpleNamespace(root=tmp_path, tml=tml, save=save, source=source)


def _config(root: Path, *, world_win: str | None = None) -> config_mod.Config:
    """A hand-built Config whose paths need not exist."""
    return config_mod.Config(
        tml_dir=root / "tml",
        save_dir=root / "save",
        mod_source=root / "Biomancy",
        mod_source_win=r"C:\src\Biomancy",
        mod_name="Biomancy",
        world_win=world_win,
        taskkill=root / "taskkill.exe",
        tasklist=root / "tasklist.exe",
        powershell=root / "powershell.exe",
    )


def _write(path: Path, text: str, *, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _freeze_heartbeat_clock(monkeypatch) -> None:
    monkeypatch.setattr(heartbeat_mod, "time", SimpleNamespace(time=lambda: NOW))


def _readings(prompt: str) -> str:
    """The CURRENT READINGS block of `diagnose_silence`."""
    _, _, rest = prompt.partition("CURRENT READINGS\n\n")
    assert rest, f"no readings block in:\n{prompt}"
    return rest.partition("\n\nTHE TREE")[0]


# ---- heartbeat: which silence -----------------------------------------------

_ABSENT_DIAGNOSIS = (
    "no heartbeat on disk. The mod is not loaded, is not enabled in this "
    "install, or was built without the dev bridge. `build_mod` and the mod "
    "list say which."
)
_ANSWERS = "live, world loaded, bridge armed — this side can answer."
_NOT_ARMED = (
    "world is loaded but the trigger bridge is not armed, so commands will "
    "not be answered."
)


def _stale(seconds: str) -> str:
    return (
        f"heartbeat is stale ({seconds} old). The file survives the process, so "
        "this is a game that ran and is no longer running."
    )


@pytest.mark.parametrize(
    ("hb", "expected"),
    [
        (heartbeat_mod.Heartbeat("unknown", False, False, None, {}), _ABSENT_DIAGNOSIS),
        (
            heartbeat_mod.Heartbeat("unknown", True, False, None, {}),
            "heartbeat present but unreadable.",
        ),
        (
            heartbeat_mod.Heartbeat("client", True, False, 125.4, {"armed": True}),
            _stale("125s"),
        ),
        (
            heartbeat_mod.Heartbeat("client", True, True, 2.0, {"world-ready": False}),
            (
                "heartbeat is live but no world is loaded — still starting up. Nothing "
                "is wrong yet; wait, or raise the launch timeout."
            ),
        ),
        (
            # The STRING "True" is not a loaded world: only a parsed bool is.
            heartbeat_mod.Heartbeat("client", True, True, 2.0, {"world-ready": "True"}),
            (
                "heartbeat is live but no world is loaded — still starting up. Nothing "
                "is wrong yet; wait, or raise the launch timeout."
            ),
        ),
        (
            heartbeat_mod.Heartbeat(
                "server", True, True, 2.0, {"world-ready": True, "armed": False}
            ),
            _NOT_ARMED,
        ),
        (
            heartbeat_mod.Heartbeat(
                "server", True, True, 2.0, {"world-ready": True, "armed": True}
            ),
            _ANSWERS,
        ),
    ],
    ids=["absent", "unreadable", "stale", "loading", "string-true", "unarmed", "ok"],
)
def test_each_silence_is_named_in_its_own_words(hb, expected):
    assert heartbeat_mod.diagnose(hb) == expected


def test_a_heartbeat_read_off_disk_types_its_fields_and_measures_its_age(tmp_path):
    path = _write(
        tmp_path / "biomancy-hooks-server.txt",
        "gameMenu: False\ndedServ: True\nworld-ready: True\narmed: False\npolls: 7\n",
        mtime=NOW - 10,
    )

    hb = heartbeat_mod.read(path, now=NOW)

    assert hb == heartbeat_mod.Heartbeat(
        side="server",
        present=True,
        live=True,
        age=10.0,
        fields={
            "gameMenu": False,
            "dedServ": True,
            "world-ready": True,
            "armed": False,
            "polls": 7,
        },
    )
    assert heartbeat_mod.diagnose(hb) == _NOT_ARMED
    # The boundary is inclusive: exactly HEARTBEAT_MAX_AGE old is still live,
    # one second more is stale - and the stale one reports its age.
    assert heartbeat_mod.read(path, now=NOW - 10 + 45).live is True
    late = heartbeat_mod.read(path, now=NOW - 10 + 46)
    assert (late.live, heartbeat_mod.diagnose(late)) == (False, _stale("46s"))


def test_the_heartbeat_tool_reports_every_client_and_the_server(install, monkeypatch):
    """A representative disk: a character's client, the menu slot it left
    behind, the server, and another mod's file that must not appear."""
    _freeze_heartbeat_clock(monkeypatch)
    _write(
        install.save / "biomancy-hooks-n43n-003f.txt",
        "gameMenu: False\ndedServ: False\nworld-ready: True\narmed: True\npolls: 12\n",
        mtime=NOW - 3,
    )
    _write(
        install.save / "biomancy-hooks.txt",
        "gameMenu: True\ndedServ: False\nworld-ready: False\narmed: False\npolls: 1\n",
        mtime=NOW - 100,
    )
    _write(
        install.save / "biomancy-hooks-server.txt",
        "dedServ: True\nworld-ready: True\narmed: False\npolls: 40\n",
        mtime=NOW - 5,
    )
    _write(install.save / "othermod-hooks-n43n-003f.txt", "dedServ: False\n")

    assert server_mod.heartbeat() == {
        "clients": [
            {
                "side": "client",
                "player": "n43n-003f",
                "present": True,
                "live": True,
                "age_seconds": 3.0,
                "world_ready": True,
                "armed": True,
                "fields": {
                    "gameMenu": False,
                    "dedServ": False,
                    "world-ready": True,
                    "armed": True,
                    "polls": 12,
                },
                "diagnosis": _ANSWERS,
            },
            {
                "side": "client",
                "player": None,
                "present": True,
                "live": False,
                "age_seconds": 100.0,
                "world_ready": False,
                "armed": False,
                "fields": {
                    "gameMenu": True,
                    "dedServ": False,
                    "world-ready": False,
                    "armed": False,
                    "polls": 1,
                },
                "diagnosis": _stale("100s"),
            },
        ],
        "server": {
            "side": "server",
            "player": None,
            "present": True,
            "live": True,
            "age_seconds": 5.0,
            "world_ready": True,
            "armed": False,
            "fields": {
                "dedServ": True,
                "world-ready": True,
                "armed": False,
                "polls": 40,
            },
            "diagnosis": _NOT_ARMED,
        },
    }


def test_the_heartbeat_tool_with_nothing_on_disk(install):
    assert server_mod.heartbeat() == {
        "clients": [],
        "server": {
            "side": "unknown",
            "player": None,
            "present": False,
            "live": False,
            "age_seconds": None,
            "world_ready": False,
            "armed": False,
            "fields": {},
            "diagnosis": _ABSENT_DIAGNOSIS,
        },
    }


_LIVE_SERVER = "dedServ: True\nworld-ready: True\narmed: True\npolls: 9\n"


@pytest.mark.xfail(
    strict=True,
    reason="heartbeat tool reads only <mod>-hooks-server.txt, never the "
    "<mod>-hooks-port<N>-server.txt a current server writes",
)
def test_the_heartbeat_tool_finds_a_server_that_writes_its_address(
    install, monkeypatch
):
    """MOD_CONTRACT.md: a dedicated server writes `<mod>-hooks-port<N>-server.txt`
    and falls back to the plain name only when it cannot read a port. `launch`
    watches both names; the tool that explains a silent game watches one."""
    _freeze_heartbeat_clock(monkeypatch)
    plain = _write(install.save / "biomancy-hooks-server.txt", _LIVE_SERVER, mtime=NOW)

    # POSITIVE CONTROL: the fallback name is found and diagnosed.
    server = server_mod.heartbeat()["server"]
    assert (server["present"], server["diagnosis"]) == (True, _ANSWERS)

    # The name a server that read its own `-port 7810` writes.
    plain.rename(install.save / "biomancy-hooks-port7810-server.txt")
    server = server_mod.heartbeat()["server"]
    assert (server["present"], server["diagnosis"]) == (True, _ANSWERS)


@pytest.mark.xfail(
    strict=True,
    reason="diagnose_silence reads only <mod>-hooks-server.txt and calls a live "
    "addressed server absent",
)
def test_diagnose_silence_finds_a_server_that_writes_its_address(install, monkeypatch):
    _freeze_heartbeat_clock(monkeypatch)
    plain = _write(install.save / "biomancy-hooks-server.txt", _LIVE_SERVER, mtime=NOW)

    line = f"server heartbeat: {_ANSWERS}"
    assert line in _readings(server_mod.diagnose_silence()).splitlines()

    plain.rename(install.save / "biomancy-hooks-port7810-server.txt")
    assert line in _readings(server_mod.diagnose_silence()).splitlines()


# ---- the two prompts ---------------------------------------------------------

_TREE = """\
THE TREE

1. No heartbeat on disk at all. Nothing ever wrote one, so the responder is
   not running. Check `inventory`: a mod with `built_here: false` was never
   compiled here, and one with `enabled: false` is switched off in the mod
   list. If it is both built and enabled, it was compiled without the dev
   bridge — the responder is a source-level thing, not a runtime flag.

2. A heartbeat that is STALE. The file outlives the process, so this is a
   game that ran and is no longer running, and it looks identical to a live
   one to anything that only checks the file exists. `logs` on the previous
   run (`previous=true`) is where the crash is, not the current log — a new
   run zips the old one away.

3. Live, but no world loaded. Nothing is wrong yet; it is still starting.
   Wait, or raise the `launch` timeout. Do not rebuild.

4. Live, world loaded, bridge NOT ARMED. The mod is running and its trigger
   responder is not listening. This is the only one of the four that is
   really a mod-side bug.

WHAT NOT TO CONCLUDE

`commands` reporting `responder: false` does not mean the mod is broken —
it means no command list was published, which is 1, 2 and 4 all at once. A
readiness TIMEOUT from `launch` does not mean the machine is slow: it is
whatever the heartbeat says above, reported as a wait.
"""

_DIAGNOSE_HEAD = """\
The mod is not answering. Work out WHICH silence this is before changing
anything — the four have four different fixes, and three of them are not a
code change.

CURRENT READINGS

"""


def test_diagnose_silence_renders_this_install_in_full(install, monkeypatch):
    _freeze_heartbeat_clock(monkeypatch)
    _write(
        install.save / "biomancy-hooks-n43n-003f.txt",
        "dedServ: False\nworld-ready: True\narmed: True\n",
        mtime=NOW - 1,
    )
    _write(
        install.save / "biomancy-hooks-server.txt",
        "dedServ: True\nworld-ready: True\narmed: True\n",
        mtime=NOW - 120,
    )
    _write(install.save / "Mods" / "enabled.json", '["Biomancy", "CheatSheet"]')
    (install.save / "Mods" / "Biomancy.tmod").write_bytes(b"TMOD")
    for name in ("client.log", "server.log", "Launch.log"):
        _write(install.tml / logs_mod.LOG_DIR / name, "")
    _write(install.tml / logs_mod.LOG_DIR / "notes.txt", "")

    assert server_mod.diagnose_silence() == (
        _DIAGNOSE_HEAD
        + "mod under test: Biomancy\n"
        + f"client heartbeat (n43n-003f): {_ANSWERS}\n"
        + f"server heartbeat: {_stale('120s')}\n"
        + "mods installed: ['Biomancy (enabled=True, built_here=True)', "
        + "'CheatSheet (enabled=True, built_here=False)']\n"
        + "logs present: ['Launch.log', 'client.log', 'server.log']"
        + "\n\n"
        + _TREE
    )


def test_diagnose_silence_renders_a_broken_mod_list_and_no_client(install, monkeypatch):
    _freeze_heartbeat_clock(monkeypatch)
    manifest = _write(install.save / "Mods" / "enabled.json", '["Biomancy"]')

    # POSITIVE CONTROL: a readable list reads.
    assert _readings(server_mod.diagnose_silence()).splitlines() == [
        "mod under test: Biomancy",
        (
            "client heartbeat: none found - no client, live or stale, has ever "
            "written one"
        ),
        f"server heartbeat: {_ABSENT_DIAGNOSIS}",
        "mods installed: ['Biomancy (enabled=True, built_here=False)']",
        "logs present: []",
    ]

    manifest.write_text("{")
    assert _readings(server_mod.diagnose_silence()).splitlines()[3] == (
        "mods installed: could not be read - InventoryError: "
        f"{manifest} exists and is not valid JSON: Expecting property name "
        "enclosed in double quotes: line 1 column 2 (char 1)"
    )
    manifest.write_text('{"Biomancy": true}')
    assert _readings(server_mod.diagnose_silence()).splitlines()[3] == (
        f"mods installed: could not be read - InventoryError: {manifest} is "
        "dict, expected a list"
    )


_UNUSABLE = (
    "RuntimeError: configuration is unusable:\n"
    f"  - TMODLOADER_SAVE_DIR {_UNSET}\n"
    f"  - TMODLOADER_MOD_SOURCE {_UNSET}"
)


def test_both_prompts_render_an_unusable_configuration_as_the_answer(
    install, monkeypatch
):
    # POSITIVE CONTROL first: configured, both prompts read the install.
    assert _readings(server_mod.diagnose_silence()).startswith(
        "mod under test: Biomancy\n"
    )
    assert server_mod.start_a_session().startswith(
        "Start a driven session on this machine.\n"
    )

    monkeypatch.delenv("TMODLOADER_SAVE_DIR")
    monkeypatch.delenv("TMODLOADER_MOD_SOURCE")

    assert _readings(server_mod.diagnose_silence()) == (
        "Nothing could be read: the configuration is unusable.\n\n"
        f"{_UNUSABLE}\n\n"
        "That IS the diagnosis - fix the paths before looking at the mod."
    )
    assert server_mod.start_a_session() == (
        "This install cannot be read, so there is nothing to launch yet:\n\n"
        f"{_UNUSABLE}\n\n"
        "Fix the configured paths first — every one is an environment "
        "variable, and the error above names the one that is wrong."
    )


_START_TAIL = """\
`player` must be one of those names. `-player` does not create a character,
and a duplicate name is kicked rather than joined. A journey character cannot
join a non-journey world, and the other way round.

THE ONLY MODE IS `server_client`. Singleplayer has no headless entry point and
an empty dedicated server never ticks, so the mod never polls and never
answers; both are refused with the measurement rather than attempted.

Then: `build_mod` if the code changed, `launch`, and `commands` to see what
this mod actually serves. If nothing answers, use the `diagnose_silence`
prompt rather than guessing — a readiness timeout names the wrong cause.
"""


def _start(worlds: str, characters: str) -> str:
    return (
        "Start a driven session on this machine.\n\n"
        "WORLDS HERE (pass `world` as the Windows path, which is what tModLoader "
        "needs\n— it runs as a Windows process and cannot resolve a /mnt path):"
        f"\n\n{worlds}\n\n"
        "CHARACTERS HERE (the name inside each file, which is what `player` "
        "takes; it\ncan differ from the file's name):"
        f"\n\n{characters}\n\n" + _START_TAIL
    )


def _as_if_on_drive_c(monkeypatch, save: Path, *, untranslatable: str) -> None:
    """Map the temporary save directory onto `/mnt/c/Saves`, so the REAL
    `windows_path_for` translates it - except one world, standing in for a save
    directory that is not on a drive mount."""
    real = config_mod.windows_path_for

    def fake(path: Path) -> str | None:
        if path.stem == untranslatable:
            return None
        return real(Path("/mnt/c/Saves") / path.relative_to(save))

    monkeypatch.setattr(inventory_mod, "windows_path_for", fake)


def test_start_a_session_lists_worlds_and_characters_exactly(install, monkeypatch):
    # POSITIVE CONTROL for the listing: the empty install has its own words.
    assert server_mod.start_a_session() == _start(
        "  (none — a world has to be created in the game first)",
        "  (none — `launch` cannot create one)",
    )

    worlds = install.save / "Worlds"
    _write(worlds / "Alpha.wld", "w", mtime=NOW)
    _write(worlds / "Beta.wld", "w", mtime=NOW - 60)
    _write(worlds / "Alpha.twld", "w", mtime=NOW + 5)
    _write(worlds / "Alpha.wld.bak", "w", mtime=NOW + 5)
    _as_if_on_drive_c(monkeypatch, install.save, untranslatable="Beta")

    players = install.save / "Players"
    players.mkdir()
    # Filed under a name that sorts FIRST, so ordering by file would show.
    (players / "a-zed.plr").write_bytes(plr_bytes("Zed", difficulty=2))
    (players / "n43n.plr").write_bytes(plr_bytes("n43n_Inside", difficulty=3))
    (players / "odd.plr").write_bytes(plr_bytes("Odd", difficulty=9))
    (players / "broken.plr").write_bytes(b"12345")
    (players / "Zed.tplr").write_bytes(b"not a player")

    assert server_mod.start_a_session() == _start(
        "  - Alpha: C:\\Saves\\Worlds\\Alpha.wld\n  - Beta: NO WINDOWS PATH",
        "  - UNREADABLE broken.plr: broken.plr: 5 bytes is too short to be a "
        "player\n"
        "  - n43n_Inside (journey, file n43n.plr)\n"
        "  - Odd (unknown difficulty, file odd.plr)\n"
        "  - Zed (hardcore, file a-zed.plr)",
    )


# ---- launch's own refusals -------------------------------------------------


def _launchable(monkeypatch) -> None:
    """Nothing running, so `launch` gets as far as choosing a world."""
    monkeypatch.setattr(session_mod, "_tml_pids", lambda cfg: set())


def test_launch_refuses_each_mode_and_name_it_cannot_honour(tmp_path, monkeypatch):
    _launchable(monkeypatch)
    cfg = _config(tmp_path)

    cases = {
        ("singleplayer", "n43n"): session_mod.NO_HEADLESS_SINGLEPLAYER,
        ("server", "n43n"): session_mod.NO_EMPTY_SERVER,
        ("solo", "n43n"): "unknown mode 'solo' - expected 'server' or 'server_client'",
        ("server_client", " n43n"): "the character name ' n43n' is not the name "
        "a request will carry: a payload naming it reads back as "
        "Request(command='diag', target='n43n', argument=None, request_id=None), "
        "not as typed. `parse` trims whitespace from the target, so a name padded "
        "with spaces - or one that is empty or all whitespace - is addressed "
        "shorter than it was typed, or to nobody at all, on every request this "
        "session sends.",
        ("server_client", "   "): "the character name '   ' is not the name a "
        "request will carry: a payload naming it reads back as None, not as "
        "typed. `parse` trims whitespace from the target, so a name padded with "
        "spaces - or one that is empty or all whitespace - is addressed shorter "
        "than it was typed, or to nobody at all, on every request this session "
        "sends.",
    }
    for (mode, player), expected in cases.items():
        with pytest.raises(SessionError) as refused:
            session_mod.launch(cfg, mode, player=player)
        assert str(refused.value) == expected, (mode, player)

    # POSITIVE CONTROL: a clean name passes both checks and the call goes on
    # to the next question - which world - rather than refusing the name.
    assert session_mod._player_problem("n43n") is None
    with pytest.raises(SessionError) as next_question:
        session_mod.launch(cfg, "server_client", player="n43n")
    assert str(next_question.value).startswith("no world to load.")

    monkeypatch.setattr(session_mod, "_tml_pids", lambda cfg: {9120, 404})
    with pytest.raises(SessionError) as running:
        session_mod.launch(cfg, "server_client")
    assert str(running.value) == (
        "tModLoader is already running (pids [404, 9120]). Close it, or stop the "
        "previous session - two instances share one save directory and would "
        "consume each other's trigger files."
    )


def test_a_world_argument_that_is_not_a_wld_file_is_named(tmp_path):
    assert session_mod.world_problem(r"C:\Worlds\Alpha.wld") is None
    assert session_mod.world_problem(r"C:\Worlds\Alpha.WLD") is None
    assert session_mod.world_problem(r"C:\Worlds\Alpha") == (
        "world path 'C:\\\\Worlds\\\\Alpha' does not name a .wld file. A "
        "directory is not a world: the server starts, finds nothing to load, "
        "and never reports a ready heartbeat."
    )


@pytest.mark.xfail(
    strict=True,
    reason="world_problem's example Windows path renders with doubled "
    "backslashes (raw string written with escapes)",
)
def test_the_wsl_path_refusal_shows_a_windows_path_as_windows_spells_it():
    # POSITIVE CONTROL: a Windows path is accepted.
    assert session_mod.world_problem(r"C:\Worlds\Alpha.wld") is None

    assert session_mod.world_problem("/mnt/c/Worlds/Alpha.wld") == (
        "world path '/mnt/c/Worlds/Alpha.wld' is a WSL path. tModLoader runs as "
        "a Windows process and cannot resolve /mnt/c - pass a Windows path such "
        "as C:\\Users\\you\\Documents\\My Games\\Terraria\\tModLoader\\Worlds"
        "\\Yours.wld (set TMODLOADER_WORLD_WIN)."
    )


@pytest.mark.xfail(
    strict=True,
    reason="launch's no-world refusal lists an untranslatable world as "
    "'Name: None', offering the text None as its Windows path",
)
def test_the_no_world_refusal_never_offers_none_as_a_path(tmp_path, monkeypatch):
    _launchable(monkeypatch)
    cfg = _config(tmp_path)
    head = (
        "no world to load. Pass `world` as a WINDOWS path, or set "
        "TMODLOADER_WORLD_WIN. Worlds here:\n"
    )

    # POSITIVE CONTROL: no worlds at all.
    with pytest.raises(SessionError) as none_here:
        session_mod.launch(cfg, "server_client")
    assert str(none_here.value) == head + "  (none in this save directory)"

    _write(cfg.save_dir / "Worlds" / "Alpha.wld", "w", mtime=NOW)
    _write(cfg.save_dir / "Worlds" / "Beta.wld", "w", mtime=NOW - 60)
    _as_if_on_drive_c(monkeypatch, cfg.save_dir, untranslatable="Beta")
    with pytest.raises(SessionError) as listed:
        session_mod.launch(cfg, "server_client")
    lines = str(listed.value).removeprefix(head).splitlines()

    assert lines[0] == "  Alpha: C:\\Saves\\Worlds\\Alpha.wld"
    # `start_a_session` renders the same fact as NO WINDOWS PATH; this
    # refusal renders it as the word None.
    assert lines[1] == "  Beta: NO WINDOWS PATH"


# ---- the readiness timeout ---------------------------------------------------


def test_the_readiness_timeout_with_nothing_on_disk_names_both_server_names(
    tmp_path,
):
    cfg = _config(tmp_path)
    cfg.save_dir.mkdir()

    with pytest.raises(SessionError) as timed_out:
        session_mod._wait_ready(
            cfg, mode="server_client", player="n43n", timeout=0.0, port=7810
        )

    assert str(timed_out.value) == (
        "no live heartbeat within 0s (missing or stale: "
        "['biomancy-hooks-server.txt', 'biomancy-hooks-port7810-server.txt', "
        "'no client heartbeat of any name appeared']). The game may have failed "
        "to start - check the logs. The client requires Steam to be running and "
        "logged in - check that first, it is the usual cause."
    )


@pytest.mark.xfail(
    strict=True,
    reason="_wait_ready timeout with both heartbeats live but no world says "
    "'no live heartbeat (missing or stale: [])' and blames the join",
)
def test_a_timeout_while_both_sides_are_live_and_loading_says_so(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    server_hb = cfg.save_dir / "biomancy-hooks-port7810-server.txt"
    client_hb = cfg.save_dir / "biomancy-hooks-n43n-003f.txt"
    monkeypatch.setattr(session_mod.time, "sleep", lambda seconds: None)

    # POSITIVE CONTROL: both live AND in a world - the wait returns.
    _write(server_hb, "dedServ: True\nworld-ready: True\n")
    _write(client_hb, "dedServ: False\nworld-ready: True\n")
    assert (
        session_mod._wait_ready(
            cfg, mode="server_client", player="n43n", timeout=30.0, port=7810
        )
        is None
    )

    # Both live, neither has a world yet: heartbeat.diagnose calls this
    # "still starting up. Nothing is wrong yet".
    _write(server_hb, "dedServ: True\nworld-ready: False\n")
    _write(client_hb, "dedServ: False\nworld-ready: False\n")
    with pytest.raises(SessionError) as timed_out:
        session_mod._wait_ready(
            cfg, mode="server_client", player="n43n", timeout=0.0, port=7810
        )
    message = str(timed_out.value)

    assert not message.startswith("no live heartbeat"), message
    assert "(missing or stale: [])" not in message
    assert "the server is not reporting" not in message


# ---- waiting on a field ------------------------------------------------------


def _session_answering(monkeypatch, tmp_path, fields: dict) -> Session:
    monkeypatch.setattr(
        Session,
        "diag",
        lambda self, *, server=False, target=None, timeout=60.0: Diag(
            fields=dict(fields), records={}
        ),
    )
    return Session(
        cfg=_config(tmp_path), mode="server_client", port=7810, player="n43n"
    )


def _no_such_field(side: str, fields: str) -> str:
    return (
        f"the {side} reports no field named 'vat', so no amount of waiting will "
        f"produce one. It reports: {fields}. Indented list bodies (`records`) are "
        "not fields and cannot be waited on."
    )


@pytest.mark.xfail(
    strict=True,
    reason="wait_until's unknown-field refusal says 'the server reports' for "
    "every dump with a side line, client dumps included",
)
def test_an_unknown_field_refusal_names_the_side_that_was_asked(tmp_path, monkeypatch):
    server = _session_answering(
        monkeypatch, tmp_path, {"side": "server netmode=2", "vats": 3}
    )
    # POSITIVE CONTROL: the real field matches; a server dump says "server".
    assert server.wait_until("vats", ">", "0", server=True).matched is True
    with pytest.raises(TriggerError) as from_server:
        server.wait_until("vat", ">", "0", server=True)
    assert str(from_server.value) == _no_such_field("server", "side, vats")

    client = _session_answering(
        monkeypatch, tmp_path, {"side": "client netmode=1", "vats": 3}
    )
    with pytest.raises(TriggerError) as from_client:
        client.wait_until("vat", ">", "0")
    assert str(from_client.value) == _no_such_field("client", "side, vats")


def test_a_wait_that_can_never_come_true_is_refused_in_these_words(
    tmp_path, monkeypatch
):
    sess = _session_answering(
        monkeypatch,
        tmp_path,
        {"npcs": "active=2 mutated=1", "armed": True, "vats": 3, "strain": None},
    )
    # POSITIVE CONTROL: each field compares in its own type.
    assert sess.wait_until("vats", ">=", "3").matched is True
    assert sess.wait_until("armed", "==", "TRUE").matched is True
    assert sess.wait_until("npcs", "contains", "mutated=1").matched is True
    assert sess.wait_until("strain", "==", "null").matched is True

    refusals = {
        ("vats", "~", "1"): "'~' is not a comparison this understands. The "
        "operators are ==, !=, <, <=, >, >=, contains, changed.",
        ("vats", "changed", "4"): "`changed` takes no value - it baselines on its "
        "first reading and fires when a later one differs. '4' reads as "
        '"changed to", which is `==` and can be asked directly.',
        ("vats", ">", None): "`>` needs a value to compare the field against",
        ("npcs", ">", "1"): "'npcs' cannot be ordered: it reads 'active=2 "
        "mutated=1', which is not a count. `>` needs a number, and this field "
        "will not become one - use `contains` for a composite line, or `==` for "
        "a boolean or a name.",
        ("armed", "<", "1"): "'armed' cannot be ordered: it reads True, which is "
        "not a count. `<` needs a number, and this field will not become one - "
        "use `contains` for a composite line, or `==` for a boolean or a name.",
        ("vats", "contains", "3"): "'vats' cannot be searched for text: it reads "
        "3. `contains` is for the composite lines the mod writes whole - use `==` "
        "or an ordering for a count.",
        ("armed", "==", "yes"): "'armed' is a flag reading 'true', and 'yes' is "
        "neither `true` nor `false`",
        ("vats", "==", "three"): "'three' is not a number, so it cannot be "
        "compared against the count 'vats'",
    }
    for (field, op, value), expected in refusals.items():
        with pytest.raises(TriggerError) as refused:
            sess.wait_until(field, op, value)
        assert str(refused.value) == expected, (field, op, value)


# ---- the trigger file's refusals -------------------------------------------


def test_a_busy_trigger_is_described_by_whose_address_it_carries(tmp_path, monkeypatch):
    monkeypatch.setattr(session_mod, "time", SimpleNamespace(time=lambda: NOW))
    sess = Session(
        cfg=_config(tmp_path), mode="server_client", port=7810, player="n43n"
    )
    trigger = _write(tmp_path / "biomancy-capture.trigger", "", mtime=NOW - 12)

    def busy(payload: str) -> str:
        trigger.write_text(payload)
        os.utime(trigger, (NOW - 12, NOW - 12))
        return sess._busy_message(trigger, 5.0)

    fresh_launch = (
        "A fresh `launch` clears a pending request addressed to this session; so "
        "does deleting the file."
    )
    assert busy("diag@N43N#r-beef") == (
        f"the trigger at {trigger} still holds 'diag@N43N#r-beef', 12s old after "
        "5s. It is addressed to this session's own player ('n43n'), so it is "
        "nobody else's to collect - and nothing has collected it, which means no "
        "client of that name is polling: either none is running, or one is "
        "running without a loaded character, whose name is empty and matches no "
        f"target. {fresh_launch}"
    )
    assert busy("diag@port7810") == (
        f"the trigger at {trigger} still holds 'diag@port7810', 12s old after "
        "5s. It is addressed to this session's own server ('port7810'), so it is "
        "nobody else's to collect - and nothing has collected it, which means no "
        "dedicated server on that port is polling: either none is running, or "
        "one is running that was started without the `-port` it would read its "
        f"own address from. {fresh_launch}"
    )
    # The negative: somebody else's request is NOT claimed as this session's.
    assert busy("shot:full@tst2") == (
        f"the trigger at {trigger} still holds 'shot:full@tst2', 12s old after "
        "5s. Whose request that is cannot be read off the trigger beyond the "
        "address it carries, so this session will not delete it - it may belong "
        "to another session still waiting for the answer, and deleting it would "
        "be the overwrite this claim exists to prevent. If the client it names "
        "is gone, remove the file by hand."
    )
    trigger.unlink()
    assert sess._busy_message(trigger, 2.5).startswith(
        f"the trigger at {trigger} still holds a request that vanished while it "
        "was being read after 2.5s. Whose request"
    )


def test_the_capture_lock_messages(tmp_path, monkeypatch):
    monkeypatch.setattr(session_mod, "time", SimpleNamespace(time=lambda: NOW))
    sess = Session(
        cfg=_config(tmp_path), mode="server_client", port=7810, player="n43n"
    )
    lock = _write(tmp_path / "biomancy-capture.lock", "", mtime=NOW - 7)
    tail = (
        "Captures are serialised because Terraria names the file it writes after "
        "the second it wrote it in, so two at once produce one picture and two "
        "callers told it is theirs. Retry with a longer timeout."
    )

    assert sess._capture_busy_message(lock, 60.0) == (
        f"another session is capturing and holds {lock}, 7s old, and the 60s "
        f"timeout ran out waiting for it. {tail}"
    )
    lock.unlink()
    assert sess._capture_busy_message(lock, 60.0) == (
        f"the capture lock at {lock} was contended for, and the 60s timeout ran "
        f"out waiting for it. {tail}"
    )

    nothing_on_disk = (
        "leaving nothing to ask the game with. NOTHING OF THIS REQUEST IS ON "
        "DISK: no trigger was written, no picture was taken, and the capture lock "
        "has been released. Retry with a longer timeout - a capture needs one big "
        "enough for the lock, up to a second of boundary wait, and the round trip "
        "after that."
    )
    assert sess._capture_out_of_time_message(1.5, 0.0) == (
        f"the 1.5s timeout went on taking the capture lock, {nothing_on_disk}"
    )
    assert sess._capture_out_of_time_message(1.5, 0.456) == (
        "the 1.5s timeout went on taking the capture lock, 0.46s of it waiting "
        f"out the previous capture's second, {nothing_on_disk}"
    )


# ---- composing a trigger -----------------------------------------------------

_PUBLISHED = (
    "# commands served by this responder, written at load\n"
    "# replies: tagged\n"
    "# name\targ|noarg\tsummary\n"
    "diag\tnoarg\tDump state\n"
    "shot\targ\tPhotograph a region: topleft, full\n"
    "say\targ\n"
)


def test_compose_refuses_in_these_words_and_composes_the_rest():
    served = commands_mod.parse_published(_PUBLISHED)

    # POSITIVE CONTROL: what the mod serves composes, in the mod's spelling.
    assert compose("DIAG", "n43n", commands=served, request_id="r-beef") == (
        "diag@n43n#r-beef"
    )
    assert compose("shot", argument="full", commands=served) == "shot:full"
    assert compose("say", argument="a:b", commands=served) == "say:a:b"

    refusals = {
        ("nope", None, None, None): "the running mod does not serve 'nope' - it "
        "serves ['diag', 'shot', 'say']",
        ("diag", None, "x", None): "'diag' takes no argument, so 'x' would be "
        "refused by the mod rather than acted on - of what it serves, only "
        "['shot', 'say'] reads one",
        ("shot", None, None, None): "'shot' needs an argument, as shot:<argument>"
        " - Photograph a region: topleft, full",
        ("say", None, None, None): "'say' needs an argument, as say:<argument>",
        ("shot", None, "", None): "'shot' was given an empty argument",
        ("diag", "", None, None): "'diag' was addressed to nobody",
        ("diag", None, None, "R-BEEF"): "'R-BEEF' is not a request id: the "
        "grammar is r- then 4-32 lowercase hex characters, and anything else "
        "rides the payload as text instead of being stripped as an id",
        ("shot", None, "top@left", None): "'shot:top@left' would not be read back "
        "as it was meant: the game hears Request(command='shot', target='left', "
        "argument='top', request_id=None), not Request(command='shot', "
        "target=None, argument='top@left', request_id=None). Delimiters (`:` "
        "before an argument, `@` before a target) and surrounding whitespace are "
        "the parts that cannot survive being inside a field",
        ("say", None, "hi #r-beef", None): "'say:hi #r-beef' would not be read "
        "back as it was meant: the game hears Request(command='say', target=None, "
        "argument='hi', request_id='r-beef'), not Request(command='say', "
        "target=None, argument='hi #r-beef', request_id=None). Delimiters (`:` "
        "before an argument, `@` before a target) and surrounding whitespace are "
        "the parts that cannot survive being inside a field",
    }
    for (command, target, argument, rid), expected in refusals.items():
        with pytest.raises(TriggerError) as refused:
            compose(command, target, argument, commands=served, request_id=rid)
        assert str(refused.value) == expected, (command, target, argument, rid)


# ---- the published command list ---------------------------------------------


def test_the_published_list_parses_and_its_refusals_name_the_line():
    served = commands_mod.parse_published(_PUBLISHED.replace("\n", "\r\n"))
    assert served == commands_mod.CommandSet(
        commands=(
            commands_mod.Command("diag", False, "Dump state"),
            commands_mod.Command("shot", True, "Photograph a region: topleft, full"),
            commands_mod.Command("say", True, ""),
        ),
        tagged_replies=True,
    )

    refusals = {
        "diag\n": "line 1 of the published command list is not tab separated, "
        "so it names no command: 'diag'",
        "# c\n\n\tnoarg\n": "line 3 names an empty command: '\\tnoarg'",
        "diag\tmaybe\tx\n": "line 1 says 'maybe' for 'diag', which is neither "
        "'arg' nor 'noarg', so whether it reads an argument is unknown",
        "diag\tnoarg\nDIAG\tNOARG\n": "'diag' is published twice; the list does "
        "not say which handler the game will actually run",
    }
    for text, expected in refusals.items():
        with pytest.raises(commands_mod.CommandsError) as refused:
            commands_mod.parse_published(text)
        assert str(refused.value) == expected, text


@pytest.mark.xfail(
    strict=True,
    reason="parse_published keeps only the text up to a summary's first tab, "
    "though its docstring says a summary with tabs is taken whole",
)
def test_a_summary_holding_a_tab_is_taken_whole():
    # POSITIVE CONTROL: a summary without a tab is kept as written.
    plain = commands_mod.parse_published("shot\targ\tregion: topleft or full\n")
    assert plain.get("shot").summary == "region: topleft or full"

    # `DevCommandRegistry.Publish` appends the summary verbatim after the
    # second tab, so a summary holding a tab arrives as more than three parts.
    tabbed = commands_mod.parse_published("shot\targ\tregion:\ttopleft or full\n")
    assert tabbed.get("shot").summary == "region:\ttopleft or full"


def test_the_command_list_on_disk_and_the_tool_that_reports_it(install, monkeypatch):
    published = install.save / "biomancy-commands.txt"
    sess = Session(
        cfg=config_mod.load(), mode="server_client", port=7810, player="n43n"
    )
    monkeypatch.setattr(server_mod, "_session", sess)

    missing = (
        f"no command list at {published}. The mod publishes one when it loads, so "
        "either no game is running, the mod is not installed in the game that "
        "is, or it is a build with the dev responder compiled out. This is not a "
        "timeout - nothing is on its way."
    )
    assert server_mod.commands() == {
        "responder": False,
        "commands": [],
        "note": missing,
    }

    _write(published, "# replies: tagged\n")
    with pytest.raises(ToolError) as empty:
        server_mod.commands()
    assert str(empty.value) == (
        f"{published} publishes no commands. A responder wrote it, so the mod is "
        "loaded, but it registered nothing to serve."
    )

    # POSITIVE CONTROL: a published list is reported in its own order.
    _write(published, _PUBLISHED)
    assert server_mod.commands() == {
        "responder": True,
        "commands": [
            {"name": "diag", "takes_argument": False, "summary": "Dump state"},
            {
                "name": "shot",
                "takes_argument": True,
                "summary": "Photograph a region: topleft, full",
            },
            {"name": "say", "takes_argument": True, "summary": ""},
        ],
        "note": None,
    }


# ---- configuration -----------------------------------------------------------


def test_unset_and_unsubstituted_variables_are_reported_alone(tmp_path, monkeypatch):
    _clear_env(monkeypatch)
    assert config_mod.check(config_mod.load()) == [
        f"TMODLOADER_SAVE_DIR {_UNSET}",
        f"TMODLOADER_MOD_SOURCE {_UNSET}",
    ]

    env = {
        "TMODLOADER_SAVE_DIR": "${TMODLOADER_SAVE_DIR}",
        "TMODLOADER_MOD_SOURCE": str(tmp_path),
        "TMODLOADER_WORLD_WIN": "$TMODLOADER_WORLD_WIN",
    }
    assert config_mod.check(config_mod.load(env)) == [
        (
            "TMODLOADER_SAVE_DIR is still the text ${TMODLOADER_SAVE_DIR}, "
            "TMODLOADER_WORLD_WIN is still the text $TMODLOADER_WORLD_WIN. Whatever "
            "started this server never substituted the reference, and nothing here "
            "can recover the value - it was gone before the process began. "
            "`.mcp.json` writes ${...} deliberately, so that no checkout carries "
            "anybody's disk, and the MCP CLIENT is what expands it, against its own "
            "environment. Export these where the client is launched rather than only "
            "in an interactive shell - a client started by a daemon or a desktop "
            "launcher inherits neither - and then restart the client."
        )
    ]

    # The placeholder never travels on as a value.
    assert config_mod.load(env).world_win is None

    # POSITIVE CONTROL: a `$` in the middle of a Windows path is a path.
    cash = config_mod.load({**env, "TMODLOADER_SAVE_DIR": str(tmp_path)})
    assert cash.unexpanded == (("TMODLOADER_WORLD_WIN", "$TMODLOADER_WORLD_WIN"),)
    assert config_mod.load(
        {"TMODLOADER_WORLD_WIN": r"C:\Cash$Mod\W.wld"}
    ).world_win == (r"C:\Cash$Mod\W.wld")


def test_every_path_problem_is_listed_in_one_pass(tmp_path):
    broken = config_mod.Config(
        tml_dir=tmp_path / "tml",
        save_dir=tmp_path / "save",
        mod_source=tmp_path / "src",
        mod_source_win=None,
        mod_name="Bio-Mancy",
        world_win=None,
        taskkill=tmp_path / "taskkill.exe",
        tasklist=tmp_path / "tasklist.exe",
        powershell=tmp_path / "powershell.exe",
    )
    assert config_mod.check(broken) == [
        f"no tModLoader install at {tmp_path / 'tml'} (set TMODLOADER_DIR)",
        f"no save directory at {tmp_path / 'save'} (set TMODLOADER_SAVE_DIR)",
        f"no mod source at {tmp_path / 'src'} (set TMODLOADER_MOD_SOURCE)",
        (
            "TMODLOADER_MOD_NAME is 'Bio-Mancy', which cannot be a mod's internal "
            "name. It becomes the prefix of every artifact filename, so it must be "
            "letters and digits only - a separator would build a path rather than a "
            "name."
        ),
        (
            "cannot reach Windows' own process tools: "
            f"TMODLOADER_TASKLIST ({tmp_path / 'tasklist.exe'}); "
            f"TMODLOADER_TASKKILL ({tmp_path / 'taskkill.exe'}); "
            f"TMODLOADER_POWERSHELL ({tmp_path / 'powershell.exe'}). This harness "
            "drives a WINDOWS tModLoader from WSL2 - it lists and kills game "
            "processes through tasklist.exe and taskkill.exe, and builds through a "
            "Windows path. A native Linux or macOS tModLoader cannot be driven by it "
            "as it stands. If this IS WSL and the tools are simply elsewhere, set the "
            "three variables named above."
        ),
        (
            f"cannot tell what {tmp_path / 'src'} is called from Windows: it is not "
            "under /mnt/<drive>, so set TMODLOADER_MOD_SOURCE_WIN. tModLoader builds "
            "inside a Windows process and cannot resolve a WSL path."
        ),
    ]

    # The second tier: directories that exist and are not what they claim.
    (tmp_path / "tml").mkdir()
    (tmp_path / "save").mkdir()
    (tmp_path / "src").mkdir()
    for exe in ("taskkill.exe", "tasklist.exe", "powershell.exe"):
        (tmp_path / exe).write_bytes(b"MZ")
    mismatched = config_mod.Config(
        tml_dir=tmp_path / "tml",
        save_dir=tmp_path / "save",
        mod_source=Path("/mnt/c/src/Biomancy"),
        mod_source_win=r"D:\Other",
        mod_name="Biomancy",
        world_win=None,
        taskkill=tmp_path / "taskkill.exe",
        tasklist=tmp_path / "tasklist.exe",
        powershell=tmp_path / "powershell.exe",
    )
    assert config_mod.check(mismatched)[0] == (
        f"{tmp_path / 'tml'} exists but holds no tModLoader.dll"
    )
    assert config_mod.check(mismatched)[-1] == (
        "TMODLOADER_MOD_SOURCE_WIN is D:\\Other, but /mnt/c/src/Biomancy is "
        "C:\\src\\Biomancy from Windows. Those name one directory and currently "
        "name two: every tool here would drive the first while `build_mod` "
        "compiled the second, and report success for doing it."
    )

    # POSITIVE CONTROL: the same directory in another casing, with a trailing
    # separator, is one directory - only the missing source is reported.
    same = config_mod.Config(
        **{**mismatched.__dict__, "mod_source_win": r"c:\SRC\Biomancy" + "\\"}
    )
    assert config_mod.check(same)[1:] == [
        "no mod source at /mnt/c/src/Biomancy (set TMODLOADER_MOD_SOURCE)"
    ]
    # And a real mod source with everything in place has no problem at all.
    (tmp_path / "tml" / "tModLoader.dll").write_bytes(b"MZ")
    (tmp_path / "src" / "build.txt").write_text("")
    agreeing = config_mod.Config(
        **{
            **mismatched.__dict__,
            "mod_source": tmp_path / "src",
            "mod_source_win": r"c:\SRC\Biomancy" + "\\",
        }
    )
    assert config_mod.check(agreeing) == []


def test_a_tool_refuses_an_unusable_configuration_with_every_problem(
    install, monkeypatch
):
    # POSITIVE CONTROL: configured, the tool answers.
    _write(install.tml / logs_mod.LOG_DIR / "client.log", "")
    assert server_mod.log_files() == {"logs": ["client.log"], "archived_runs": 0}

    monkeypatch.delenv("TMODLOADER_SAVE_DIR")
    monkeypatch.delenv("TMODLOADER_MOD_SOURCE")
    with pytest.raises(ToolError) as refused:
        server_mod.log_files()
    assert str(refused.value) == _UNUSABLE.removeprefix("RuntimeError: ")


# ---- logs ---------------------------------------------------------------------


def test_the_logs_tool_tails_and_reports_absence_as_an_answer(install):
    logs = install.tml / logs_mod.LOG_DIR
    _write(
        logs / "client.log", "boot\n[Mod] Biomancy loaded\nidle\n[mod] biomancy ok\n"
    )

    # POSITIVE CONTROL: the last N MATCHING lines, filtered before the tail.
    assert server_mod.logs(contains="BIOMANCY", lines=1) == {
        "name": "client.log",
        "previous": False,
        "found": True,
        "lines": ["[mod] biomancy ok"],
    }
    assert server_mod.logs(lines=0)["lines"] == []

    assert server_mod.logs(name="server.log") == {
        "name": "server.log",
        "previous": False,
        "found": False,
        "lines": [],
        "note": f"there is no 'server.log' in {logs}. Present: ['client.log']",
    }
    assert server_mod.logs(previous=True)["note"] == (
        f"no archived runs in {logs / 'Old'}, so there is no previous run to "
        "read. This is the first run since the logs were last cleared."
    )

    (logs / "Old").mkdir()
    archive = logs / "Old" / "run-1.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("client.log", "the crash\n")
    assert server_mod.logs(previous=True)["lines"] == ["the crash"]
    assert server_mod.logs(name="server.log", previous=True)["note"] == (
        "'server.log' is not in the newest archive run-1.zip, which holds "
        "['client.log']. That run may not have had this side."
    )

    # A bad NAME is a caller mistake, and stays loud.
    with pytest.raises(ToolError) as refused:
        server_mod.logs(name="../client.log")
    assert str(refused.value) == (
        "'../client.log' is not a log filename. Pass a name from `available`, "
        "such as client.log - never a path."
    )
    with pytest.raises(ToolError) as negative:
        server_mod.logs(lines=-1)
    assert str(negative.value) == "lines=-1 is not a number of lines to return"


def test_log_since_reports_whole_lines_and_where_to_resume(install):
    log = _write(install.tml / logs_mod.LOG_DIR / "client.log", "one\ntwo\nthr")
    first = server_mod.log_since("client.log")

    assert first == {
        "lines": ["one", "two"],
        "next_offset": 8,
        "restarted": False,
        "fingerprint": first["fingerprint"],
        "truncated": False,
    }
    assert first["fingerprint"].startswith("11:") and len(first["fingerprint"]) == 15

    with log.open("a") as handle:
        handle.write("ee\nfour\n")
    assert server_mod.log_since(
        "client.log", offset=8, fingerprint=first["fingerprint"]
    )["lines"] == ["three", "four"]

    # Rotated under the reader: the old offset is past the new file's end.
    log.write_text("new\n")
    rotated = server_mod.log_since("client.log", offset=8)
    assert (rotated["lines"], rotated["next_offset"], rotated["restarted"]) == (
        ["new"],
        4,
        True,
    )

    for kwargs, expected in (
        ({"offset": -1}, "offset=-1 is not a position in a file"),
        (
            {"name": "client.txt"},
            (
                "'client.txt' is not a log filename. Pass a name "
                "from `available`, such as client.log - never a path."
            ),
        ),
    ):
        with pytest.raises(ToolError) as refused:
            server_mod.log_since(**{"name": "client.log", **kwargs})
        assert str(refused.value) == expected


# ---- captures ------------------------------------------------------------------


def test_captures_are_listed_read_and_pruned_by_name_only(install, tmp_path):
    names = [
        "biomancy-shot-n43n-003f-001-full.png",
        "biomancy-shot-n43n-003f-002-topleft.png",
        "biomancy-shot-tst2-81d0-001-full.png",
    ]
    for at, name in enumerate(names):
        _write(install.save / name, f"png {at}", mtime=NOW + at)
    _write(install.save / "othermod-shot-n43n-003f-001-full.png", "theirs")
    _write(install.save / "biomancy-diag-n43n-003f.txt", "side: client")

    # POSITIVE CONTROL: this mod's captures, by name, and their bytes.
    assert server_mod.captures() == {"captures": sorted(names)}
    assert captures_mod.read(install.save, "Biomancy", names[0]) == b"png 0"

    root = install.save.resolve()
    refusals = {
        "biomancy-diag-n43n-003f.txt": "'biomancy-diag-n43n-003f.txt' is not a "
        "capture name for Biomancy. Only files this harness wrote - "
        "biomancy-shot-<token>-<index>-<region>.png - can be read back; the save "
        "directory also holds diag dumps, heartbeats, the world, and any other "
        "mod's captures.",
        "biomancy-shot-n43n-003f-009-full.png": "there is no capture called "
        f"'biomancy-shot-n43n-003f-009-full.png' in {root}",
    }
    outside = _write(tmp_path / "elsewhere.png", "not yours")
    escape = install.save / "biomancy-shot-n43n-003f-003-full.png"
    escape.symlink_to(outside)
    refusals[escape.name] = (
        f"'{escape.name}' resolves to {outside.resolve()}, which is outside "
        f"{root}. Captures are served from the save directory only."
    )
    for name, expected in refusals.items():
        with pytest.raises(captures_mod.CaptureError) as refused:
            captures_mod.read(install.save, "Biomancy", name)
        assert str(refused.value) == expected, name

    escape.unlink()
    with pytest.raises(ToolError) as negative:
        server_mod.prune_captures(keep=-1)
    assert str(negative.value) == "keep must be 0 or more, not -1"
    assert server_mod.prune_captures(keep=1) == {
        "removed": [names[0], names[1]],
        "remaining": [names[2]],
    }
    # `keep=0` means all of them, not none of them.
    assert server_mod.prune_captures(keep=0) == {"removed": [names[2]], "remaining": []}
    assert (install.save / "othermod-shot-n43n-003f-001-full.png").is_file()


# ---- build ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("output", "verdict", "summary"),
    [
        (
            "Building Biomancy\nCompilation finished with 0 errors and 2 warnings\n",
            (True, 0, 2, False),
            "Compilation finished with 0 errors and 2 warnings",
        ),
        (
            "Compilation finished with 3 errors, 1 warning\n",
            (False, 3, 1, False),
            "build failed: 3 error(s), 1 warning(s)",
        ),
        (
            (
                "Compilation finished with 0 errors and 0 warnings\n"
                "Mod Build error TML003: tModLoader is open\n"
            ),
            (False, 0, 0, True),
            (
                "tModLoader refused to build because the game is open. Close "
                "tModLoader and build again - this is not a compile failure."
            ),
        ),
        (
            "Compilation finished with ² errors and 99999999999 warnings\n",
            (True, 0, 0, False),
            "Compilation finished with 0 errors and 0 warnings",
        ),
        (
            "error: something before the compiler\n",
            (False, 0, 0, False),
            "build failed: 0 error(s), 0 warning(s)",
        ),
    ],
    ids=["warnings", "errors", "game-open", "not-counts", "no-compiler-line"],
)
def test_a_build_output_is_summarised_in_these_words(output, verdict, summary):
    result = build_mod.interpret(output)
    assert (result.ok, result.errors, result.warnings, result.game_was_open) == verdict
    assert result.summary == summary
    assert result.output == output


def test_a_timed_out_build_reports_its_own_words(tmp_path, monkeypatch):
    def too_slow(*args, timeout, **kwargs):
        raise build_mod.subprocess.TimeoutExpired(args[0], timeout)

    monkeypatch.setattr(build_mod.subprocess, "run", too_slow)
    result = build_mod.build(_config(tmp_path), timeout=12.6)

    assert result.summary == (
        "the build did not finish within 13s, so nothing is known about whether "
        "the code compiles"
    )
    assert (result.ok, result.timed_out) == (False, True)

    # POSITIVE CONTROL: the same config builds when the compiler answers.
    monkeypatch.setattr(
        build_mod.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(
            stdout="Compilation finished with 0 errors and 0 warnings\n", stderr=""
        ),
    )
    assert build_mod.build(_config(tmp_path)).summary == (
        "Compilation finished with 0 errors and 0 warnings"
    )

    nowhere = config_mod.Config(
        **{**_config(tmp_path).__dict__, "mod_source_win": None}
    )
    with pytest.raises(config_mod.ConfigError) as refused:
        build_mod.build(nowhere)
    assert str(refused.value) == (
        f"{tmp_path / 'Biomancy'} has no known Windows path, so there is nothing "
        "to hand `-build`. Set TMODLOADER_MOD_SOURCE_WIN."
    )


# ---- api search ------------------------------------------------------------------

_INDEX = (
    "Terraria.Main\ttype\tTerraria.Main\n"
    "Terraria.Main.raining\tfield\tSystem.Boolean\n"
    "Terraria.Main.maxRaining\tfield\tSystem.Single\n"
    "Terraria.Main.slimeRainKillCount\tfield\tSystem.Int32\n"
    "Terraria.Player.QuickSpawnItem(Terraria.DataStructures.IEntitySource, int)"
    "\tmethod\tSystem.Int32\n"
    "a torn line\n"
)


def _indexed(install, monkeypatch) -> None:
    index = _write(install.root / "api.txt", _INDEX)
    monkeypatch.setattr(server_mod.api_mod, "ensure_index", lambda cfg: index)


def test_api_search_ranks_and_reports_what_it_searched(install, monkeypatch):
    _indexed(install, monkeypatch)

    assert server_mod.api_search("RAIN", limit=10) == {
        "matches": [
            {
                "path": "Terraria.Main.raining",
                "kind": "field",
                "type": "System.Boolean",
            },
            {
                "path": "Terraria.Main.maxRaining",
                "kind": "field",
                "type": "System.Single",
            },
            {
                "path": "Terraria.Main.slimeRainKillCount",
                "kind": "field",
                "type": "System.Int32",
            },
        ],
        "indexed": 5,
        "truncated": False,
    }
    assert server_mod.api_search("rain", limit=1) == {
        "matches": [
            {"path": "Terraria.Main.raining", "kind": "field", "type": "System.Boolean"}
        ],
        "indexed": 5,
        "truncated": True,
    }
    assert [m["path"] for m in server_mod.api_search("ientitysource")["matches"]] == [
        "Terraria.Player.QuickSpawnItem(Terraria.DataStructures.IEntitySource, int)"
    ]
    with pytest.raises(ToolError) as refused:
        server_mod.api_search("rain", kind="event")
    assert str(refused.value) == "'event' is not one of type, field, property, method"
    with pytest.raises(ToolError) as empty:
        server_mod.api_search("   ")
    assert str(empty.value) == (
        "search needs something to look for. An empty query matches all 36,000 "
        "members, which is the index rather than an answer"
    )


@pytest.mark.xfail(
    strict=True,
    reason="api_search reports truncated=True whenever the match count equals "
    "limit, though nothing was cut",
)
def test_api_search_is_not_truncated_when_every_match_fits(install, monkeypatch):
    _indexed(install, monkeypatch)

    # POSITIVE CONTROL: three matches, limit two - one really was cut.
    cut = server_mod.api_search("rain", limit=2)
    assert (len(cut["matches"]), cut["truncated"]) == (2, True)

    # Three matches, limit three: all of them are here.
    whole = server_mod.api_search("rain", limit=3)
    assert (len(whole["matches"]), whole["truncated"]) == (3, False)


# ---- inventory and saves ---------------------------------------------------------


def test_the_inventory_tool_reports_each_fact_separately(install, monkeypatch):
    _write(install.save / "Worlds" / "Alpha.wld", "w", mtime=NOW)
    _as_if_on_drive_c(monkeypatch, install.save, untranslatable="none")
    (install.save / "Players").mkdir()
    (install.save / "Players" / "Betula.plr").write_bytes(
        plr_bytes("Betula_Calamity", difficulty=1)
    )
    (install.save / "Players" / "junk.plr").write_bytes(b"\0" * 32)
    _write(install.save / "Mods" / "enabled.json", '["CheatSheet", "Biomancy"]')
    (install.save / "Mods" / "Biomancy.tmod").write_bytes(b"T")
    (install.save / "Mods" / "Old.tmod").write_bytes(b"T")

    assert server_mod.inventory() == {
        "worlds": [{"name": "Alpha", "path_win": "C:\\Saves\\Worlds\\Alpha.wld"}],
        "players": [
            {
                "name": "Betula_Calamity",
                "file": "Betula",
                "difficulty": "mediumcore",
                "error": None,
            },
            {
                "name": None,
                "file": "junk",
                "difficulty": None,
                "error": "junk.plr: not a player file: the decrypted header has no "
                "relogic/player magic",
            },
        ],
        "mods": [
            {"name": "Biomancy", "enabled": True, "built_here": True},
            {"name": "CheatSheet", "enabled": True, "built_here": False},
            {"name": "Old", "enabled": False, "built_here": True},
        ],
    }


def test_snapshot_refusals_and_the_listing(install, monkeypatch):
    cfg = config_mod.load()
    _write(install.save / "Worlds" / "Alpha.wld", "world", mtime=NOW)
    _write(install.save / "Players" / "n43n.plr", "player", mtime=NOW)

    label_rule = (
        "is not a usable label. Letters, digits, dot, dash and underscore, "
        "starting with a letter or digit, up to 64 characters - a label becomes "
        "a directory name, so anything that could climb out of the snapshot "
        "folder is refused rather than rewritten."
    )
    refusals = {
        ("../up", lambda c: set()): f"'../up' {label_rule}",
        ("", lambda c: set()): f"'' {label_rule}",
        ("Auto-Before-Restore", lambda c: set()): "'Auto-Before-Restore' is "
        "reserved: `restore` writes 'auto-before-restore' automatically so that a "
        "restore can be undone. Taking it by hand would overwrite the one copy "
        "that undo depends on.",
        ("RESTORE-STATE.json", lambda c: set()): "'RESTORE-STATE.json' is "
        "reserved: the restore record is kept under that name beside the "
        "snapshots.",
        ("pre", lambda c: {9120, 404}): "cannot take the snapshot 'pre' while "
        "tModLoader is running (pids [404, 9120]). A running game owns these "
        "files: a copy taken now is mid-write, and a restore is overwritten by "
        "the next save. Stop the session first.",
    }
    for (label, pids), expected in refusals.items():
        with pytest.raises(saves_mod.SaveError) as refused:
            saves_mod.take(cfg, label, pids=pids, world="Alpha")
        assert str(refused.value) == expected, label

    with pytest.raises(saves_mod.SaveError) as no_world:
        saves_mod.take(cfg, "pre", pids=lambda c: set())
    assert str(no_world.value) == (
        "no world is configured, so there is nothing to snapshot. Set "
        "TMODLOADER_WORLD_WIN to the world this session drives, or name the world."
    )
    with pytest.raises(saves_mod.SaveError) as bare:
        saves_mod.world_stem("C:\\Worlds\\.WLD")
    assert str(bare.value) == "'C:\\\\Worlds\\\\.WLD' does not name a world"

    # POSITIVE CONTROL: the same label, idle, with a world named - and the
    # listing the tool reports for it.
    held = saves_mod.take(cfg, "pre", pids=lambda c: set(), world=r"C:\W\Alpha.WLD")
    assert (held.label, held.files, held.size) == (
        "pre",
        ("Worlds/Alpha.wld", "Players/n43n.plr"),
        11,
    )
    listed = server_mod.save_snapshots()
    assert listed == {
        "snapshots": [
            {
                "label": "pre",
                "taken": held.taken,
                "files": ["Worlds/Alpha.wld", "Players/n43n.plr"],
                "size": 11,
            }
        ],
        "root": str(install.root / ".tmodloader-mcp-snapshots"),
        "restore_state": None,
    }
    assert json.loads(
        (
            install.root / ".tmodloader-mcp-snapshots" / "pre" / "snapshot.json"
        ).read_text(encoding="utf-8")
    )["files"] == ["Worlds/Alpha.wld", "Players/n43n.plr"]
