"""End-to-end flows through the MCP surface, with a stand-in game on real files.

Every other suite here stops at one layer: the protocol tests drive the server
but only the tools that need no game, and the session tests drive the trigger
protocol with `Session.ask` monkeypatched out. This file joins them. Each test
calls the tools OVER THE PROTOCOL (the SDK's in-process client, so the output
is validated against the generated schema exactly as a real client sees it),
with the configuration read from the environment by `config.load`, and a
stand-in game that does what the responder does: polls the real trigger file,
deletes it, and writes its answers under the real per-player file names.

THE STAND-IN DOES NOT USE THIS PACKAGE TO MODEL THE MOD. It parses payloads
with its own few lines and writes to file names spelled out literally below
(`n43n` hashes to `003f`, the server answers as `port7810`), taken from
docs/MOD_CONTRACT.md. A stand-in built from `triggers.parse` and
`artifacts_for` would agree with the harness by construction and could not
fail on a naming disagreement, which is the bug class this layer exists for.

Tests marked `xfail(strict=True)` reproduce a real defect: they assert the
correct behaviour, fail today for the reason in their `reason=`, and will turn
the run red (XPASS) the day the defect is fixed, so the mark has to go with it.
"""

import base64
import json
import os
import re
import stat
import struct
import threading
import time
import zipfile
import zlib
from pathlib import Path

import anyio
import pytest
from mcp import Client
from plr_fixture import plr_bytes

from tmodloader_mcp import config as config_mod
from tmodloader_mcp import server as server_mod
from tmodloader_mcp import session as session_mod

MOD = "Fakemod"
PLAYER = "n43n"
#: md5("n43n")[:4] is 003f - the contract's token rule, spelled out rather
#: than computed by the code under test.
TOKEN = "n43n-003f"
PORT = 7810
SERVER_ADDRESS = "port7810"

#: A real Windows-style world path; `world_problem` wants `.wld` and no `/`.
WORLD_WIN = r"C:\Fake\Worlds\Testworld.wld"

#: The commands the stand-in publishes. `# replies: tagged` is the capability
#: line a current responder writes, so every request carries a request id and
#: every reply echoes it - the full modern path, not the degraded one.
CLIENT_COMMANDS = (
    "# commands served by this responder, written at load\n"
    "# replies: tagged\n"
    "# name\targ|noarg\tsummary\n"
    "diag\tnoarg\tWrite this side's state dump.\n"
    "shot\targ\tOne region of the frame (topleft, topright, full).\n"
    "say\targ\tPost a chat line.\n"
    "refuseme\tnoarg\tAlways refuses.\n"
    "breakme\tnoarg\tAlways errors.\n"
)
SERVER_COMMANDS = (
    "# replies: tagged\ndiag\tnoarg\tServer state dump.\nsay\targ\tPost a line.\n"
)


# ---- the install, from the environment -------------------------------------


@pytest.fixture
def install(tmp_path, monkeypatch):
    """A tree `config.check` accepts, configured ONLY through the environment.

    `_cfg()` is what every tool calls, and it reads `os.environ`, so the
    variables are set the way a client sets them rather than a Config being
    handed in. PowerShell is a real executable stand-in: `_tml_pids` runs it
    as a subprocess and parses its stdout, so the save verbs' "is a game
    running" question is answered by real process execution. It prints the
    contents of `pids.txt`, which a test writes to simulate a running game.
    """
    tml = tmp_path / "tml"
    (tml / "tModLoader-Logs" / "Old").mkdir(parents=True)
    dll = tml / "tModLoader.dll"
    dll.write_bytes(b"")
    # A known stamp, so the API index cache key is known without asking the
    # code under test how it builds one: size 0, mtime 1700000000.
    os.utime(dll, (1_700_000_000, 1_700_000_000))

    save = tmp_path / "save"
    for sub in ("Worlds", "Players", "Mods"):
        (save / sub).mkdir(parents=True)

    mod = tmp_path / "modsrc" / MOD
    mod.mkdir(parents=True)
    (mod / "build.txt").write_text("displayName = Fake\n")

    winbin = tmp_path / "winbin"
    winbin.mkdir()
    pids = tmp_path / "pids.txt"
    pids.write_text("")
    shell = winbin / "powershell.exe"
    shell.write_text(f'#!/bin/sh\ncat "{pids}"\nexit 0\n')
    shell.chmod(shell.stat().st_mode | stat.S_IXUSR)
    for name in ("taskkill.exe", "tasklist.exe"):
        (winbin / name).write_bytes(b"")

    for name in list(os.environ):
        if name.startswith("TMODLOADER_"):
            monkeypatch.delenv(name)
    env = {
        "TMODLOADER_DIR": str(tml),
        "TMODLOADER_SAVE_DIR": str(save),
        "TMODLOADER_MOD_SOURCE": str(mod),
        "TMODLOADER_MOD_SOURCE_WIN": r"C:\Fake\ModSources\Fakemod",
        "TMODLOADER_MOD_NAME": MOD,
        "TMODLOADER_WORLD_WIN": WORLD_WIN,
        "TMODLOADER_TASKKILL": str(winbin / "taskkill.exe"),
        "TMODLOADER_TASKLIST": str(winbin / "tasklist.exe"),
        "TMODLOADER_POWERSHELL": str(shell),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    # The server's process-global state, reset per test and restored after.
    monkeypatch.setattr(server_mod, "_session", None)
    monkeypatch.setattr(server_mod, "_last_world", None)

    class Install:
        pass

    out = Install()
    out.root = tmp_path
    out.tml = tml
    out.logs = tml / "tModLoader-Logs"
    out.save = save
    out.pids = pids
    out.cache = tmp_path / "cache"
    return out


def _session_up(install) -> session_mod.Session:
    """A session as `launch` would leave it, without starting a game.

    `launch` itself needs Windows; what every driving tool needs is only the
    Session it stored, so that is put where `launch` puts it.
    """
    sess = session_mod.Session(
        cfg=config_mod.load(), mode="server_client", port=PORT, player=PLAYER
    )
    server_mod._session = sess
    return sess


# ---- talking to the server over the protocol -------------------------------


def _over_protocol(call):
    """Run `call(client)` against the real MCPServer, in-process."""

    async def main():
        async with Client(server_mod.mcp) as client:
            return await call(client)

    return anyio.run(main)


def _tool(name: str, args: dict | None = None):
    return _over_protocol(lambda c: c.call_tool(name, args or {}))


def _text(result) -> str:
    return "".join(c.text for c in result.content if hasattr(c, "text"))


def _ok(result) -> dict:
    assert not result.is_error, _text(result)
    assert result.structured_content is not None
    return result.structured_content


def _refused(result) -> str:
    assert result.is_error, f"expected a refusal, got {result.structured_content}"
    return _text(result)


# ---- a stand-in game --------------------------------------------------------


def _chunk(kind: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data))
    )


def _png(label: str) -> bytes:
    """A real 1x1 PNG carrying `label` in a tEXt chunk, so two are distinct."""
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
        + _chunk(b"tEXt", b"region\x00" + label.encode())
        + _chunk(b"IDAT", zlib.compress(b"\x00\x00"))
        + _chunk(b"IEND", b"")
    )


def _publish(install, *, server: bool = False, text: str | None = None) -> None:
    name = f"{MOD.lower()}-commands{'-server' if server else ''}.txt"
    body = text if text is not None else SERVER_COMMANDS if server else CLIENT_COMMANDS
    (install.save / name).write_text(body)


def _write(path: Path, data: bytes) -> None:
    """Whole-file write the way a careful responder does: stage, then rename."""
    staged = path.with_name(path.name + ".tmp-standin")
    staged.write_bytes(data)
    staged.replace(path)


class StandInGame:
    """Polls BOTH trigger files and answers like DevResponder.

    `diag` maps a side ("client"/"server") to a callable returning the dump
    text for the n-th request, so a counter can move between polls. Every
    payload consumed is recorded in `heard`, raw, so a test can assert exactly
    what was written to disk.
    """

    def __init__(self, install, *, diag=None, replies=None):
        self.save = install.save
        self.diag = diag or {}
        self.replies = replies or {}
        self.heard: list[tuple[str, str]] = []
        self.diag_count = {"client": 0, "server": 0}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(timeout=5)

    @staticmethod
    def _parse(payload: str):
        text = payload.strip()
        request_id = None
        tagged = re.search(r"#(r-[0-9a-f]{4,32})$", text)
        if tagged:
            request_id = tagged.group(1)
            text = text[: tagged.start()].rstrip()
        target = None
        if "@" in text:
            text, target = (part.strip() for part in text.split("@", 1))
        argument = None
        if ":" in text:
            text, argument = (part.strip() for part in text.split(":", 1))
        return text.lower(), target, argument, request_id

    def _run(self):
        prefix = MOD.lower()
        triggers = {
            "client": self.save / f"{prefix}-capture.trigger",
            "server": self.save / f"{prefix}-capture-server.trigger",
        }
        while not self._stop.is_set():
            for side, trigger in triggers.items():
                try:
                    payload = trigger.read_text(encoding="utf-8")
                except OSError:
                    continue
                trigger.unlink()
                self.heard.append((side, payload))
                self._answer(side, payload)
            time.sleep(0.01)

    def _answer(self, side: str, payload: str) -> None:
        prefix = MOD.lower()
        command, target, argument, request_id = self._parse(payload)
        if side == "server":
            if target != SERVER_ADDRESS:
                return
            token, suffix = SERVER_ADDRESS, "-server"
        else:
            if target != PLAYER:
                return
            token, suffix = TOKEN, ""

        if command == "diag":
            self.diag_count[side] += 1
            dump = self.diag[side](self.diag_count[side])
            _write(self.save / f"{prefix}-diag-{token}{suffix}.txt", dump.encode())
            text = "OK: diag written"
        elif command == "shot":
            _write(self.save / f"{prefix}-shot-{token}.png", _png(argument))
            text = f"OK: shot {argument}"
        elif command == "say":
            text = f"OK: said {argument}"
        elif command == "refuseme":
            text = "REFUSED: not in this world"
        elif command == "breakme":
            text = "ERROR: something broke"
        else:
            text = f"ERROR: unknown {command}"
        text = self.replies.get(command, text)

        echo = f"#{request_id}\n" if request_id else ""
        _write(
            self.save / f"{prefix}-capture-{token}{suffix}.txt",
            (echo + text + "\n").encode(),
        )


CLIENT_DUMP = (
    "version: 0.8.1\n"
    "side: client netmode=1\n"
    "npcs: active=2 mutated=1\n"
    "  idx=0 type=37 name=Old Man life=250/250 at=770,231\n"
    "  idx=1 type=22 name=Guide life=250/250 at=2171,253\n"
    "creep-tiles: {n}\n"
    "world-ready: True\n"
    "strains: N/A (never sent to clients)\n"
)
SERVER_DUMP = "version: 0.8.1\nside: server netmode=2\ncreep-tiles: 9\n"


def _dumps(client_tiles=lambda n: 47):
    return {
        "client": lambda n: CLIENT_DUMP.format(n=client_tiles(n)),
        "server": lambda n: SERVER_DUMP,
    }


_REQUEST_ID = r"#r-[0-9a-f]{12}"


# ---- trigger / commands -----------------------------------------------------


def test_trigger_round_trip_addresses_this_player_and_strips_the_echo(install):
    """`trigger` composes against the PUBLISHED list, addresses this session's
    own player, tags the request, and hands back the reply with the echo
    stripped - across commands.py, triggers.py, session.py and the schema."""
    _session_up(install)
    _publish(install)

    with StandInGame(install, diag=_dumps()) as game:
        out = _ok(_tool("trigger", {"command": "SAY", "argument": "hello world"}))
        unserved = _tool("trigger", {"command": "teleport"})

    assert out == {
        "command": "SAY",
        "ok": True,
        "refused": False,
        "text": "OK: said hello world",
        "note": None,
    }
    assert len(game.heard) == 1, game.heard
    side, payload = game.heard[0]
    assert side == "client"
    # The mod's own spelling of the verb, the argument, this player, an id.
    assert re.fullmatch(rf"say:hello world@{PLAYER}{_REQUEST_ID}", payload), payload
    assert not (install.save / f"{MOD.lower()}-capture.trigger").exists()

    # Negative, same run: a verb the mod does not publish never reaches disk.
    text = _refused(unserved)
    assert "does not serve 'teleport'" in text
    assert "'say'" in text
    assert len(game.heard) == 1


def test_a_refusal_and_an_error_are_told_apart_from_success(install):
    _session_up(install)
    _publish(install)

    with StandInGame(install, diag=_dumps()):
        fine = _ok(_tool("trigger", {"command": "say", "argument": "x"}))
        refused = _ok(_tool("trigger", {"command": "refuseme"}))
        broken = _ok(_tool("trigger", {"command": "breakme"}))
        wrong_arg = _tool("trigger", {"command": "refuseme", "argument": "x"})

    assert (fine["ok"], fine["refused"]) == (True, False)
    assert refused == {
        "command": "refuseme",
        "ok": False,
        "refused": True,
        "text": "REFUSED: not in this world",
        "note": None,
    }
    assert (broken["ok"], broken["refused"], broken["text"]) == (
        False,
        False,
        "ERROR: something broke",
    )
    assert "takes no argument" in _refused(wrong_arg)


def test_trigger_to_the_server_goes_to_its_own_trigger_addressed_by_port(install):
    _session_up(install)
    _publish(install)
    _publish(install, server=True)

    with StandInGame(install, diag=_dumps()) as game:
        out = _ok(
            _tool("trigger", {"command": "say", "argument": "hi", "server": True})
        )
        client_only = _tool(
            "trigger", {"command": "shot", "argument": "full", "server": True}
        )

    assert out["text"] == "OK: said hi" and out["ok"] is True
    assert [side for side, _ in game.heard] == ["server"]
    assert re.fullmatch(rf"say:hi@{SERVER_ADDRESS}{_REQUEST_ID}", game.heard[0][1])
    # The server publishes its own list, and `shot` is not on it.
    assert "does not serve 'shot'" in _refused(client_only)


def test_commands_reports_the_published_list_and_absence_differently(install):
    _session_up(install)
    _publish(install)

    client = _ok(_tool("commands", {}))
    server = _ok(_tool("commands", {"server": True}))

    assert client["responder"] is True and client["note"] is None
    assert client["commands"] == [
        {
            "name": "diag",
            "takes_argument": False,
            "summary": "Write this side's state dump.",
        },
        {
            "name": "shot",
            "takes_argument": True,
            "summary": "One region of the frame (topleft, topright, full).",
        },
        {"name": "say", "takes_argument": True, "summary": "Post a chat line."},
        {"name": "refuseme", "takes_argument": False, "summary": "Always refuses."},
        {"name": "breakme", "takes_argument": False, "summary": "Always errors."},
    ]
    assert server["responder"] is False and server["commands"] == []
    assert "no command list at" in server["note"]
    assert server["note"].endswith("nothing is on its way.")


@pytest.mark.xfail(
    strict=True,
    reason="commands.parse_published keeps only parts[2] of a published line, "
    "so a summary containing a tab is cut at it despite its docstring",
)
def test_a_published_summary_containing_a_tab_survives_whole(install):
    """`parse_published` says the summary "may itself contain tabs and is taken
    whole"; the mod's registry strips CR/LF from a summary but not tabs, so a
    tab does reach the file."""
    _session_up(install)
    _publish(
        install,
        text="diag\tnoarg\tState dump.\nmove\targ\tMove the player\tx,y in tiles.\n",
    )

    out = _ok(_tool("commands", {}))

    # Positive control: a summary without a tab survives.
    assert out["commands"][0]["summary"] == "State dump."
    assert out["commands"][1]["summary"] == "Move the player\tx,y in tiles."


# ---- diag / wait_until ------------------------------------------------------


def test_diag_returns_typed_fields_and_records_from_the_addressed_dump(install):
    _session_up(install)
    _publish(install)

    with StandInGame(install, diag=_dumps()) as game:
        client = _ok(_tool("diag", {}))
        server_unpublished = _tool("diag", {"server": True})

    assert client == {
        "side": "client",
        "fields": {
            "version": "0.8.1",
            "side": "client netmode=1",
            "npcs": "active=2 mutated=1",
            "creep-tiles": 47,
            "world-ready": True,
            "strains": None,
        },
        "records": {
            "npcs": [
                "idx=0 type=37 name=Old Man life=250/250 at=770,231",
                "idx=1 type=22 name=Guide life=250/250 at=2171,253",
            ]
        },
    }
    assert [side for side, _ in game.heard] == ["client"]
    assert re.fullmatch(rf"diag@{PLAYER}{_REQUEST_ID}", game.heard[0][1])
    # The dump the harness read is the per-player one, and the reply file too.
    assert (install.save / f"fakemod-diag-{TOKEN}.txt").is_file()

    # Negative, same run: the server published nothing, which is "no
    # responder", not a timeout.
    assert "no command list at" in _refused(server_unpublished)


def test_diag_of_the_server_reads_the_port_addressed_dump(install):
    _session_up(install)
    _publish(install)
    _publish(install, server=True)

    with StandInGame(install, diag=_dumps()):
        server = _ok(_tool("diag", {"server": True}))

    assert server == {
        "side": "server",
        "fields": {"version": "0.8.1", "side": "server netmode=2", "creep-tiles": 9},
        "records": {},
    }
    assert (install.save / f"fakemod-diag-{SERVER_ADDRESS}-server.txt").is_file()
    assert not (install.save / f"fakemod-diag-{TOKEN}.txt").exists()


def test_wait_until_polls_until_a_typed_counter_crosses_the_value(install):
    _session_up(install)
    _publish(install)

    with StandInGame(install, diag=_dumps(client_tiles=lambda n: n)) as game:
        got = _ok(
            _tool(
                "wait_until",
                {"field": "creep-tiles", "op": ">=", "value": "2", "poll": 0.05},
            )
        )
        before = len(game.heard)
        bad_op = _tool("wait_until", {"field": "creep-tiles", "op": "=~", "value": "2"})
        after = len(game.heard)

    assert got["matched"] is True
    assert got["last"] == 2
    assert got["polls"] == 2
    assert got["note"] is None
    # Refused before the first poll: nothing was asked of the game.
    text = _refused(bad_op)
    assert "'=~' is not a comparison" in text
    assert "==, !=, <, <=, >, >=, contains, changed" in text
    assert after == before


@pytest.mark.xfail(
    strict=True,
    reason="session._unknown_field_message says 'the server reports' whenever the "
    "dump has a `side` field, which every client diag has",
)
def test_wait_until_names_the_side_that_was_actually_asked(install):
    """A misspelled field on the CLIENT is reported as the SERVER's."""
    _session_up(install)
    _publish(install)
    _publish(install, server=True)

    with StandInGame(install, diag=_dumps()):
        on_server = _tool(
            "wait_until",
            {"field": "creep-tile", "op": "==", "value": "1", "server": True},
        )
        on_client = _tool(
            "wait_until", {"field": "creep-tile", "op": "==", "value": "1"}
        )

    # Control: the server-side refusal says server and lists the real fields.
    server_text = _refused(on_server)
    assert "the server reports no field named 'creep-tile'" in server_text
    assert "creep-tiles, side, version" in server_text

    client_text = _refused(on_client)
    assert "no field named 'creep-tile'" in client_text
    assert "creep-tiles" in client_text
    assert "the server reports" not in client_text, client_text


# ---- shot / captures / read_capture / prune_captures ------------------------


def test_shots_are_listed_read_back_and_pruned_end_to_end(install):
    _session_up(install)
    _publish(install)

    with StandInGame(install, diag=_dumps()):
        first = _ok(_tool("shot", {"region": "topleft"}))
        second = _ok(_tool("shot", {"region": "Top-Right"}))

    name1 = f"fakemod-shot-{TOKEN}-001-topleft.png"
    name2 = f"fakemod-shot-{TOKEN}-002-topright.png"
    assert first == {"path": str(install.save / name1), "region": "topleft"}
    assert second == {"path": str(install.save / name2), "region": "Top-Right"}
    # The drop box was emptied into the numbered names.
    assert not (install.save / f"fakemod-shot-{TOKEN}.png").exists()

    assert _ok(_tool("captures")) == {"captures": [name1, name2]}

    image = _tool("read_capture", {"name": name2})
    assert not image.is_error, _text(image)
    assert base64.b64decode(image.content[0].data) == _png("Top-Right")

    older = time.time() - 100
    os.utime(install.save / name1, (older, older))
    pruned = _ok(_tool("prune_captures", {"keep": 1}))
    assert pruned == {"removed": [name1], "remaining": [name2]}

    # Negative, same run: what was pruned cannot be read back.
    assert f"there is no capture called '{name1}'" in _refused(
        _tool("read_capture", {"name": name1})
    )


@pytest.mark.xfail(
    strict=True,
    reason="session.shot numbers captures with {index:03d}, which grows to four "
    "digits at 1000, while captures.capture_pattern accepts exactly \\d{3}",
)
def test_the_thousandth_capture_is_still_visible_to_captures(install):
    """The index comes from the highest number ON DISK, and `prune` keeps the
    newest, so an agent that shoots in a loop and prunes reaches 1000 with a
    handful of files present. From then on every capture is taken, reported,
    and invisible to `captures`, `read_capture` and `prune_captures`."""
    _session_up(install)
    _publish(install)
    (install.save / f"fakemod-shot-{TOKEN}-998-full.png").write_bytes(_png("old"))

    with StandInGame(install, diag=_dumps()):
        ninth = _ok(_tool("shot", {"region": "full"}))
        thousandth = _ok(_tool("shot", {"region": "full"}))

    # Positive control: 999 is a three-digit index and is listed.
    assert Path(ninth["path"]).name == f"fakemod-shot-{TOKEN}-999-full.png"
    listed = _ok(_tool("captures"))["captures"]
    assert f"fakemod-shot-{TOKEN}-999-full.png" in listed

    assert Path(thousandth["path"]).is_file()
    assert Path(thousandth["path"]).name in listed, listed


@pytest.mark.xfail(
    strict=True,
    reason="captures.contained resolves a capture-named symlink and returns the "
    "TARGET, so prune_captures unlinks a non-capture file in the save directory",
)
def test_prune_never_deletes_a_file_that_is_not_a_capture(install):
    """`prune`'s docstring: a symlink named like a capture "passes the pattern
    while resolving somewhere else entirely. `contained` is what notices." It
    notices only when the target is OUTSIDE the save directory. A target that
    is a direct child - here tModLoader's own config.json - passes, and the
    unlink is applied to the resolved path. `read_capture` serves the same
    file's bytes as a PNG through the same name."""
    _session_up(install)
    real_old = install.save / f"fakemod-shot-{TOKEN}-001-full.png"
    real_new = install.save / f"fakemod-shot-{TOKEN}-002-full.png"
    real_old.write_bytes(_png("one"))
    real_new.write_bytes(_png("two"))
    older = time.time() - 100
    os.utime(real_old, (older, older))

    # Positive control: an ordinary prune removes exactly the oldest capture.
    assert _ok(_tool("prune_captures", {"keep": 1})) == {
        "removed": [real_old.name],
        "remaining": [real_new.name],
    }

    settings = install.save / "config.json"
    settings.write_text('{"keep": "me"}')
    (install.save / f"fakemod-shot-{TOKEN}-003-full.png").symlink_to("config.json")

    _tool("prune_captures", {"keep": 0})

    assert settings.is_file(), "prune_captures deleted config.json"
    assert settings.read_text() == '{"keep": "me"}'


# ---- heartbeat / diagnose_silence -------------------------------------------


HEARTBEAT = (
    "hooks-seen: PostUpdateEverything\n"
    "gameMenu: False\n"
    "dedServ: {ded}\n"
    "world-ready: True\n"
    "armed: True\n"
    "polls: 12\n"
)

_ARMED = "live, world loaded, bridge armed — this side can answer."


def test_heartbeat_reports_each_client_and_the_server_from_disk(install):
    (install.save / f"fakemod-hooks-{TOKEN}.txt").write_text(
        HEARTBEAT.format(ded=False)
    )
    server_file = install.save / "fakemod-hooks-server.txt"
    server_file.write_text(HEARTBEAT.format(ded=True))

    out = _ok(_tool("heartbeat"))

    assert len(out["clients"]) == 1
    client = out["clients"][0]
    assert 0 <= client.pop("age_seconds") < 45
    assert client == {
        "side": "client",
        "player": TOKEN,
        "present": True,
        "live": True,
        "world_ready": True,
        "armed": True,
        "fields": {
            "hooks-seen": "PostUpdateEverything",
            "gameMenu": False,
            "dedServ": False,
            "world-ready": True,
            "armed": True,
            "polls": 12,
        },
        "diagnosis": _ARMED,
    }
    assert out["server"]["side"] == "server"
    assert out["server"]["player"] is None
    assert out["server"]["diagnosis"] == _ARMED

    # Negative, same run: the same file gone stale reads as a dead game.
    old = time.time() - 120
    os.utime(server_file, (old, old))
    stale = _ok(_tool("heartbeat"))["server"]
    assert (stale["present"], stale["live"]) == (True, False)
    assert stale["diagnosis"].startswith("heartbeat is stale (")
    assert "a game that ran and is no longer running" in stale["diagnosis"]


@pytest.mark.xfail(
    strict=True,
    reason="server.heartbeat reads only <mod>-hooks-server.txt; a server started "
    "with -port writes <mod>-hooks-port<N>-server.txt (which launch watches)",
)
def test_heartbeat_finds_a_server_that_writes_under_its_port(install):
    """MOD_CONTRACT.md: "A DEDICATED SERVER writes `<mod>-hooks-port<N>-server.txt`",
    and `launch` always passes `-port`. The tool reports that server absent -
    "The mod is not loaded" - while it is live, armed and answering, and the
    running session knows exactly which port it is."""
    _session_up(install)
    legacy = install.save / "fakemod-hooks-server.txt"
    legacy.write_text(HEARTBEAT.format(ded=True))

    # Positive control: the pre-address name is found.
    assert _ok(_tool("heartbeat"))["server"]["diagnosis"] == _ARMED

    legacy.unlink()
    (install.save / f"fakemod-hooks-{SERVER_ADDRESS}-server.txt").write_text(
        HEARTBEAT.format(ded=True)
    )
    server = _ok(_tool("heartbeat"))["server"]
    assert server["present"] is True, server["diagnosis"]
    assert server["diagnosis"] == _ARMED


@pytest.mark.xfail(
    strict=True,
    reason="server.diagnose_silence reads only <mod>-hooks-server.txt, so a "
    "port-addressed server's live heartbeat is reported as absent",
)
def test_the_diagnose_silence_prompt_reads_the_port_named_server_heartbeat(install):
    _session_up(install)
    (install.save / f"fakemod-hooks-{TOKEN}.txt").write_text(
        HEARTBEAT.format(ded=False)
    )
    (install.save / f"fakemod-hooks-{SERVER_ADDRESS}-server.txt").write_text(
        HEARTBEAT.format(ded=True)
    )

    prompt = _over_protocol(lambda c: c.get_prompt("diagnose_silence"))
    text = prompt.messages[0].content.text

    # Positive control: the client's tokened heartbeat is read.
    assert f"client heartbeat ({TOKEN}): {_ARMED}" in text
    assert f"server heartbeat: {_ARMED}" in text, text


# ---- logs / log_files / log_since / log_watch -------------------------------


def test_log_since_resumes_by_bytes_withholds_a_fragment_and_sees_rotation(install):
    log = install.logs / "client.log"
    log.write_bytes(b"boot\nmod loaded\n")

    first = _ok(_tool("log_since", {"name": "client.log"}))
    assert first["lines"] == ["boot", "mod loaded"]
    assert first["next_offset"] == 16
    assert (first["restarted"], first["truncated"]) == (False, False)

    with log.open("ab") as handle:
        handle.write(b"tick 1\nhalf a li")
    second = _ok(
        _tool(
            "log_since",
            {"name": "client.log", "offset": 16, "fingerprint": first["fingerprint"]},
        )
    )
    # The unterminated tail is left for next time, not split across two reads.
    assert second["lines"] == ["tick 1"]
    assert second["next_offset"] == 23
    assert second["restarted"] is False

    # Nothing but the fragment: no line is returned and the offset holds.
    fragment = _ok(_tool("log_since", {"name": "client.log", "offset": 23}))
    assert (fragment["lines"], fragment["next_offset"]) == ([], 23)

    # A new run that has already OUTGROWN the old offset: only the fingerprint
    # can tell, and it does.
    log.write_bytes(b"NEW RUN header line that is long\nmod loaded again\n")
    third = _ok(
        _tool(
            "log_since",
            {"name": "client.log", "offset": 23, "fingerprint": second["fingerprint"]},
        )
    )
    assert third["restarted"] is True
    assert third["lines"] == ["NEW RUN header line that is long", "mod loaded again"]
    assert third["next_offset"] == len(
        b"NEW RUN header line that is long\nmod loaded again\n"
    )

    # Negative, same run: a path is not a log name.
    assert "is not a log filename" in _refused(
        _tool("log_since", {"name": "../client.log"})
    )


def test_log_watch_matches_history_then_only_what_is_new(install):
    log = install.logs / "server.log"
    log.write_bytes(b"Loading mods\nFakemod loaded\nListening on 7810\n")

    history = _ok(
        _tool("log_watch", {"name": "server.log", "contains": "FAKEMOD", "timeout": 5})
    )
    assert history["matched"] is True
    assert history["lines"] == ["Fakemod loaded"]
    assert history["polls"] == 1
    end = history["next_offset"]
    assert end == log.stat().st_size

    quiet = _ok(
        _tool(
            "log_watch",
            {
                "name": "server.log",
                "contains": "fakemod",
                "offset": end,
                "timeout": 0.2,
                "poll": 0.05,
            },
        )
    )
    # Not matching is an answer: the earlier line is not news.
    assert quiet["matched"] is False and quiet["lines"] == []
    assert quiet["next_offset"] == end
    assert quiet["polls"] >= 1

    with log.open("ab") as handle:
        handle.write(b"Fakemod unloaded\n")
    news = _ok(
        _tool(
            "log_watch",
            {
                "name": "server.log",
                "contains": "fakemod",
                "offset": end,
                "fingerprint": quiet["fingerprint"],
            },
        )
    )
    assert news["lines"] == ["Fakemod unloaded"]
    assert news["restarted"] is False

    assert "there is no 'client.log'" in _refused(
        _tool("log_watch", {"name": "client.log", "contains": "x", "timeout": 0})
    )


def test_logs_previous_reads_the_newest_archive_filtered_before_the_tail(install):
    (install.logs / "client.log").write_text("retry run\n")
    old = install.logs / "Old"
    for name, body, when in (
        ("older.zip", "Error: from two runs ago\n", 1_000_000),
        ("newer.zip", "boot\nError: A\nnoise\nError: B\nshutdown\n", 2_000_000),
    ):
        with zipfile.ZipFile(old / name, "w") as archive:
            archive.writestr("client.log", body)
        os.utime(old / name, (when, when))

    assert _ok(_tool("log_files")) == {"logs": ["client.log"], "archived_runs": 2}

    out = _ok(
        _tool(
            "logs",
            {"name": "client.log", "previous": True, "contains": "error", "lines": 1},
        )
    )
    assert out == {
        "name": "client.log",
        "previous": True,
        "found": True,
        "lines": ["Error: B"],
    }

    missing = _ok(_tool("logs", {"name": "server.log", "previous": True}))
    assert missing["found"] is False and missing["lines"] == []
    assert "is not in the newest archive newer.zip" in missing["note"]

    assert "is not a number of lines" in _refused(
        _tool("logs", {"name": "client.log", "lines": -1})
    )


# ---- api_search, from a cached index ----------------------------------------


INDEX = (
    "Terraria.Main.slimeRainKillCount\tfield\tSystem.Int32\n"
    "Terraria.Main.raining\tfield\tSystem.Boolean\n"
    "Terraria.Main.StartRain()\tmethod\tSystem.Void\n"
    "this line is malformed\n"
    "Terraria.GameContent.Weather.RainingHelper\ttype\t\n"
    "Terraria.Rain.Go()\tmethod\tSystem.Void\n"
    "Terraria.Main.weather\tfield\tTerraria.RainState\n"
)


def _index(install) -> None:
    root = install.cache / "tmodloader-mcp"
    root.mkdir(parents=True)
    (root / "api-0-1700000000.txt").write_text(INDEX)


def test_api_search_ranks_exact_then_name_then_path(install):
    _index(install)

    out = _ok(_tool("api_search", {"query": "Raining"}))
    assert out == {
        "matches": [
            {
                "path": "Terraria.Main.raining",
                "kind": "field",
                "type": "System.Boolean",
            },
            {
                "path": "Terraria.GameContent.Weather.RainingHelper",
                "kind": "type",
                "type": "",
            },
        ],
        "indexed": 6,
        "truncated": False,
    }

    # Name contains, by path length; then path only; then type only.
    ranked = _ok(_tool("api_search", {"query": "rain"}))
    assert [m["path"] for m in ranked["matches"]] == [
        "Terraria.Main.raining",
        "Terraria.Main.StartRain()",
        "Terraria.Main.slimeRainKillCount",
        "Terraria.GameContent.Weather.RainingHelper",
        "Terraria.Rain.Go()",
        "Terraria.Main.weather",
    ]

    methods = _ok(_tool("api_search", {"query": "rain", "kind": "method"}))
    assert [m["path"] for m in methods["matches"]] == [
        "Terraria.Main.StartRain()",
        "Terraria.Rain.Go()",
    ]

    capped = _ok(_tool("api_search", {"query": "rain", "limit": 2}))
    assert [m["path"] for m in capped["matches"]] == [
        "Terraria.Main.raining",
        "Terraria.Main.StartRain()",
    ]
    assert capped["truncated"] is True

    assert "'event' is not one of type, field, property, method" in _refused(
        _tool("api_search", {"query": "rain", "kind": "event"})
    )


@pytest.mark.xfail(
    strict=True,
    reason="server.api_search sets truncated = len(found) == limit, so it says "
    "results were cut when exactly `limit` members matched and none were",
)
def test_api_search_is_not_truncated_when_every_match_fit(install):
    _index(install)

    # Positive control: six members match "rain"; a limit of 5 cuts one.
    cut = _ok(_tool("api_search", {"query": "rain", "limit": 5}))
    assert len(cut["matches"]) == 5 and cut["truncated"] is True

    exact = _ok(_tool("api_search", {"query": "rain", "limit": 6}))
    assert len(exact["matches"]) == 6
    assert exact["truncated"] is False


@pytest.mark.xfail(
    strict=True,
    reason="api.search slices scored[:limit] with no bound check, so a negative "
    "limit silently drops the worst-ranked matches and reports truncated=false",
)
def test_api_search_refuses_a_negative_limit(install):
    _index(install)

    whole = _ok(_tool("api_search", {"query": "rain"}))
    assert len(whole["matches"]) == 6  # positive control

    negative = _tool("api_search", {"query": "rain", "limit": -1})
    assert negative.is_error, negative.structured_content


# ---- save_snapshot / save_snapshots / save_restore --------------------------


def test_a_snapshot_round_trip_restores_bytes_and_keeps_an_undo(install):
    worlds, players = install.save / "Worlds", install.save / "Players"
    (worlds / "Testworld.wld").write_bytes(b"world v1")
    (worlds / "Testworld.twld").write_bytes(b"twld v1")
    (worlds / "Other.wld").write_bytes(b"not this world")
    (players / "n43n.plr").write_bytes(b"player v1")
    (players / "n43n.plr.bak").write_bytes(b"game's own backup")

    taken = _ok(_tool("save_snapshot", {"label": "pre-test"}))
    assert taken["label"] == "pre-test"
    assert taken["files"] == [
        "Worlds/Testworld.wld",
        "Worlds/Testworld.twld",
        "Players/n43n.plr",
    ]
    assert taken["size"] == len(b"world v1") + len(b"twld v1") + len(b"player v1")

    # The run changes the world and the character.
    (worlds / "Testworld.wld").write_bytes(b"world v2, mutated")
    (players / "n43n.plr").write_bytes(b"player v2")

    put = _ok(_tool("save_restore", {"label": "pre-test"}))
    assert put == {
        "label": "pre-test",
        "files": ["Worlds/Testworld.wld", "Worlds/Testworld.twld", "Players/n43n.plr"],
        "size": taken["size"],
        "undo": "auto-before-restore",
        "removed": [],
        "undo_kept": None,
    }
    assert (worlds / "Testworld.wld").read_bytes() == b"world v1"
    assert (players / "n43n.plr").read_bytes() == b"player v1"
    assert (worlds / "Other.wld").read_bytes() == b"not this world"

    listed = _ok(_tool("save_snapshots"))
    assert [s["label"] for s in listed["snapshots"]] == [
        "auto-before-restore",
        "pre-test",
    ]
    assert listed["restore_state"] == {
        "state": "restored",
        "from": "pre-test",
        "undo": "auto-before-restore",
    }
    undo_dir = Path(listed["root"]) / "auto-before-restore"
    assert (undo_dir / "Worlds" / "Testworld.wld").read_bytes() == b"world v2, mutated"

    # Negative, same run: with a game in the process table, both verbs refuse
    # and touch nothing. The pid comes back through a real subprocess.
    install.pids.write_text("4242 133500000000000000\n")
    refused = _refused(_tool("save_restore", {"label": "auto-before-restore"}))
    assert "while tModLoader is running (pids [4242])" in refused
    assert (worlds / "Testworld.wld").read_bytes() == b"world v1"
    assert "is not a usable label" in _refused(
        _tool("save_snapshot", {"label": "../x"})
    )


# ---- session-less surface ---------------------------------------------------


def test_status_follows_the_session_and_the_session_tools_refuse_without_one(install):
    idle = _ok(_tool("status"))
    assert idle == {
        "running": False,
        "mode": None,
        "port": None,
        "player": None,
        "world": None,
        "joined": None,
        "started_pids": None,
    }
    for name, args in (
        ("trigger", {"command": "diag"}),
        ("diag", {}),
        ("shot", {"region": "full"}),
        ("join", {"player": "tst2"}),
    ):
        assert "no session — call `launch` first" in _refused(_tool(name, args)), name
    assert "no session to restart" in _refused(_tool("restart"))
    assert _ok(_tool("stop")) == {"killed_pids": [], "note": "no session was running"}

    sess = _session_up(install)
    sess.started.update({31, 7})
    sess.joined.append("tst2")
    sess.world = WORLD_WIN
    assert _ok(_tool("status")) == {
        "running": True,
        "mode": "server_client",
        "port": PORT,
        "player": PLAYER,
        "world": WORLD_WIN,
        "joined": ["tst2"],
        "started_pids": [7, 31],
    }
    assert "a session is already running" in _refused(_tool("launch"))


def test_inventory_reads_names_from_inside_player_files(install):
    worlds = install.save / "Worlds"
    (worlds / "Older.wld").write_bytes(b"")
    os.utime(worlds / "Older.wld", (1_000_000, 1_000_000))
    (worlds / "Newer.wld").write_bytes(b"")
    (worlds / "Newer.wld.bak").write_bytes(b"")
    (install.save / "Players" / "n43n.plr").write_bytes(plr_bytes("n43n_Inside", 3))
    (install.save / "Players" / "broken.plr").write_bytes(b"not encrypted")
    (install.save / "Mods" / "Fakemod.tmod").write_bytes(b"")
    (install.save / "Mods" / "enabled.json").write_text(json.dumps(["Workshop"]))

    out = _ok(_tool("inventory"))

    assert out["worlds"] == [
        {"name": "Newer", "path_win": None},
        {"name": "Older", "path_win": None},
    ]
    players = {p["file"]: p for p in out["players"]}
    assert players["n43n"] == {
        "name": "n43n_Inside",
        "file": "n43n",
        "difficulty": "journey",
        "error": None,
    }
    # Negative, same run: an unreadable file is listed with its reason.
    assert players["broken"]["name"] is None
    assert players["broken"]["error"]
    assert out["mods"] == [
        {"name": "Fakemod", "enabled": False, "built_here": True},
        {"name": "Workshop", "enabled": True, "built_here": False},
    ]
